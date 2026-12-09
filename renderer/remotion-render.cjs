#!/usr/bin/env node
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');

const EVENT_PREFIX = 'URC_EVENT:';
const emit = (stage, progress, message, extra = {}) => {
  process.stdout.write(EVENT_PREFIX + JSON.stringify({ stage, progress, message, ...extra }) + '\n');
};

const ensurePreinstalledBrowser = async (ensureBrowser, chromeMode, diagnostics = {}) => {
  const expectedVersion = diagnostics.expectedVersion || 'unknown';
  const projectVersion = diagnostics.projectVersion || 'unknown';
  if (projectVersion !== expectedVersion) {
    throw new Error(
      `Remotion version mismatch: this renderer image preinstalls Remotion ${expectedVersion}, ` +
      `but this project uses Remotion ${projectVersion}. Align remotion, @remotion/bundler, and ` +
      '@remotion/renderer to the image version and redeploy the worker image.'
    );
  }

  try {
    return await ensureBrowser({
      chromeMode,
      logLevel: 'warn',
      // Remotion invokes this only when it would need to download the browser.
      // Throwing here deliberately prevents runtime network access/downloads.
      onBrowserDownload: () => {
        throw new Error(
          `Runtime browser downloads are disabled. The preinstalled Remotion ${expectedVersion} ` +
          `${chromeMode} browser is missing or incompatible; rebuild/redeploy the renderer image.`
        );
      },
    });
  } catch (error) {
    throw new Error(
      `Could not use the preinstalled Remotion ${expectedVersion} ${chromeMode} browser ` +
      `(project Remotion version: ${projectVersion}). ${error.message}`,
      { cause: error },
    );
  }
};

const findPackageVersion = (projectRequire, packageName) => {
  let directory = path.dirname(projectRequire.resolve(packageName));
  while (directory !== path.dirname(directory)) {
    const manifest = path.join(directory, 'package.json');
    if (fs.existsSync(manifest)) {
      const metadata = JSON.parse(fs.readFileSync(manifest, 'utf8'));
      if (metadata.name === packageName && metadata.version) {
        return metadata.version;
      }
    }
    directory = path.dirname(directory);
  }
  throw new Error(`Could not determine installed version for ${packageName}`);
};

const main = async () => {
  if (process.argv.length !== 4) {
    throw new Error('Usage: remotion-render.cjs request.json output.mp4');
  }
  const request = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const outputLocation = path.resolve(process.argv[3]);
  const projectRoot = path.resolve(request.project_root);
  const projectRequire = createRequire(path.join(projectRoot, 'package.json'));

  let bundle;
  let getCompositions;
  let ensureBrowser;
  let renderMedia;
  try {
    ({ bundle } = projectRequire('@remotion/bundler'));
    ({ getCompositions, ensureBrowser, renderMedia } = projectRequire('@remotion/renderer'));
  } catch (error) {
    throw new Error(
      `Could not load the official Remotion APIs from this project's node_modules. ` +
      `Install remotion, @remotion/bundler and @remotion/renderer at matching versions. ${error.message}`
    );
  }

  const imageRemotion = JSON.parse(
    fs.readFileSync(path.join(__dirname, 'browser', 'package.json'), 'utf8'),
  );
  const expectedVersion = imageRemotion.dependencies.remotion;
  const projectVersions = ['remotion', '@remotion/bundler', '@remotion/renderer']
    .map((packageName) => ({ name: packageName, version: findPackageVersion(projectRequire, packageName) }));
  const mismatched = projectVersions.filter(({ version }) => version !== expectedVersion);
  if (mismatched.length) {
    throw new Error(
      `The renderer image has Remotion ${expectedVersion} preinstalled. Project package versions do not ` +
      `match: ${mismatched.map(({ name, version }) => `${name}=${version}`).join(', ')}. ` +
      'Align remotion, @remotion/bundler, and @remotion/renderer to the image version and redeploy.'
    );
  }

  const isGpu = request.compute === 'gpu';
  const chromeMode = isGpu ? 'chrome-for-testing' : 'headless-shell';
  const gl = request.gl_renderer || (isGpu ? 'angle-egl' : 'swangle');
  const browser = await ensurePreinstalledBrowser(ensureBrowser, chromeMode, {
    expectedVersion,
    projectVersion: projectVersions[0].version,
  });
  if (!browser || !browser.path || !fs.existsSync(browser.path)) {
    throw new Error(
      `Remotion ${expectedVersion} returned no usable ${chromeMode} executable from the image cache. ` +
      `Reported path: ${browser && browser.path ? browser.path : '(none)'}`
    );
  }
  try {
    fs.accessSync(browser.path, fs.constants.X_OK);
  } catch (error) {
    throw new Error(`Preinstalled ${chromeMode} executable is not executable: ${browser.path}. ${error.message}`);
  }
  emit('Preparing Chromium', 9, `Using image-preinstalled Remotion ${expectedVersion} ${chromeMode} at ${browser.path}`);

  emit('Bundling Remotion project', 11, 'Bundling the Remotion composition');
  const bundleDir = path.join(request.temp_root || '/tmp/urc', 'remotion-bundle');
  fs.rmSync(bundleDir, { recursive: true, force: true });
  const serveUrl = await bundle({
    entryPoint: request.entrypoint,
    outDir: bundleDir,
    onProgress: (progress) => {
      if (Number.isFinite(progress)) {
        emit('Bundling Remotion project', 11, `Bundling project: ${Math.round(progress)}%`);
      }
    },
  });

  const inputProps = request.input_props || {};
  const chromiumOptions = { gl };
  emit('Inspecting composition', 12, 'Detecting composition metadata and native duration');
  const compositions = await getCompositions({
    serveUrl,
    inputProps,
    browserExecutable: browser.path,
    chromiumOptions,
    logLevel: 'warn',
  });

  if (!Array.isArray(compositions) || compositions.length === 0) {
    throw new Error('No Remotion compositions were found. Register at least one <Composition> in your Remotion root.');
  }

  const requestedId = String(request.composition_id || '').trim();
  let composition;
  if (requestedId) {
    composition = compositions.find((item) => item.id === requestedId);
    if (!composition) {
      throw new Error(
        `Composition '${requestedId}' was not found. Available composition IDs: ` +
        compositions.map((item) => item.id).join(', ')
      );
    }
  } else if (compositions.length === 1) {
    composition = compositions[0];
  } else {
    throw new Error(
      'This project has multiple Remotion compositions. Add remotion.composition_id to render.config.json. ' +
      `Available IDs: ${compositions.map((item) => item.id).join(', ')}`
    );
  }

  const width = request.width ?? composition.width;
  const height = request.height ?? composition.height;
  const fps = request.fps ?? composition.fps;
  const durationSeconds = request.duration_seconds ?? request.config_duration_seconds;
  let durationInFrames = request.duration_in_frames ?? composition.durationInFrames;
  if (durationSeconds != null) {
    durationInFrames = Math.round(Number(durationSeconds) * Number(fps));
  }
  if (![width, height, fps, durationInFrames].every((value) => Number.isFinite(Number(value)) && Number(value) > 0)) {
    throw new Error('The selected Remotion composition returned invalid width, height, FPS or duration metadata.');
  }
  if (width > 3840 || height > 2160 || fps > 120 || durationInFrames / fps > 86_400) {
    throw new Error('The requested output exceeds the service limits (3840×2160, 120 FPS, 24 hours per job).');
  }

  const resolvedComposition = {
    ...composition,
    width: Number(width),
    height: Number(height),
    fps: Number(fps),
    durationInFrames: Math.round(Number(durationInFrames)),
  };
  const resolvedDuration = resolvedComposition.durationInFrames / resolvedComposition.fps;
  emit(
    'Composition ready',
    14,
    `Selected '${composition.id}' · ${width}×${height} · ${fps} FPS · ${resolvedDuration.toFixed(2)} seconds`,
    {
      engine: 'remotion',
      composition_id: composition.id,
      width: Number(width),
      height: Number(height),
      fps: Number(fps),
      duration_seconds: resolvedDuration,
      duration_frames: resolvedComposition.durationInFrames,
    },
  );

  const concurrency = Number(request.concurrency) > 0 ? Number(request.concurrency) : undefined;
  await renderMedia({
    composition: resolvedComposition,
    serveUrl,
    codec: 'h264',
    outputLocation,
    inputProps,
    browserExecutable: browser.path,
    chromeMode,
    chromiumOptions,
    hardwareAcceleration: isGpu ? 'if-possible' : 'disable',
    pixelFormat: 'yuv420p',
    x264Preset: 'veryfast',
    logLevel: 'info',
    ...(concurrency ? { concurrency } : {}),
    onStart: ({ frameCount, resolvedConcurrency }) => {
      emit('Rendering frames', 15, `Rendering ${frameCount.toLocaleString()} frames with concurrency ${resolvedConcurrency}`,
        { frame_count: frameCount, composition_id: composition.id });
    },
    onProgress: ({ progress, renderedFrames, encodedFrames, stitchStage }) => {
      const pct = 15 + Math.min(75, Math.round(Math.max(0, Math.min(1, progress)) * 75));
      const stage = stitchStage === 'encoding' ? 'Encoding video' :
        stitchStage === 'muxing' ? 'Finalizing audio and video' : 'Rendering frames';
      const detail = stitchStage === 'encoding'
        ? `Encoded ${Number(encodedFrames || 0).toLocaleString()} frames`
        : `Rendered ${Number(renderedFrames || 0).toLocaleString()} frames`;
      emit(stage, pct, `${detail} · ${Math.round(progress * 100)}%`);
    },
  });

  if (!fs.existsSync(outputLocation) || fs.statSync(outputLocation).size <= 0) {
    throw new Error('Remotion finished without creating a non-empty output video.');
  }
  emit('Remotion render complete', 91, 'Remotion finished encoding the MP4.');
};

if (require.main === module) {
  main().catch((error) => {
    process.stderr.write(`RENDER_ERROR: ${error && error.stack ? error.stack : String(error)}\n`);
    process.exitCode = 1;
  });
}

module.exports = { ensurePreinstalledBrowser };

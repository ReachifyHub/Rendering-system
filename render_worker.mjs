#!/usr/bin/env node
/**
 * Universal Render Cloud (URC) — Remotion Worker
 *
 * Executes inside Modal GPU/CPU worker containers to bundle and render any
 * project following the URC Remotion project contract:
 *   - package.json + package-lock.json
 *   - render.config.json (optional fallback to standard entrypoints)
 *   - public/ + src/
 */

import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

function emitEvent(payload) {
  process.stdout.write(`@@URC_EVENT:${JSON.stringify(payload)}\n`);
}

function parseArgs(argv) {
  const opts = {
    project: process.cwd(),
    out: null,
    gpu: true,
    compositionId: '',
    fps: 0,
    crf: 18,
    concurrency: 0,
    inputPropsJson: '',
  };

  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--project' && argv[i + 1]) opts.project = argv[++i];
    else if (a === '--out' && argv[i + 1]) opts.out = argv[++i];
    else if (a === '--gpu') opts.gpu = true;
    else if (a === '--cpu') opts.gpu = false;
    else if (a === '--composition-id' && argv[i + 1]) opts.compositionId = argv[++i].trim();
    else if (a === '--fps' && argv[i + 1]) opts.fps = Number(argv[++i]) || 0;
    else if (a === '--crf' && argv[i + 1]) opts.crf = Number(argv[++i]) || 18;
    else if (a === '--concurrency' && argv[i + 1]) opts.concurrency = Number(argv[++i]) || 0;
    else if (a === '--input-props' && argv[i + 1]) opts.inputPropsJson = argv[++i];
  }

  return opts;
}

function confinePath(rootDir, targetPath) {
  const resolvedRoot = fs.realpathSync(rootDir);
  const candidate = path.resolve(resolvedRoot, targetPath);
  const realCandidate = fs.existsSync(candidate) ? fs.realpathSync(candidate) : candidate;
  if (realCandidate !== resolvedRoot && !realCandidate.startsWith(resolvedRoot + path.sep)) {
    throw new Error(`Security error: path "${targetPath}" escapes project root`);
  }
  return realCandidate;
}

function readRenderConfig(projectRoot) {
  const configPath = path.join(projectRoot, 'render.config.json');
  if (!fs.existsSync(configPath)) {
    return {};
  }
  const raw = fs.readFileSync(configPath, 'utf8');
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== 'object') {
    throw new Error('render.config.json must contain a JSON object');
  }
  return parsed;
}

function resolveEntrypoint(projectRoot, renderConfig) {
  const configured = renderConfig?.remotion?.entrypoint;
  if (typeof configured === 'string' && configured.trim().length > 0) {
    const resolved = confinePath(projectRoot, configured.trim());
    if (!fs.existsSync(resolved)) {
      throw new Error(`Configured entrypoint not found: ${configured}`);
    }
    return resolved;
  }

  const candidates = [
    'src/index.ts',
    'src/remotion/index.ts',
    'src/index.tsx',
    'src/remotion/index.tsx',
    'src/index.js',
    'src/remotion/index.js',
  ];

  for (const rel of candidates) {
    const full = path.join(projectRoot, rel);
    if (fs.existsSync(full)) {
      return confinePath(projectRoot, rel);
    }
  }

  throw new Error(
    'Could not find a Remotion entrypoint. Provide render.config.json with "remotion.entrypoint" or create src/index.ts.'
  );
}

async function loadProjectRemotionPackages(projectRoot) {
  const pkgJsonPath = path.join(projectRoot, 'package.json');
  if (!fs.existsSync(pkgJsonPath)) {
    throw new Error('Project is missing package.json');
  }

  const projectRequire = createRequire(pkgJsonPath);
  let bundlerPath;
  let rendererPath;

  try {
    bundlerPath = projectRequire.resolve('@remotion/bundler');
  } catch {
    throw new Error('Missing @remotion/bundler in project dependencies. Add it to package.json.');
  }

  try {
    rendererPath = projectRequire.resolve('@remotion/renderer');
  } catch {
    throw new Error('Missing @remotion/renderer in project dependencies. Add it to package.json.');
  }

  const [bundlerMod, rendererMod] = await Promise.all([
    import(pathToFileURL(bundlerPath).href),
    import(pathToFileURL(rendererPath).href),
  ]);

  return {
    bundle: bundlerMod.bundle,
    ensureBrowser: rendererMod.ensureBrowser,
    getCompositions: rendererMod.getCompositions,
    selectComposition: rendererMod.selectComposition,
    renderMedia: rendererMod.renderMedia,
  };
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const projectRoot = fs.realpathSync(opts.project);
  const outFile = opts.out
    ? path.resolve(opts.out)
    : path.join(projectRoot, 'out', 'render.mp4');

  fs.mkdirSync(path.dirname(outFile), { recursive: true });

  emitEvent({ stage: 'resolving', progress: 5, message: 'Reading render.config.json & entrypoint' });
  const renderConfig = readRenderConfig(projectRoot);
  const entryPoint = resolveEntrypoint(projectRoot, renderConfig);
  const publicDirCandidate = path.join(projectRoot, 'public');
  const publicDir = fs.existsSync(publicDirCandidate) ? publicDirCandidate : undefined;

  let mergedProps = {};
  if (renderConfig?.remotion?.input_props && typeof renderConfig.remotion.input_props === 'object') {
    mergedProps = { ...renderConfig.remotion.input_props };
  }
  if (opts.inputPropsJson) {
    try {
      const overrideProps = JSON.parse(opts.inputPropsJson);
      if (overrideProps && typeof overrideProps === 'object' && !Array.isArray(overrideProps)) {
        mergedProps = { ...mergedProps, ...overrideProps };
      }
    } catch (err) {
      throw new Error(`Invalid input_props JSON override: ${err.message}`);
    }
  }

  console.log(`[URC] Project root: ${projectRoot}`);
  console.log(`[URC] Entrypoint: ${path.relative(projectRoot, entryPoint)}`);
  console.log(`[URC] Public dir: ${publicDir ? 'public/' : '(none)'}`);

  const { bundle, ensureBrowser, getCompositions, selectComposition, renderMedia } =
    await loadProjectRemotionPackages(projectRoot);

  const gl = opts.gpu ? 'angle-egl' : 'swangle';
  const chromeMode = opts.gpu ? 'chrome-for-testing' : 'headless-shell';

  emitEvent({
    stage: 'browser',
    progress: 12,
    message: `Preparing Chromium (${chromeMode}, ${gl})`,
  });

  if (typeof ensureBrowser === 'function') {
    const browserStatus = await ensureBrowser({
      chromeMode,
      logLevel: 'info',
    });
    console.log('[URC] Browser status:', JSON.stringify(browserStatus));
  }

  emitEvent({ stage: 'bundling', progress: 20, message: 'Bundling Remotion composition with Webpack' });
  let lastBundlePct = -1;
  const serveUrl = await bundle({
    entryPoint,
    publicDir,
    onProgress: (pct) => {
      const rounded = Math.floor(pct);
      if (rounded >= lastBundlePct + 10 || rounded === 100) {
        lastBundlePct = rounded;
        const overall = 20 + Math.round((rounded / 100) * 25);
        emitEvent({ stage: 'bundling', progress: overall, bundleProgress: rounded });
        console.log(`[URC] Bundle progress: ${rounded}%`);
      }
    },
    webpackOverride: (config) => ({
      ...config,
      resolve: {
        ...config.resolve,
        alias: {
          '@': projectRoot,
          ...(config.resolve?.alias || {}),
        },
      },
    }),
  });

  emitEvent({ stage: 'selecting', progress: 48, message: 'Resolving Remotion composition metadata' });

  let targetCompId = opts.compositionId || renderConfig?.remotion?.composition_id || '';
  if (!targetCompId) {
    const compositions = await getCompositions(serveUrl, {
      inputProps: mergedProps,
      chromiumOptions: { gl },
      chromeMode,
    });
    if (!compositions || compositions.length === 0) {
      throw new Error('No <Composition> components were registered in root.');
    }
    if (compositions.length === 1) {
      targetCompId = compositions[0].id;
    } else {
      const mainComp = compositions.find((c) => c.id === 'Main');
      if (mainComp) {
        targetCompId = mainComp.id;
      } else {
        const ids = compositions.map((c) => c.id).join(', ');
        throw new Error(
          `Multiple compositions found (${ids}), but no composition_id was specified in render.config.json or request.`
        );
      }
    }
  }

  console.log(`[URC] Selecting composition: "${targetCompId}"`);
  const composition = await selectComposition({
    serveUrl,
    id: targetCompId,
    inputProps: mergedProps,
    chromiumOptions: { gl },
    chromeMode,
  });

  let finalComposition = composition;
  if (opts.fps > 0 && opts.fps !== composition.fps) {
    const durationSec = composition.durationInFrames / composition.fps;
    finalComposition = {
      ...composition,
      fps: opts.fps,
      durationInFrames: Math.max(1, Math.ceil(durationSec * opts.fps)),
    };
  }

  const durationSec = Number((finalComposition.durationInFrames / finalComposition.fps).toFixed(2));
  console.log(
    `[URC] Rendering ${finalComposition.id}: ${finalComposition.width}x${finalComposition.height} @ ${finalComposition.fps}fps (${finalComposition.durationInFrames} frames, ${durationSec}s)`
  );

  emitEvent({
    stage: 'rendering',
    progress: 50,
    compositionId: finalComposition.id,
    width: finalComposition.width,
    height: finalComposition.height,
    fps: finalComposition.fps,
    totalFrames: finalComposition.durationInFrames,
    durationSec,
    message: `Rendering ${finalComposition.width}x${finalComposition.height} @ ${finalComposition.fps}fps`,
  });

  const concurrency = opts.concurrency > 0 ? opts.concurrency : opts.gpu ? 2 : 4;
  let lastRenderPct = -1;

  await renderMedia({
    composition: finalComposition,
    serveUrl,
    inputProps: mergedProps,
    codec: 'h264',
    crf: opts.crf,
    pixelFormat: 'yuv420p',
    imageFormat: 'png',
    outputLocation: outFile,
    chromeMode,
    chromiumOptions: { gl },
    concurrency,
    timeoutInMilliseconds: 180000,
    onProgress: ({ progress, renderedFrames, encodedFrames }) => {
      const pct = Math.floor(progress * 100);
      if (pct >= lastRenderPct + 2 || pct === 100) {
        lastRenderPct = pct;
        const overall = 50 + Math.round(progress * 49);
        emitEvent({
          stage: 'rendering',
          progress: overall,
          renderProgress: pct,
          renderedFrames,
          encodedFrames,
          totalFrames: finalComposition.durationInFrames,
        });
      }
      if (pct % 10 === 0 && pct !== 0) {
        console.log(
          `[URC] Render progress: ${pct}% (rendered ${renderedFrames}/${finalComposition.durationInFrames}, encoded ${encodedFrames})`
        );
      }
    },
  });

  const stats = fs.statSync(outFile);
  emitEvent({
    stage: 'completed',
    progress: 100,
    compositionId: finalComposition.id,
    width: finalComposition.width,
    height: finalComposition.height,
    fps: finalComposition.fps,
    totalFrames: finalComposition.durationInFrames,
    durationSec,
    outputBytes: stats.size,
  });

  console.log(`[URC] Render complete: ${outFile} (${(stats.size / (1024 * 1024)).toFixed(2)} MB)`);
}

main().catch((err) => {
  console.error('[URC] Render failed:', err?.stack || err?.message || String(err));
  emitEvent({
    stage: 'failed',
    error: err?.message || String(err),
  });
  process.exit(1);
});

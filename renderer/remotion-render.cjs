'use strict';
const path = require('node:path');
const {createRequire} = require('node:module');

const [projectRootArg, entrypoint, requestedId, outputLocation, propsJson] = process.argv.slice(2);
if (!projectRootArg || !entrypoint || !outputLocation) throw new Error('Missing Remotion render arguments');
const projectRoot = path.resolve(projectRootArg);
const projectRequire = createRequire(path.join(projectRoot, 'package.json'));
const {bundle} = projectRequire('@remotion/bundler');
const {getCompositions, renderMedia} = projectRequire('@remotion/renderer');
const browserExecutable = process.env.URC_CHROME_EXECUTABLE;
const expectedVersion = process.env.URC_REMOTION_VERSION;
function findPackageVersion(name) {
  const entry = projectRequire.resolve(name);
  let dir = path.dirname(entry);
  while (dir !== path.dirname(dir)) {
    const candidate = path.join(dir, 'package.json');
    try {
      const pkg = require(candidate);
      if (pkg.name === name) return pkg.version;
    } catch (_) {}
    dir = path.dirname(dir);
  }
  return null;
}
for (const name of ['remotion', '@remotion/bundler', '@remotion/renderer']) {
  const actual = findPackageVersion(name);
  if (actual !== expectedVersion) {
    throw new Error(`${name} must be exactly ${expectedVersion} to use the preinstalled browser; found ${actual || 'not installed'}.`);
  }
}
if (!browserExecutable) throw new Error('URC_CHROME_EXECUTABLE is not set; refusing runtime browser download');
const renderOptions = JSON.parse(propsJson || '{}');
const inputProps = renderOptions.inputProps || {};
const emit = (stage, progress, message, extra = {}) => {
  process.stdout.write('URC_EVENT:' + JSON.stringify({stage, progress, message, ...extra}) + '\n');
};

(async () => {
  const entryPoint = path.resolve(projectRoot, entrypoint);
  if (!entryPoint.startsWith(projectRoot + path.sep)) throw new Error('Entrypoint escapes project root');
  const serveUrl = await bundle({entryPoint, onProgress: (p) => emit('Bundling Remotion project', 16 + Math.round(p * 8), `Bundling Remotion project (${Math.round(p * 100)}%)`)});
  emit('Discovering compositions', 25, 'Reading composition metadata');
  const compositions = await getCompositions(serveUrl, {inputProps, browserExecutable});
  if (!compositions.length) throw new Error('No Remotion compositions were registered by the project');
  let composition;
  if (requestedId) composition = compositions.find((item) => item.id === requestedId);
  else if (compositions.length === 1) composition = compositions[0];
  else throw new Error(`Project has ${compositions.length} compositions. Set remotion.composition_id in render.config.json.`);
  if (!composition) throw new Error(`Composition '${requestedId}' was not found. Available: ${compositions.map((c) => c.id).join(', ')}`);
  const fps = Number(renderOptions.fps || composition.fps);
  const width = Number(renderOptions.width || composition.width);
  const height = Number(renderOptions.height || composition.height);
  const durationInFrames = renderOptions.duration_in_frames
    ? Math.max(1, Math.round(Number(renderOptions.duration_in_frames)))
    : renderOptions.duration_seconds
      ? Math.max(1, Math.round(Number(renderOptions.duration_seconds) * fps))
      : composition.durationInFrames;
  composition = {...composition, fps, width, height, durationInFrames};
  emit('Rendering composition', 30, `Rendering ${composition.id}: ${composition.width}x${composition.height}, ${fps} FPS, ${durationInFrames} frames`, {
    composition_id: composition.id, width: composition.width, height: composition.height, fps,
    duration_seconds: durationInFrames / fps, duration_frames: durationInFrames, frame_count: durationInFrames
  });
  const compute = process.env.URC_COMPUTE || 'cpu';
  await renderMedia({
    composition, serveUrl, codec: 'h264', outputLocation, inputProps,
    browserExecutable,
    hardwareAcceleration: compute === 'gpu' ? 'if-possible' : 'disable',
    chromiumOptions: { gl: compute === 'gpu' ? 'angle-egl' : 'swangle', disableWebSecurity: false },
    onProgress: ({progress}) => emit('Rendering composition', 30 + Math.floor(progress * 60), `Rendered ${Math.round(progress * 100)}%`)
  });
  emit('Render encoded', 92, 'Remotion finished encoding the MP4');
})().catch((error) => { console.error(error && error.stack ? error.stack : error); process.exitCode = 1; });

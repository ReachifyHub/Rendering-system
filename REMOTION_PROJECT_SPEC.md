# Remotion project contract for AI coding agents

Use this document when asking AI Studio, Claude Code, Codex or another coding agent to create an animation that will be rendered by Universal Render Cloud.

## Non-negotiable requirement

Build the animation as a **Remotion project**. Do not make the deliverable a standalone HTML/Three.js animation, an FFmpeg shell script, or a custom Playwright project. URC has one project renderer: the official `@remotion/renderer` API.

## Required project structure

```text
my-animation/
├── package.json
├── package-lock.json
├── render.config.json
├── public/
│   ├── images/
│   ├── audio/
│   └── video/
└── src/
    ├── index.ts
    ├── Root.tsx
    └── MainComposition.tsx
```

The project may use a different file structure, provided the `render.config.json` entrypoint resolves correctly.

## Required dependencies

Declare these packages in `package.json`:

- `remotion`
- `@remotion/bundler`
- `@remotion/renderer`
- `react`
- `react-dom`

Use Remotion 4.0.540 exactly. URC preinstalls the matching Chrome binaries into its Modal image; projects using another Remotion version are rejected instead of downloading a browser at runtime. All `remotion` and `@remotion/*` packages must use the same exact version. Add `@remotion/three`, `three` and `@react-three/fiber` when using 3D. Add `@remotion/cli` when a local CLI workflow is also desired.

## Animation implementation rules

- Register one or more `<Composition>` components through `registerRoot()`.
- Use `useCurrentFrame()`, `useVideoConfig()`, `interpolate()`, `spring()`, `<Sequence>` and other Remotion APIs for deterministic frame-based animation.
- Do not base the animation on wall-clock time, `setInterval()`, `requestAnimationFrame()` or uncontrolled random values.
- For randomness, use Remotion's deterministic `random()` helper or a seeded random generator.
- Put local assets in `public/` and reference them using `staticFile()`.
- Load remote assets only when necessary; cloud render workers need network access to fetch them.
- For 3D, use React Three Fiber wrapped in `@remotion/three`'s `<ThreeCanvas>`. Animate objects from Remotion's current frame instead of relying on R3F's `useFrame()` loop.
- For audio/video assets, use supported Remotion components such as `<Audio>`, `<Video>`, `<OffthreadVideo>` or the current `@remotion/media` APIs.
- Make `durationInFrames`, width, height and FPS accurate in the composition. Use `calculateMetadata()` when metadata depends on props or asset data.
- Do not hardcode an artificial 45-second render length. The composition's native duration is used automatically unless the dashboard or `render.config.json` explicitly overrides it.
- Include every source asset required for rendering in the ZIP/repository.

## 3D & WebGL anti-flicker rules (critical for GPU cloud renders)

When building Three.js / React Three Fiber animations inside `<ThreeCanvas>`, follow every rule below to prevent single-frame flickers, Z-fighting, and HUD desync on Modal GPU workers:

- **Single-pass deterministic frame updates (never call `setState` inside `useLayoutEffect` or `useEffect` per frame):** Do not project 3D coordinates into React state (`setState`) or trigger a second React commit on each frame. `<ThreeCanvas>` unlocks Remotion's frame hold right after the first `useEffect` pass, so per-frame `setState` causes 1-frame HUD/canvas desync and flickering. Compute 2D overlays/callouts synchronously during render from pure deterministic camera/timeline functions.
- **Update Three.js transforms in `useLayoutEffect`, not `useEffect`:** `<ThreeCanvas>`'s internal frame renderer advances WebGL inside `useEffect`. Updating camera pose, `fov`, `updateProjectionMatrix()`, scene rigs, and `updateMatrixWorld(true)` inside `useLayoutEffect` guarantees the 3D scene matches the current `frame` before WebGL draws.
- **Initialize environment lighting & assets synchronously for Frame 0:** Create `RoomEnvironment` / PMREM textures, `scene.background`, `scene.fog`, and procedural geometries inside `useMemo()` (and dispose them only in `useEffect` unmount cleanup) rather than setting them up in `useEffect()`, so Frame 0 already has complete lighting before `<ThreeCanvas>` fires `onCreated`.
- **Configure `<ThreeCanvas>` WebGL preservation:** Always pass `gl={{ antialias: true, preserveDrawingBuffer: true }}` (and `dpr={1}` for crisp predictable 1:1 frame buffers).
- **Eliminate Z-fighting and transparent draw-order pops:**
  - Never leave `transparent: true` enabled on fully opaque solid shells (`opacity >= 0.995`). Toggle `material.transparent = opacity < 0.995`, `material.depthWrite = !material.transparent`, and set `material.needsUpdate = true` only when that boolean flips.
  - When layering X-ray glass shells or wireframe `EdgesGeometry` over solid meshes, apply a slight scale offset (`1.003`–`1.005`), `polygonOffset: true`, `depthWrite: false`, and explicit ascending `renderOrder` values across transparent layers (`duct` -> `particles` -> `glass` -> `edges`) so Three.js never swaps draw order as the camera orbits.
- **Anchor callouts to non-rotating parents:** Attach 3D label anchors to a stationary parent group rather than a high-RPM rotating mesh so callout lines never jitter frame-to-frame.
- **Keep single-GPU worker concurrency moderate:** Render GPU jobs with `concurrency: 2` (or lower if scenes use heavy post-processing/shadows) under `--gl=angle-egl` to avoid Chromium WebGL buffer contention across tabs.

## render.config.json

For a project with a single composition:

```json
{
  "remotion": {
    "entrypoint": "src/index.ts"
  }
}
```

For a project with more than one composition:

```json
{
  "remotion": {
    "entrypoint": "src/index.ts",
    "composition_id": "Main",
    "input_props": {}
  }
}
```

## Final validation

Before returning the project:

1. Confirm `npm install` or `npm ci` succeeds.
2. Confirm the Remotion root registers the intended composition.
3. Confirm the composition ID matches `render.config.json` when multiple compositions exist.
4. Confirm all required media assets are present.
5. Run a local low-resolution Remotion render when possible.
6. Return the complete project source and its ZIP, not only a preview MP4.

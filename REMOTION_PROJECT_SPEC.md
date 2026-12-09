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

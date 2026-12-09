# Universal Render Cloud (URC)

Universal Render Cloud is a private web dashboard backed by Modal. It accepts a project ZIP or a public GitHub repository, renders the project with **one rendering engine — the official Remotion renderer** — reports progress, then stores the finished MP4 in a persistent Modal Volume.

## Rendering architecture

There is one project-rendering pipeline:

1. Upload a ZIP or submit a public GitHub HTTPS URL.
2. URC starts a dedicated Modal Function invocation using the renderer image and the requested CPU/GPU configuration.
3. The worker extracts/clones the project and installs its npm dependencies.
4. The renderer image is built from the Node.js 22 Bookworm image mirrored on Amazon ECR Public (not Docker Hub), installs the Linux browser libraries, and preinstalls both Remotion Chrome Headless Shell (CPU) and Chrome for Testing (GPU) for the pinned Remotion 4.0.540 runtime. These browser binaries are reused by render jobs; jobs do not download Chromium at startup.
5. The worker bundles the Remotion composition with `@remotion/bundler`.
6. It inspects the registered compositions with `@remotion/renderer`, automatically selecting the only composition when there is one. For projects with multiple compositions, the project must specify `composition_id` in `render.config.json`.
7. `@remotion/renderer` renders and encodes the MP4. Remotion uses FFmpeg internally for encoding; URC does not run user-defined FFmpeg commands as a separate engine.
8. The finished MP4 is copied atomically into the persistent Modal Volume. The uploaded ZIP and temporary worker directory are deleted when the invocation finishes.

**Important:** Every submitted project must be a Remotion project. URC does not execute arbitrary HTML/Three.js projects or raw FFmpeg command files as standalone render engines. Those animations must be authored or adapted into a Remotion composition first. For 3D work, use React Three Fiber with `@remotion/three` and its `<ThreeCanvas>` component; see [Remotion's Three.js documentation](https://www.remotion.dev/docs/three). A raw Three.js `requestAnimationFrame` scene or an FFmpeg filter script cannot be automatically converted just by uploading it.

## Repository layout

```text
universal-render-cloud/
├── modal_app.py
├── requirements.txt
├── renderer/
│   ├── runner.py
│   └── remotion-render.cjs
├── examples/hello-remotion/
│   ├── package.json
│   ├── render.config.json
│   └── src/index.jsx
├── tests/test_runner.py
├── web/
│   └── index.html
├── REMOTION_PROJECT_SPEC.md
└── .github/workflows/deploy.yml
```

## Requirements for submitted Remotion projects

A submitted project should contain:

- `package.json` and an npm lockfile (`package-lock.json` recommended).
- `remotion`, `@remotion/bundler`, and `@remotion/renderer` installed at exactly `4.0.540`. URC's browser is preinstalled for this version; projects using another Remotion version are rejected with a clear error rather than triggering a runtime browser download.
- A Remotion entry point, normally `src/index.ts`, which calls `registerRoot()`.
- At least one `<Composition>` registered in the Remotion root.
- All local assets included in the ZIP/repository, normally under `public/` and referenced using `staticFile()`.

For a local preview workflow, add `@remotion/cli` too. URC's worker uses the official Node.js APIs from `@remotion/bundler` and `@remotion/renderer` directly.

See [REMOTION_PROJECT_SPEC.md](REMOTION_PROJECT_SPEC.md) for the project contract to give AI Studio or another coding agent.

A minimal 8-second example project is included in [`examples/hello-remotion/`](examples/hello-remotion/). ZIP that directory and submit it after deployment as your first smoke test. It uses the same Remotion renderer path as every other job.

## Optional `render.config.json`

Place this file beside the `package.json` for the Remotion app:

```json
{
  "project_dir": "video-app",
  "remotion": {
    "entrypoint": "src/index.ts",
    "composition_id": "Main",
    "input_props": {}
  }
}
```

- `project_dir` is optional. Use it when the Remotion app is inside a subdirectory of the uploaded repository.
- `remotion.entrypoint` is optional and defaults to `src/index.ts`.
- `remotion.composition_id` is optional only when the project registers exactly one composition. If there are multiple compositions, set the desired ID.
- `remotion.input_props` is an optional JSON object passed into `getCompositions()` and `renderMedia()`.
- `remotion.duration_seconds` or top-level `duration_seconds` can explicitly override the composition's native duration. The dashboard's Seconds field takes priority over the config.
- `remotion.duration_in_frames` is an optional explicit frame-count override from the project config.
- `remotion.concurrency` can set the number of render workers.
- `remotion.gl_renderer` can override the default graphics backend. Defaults are `swangle` on CPU and `angle-egl` on GPU. Check compatibility with your installed Remotion version.

If no duration override is supplied, URC uses the composition's actual `durationInFrames` metadata (including `calculateMetadata()` results). There is no default 45-second duration. Blank Width, Height and FPS fields also use the composition's own settings. The optional dashboard Seconds override is limited to 86,400 seconds (24 hours), matching the configured maximum Modal Function invocation timeout.

## Modal setup

### 1. Dashboard authentication secret

Generate a private dashboard token locally:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Create the Modal secret in the same Modal workspace/environment used for deployment:

```bash
modal secret create urc-dashboard-auth URC_API_TOKEN=PASTE_GENERATED_VALUE
```

Enter that generated value into the dashboard sign-in screen. Do not commit it to GitHub. This is separate from the Modal deployment token used by GitHub Actions.

To rotate it:

```bash
modal secret create --force urc-dashboard-auth URC_API_TOKEN=YOUR_NEW_TOKEN
modal deploy modal_app.py
```

### 2. GitHub Actions secrets

In GitHub → repository Settings → Secrets and variables → Actions, add/confirm:

- `MODAL_TOKEN_ID`
- `MODAL_TOKEN_SECRET`

The workflow in `.github/workflows/deploy.yml` uses those exact names.

### 3. Deploy

Push the repository to the `main` branch. GitHub Actions will:

1. Check out the repository.
2. Set up Python 3.12.
3. Install the pinned root `requirements.txt` file (Modal SDK `1.7.0`).
4. Verify both renderer scripts exist and print their SHA-256 hashes.
5. Compile-check the Python files, run the unit/architecture tests, and validate the Remotion helper.
6. Run `modal deploy modal_app.py`. During the Modal Image build, the Node 22 Bookworm base is pulled from Amazon ECR Public, the renderer directory is copied to `/opt/urc/renderer`, pinned Remotion 4.0.540 packages and both browser modes are installed, and image-layer checks verify the browser executables and renderer scripts before deployment.

You can also run the workflow manually from the GitHub Actions tab, or deploy locally:

```bash
python -m pip install -r requirements.txt
modal deploy modal_app.py
```

The deploy output contains the dashboard URL. Open it and sign in using the `URC_API_TOKEN` value.

## CPU and GPU rendering

- CPU jobs use a Modal Function with 4 CPU cores and 8 GiB memory, using the preinstalled Chrome Headless Shell and software rendering/encoding path.
- GPU jobs request the selected Modal GPU. Remotion uses the preinstalled Chrome for Testing browser mode and requests hardware encoding when available (`if-possible`). If a compatible hardware encoder is unavailable, Remotion can fall back to software encoding.
- A GPU reservation does not guarantee that every effect or every part of a composition runs faster. The largest gains are usually in GPU-accelerated 3D/WebGL rendering and supported video encoding paths.
- Actual GPU types and capacity depend on the Modal workspace and region.

A Modal Function invocation has a configured 24-hour timeout in this starter deployment. A 90-second, 5-minute or 30-minute composition is not cut off at 45 seconds; it renders to its declared Remotion duration unless you explicitly override it. The job still has to finish within the 24-hour Function timeout; a long video may take longer to render than its playback duration.

## Storage and cleanup

A Modal Volume named `urc-render-store` is mounted at `/data` in both the dashboard and rendering Function containers. CPU workers use the base Function configuration; GPU workers use `Function.with_options()` and explicitly remount the same Volume because dynamic options replace the Function's volume configuration.

For each render:

- An uploaded ZIP is temporarily written to `/data/jobs/<job-id>/source.zip`.
- The ZIP is copied from the Volume into a job-specific `/tmp` workspace, or a public GitHub repo is cloned into that workspace.
- The project, npm dependencies, Remotion bundle and working output stay in the job-specific temporary directory.
- The finished MP4 is copied to `/data/jobs/<job-id>/output.mp4` and committed to the Volume.
- The source ZIP and job-specific temporary directory are deleted when the Function invocation finishes. The Function container can then be reused by Modal, but the next job gets a new unique workspace.
- The MP4 and job record remain in the Modal Volume until the user deletes the job in the dashboard.

The Modal Volume is persistent but not unlimited; monitor usage and delete old output videos you no longer need.

## Current first-release limits

- ZIP upload: maximum 1 GiB.
- Git source: public GitHub HTTPS repositories only; private repositories are not enabled.
- Renderer: Remotion projects only.
- Output: MP4 / H.264.
- Optional output override: 320–3840 px width, 240–2160 px height, 1–120 FPS.
- Optional duration override: 1–86,400 seconds. Blank means use the Remotion composition duration.
- Modal Function runtime: up to 24 hours per invocation.
- GPU choices shown: T4, L4, A10G, A100 and H100; actual access depends on Modal workspace eligibility and availability.
- Dashboard authentication: one shared private token. Add per-user authentication, quotas and storage isolation before exposing it as a public multi-user service.

## Security notes

ZIPs and Git repositories contain executable code. Because this private, single-user version runs submitted project code inside the rendering Function container rather than a separate Modal Sandbox, only upload projects and repositories you trust. The dashboard authentication secret is attached only to the dashboard Function, not the renderer Function. The renderer needs outbound network access for public GitHub cloning, npm installs and remote assets. Do not expose this version to untrusted public users; that would require a stronger execution boundary, stricter network controls, per-user auth and quotas, archive scanning, upload limits and resource controls.

## Troubleshooting

- **"This is not a Remotion project":** the ZIP/repository must contain the Remotion app's `package.json` and `remotion` dependency.
- **"Remotion dependencies could not be resolved":** install `remotion`, `@remotion/bundler` and `@remotion/renderer` at the same exact version.
- **Multiple composition IDs:** add `remotion.composition_id` to `render.config.json`.
- **Composition not found:** ensure the configured ID exactly matches the `<Composition id="...">` in the Remotion root.
- **Missing entry point:** set `remotion.entrypoint` to the correct file, relative to the configured project root.
- **Three.js/WebGL blank output:** use React Three Fiber with `@remotion/three`'s `<ThreeCanvas>` and Remotion's frame-driven animation hooks. See the linked Remotion 3D guide.
- **GPU render fails:** try CPU to separate project problems from GPU/driver availability; then check Modal GPU access and the configured `gl_renderer`.
- **Output storage grows:** delete completed jobs from the dashboard; this deletes the MP4 and its job record from the persistent Volume.

## Official references

- Modal deployment from GitHub Actions: https://modal.com/docs/guide/useful-snippets
- Modal Python SDK release notes: https://modal.com/docs/sdk/py/releases
- Modal Functions: https://modal.com/docs/sdk/py/latest/Function
- Modal Function calls: https://modal.com/docs/sdk/py/latest/FunctionCall
- Modal Images: https://modal.com/docs/sdk/py/latest/Image
- Modal Volumes: https://modal.com/docs/sdk/py/latest/Volume
- Remotion server-side rendering: https://www.remotion.dev/docs/ssr
- Remotion `bundle()`: https://www.remotion.dev/docs/bundler/bundle
- Remotion `getCompositions()`: https://www.remotion.dev/docs/renderer/get-compositions
- Remotion `renderMedia()`: https://www.remotion.dev/docs/renderer/render-media
- Remotion Three.js integration: https://www.remotion.dev/docs/three

# Universal Render Cloud

A single Modal application with a small HTML/Tailwind dashboard and three rendering adapters:

- **Playwright + Chromium** for HTML/CSS, Canvas and browser-based projects such as Three.js.
- **Official Remotion CLI renderer** for Remotion projects.
- **FFmpeg** for projects that provide a `render.sh` script or an `ffmpeg_command`.

Each project executes in a **disposable Modal Sandbox**. The final MP4 is copied into a persistent Modal Volume. Uploaded ZIP archives are deleted after the render attempt; a cloned Git repository lives only inside the disposable Sandbox and disappears when that Sandbox is terminated.

> This is a usable first-release foundation, not a promise that every arbitrary project can render without configuration. Projects need an entrypoint, composition ID, frame-control hook or render command when the framework cannot infer those details safely.

## 1. Repository layout

```text
universal-render-cloud/
├── modal_app.py
├── renderer/
│   └── runner.py
├── web/
│   └── index.html
├── examples/
│   └── threejs-css-demo/
├── requirements.txt
└── .github/workflows/deploy.yml
```

## 2. One-time Modal setup

### A. Create the dashboard access secret

The Modal API token used by GitHub Actions deploys the app. It is **not** the dashboard login token. Create a separate access token for the dashboard:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Copy the generated value, then create a Modal Secret in the same Modal workspace/environment that GitHub Actions deploys to:

```bash
modal secret create urc-dashboard-auth URC_API_TOKEN=PASTE_THE_GENERATED_VALUE
```

Enter that same generated value on the dashboard sign-in screen. Do not commit it to GitHub or put it in the renderer project. The value is only injected into the dashboard API function; it is never injected into project sandboxes.

If you change the token later, update the Modal secret and redeploy:

```bash
modal secret create --force urc-dashboard-auth URC_API_TOKEN=YOUR_NEW_TOKEN
modal deploy modal_app.py
```

### B. Add the existing Modal token secrets to GitHub

In the repository's **Settings → Secrets and variables → Actions**, ensure these two repository secrets exist:

- `MODAL_TOKEN_ID`
- `MODAL_TOKEN_SECRET`

Those are the exact names expected by `.github/workflows/deploy.yml` and Modal's documented GitHub Actions flow.

### C. Deploy

Push this repository to GitHub and use the `main` branch, or manually run the workflow from the **Actions** tab. The workflow deploys `modal_app.py` using:

```bash
modal deploy modal_app.py
```

You can also deploy locally after authenticating the Modal CLI:

```bash
python -m pip install -r requirements.txt
modal deploy modal_app.py
```

The deploy output contains the public `.modal.run` dashboard URL. Open it in a browser, then sign in with `URC_API_TOKEN`.

The first deploy builds the common renderer image (Node.js, Chromium/Playwright, Python and FFmpeg), so the first image build is larger than subsequent deploys.

## 3. How storage and cleanup work

A persistent Modal Volume named **`urc-render-store`** is created automatically and mounted at `/data` in the dashboard and orchestration functions.

For each job:

1. A ZIP upload is temporarily saved under `/data/jobs/<job-id>/source.zip`, or a Git URL is stored as job metadata.
2. The orchestrator provisions a new Modal Sandbox.
3. ZIP files are copied into that Sandbox, or the public GitHub repository is cloned there.
4. The project is extracted, dependencies are installed and the selected engine renders `/tmp/urc/output.mp4` inside the Sandbox.
5. The MP4 is transferred back in 16 MiB parts and saved as `/data/jobs/<job-id>/output.mp4`.
6. The uploaded ZIP is deleted, and the Sandbox is terminated. A cloned repository and installed dependencies disappear with that Sandbox.
7. The MP4 and the small job record remain in the persistent Modal Volume until you delete the job from the dashboard.

**The output is not stored in a temporary Sandbox.** It remains in the Modal Volume and can be downloaded whenever the dashboard is available. Modal Volume storage is persistent, but it is not unlimited or free; monitor your Modal storage usage and delete old outputs you no longer need.

## 4. Project configuration

Place a `render.config.json` in the root of the project ZIP/repository. The UI settings are used as defaults; project config can define framework-specific details.

### Playwright / Three.js / HTML

```json
{
  "engine": "playwright",
  "entrypoint": "index.html",
  "duration_seconds": 45,
  "fps": 30,
  "width": 1920,
  "height": 1080,
  "initial_wait_ms": 1000
}
```

The Playwright adapter can capture ordinary HTML/CSS animations by seeking Web Animations API animations frame by frame. Three.js scenes that use their own `requestAnimationFrame` loop, internal clock or physics simulation should expose a deterministic frame hook on `window`:

```js
// Install this in your project's browser entrypoint.
// The renderer calls it once for every output frame.
window.__URC_RENDER_FRAME__ = async ({ frame, fps, timeMs, time }) => {
  // Set your scene clock to `time` (seconds), update animation mixers,
  // update camera/object state, and render one frame synchronously.
  animationMixer.setTime(time);
  renderer.render(scene, camera);
};
```

The exact body depends on your Three.js scene. The hook must update the scene for the supplied time without relying on real elapsed wall-clock time. This is what makes repeated renders deterministic.

For a development server, you may add:

```json
{
  "engine": "playwright",
  "start_command": "npm run dev -- --host 0.0.0.0 --port 4173",
  "entrypoint": "index.html",
  "duration_seconds": 45
}
```

If no `start_command` is supplied, the runner uses `npm run dev` when available; otherwise it runs `npm run build` (if present) and serves `dist`, `build`, `out` or the project directory as static files.

Optional `audio_file` may point to an audio file inside the project. It is muxed into the rendered browser video.

### Remotion

```json
{
  "engine": "remotion",
  "remotion": {
    "entrypoint": "src/index.ts",
    "composition_id": "Main"
  }
}
```

The project must include its normal Remotion packages, including the Remotion CLI (`@remotion/cli`) and compatible `remotion` dependencies. The renderer runs `npx --no-install remotion render` with the selected dimensions, FPS, duration and H.264 output settings. The composition ID is required because a non-interactive cloud worker cannot select a composition from a prompt.

### FFmpeg

Either include an executable `render.sh` in the project root or define a command:

```json
{
  "engine": "ffmpeg",
  "ffmpeg_command": "ffmpeg -y -i input.mp4 -vf scale=1920:1080 -c:v libx264 -preset veryfast -pix_fmt yuv420p \"$URC_OUTPUT_PATH\""
}
```

`URC_PROJECT_DIR` and `URC_OUTPUT_PATH` are set for the command. The command should write its final MP4 to `$URC_OUTPUT_PATH`. A most-recent MP4 inside the project is accepted as a fallback, but writing to the supplied path is recommended.

For NVIDIA hardware encoding, your FFmpeg command can use an available encoder such as `h264_nvenc`. Hardware codecs are dependent on the FFmpeg build and GPU type; GPU selection does not automatically make every filter or encoder GPU-accelerated.

## 5. Current first-release limits

- ZIP uploads: maximum 1 GiB in this starter build.
- Git source: public GitHub HTTPS repositories only. Private repositories and other Git hosts are not enabled yet.
- Output: MP4 / H.264.
- Resolution: 320×240 through 3840×2160.
- FPS: 1–60.
- Duration setting: 1–900 seconds.
- CPU sandbox request: 4 CPU cores and 8 GiB memory.
- GPU choices exposed in the dashboard: T4, L4, A10G, A100 and H100. Actual access depends on Modal workspace eligibility and availability.
- The initial UI uses a single shared dashboard access token. It is suitable for a private personal tool, not a public multi-user SaaS without user accounts, per-user quotas, rate limits and storage isolation.

## 6. Security notes

User repositories and ZIPs contain executable code. They are run in a disposable Modal Sandbox, not in the dashboard/API container. The dashboard access secret and Modal API credentials are **not** passed into the Sandbox. Sandboxes need outbound network access for GitHub, npm, pip and remote assets in this first release. Before opening this to untrusted public users, add a restrictive Modal Sandbox outbound policy, per-user authentication and quotas, archive scanning, upload rate limits and stricter project/network controls.

## 7. Troubleshooting

- **Dashboard says access is not configured:** create `urc-dashboard-auth` with the `URC_API_TOKEN` key in the same Modal environment, then redeploy.
- **Git clone fails:** confirm the repository is public and the URL uses `https://github.com/owner/repository`.
- **Remotion composition not found:** check `remotion.composition_id` and `remotion.entrypoint` in `render.config.json`.
- **Three.js renders a frozen or incorrect frame:** add `window.__URC_RENDER_FRAME__` and make your scene time deterministic.
- **Chromium fails with GPU mode:** try CPU mode first; GPU-backed browser rendering depends on Chromium's selected graphics backend and the GPU driver exposed to the Sandbox.
- **FFmpeg command cannot find input files:** use paths relative to the project root or absolute paths under `URC_PROJECT_DIR`.
- **Video storage grows:** delete completed jobs from the dashboard. This removes their MP4 and job metadata from the persistent Volume.

## 8. References

- Modal GitHub Actions deployment: https://modal.com/docs/guide/useful-snippets
- Modal Sandboxes: https://modal.com/docs/sdk/py/latest/Sandbox
- Modal Volumes: https://modal.com/docs/sdk/py/latest/Volume
- Remotion CLI rendering: https://www.remotion.dev/docs/cli/render

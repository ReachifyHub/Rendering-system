# Universal Render Cloud — Modal System

This folder contains a self-contained **Modal** web application and **NVIDIA T4 GPU / 8 vCPU** Remotion rendering backend designed for projects that follow the **URC Remotion project contract**.

## Contents

- `app.py` — Modal FastAPI web dashboard + REST API + `render_project_gpu` / `render_project_cpu` workers backed by a persistent `modal.Volume` (`urc-render-volume`).
- `render_worker.mjs` — Universal `@remotion/bundler` + `@remotion/renderer` runner that resolves `render.config.json`, merges optional `input_props`, ensures the matching browser binary (`chrome-for-testing` on GPU with `angle-egl`, `headless-shell` on CPU with `swangle`), and streams frame progress to the web UI.
- `web/index.html` — Web dashboard supporting:
  - **Project ZIP upload** (up to 250 MB, drag-and-drop, safe path-confined extraction)
  - **Public GitHub repository cloning** (`https://github.com/<owner>/<repo>`, optional branch & subdirectory)
  - Live stage/frame progress, worker logs, in-browser MP4 preview, and direct MP4 download.
- `requirements.txt` — Python dependencies (`modal`, `fastapi`, `python-multipart`, `pydantic`).
- `../.github/workflows/deploy-modal.yml` — GitHub Actions automated deployment workflow.

## Deploy via GitHub Actions

1. Create a Modal API token at <https://modal.com/settings/tokens> (you will receive `Token ID` and `Token Secret`).
2. In your GitHub repository, open **Settings → Secrets and variables → Actions** and add two repository secrets:
   - `MODAL_TOKEN_ID`
   - `MODAL_TOKEN_SECRET`
3. Push changes to `main` (or trigger **Actions → Deploy Universal Render Cloud to Modal → Run workflow**).
4. Open the `web_app` HTTPS URL printed in the GitHub Actions summary (`View` / `Created web function web_app => https://...modal.run`).

## Manual CLI Deployment / Local Dev

```bash
pip install -r modal/requirements.txt
modal setup
modal deploy modal/app.py
```

For hot-reloading during local development:

```bash
modal serve modal/app.py
```

## Optional Access Protection

If you want to restrict job submission and deletion on your deployed Modal URL, create a Modal Secret named `urc-auth` with `URC_ACCESS_TOKEN=<your-secret>` and attach `secrets=[modal.Secret.from_name("urc-auth")]` to `web_app` in `modal/app.py`. When set, the dashboard header exposes an **Access Token** button.

## API Endpoints

- `GET /` — Web dashboard
- `POST /api/jobs/zip` — Multipart `.zip` upload + render options
- `POST /api/jobs/github` — JSON `{ repo_url, branch, subdir, composition_id, compute, fps, crf, input_props }`
- `GET /api/jobs` — List recent jobs
- `GET /api/jobs/{job_id}` — Job status, metadata, and worker logs
- `GET /api/jobs/{job_id}/video` — Stream (`Range`) or download (`?download=1`) finished MP4
- `DELETE /api/jobs/{job_id}` — Remove job artifacts from Modal Volume

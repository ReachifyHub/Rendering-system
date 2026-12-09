from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import modal
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

APP_NAME = "universal-render-cloud"
DATA_ROOT = Path("/data")
JOBS_ROOT = DATA_ROOT / "jobs"
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # 1 GiB; adjust to your Modal/web upload limits.
MAX_DURATION_SECONDS = 86_400  # Modal Function invocation timeout ceiling.
VALID_GPUS = {"T4", "L4", "A10G", "A100", "H100"}

app = modal.App(APP_NAME)
store = modal.Volume.from_name("urc-render-store", create_if_missing=True)
auth_secret = modal.Secret.from_name("urc-dashboard-auth", required_keys=["URC_API_TOKEN"])

api_image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("modal==1.7.0", "fastapi>=0.115,<1", "python-multipart>=0.0.20", "pydantic>=2,<3")
    .run_commands("mkdir -p /opt/urc/web")
    .add_local_file(
        str(Path(__file__).parent / "web" / "index.html"),
        remote_path="/opt/urc/web/index.html",
    )
)

# One project renderer: the official Remotion Node.js renderer. FFmpeg is used
# internally by Remotion for media encoding; there is no separate FFmpeg job path.
REMOTION_VERSION = "4.0.540"

renderer_image = (
    # ECR Public mirror avoids Docker Hub anonymous pull-rate limits.
    modal.Image.from_registry("public.ecr.aws/docker/library/node:22-bookworm-slim", add_python="3.12")
    .pip_install("modal==1.7.0", "fastapi>=0.115,<1", "python-multipart>=0.0.20", "pydantic>=2,<3")
    .apt_install(
        "ca-certificates", "curl", "git", "build-essential", "unzip", "xz-utils",
        "libnss3", "libdbus-1-3", "libatk1.0-0", "libgbm-dev", "libasound2",
        "libxrandr2", "libxkbcommon-dev", "libxfixes3", "libxcomposite1",
        "libxdamage1", "libatk-bridge2.0-0", "libpango-1.0-0", "libcairo2",
        "libcups2", "libglib2.0-0", "libgtk-3-0", "libx11-6", "libx11-xcb1",
        "libxcb1", "libxext6", "libxrender1", "libxi6", "libxtst6", "libxss1",
        "libxkbcommon0", "libgbm1", "libatspi2.0-0", "libdrm2", "libxshmfence1",
        "fonts-liberation", "fonts-noto-color-emoji",
    )
    .run_commands(
        "mkdir -p /opt/urc/renderer /opt/urc/remotion-runtime /workspace",
        f"npm install --prefix /opt/urc/remotion-runtime --no-audit --no-fund --no-save remotion@{REMOTION_VERSION} @remotion/cli@{REMOTION_VERSION} @remotion/renderer@{REMOTION_VERSION} @remotion/bundler@{REMOTION_VERSION}",
        # Preinstall both modes: headless-shell for CPU and Chrome for Testing for GPU.
        # Install CPU browser.
        "cd /opt/urc/remotion-runtime && npx remotion browser ensure --chrome-mode=headless-shell --log=info",

         # Install GPU browser separately.
         "cd /opt/urc/remotion-runtime && npx remotion browser ensure --chrome-mode=chrome-for-testing --log=info",

         # Verify CPU browser.
         "test -x /opt/urc/remotion-runtime/.remotion/chrome-headless-shell/linux64/chrome-headless-shell-linux64/chrome-headless-shell",

         # Verify GPU browser exists and is executable.
         "find /opt/urc/remotion-runtime/.remotion/chrome-for-testing -type f -name chrome -perm /111 -print -quit | grep -q .",
    )
    .add_local_dir(
        str(Path(__file__).parent / "renderer"),
        remote_path="/opt/urc/renderer",
        copy=True,
    )
    .run_commands(
        "test -s /opt/urc/renderer/runner.py && test -s /opt/urc/renderer/remotion-render.cjs && python3 -m py_compile /opt/urc/renderer/runner.py",
        "node --check /opt/urc/renderer/remotion-render.cjs",
    )
)

web = FastAPI(title="Universal Render Cloud", docs_url=None, redoc_url=None)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    return JOBS_ROOT / job_id


def read_job(job_id: str) -> dict[str, Any]:
    path = job_dir(job_id) / "job.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=500, detail="Could not read job record")


def _write_job_file(job: dict[str, Any]) -> None:
    directory = job_dir(job["id"])
    directory.mkdir(parents=True, exist_ok=True)
    job["updated_at"] = utc_now()
    temporary = directory / "job.json.tmp"
    temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2), "utf-8")
    temporary.replace(directory / "job.json")


def write_job(job: dict[str, Any], *, commit: bool = True) -> None:
    """Synchronous helper for Modal worker functions."""
    _write_job_file(job)
    if commit:
        store.commit()


async def write_job_async(job: dict[str, Any], *, commit: bool = True) -> None:
    """Async helper for FastAPI routes to avoid blocking Modal Volume calls."""
    _write_job_file(job)
    if commit:
        await store.commit.aio()


def require_auth(authorization: str | None = Header(default=None)) -> None:
    expected = os.environ.get("URC_API_TOKEN", "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Dashboard access is not configured. Add URC_API_TOKEN to the Modal secret named urc-dashboard-auth.",
        )
    supplied = ""
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Invalid dashboard access token")


def clean_name(value: str) -> str:
    value = Path(value or "render").name
    value = re.sub(r"[^A-Za-z0-9._ -]+", "", value).strip(" .")
    return (value[:90] or "render")


def validate_repo_url(repo_url: str) -> str:
    parsed = urlparse(repo_url.strip())
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"github.com", "www.github.com"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in {None, 443}
        or parsed.query
        or parsed.fragment
    ):
        raise HTTPException(status_code=400, detail="Enter a public GitHub HTTPS repository URL; private repositories are not supported yet.")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2 or any(part in {".", ".."} for part in parts):
        raise HTTPException(status_code=400, detail="Repository URL must look like https://github.com/owner/repository")
    owner, repo = parts
    repo = repo.removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        raise HTTPException(status_code=400, detail="Invalid GitHub repository URL")
    return f"https://github.com/{owner}/{repo}.git"


def validate_options(
    compute: str,
    gpu_type: str,
    width: int | None,
    height: int | None,
    fps: int | None,
    duration_seconds: int | None,
) -> None:
    if compute not in {"cpu", "gpu"}:
        raise HTTPException(status_code=400, detail="Compute must be CPU or GPU")
    if compute == "gpu" and gpu_type not in VALID_GPUS:
        raise HTTPException(status_code=400, detail="Unsupported GPU type")
    if width is not None and not (320 <= width <= 3840):
        raise HTTPException(status_code=400, detail="Width must be between 320 and 3840 pixels")
    if height is not None and not (240 <= height <= 2160):
        raise HTTPException(status_code=400, detail="Height must be between 240 and 2160 pixels")
    if fps is not None and not (1 <= fps <= 120):
        raise HTTPException(status_code=400, detail="FPS must be between 1 and 120")
    if duration_seconds is not None and not (1 <= duration_seconds <= MAX_DURATION_SECONDS):
        raise HTTPException(
            status_code=400,
            detail=f"Duration override must be between 1 and {MAX_DURATION_SECONDS} seconds; leave it blank to use the composition's duration.",
        )


async def new_job(
    *,
    name: str,
    source_type: Literal["zip", "git"],
    options: dict[str, Any],
    source_name: str,
) -> dict[str, Any]:
    job_id = uuid.uuid4().hex
    now = utc_now()
    job = {
        "id": job_id,
        "name": clean_name(name),
        "source_type": source_type,
        "source_name": source_name,
        "status": "queued",
        "stage": "Queued",
        "progress": 0,
        "message": "Waiting for a Modal rendering worker",
        "engine": "remotion",
        "compute": options["compute"],
        "gpu_type": options["gpu_type"] if options["compute"] == "gpu" else None,
        "width": options.get("width"),
        "height": options.get("height"),
        "fps": options.get("fps"),
        "duration_seconds": None,
        "requested_duration_seconds": options.get("duration_seconds"),
        "created_at": now,
        "updated_at": now,
        "logs": [],
        "output_ready": False,
        "download_url": None,
        "cancel_requested": False,
        "error": None,
    }
    (JOBS_ROOT / job_id).mkdir(parents=True, exist_ok=True)
    await write_job_async(job)
    return job


class RepoJobRequest(BaseModel):
    repo_url: str = Field(min_length=10, max_length=500)
    branch: str | None = Field(default=None, max_length=120)
    name: str | None = Field(default=None, max_length=120)
    compute: str = "cpu"
    gpu_type: str = "T4"
    width: int | None = None
    height: int | None = None
    fps: int | None = None
    duration_seconds: int | None = None


@web.get("/", response_class=HTMLResponse)
async def dashboard_home() -> HTMLResponse:
    html = Path("/opt/urc/web/index.html").read_text("utf-8")
    return HTMLResponse(html)


@web.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": APP_NAME}


@web.get("/api/jobs")
async def list_jobs(_: None = Depends(require_auth)) -> dict[str, Any]:
    await store.reload.aio()
    jobs: list[dict[str, Any]] = []
    if JOBS_ROOT.exists():
        for folder in JOBS_ROOT.iterdir():
            record = folder / "job.json"
            if folder.is_dir() and record.is_file():
                try:
                    jobs.append(json.loads(record.read_text("utf-8")))
                except (OSError, json.JSONDecodeError):
                    continue
    jobs.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return {"jobs": jobs[:100]}


@web.get("/api/jobs/{job_id}")
async def get_job(job_id: str, _: None = Depends(require_auth)) -> dict[str, Any]:
    await store.reload.aio()
    return read_job(job_id)


@web.post("/api/jobs/upload")
async def upload_job(
    file: UploadFile = File(...),
    compute: str = Form("cpu"),
    gpu_type: str = Form("T4"),
    width: int | None = Form(None),
    height: int | None = Form(None),
    fps: int | None = Form(None),
    duration_seconds: int | None = Form(None),
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    validate_options(compute, gpu_type, width, height, fps, duration_seconds)
    original_name = clean_name(file.filename or "project.zip")
    if not original_name.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Upload a .zip project archive")

    job = await new_job(
        name=Path(original_name).stem,
        source_type="zip",
        source_name=original_name,
        options={
            "compute": compute,
            "gpu_type": gpu_type,
            "width": width,
            "height": height,
            "fps": fps,
            "duration_seconds": duration_seconds,
        },
    )
    destination = job_dir(job["id"]) / "source.zip"
    bytes_written = 0
    try:
        with destination.open("wb") as target:
            while chunk := await file.read(8 * 1024 * 1024):
                bytes_written += len(chunk)
                if bytes_written > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="ZIP files are limited to 1 GiB in this starter release")
                target.write(chunk)
        if bytes_written == 0 or not destination.is_file():
            raise HTTPException(status_code=400, detail="The uploaded file is empty")
        import zipfile

        if not zipfile.is_zipfile(destination):
            raise HTTPException(status_code=400, detail="The uploaded file is not a valid ZIP archive")
        job["upload_bytes"] = bytes_written
        await write_job_async(job)
        if compute == "gpu":
            worker = run_job.with_options(volumes={"/data": store}, gpu=job.get("gpu_type") or "T4")
            await worker.spawn.aio(job["id"])
        else:
            await run_job.spawn.aio(job["id"])
        return {"job": job}
    except Exception:
        shutil.rmtree(job_dir(job["id"]), ignore_errors=True)
        await store.commit.aio()
        raise
    finally:
        await file.close()


@web.post("/api/jobs/repo")
async def create_repo_job(
    payload: RepoJobRequest,
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    repo_url = validate_repo_url(payload.repo_url)
    validate_options(
        payload.compute,
        payload.gpu_type,
        payload.width,
        payload.height,
        payload.fps,
        payload.duration_seconds,
    )
    branch = (payload.branch or "").strip()
    if branch and (branch.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_./-]{1,120}", branch)):
        raise HTTPException(status_code=400, detail="Branch name contains unsupported characters")
    repo_name = repo_url.rsplit("/", 1)[-1].removesuffix(".git")
    job = await new_job(
        name=payload.name or repo_name,
        source_type="git",
        source_name=repo_name,
        options={
            "compute": payload.compute,
            "gpu_type": payload.gpu_type,
            "width": payload.width,
            "height": payload.height,
            "fps": payload.fps,
            "duration_seconds": payload.duration_seconds,
        },
    )
    job["repo_url"] = repo_url
    job["branch"] = branch or None
    await write_job_async(job)
    if job["compute"] == "gpu":
        worker = run_job.with_options(volumes={"/data": store}, gpu=job.get("gpu_type") or "T4")
        await worker.spawn.aio(job["id"])
    else:
        await run_job.spawn.aio(job["id"])
    return {"job": job}


@web.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, _: None = Depends(require_auth)) -> dict[str, Any]:
    await store.reload.aio()
    job = read_job(job_id)
    if job.get("status") in {"completed", "failed", "cancelled"}:
        return {"job": job}
    job["cancel_requested"] = True
    job["status"] = "cancelling"
    job["stage"] = "Cancelling"
    job["message"] = "Cancellation requested"
    await write_job_async(job)
    return {"job": job}


@web.get("/api/jobs/{job_id}/download")
async def download_job(job_id: str, _: None = Depends(require_auth)) -> FileResponse:
    await store.reload.aio()
    job = read_job(job_id)
    output = job_dir(job_id) / "output.mp4"
    if job.get("status") != "completed" or not output.is_file():
        raise HTTPException(status_code=404, detail="Rendered video is not available yet")
    return FileResponse(
        output,
        media_type="video/mp4",
        filename=f"{clean_name(job.get('name', 'render'))}.mp4",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@web.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str, _: None = Depends(require_auth)) -> dict[str, str]:
    await store.reload.aio()
    job_dir_path = job_dir(job_id)
    if not job_dir_path.exists():
        raise HTTPException(status_code=404, detail="Job not found")
    existing_job = read_job(job_id)
    if existing_job.get("status") in {"queued", "preparing", "rendering", "cancelling"}:
        raise HTTPException(status_code=409, detail="Cancel the active job before deleting it")
    shutil.rmtree(job_dir_path, ignore_errors=True)
    await store.commit.aio()
    return {"status": "deleted", "id": job_id}


def update_job(job_id: str, **changes: Any) -> dict[str, Any]:
    store.reload()
    job = read_job(job_id)
    job.update(changes)
    write_job(job)
    return job


def append_log(job: dict[str, Any], line: str) -> None:
    line = line.rstrip()
    if not line:
        return
    logs = job.setdefault("logs", [])
    logs.append(line[:1600])
    job["logs"] = logs[-160:]


@app.function(
    image=renderer_image,
    volumes={"/data": store},
    timeout=24 * 60 * 60,
    cpu=4,
    memory=8192,
    max_containers=4,
)
def run_job(job_id: str) -> None:
    """Render directly in a disposable Modal Function container; no Sandbox API."""
    import selectors
    import subprocess
    import time

    store.reload()
    job = read_job(job_id)
    workspace = Path("/tmp") / f"urc-{job_id}"
    output = workspace / "output.mp4"
    process = None
    try:
        shutil.rmtree(workspace, ignore_errors=True)
        workspace.mkdir(parents=True, exist_ok=True)
        update_job(job_id, status="preparing", stage="Preparing worker", progress=3,
                   message="Starting the Remotion rendering Function")
        if job["source_type"] == "zip":
            source = job_dir(job_id) / "source.zip"
            if not source.is_file():
                raise RuntimeError("Uploaded ZIP file is missing from persistent storage")
            shutil.copy2(source, workspace / "source.zip")
        request = {
            "job_id": job_id, "source_type": job["source_type"],
            "repo_url": job.get("repo_url"), "branch": job.get("branch"),
            "engine": "remotion", "compute": job["compute"],
            "gpu_type": job.get("gpu_type"), "width": job.get("width"),
            "height": job.get("height"), "fps": job.get("fps"),
            "duration_seconds": job.get("requested_duration_seconds"),
            "source_zip": str(workspace / "source.zip"),
            "workspace": str(workspace), "output": str(output),
        }
        request_path = workspace / "request.json"
        request_path.write_text(json.dumps(request), "utf-8")
        update_job(job_id, status="rendering", stage="Preparing project", progress=5,
                   message="Extracting project and checking Remotion dependencies")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["NODE_OPTIONS"] = "--unhandled-rejections=strict"
        env["URC_COMPUTE"] = job["compute"]
        process = subprocess.Popen(
            ["python3", "-u", "/opt/urc/renderer/runner.py", str(request_path)],
            cwd=str(workspace), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        selector = selectors.DefaultSelector()
        assert process.stdout is not None
        selector.register(process.stdout, selectors.EVENT_READ)
        last_commit = time.monotonic()
        pending = []
        while process.poll() is None or selector.get_map():
            store.reload()
            current = read_job(job_id)
            if current.get("cancel_requested") and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                raise RuntimeError("Render cancelled by user")
            events = selector.select(timeout=1.0)
            for key, _ in events:
                line = key.fileobj.readline()
                if line == "":
                    selector.unregister(key.fileobj)
                    continue
                line = line.rstrip("\n")
                if line.startswith("URC_EVENT:"):
                    try:
                        event = json.loads(line[len("URC_EVENT:"):])
                        current.update(
                            status="rendering",
                            stage=event.get("stage", current.get("stage", "Rendering")),
                            progress=max(5, min(92, int(event.get("progress", current.get("progress", 5))))),
                            message=event.get("message", current.get("message", "Rendering")),
                        )
                        for k in ("composition_id", "width", "height", "fps", "duration_seconds", "duration_frames", "frame_count"):
                            if event.get(k) is not None:
                                current[k] = event[k]
                        if event.get("log"):
                            append_log(current, str(event["log"]))
                    except Exception as exc:
                        append_log(current, f"Progress event parse warning: {exc}")
                elif line.strip():
                    print(f"[{job_id[:8]}] {line}", flush=True)
                    append_log(current, line)
                write_job(current)
                last_commit = time.monotonic()
            if time.monotonic() - last_commit > 5:
                write_job(current)
                last_commit = time.monotonic()
        return_code = process.wait()
        store.reload()
        current = read_job(job_id)
        if current.get("cancel_requested"):
            raise RuntimeError("Render cancelled by user")
        if return_code != 0:
            raise RuntimeError(f"Renderer exited with code {return_code}. " + "\n".join(current.get("logs", [])[-12:]))
        if not output.is_file() or output.stat().st_size <= 0:
            raise RuntimeError("Renderer finished without producing a non-empty MP4")
        update_job(job_id, stage="Saving output", progress=95,
                   message="Saving the finished MP4 to persistent storage")
        destination = job_dir(job_id) / "output.mp4"
        partial = destination.with_suffix(".mp4.partial")
        shutil.copyfile(output, partial)
        partial.replace(destination)
        store.commit()
        update_job(job_id, status="completed", stage="Completed", progress=100,
                   message="Video rendered and saved to persistent storage", output_ready=True,
                   download_url=f"/api/jobs/{job_id}/download", output_bytes=destination.stat().st_size)
    except Exception as exc:
        store.reload()
        try:
            current = read_job(job_id)
        except HTTPException:
            current = {"id": job_id, "logs": []}
        cancelled = current.get("cancel_requested") or "cancelled" in str(exc).lower()
        current.update(status="cancelled" if cancelled else "failed",
                       stage="Cancelled" if cancelled else "Failed",
                       message="Render cancelled" if cancelled else "Rendering failed",
                       error=str(exc)[:3000])
        append_log(current, str(exc))
        write_job(current)
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        shutil.rmtree(workspace, ignore_errors=True)
        try:
            source_zip = job_dir(job_id) / "source.zip"
            source_zip.unlink(missing_ok=True)
            current = read_job(job_id)
            current["temporary_source_deleted"] = True
            write_job(current)
        except Exception:
            pass


@app.function(
    image=api_image,
    volumes={"/data": store},
    secrets=[auth_secret],
    scaledown_window=300,
)
@modal.asgi_app()
def dashboard_app():
    JOBS_ROOT.mkdir(parents=True, exist_ok=True)
    store.commit()
    return web

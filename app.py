"""
Universal Render Cloud (URC) — Modal Deployment App

Hosts:
  1. FastAPI Web Dashboard + REST API (`web_app` ASGI endpoint)
     - Upload a Remotion project `.zip` OR submit a GitHub repository URL
     - Track live render stages, frame progress, and worker logs
     - Preview and download rendered H.264 MP4 videos
  2. Modal GPU Worker (`render_project_gpu` on NVIDIA T4 with ANGLE EGL + Chrome for Testing)
  3. Modal CPU Worker (`render_project_cpu` on 8 vCPU with SwANGLE + Headless Shell)

Deploy:
  modal deploy modal/app.py
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import modal
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

APP_NAME = "universal-render-cloud"
VOLUME_NAME = "urc-render-volume"
VOL_MOUNT = Path("/vol")
JOBS_DIR = VOL_MOUNT / "jobs"
MODAL_DIR = Path(__file__).resolve().parent

MAX_ZIP_BYTES = 250 * 1024 * 1024  # 250 MB upload cap
MAX_EXTRACTED_BYTES = 1500 * 1024 * 1024  # 1.5 GB uncompressed cap
MAX_ZIP_FILES = 15000

JOB_ID_RE = re.compile(r"^[a-f0-9]{12,32}$")
GITHUB_PATH_RE = re.compile(
    r"^/([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$"
)
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
COMP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

app = modal.App(APP_NAME)
volume = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)

render_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install(
        "curl",
        "ca-certificates",
        "ffmpeg",
        "git",
        "libnss3",
        "libatk1.0-0",
        "libatk-bridge2.0-0",
        "libcups2",
        "libdrm2",
        "libxkbcommon0",
        "libxcomposite1",
        "libxdamage1",
        "libxfixes3",
        "libxrandr2",
        "libgbm1",
        "libasound2",
        "libpango-1.0-0",
        "libcairo2",
        "libegl1",
        "libgl1",
        "libgles2",
        "libglvnd0",
        "libvulkan1",
        "fonts-liberation",
    )
    .run_commands(
        "curl -fsSL https://deb.nodesource.com/setup_20.x | bash -",
        "apt-get install -y nodejs",
    )
    .pip_install(
        "fastapi[standard]>=0.115.0",
        "python-multipart>=0.0.12",
        "pydantic>=2.8.0",
    )
    .add_local_file(
        str(MODAL_DIR / "render_worker.mjs"),
        "/opt/urc/render_worker.mjs",
        copy=False,
    )
    .add_local_dir(
        str(MODAL_DIR / "web"),
        "/opt/urc/web",
        copy=False,
    )
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _commit_volume() -> None:
    try:
        volume.commit()
    except Exception:
        pass


def _reload_volume() -> None:
    try:
        volume.reload()
    except Exception:
        pass


def _job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="Invalid job ID format")
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    return JOBS_DIR / job_id


def _read_status(job_id: str) -> dict[str, Any]:
    status_path = _job_dir(job_id) / "status.json"
    if not status_path.is_file():
        raise HTTPException(status_code=404, detail="Render job not found")
    return json.loads(status_path.read_text(encoding="utf-8"))


def _write_status(job_id: str, data: dict[str, Any], commit: bool = True) -> None:
    jdir = _job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    data["updatedAt"] = _utc_now()
    tmp_path = jdir / "status.json.tmp"
    final_path = jdir / "status.json"
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp_path, final_path)
    if commit:
        _commit_volume()


def _append_log(job_id: str, line: str) -> None:
    jdir = _job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    log_path = jdir / "render.log"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")


def _tail_log(job_id: str, max_lines: int = 120) -> str:
    log_path = _job_dir(job_id) / "render.log"
    if not log_path.is_file():
        return ""
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def validate_github_url(raw_url: str) -> tuple[str, str]:
    cleaned = (raw_url or "").strip()
    if not cleaned or len(cleaned) > 300:
        raise ValueError("Provide a valid GitHub HTTPS repository URL")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValueError("Only https://github.com/<owner>/<repo> URLs are permitted")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.params:
        raise ValueError("GitHub URL must not contain credentials, query strings, or fragments")
    match = GITHUB_PATH_RE.match(parsed.path)
    if not match:
        raise ValueError("GitHub URL must follow https://github.com/<owner>/<repo>")
    owner, repo = match.group(1), match.group(2)
    if ".." in repo or repo.startswith("-") or owner.startswith("-"):
        raise ValueError("Invalid GitHub repository owner or name")
    canonical = f"https://github.com/{owner}/{repo}.git"
    display = f"{owner}/{repo}"
    return canonical, display


def validate_branch(branch: Optional[str]) -> str:
    val = (branch or "").strip()
    if not val:
        return ""
    if (
        not BRANCH_RE.match(val)
        or ".." in val
        or val.startswith("-")
        or val.startswith("/")
        or val.endswith("/")
        or "//" in val
    ):
        raise ValueError("Invalid branch name")
    return val


def validate_subdir(subdir: Optional[str]) -> str:
    val = (subdir or "").strip().replace("\\", "/")
    if not val or val == ".":
        return ""
    if val.startswith("/") or "\x00" in val:
        raise ValueError("Subdirectory must be a relative path inside the project")
    parts = [p for p in val.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("Subdirectory cannot traverse upward ('..')")
    return "/".join(parts)


def validate_composition_id(comp_id: Optional[str]) -> str:
    val = (comp_id or "").strip()
    if not val:
        return ""
    if not COMP_ID_RE.match(val):
        raise ValueError("Composition ID contains unsupported characters")
    return val


def validate_input_props(raw_json: Optional[str]) -> str:
    val = (raw_json or "").strip()
    if not val:
        return ""
    try:
        parsed = json.loads(val)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Input props must be valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Input props JSON must be an object (e.g. {\"showCaptions\": true})")
    return json.dumps(parsed)


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_real = os.path.realpath(dest_dir)
    total_bytes = 0
    file_count = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            file_count += 1
            if file_count > MAX_ZIP_FILES:
                raise ValueError(f"ZIP exceeds maximum entry limit ({MAX_ZIP_FILES} files)")

            # Reject symlinks stored in POSIX external attributes
            unix_mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(unix_mode):
                raise ValueError(f"Symbolic links are not permitted in ZIP archives ({info.filename})")

            member_name = info.filename.replace("\\", "/")
            if not member_name or member_name.startswith("/"):
                raise ValueError(f"Invalid archive member path: {info.filename}")

            # Skip macOS metadata fork folders cleanly
            if member_name.startswith("__MACOSX/"):
                continue

            target_path = os.path.realpath(os.path.join(dest_real, member_name))
            if target_path != dest_real and not target_path.startswith(dest_real + os.sep):
                raise ValueError(f"Unsafe path traversal detected in ZIP: {info.filename}")

            if info.is_dir():
                os.makedirs(target_path, exist_ok=True)
                continue

            total_bytes += max(0, info.file_size)
            if total_bytes > MAX_EXTRACTED_BYTES:
                raise ValueError("Uncompressed ZIP exceeds 1.5 GB safety limit")

            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with zf.open(info, "r") as src, open(target_path, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)


def find_project_root(base_dir: Path, subdir: str) -> Path:
    base_real = Path(os.path.realpath(base_dir))

    if subdir:
        candidate = Path(os.path.realpath(base_real / subdir))
        if candidate != base_real and not str(candidate).startswith(str(base_real) + os.sep):
            raise ValueError("Subdirectory escapes project root")
        if not (candidate / "package.json").is_file():
            raise ValueError(f"No package.json found in subdirectory '{subdir}'")
        return candidate

    if (base_real / "package.json").is_file():
        return base_real

    # Handle standard single-folder archives (e.g. GitHub repo zip or zipped folder)
    children = [
        p
        for p in base_real.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name != "__MACOSX"
    ]
    if len(children) == 1 and (children[0] / "package.json").is_file():
        return Path(os.path.realpath(children[0]))

    raise ValueError(
        "Could not locate package.json at archive root. Ensure your ZIP or repository follows the URC Remotion contract."
    )


def _run_render_job(job_id: str, use_gpu: bool) -> None:
    _reload_volume()
    status = _read_status(job_id)
    jdir = _job_dir(job_id)

    work_root = Path(f"/tmp/urc_work_{job_id}")
    if work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)
    work_root.mkdir(parents=True, exist_ok=True)

    last_commit_ts = 0.0

    def update_progress(
        *,
        state: Optional[str] = None,
        stage: Optional[str] = None,
        progress: Optional[int] = None,
        message: Optional[str] = None,
        extra: Optional[dict[str, Any]] = None,
        force_commit: bool = False,
    ) -> None:
        nonlocal last_commit_ts
        if state is not None:
            status["status"] = state
        if stage is not None:
            status["stage"] = stage
        if progress is not None:
            status["progress"] = max(0, min(100, int(progress)))
        if message is not None:
            status["stageMessage"] = message
        if extra:
            status.update(extra)

        now = time.monotonic()
        should_commit = force_commit or (now - last_commit_ts >= 2.0)
        _write_status(job_id, status, commit=should_commit)
        if should_commit:
            last_commit_ts = now

    try:
        source_type = status["sourceType"]
        subdir = status.get("subdir", "")
        source_workspace = work_root / "repo"

        if source_type == "github":
            repo_url = status["repoUrl"]
            branch = status.get("branch", "")
            update_progress(
                state="running",
                stage="cloning",
                progress=4,
                message=f"Cloning {status.get('label', repo_url)}",
                force_commit=True,
            )
            _append_log(job_id, f"[URC] Cloning {repo_url}" + (f" (branch: {branch})" if branch else ""))
            cmd = ["git", "clone", "--depth", "1"]
            if branch:
                cmd.extend(["--branch", branch])
            cmd.extend(["--", repo_url, str(source_workspace)])
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
            if proc.stdout:
                _append_log(job_id, proc.stdout)
            if proc.stderr:
                _append_log(job_id, proc.stderr)
            if proc.returncode != 0:
                raise RuntimeError("Git clone failed. Check repository URL, visibility (public), and branch name.")

        elif source_type == "zip":
            zip_path = jdir / "upload.zip"
            if not zip_path.is_file():
                raise RuntimeError("Uploaded ZIP file missing from job storage")
            update_progress(
                state="running",
                stage="extracting",
                progress=4,
                message="Extracting project ZIP safely",
                force_commit=True,
            )
            _append_log(job_id, f"[URC] Extracting {zip_path.name} into worker NVMe workspace")
            safe_extract_zip(zip_path, source_workspace)
        else:
            raise RuntimeError(f"Unsupported source type: {source_type}")

        project_root = find_project_root(source_workspace, subdir)
        _append_log(job_id, f"[URC] Resolved Remotion project root: {project_root}")

        # Install Node dependencies in local container /tmp for speed
        update_progress(
            state="running",
            stage="installing",
            progress=8,
            message="Installing npm dependencies",
            force_commit=True,
        )
        has_lock = (project_root / "package-lock.json").is_file()
        npm_cmd = (
            ["npm", "ci", "--no-audit", "--no-fund"]
            if has_lock
            else ["npm", "install", "--no-audit", "--no-fund"]
        )
        _append_log(job_id, f"[URC] Running {' '.join(npm_cmd)}")
        install_proc = subprocess.Popen(
            npm_cmd,
            cwd=str(project_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert install_proc.stdout is not None
        for line in install_proc.stdout:
            clean_line = line.rstrip("\n")
            if clean_line:
                _append_log(job_id, clean_line)
        install_rc = install_proc.wait()
        if install_rc != 0:
            raise RuntimeError(
                f"{'npm ci' if has_lock else 'npm install'} exited with code {install_rc}. Verify package.json / package-lock.json."
            )

        # Log active esbuild version for diagnostics
        esbuild_check = subprocess.run(
            ["npx", "--no-install", "esbuild", "--version"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if esbuild_check.returncode == 0 and esbuild_check.stdout.strip():
            _append_log(job_id, f"[URC] Active esbuild version: {esbuild_check.stdout.strip()}")

        out_mp4_local = work_root / "output.mp4"
        worker_cmd = [
            "node",
            "/opt/urc/render_worker.mjs",
            "--project",
            str(project_root),
            "--out",
            str(out_mp4_local),
            "--gpu" if use_gpu else "--cpu",
            "--crf",
            str(status.get("crf", 18)),
        ]
        if status.get("compositionId"):
            worker_cmd.extend(["--composition-id", str(status["compositionId"])])
        if int(status.get("fps") or 0) > 0:
            worker_cmd.extend(["--fps", str(int(status["fps"]))])
        if status.get("inputProps"):
            worker_cmd.extend(["--input-props", str(status["inputProps"])])

        _append_log(
            job_id,
            f"[URC] Launching Remotion worker ({'NVIDIA T4 GPU / angle-egl' if use_gpu else '8 vCPU / swangle'})",
        )

        worker_proc = subprocess.Popen(
            worker_cmd,
            cwd=str(project_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert worker_proc.stdout is not None

        for raw_line in worker_proc.stdout:
            line = raw_line.rstrip("\n")
            if line.startswith("@@URC_EVENT:"):
                payload_str = line[len("@@URC_EVENT:") :]
                try:
                    evt = json.loads(payload_str)
                except json.JSONDecodeError:
                    continue
                extra_fields: dict[str, Any] = {}
                for k in (
                    "compositionId",
                    "width",
                    "height",
                    "fps",
                    "totalFrames",
                    "durationSec",
                    "renderedFrames",
                    "encodedFrames",
                ):
                    if k in evt:
                        extra_fields[k] = evt[k]
                stage_val = evt.get("stage")
                force = stage_val in ("browser", "bundling", "selecting", "rendering", "completed", "failed")
                update_progress(
                    stage=stage_val,
                    progress=evt.get("progress"),
                    message=evt.get("message"),
                    extra=extra_fields,
                    force_commit=force,
                )
            elif line:
                _append_log(job_id, line)

        worker_rc = worker_proc.wait()
        if worker_rc != 0 or not out_mp4_local.is_file():
            raise RuntimeError(f"Remotion render failed (exit code {worker_rc}). Review worker logs for details.")

        final_mp4 = jdir / "output.mp4"
        shutil.copy2(out_mp4_local, final_mp4)
        file_size = final_mp4.stat().st_size

        # Remove uploaded source zip after successful render to save volume space
        upload_zip = jdir / "upload.zip"
        if upload_zip.is_file():
            upload_zip.unlink(missing_ok=True)

        update_progress(
            state="completed",
            stage="completed",
            progress=100,
            message="MP4 render ready",
            extra={
                "outputBytes": file_size,
                "completedAt": _utc_now(),
            },
            force_commit=True,
        )
        _append_log(job_id, f"[URC] Saved output MP4 ({file_size / (1024 * 1024):.2f} MB)")

    except Exception as exc:
        err_msg = str(exc)
        _append_log(job_id, f"[URC] ERROR: {err_msg}")
        update_progress(
            state="failed",
            stage="failed",
            message="Render failed",
            extra={"error": err_msg, "completedAt": _utc_now()},
            force_commit=True,
        )
        raise
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


@app.function(
    image=render_image,
    gpu="T4",
    cpu=4.0,
    memory=16384,
    timeout=1800,
    volumes={str(VOL_MOUNT): volume},
)
def render_project_gpu(job_id: str) -> None:
    _run_render_job(job_id, use_gpu=True)


@app.function(
    image=render_image,
    cpu=8.0,
    memory=16384,
    timeout=1800,
    volumes={str(VOL_MOUNT): volume},
)
def render_project_cpu(job_id: str) -> None:
    _run_render_job(job_id, use_gpu=False)


class GithubJobRequest(BaseModel):
    repo_url: str = Field(..., min_length=1, max_length=300)
    branch: str = Field("", max_length=120)
    subdir: str = Field("", max_length=200)
    composition_id: str = Field("", max_length=128)
    compute: Literal["gpu", "cpu"] = "gpu"
    fps: int = Field(0, ge=0, le=120)
    crf: int = Field(18, ge=10, le=35)
    input_props: str = Field("", max_length=16384)


def _check_auth(request: Request) -> None:
    expected = os.environ.get("URC_ACCESS_TOKEN", "").strip()
    if not expected:
        return
    auth_header = request.headers.get("Authorization", "")
    token = ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif request.headers.get("X-URC-Token"):
        token = request.headers.get("X-URC-Token", "").strip()
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Valid access token required")


def _dispatch_job(job_data: dict[str, Any]) -> dict[str, Any]:
    job_id = job_data["jobId"]
    _write_status(job_id, job_data, commit=True)
    compute = job_data["compute"]
    if compute == "cpu":
        render_project_cpu.spawn(job_id)
    else:
        render_project_gpu.spawn(job_id)
    return job_data


def create_web_app() -> FastAPI:
    api = FastAPI(title="Universal Render Cloud", version="1.0.0")

    @api.get("/", response_class=HTMLResponse)
    async def serve_dashboard() -> HTMLResponse:
        index_path = Path("/opt/urc/web/index.html")
        if not index_path.is_file():
            index_path = MODAL_DIR / "web" / "index.html"
        return HTMLResponse(index_path.read_text(encoding="utf-8"))

    @api.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return {
            "authRequired": bool(os.environ.get("URC_ACCESS_TOKEN", "").strip()),
            "maxZipMb": MAX_ZIP_BYTES // (1024 * 1024),
            "defaultCompute": "gpu",
        }

    @api.get("/api/jobs")
    async def list_jobs() -> dict[str, Any]:
        _reload_volume()
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        for entry in JOBS_DIR.iterdir():
            if not entry.is_dir():
                continue
            status_file = entry / "status.json"
            if status_file.is_file():
                try:
                    items.append(json.loads(status_file.read_text(encoding="utf-8")))
                except Exception:
                    continue
        items.sort(key=lambda x: x.get("createdAt", ""), reverse=True)
        return {"jobs": items[:50]}

    @api.get("/api/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        _reload_volume()
        status = _read_status(job_id)
        status["logs"] = _tail_log(job_id, max_lines=160)
        return status

    @api.get("/api/jobs/{job_id}/video")
    async def get_job_video(job_id: str, download: int = Query(0)):
        _reload_volume()
        status = _read_status(job_id)
        video_path = _job_dir(job_id) / "output.mp4"
        if not video_path.is_file():
            raise HTTPException(status_code=404, detail="Rendered video not available yet")
        safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", status.get("compositionId") or "render").strip("_") or "render"
        filename = f"{safe_slug}_{job_id[:8]}.mp4"
        disposition = "attachment" if download else "inline"
        return FileResponse(
            path=video_path,
            media_type="video/mp4",
            filename=filename if download else None,
            headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
        )

    @api.delete("/api/jobs/{job_id}")
    async def delete_job(job_id: str, request: Request) -> dict[str, Any]:
        _check_auth(request)
        _reload_volume()
        jdir = _job_dir(job_id)
        if not jdir.exists():
            raise HTTPException(status_code=404, detail="Job not found")
        shutil.rmtree(jdir, ignore_errors=True)
        _commit_volume()
        return {"deleted": job_id}

    @api.post("/api/jobs/github")
    async def submit_github_job(payload: GithubJobRequest, request: Request) -> JSONResponse:
        _check_auth(request)
        try:
            canonical_url, display_label = validate_github_url(payload.repo_url)
            branch = validate_branch(payload.branch)
            subdir = validate_subdir(payload.subdir)
            comp_id = validate_composition_id(payload.composition_id)
            input_props = validate_input_props(payload.input_props)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = secrets.token_hex(12)
        job_data: dict[str, Any] = {
            "jobId": job_id,
            "sourceType": "github",
            "label": display_label,
            "repoUrl": canonical_url,
            "branch": branch,
            "subdir": subdir,
            "compositionId": comp_id,
            "compute": payload.compute,
            "fps": payload.fps,
            "crf": payload.crf,
            "inputProps": input_props,
            "status": "queued",
            "stage": "queued",
            "stageMessage": f"Queued on Modal ({'NVIDIA T4 GPU' if payload.compute == 'gpu' else '8 vCPU'})",
            "progress": 0,
            "createdAt": _utc_now(),
        }
        _dispatch_job(job_data)
        return JSONResponse(job_data, status_code=201)

    @api.post("/api/jobs/zip")
    async def submit_zip_job(
        request: Request,
        file: UploadFile = File(...),
        subdir: str = Form(""),
        composition_id: str = Form(""),
        compute: Literal["gpu", "cpu"] = Form("gpu"),
        fps: int = Form(0),
        crf: int = Form(18),
        input_props: str = Form(""),
    ) -> JSONResponse:
        _check_auth(request)
        if not file.filename or not file.filename.lower().endswith(".zip"):
            raise HTTPException(status_code=400, detail="Please upload a .zip archive")

        try:
            clean_subdir = validate_subdir(subdir)
            comp_id = validate_composition_id(composition_id)
            clean_props = validate_input_props(input_props)
            if fps < 0 or fps > 120:
                raise ValueError("FPS override must be between 0 (native) and 120")
            if crf < 10 or crf > 35:
                raise ValueError("CRF quality must be between 10 and 35")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = secrets.token_hex(12)
        jdir = _job_dir(job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        zip_dest = jdir / "upload.zip"

        total_written = 0
        try:
            with zip_dest.open("wb") as out_fh:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > MAX_ZIP_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=f"ZIP upload exceeds {MAX_ZIP_BYTES // (1024 * 1024)} MB limit",
                        )
                    out_fh.write(chunk)
            if not zipfile.is_zipfile(zip_dest):
                raise HTTPException(status_code=400, detail="Uploaded file is not a valid ZIP archive")
        except Exception:
            shutil.rmtree(jdir, ignore_errors=True)
            raise

        safe_name = Path(file.filename).name[:120]
        job_data: dict[str, Any] = {
            "jobId": job_id,
            "sourceType": "zip",
            "label": safe_name,
            "archiveBytes": total_written,
            "subdir": clean_subdir,
            "compositionId": comp_id,
            "compute": compute,
            "fps": fps,
            "crf": crf,
            "inputProps": clean_props,
            "status": "queued",
            "stage": "queued",
            "stageMessage": f"Queued on Modal ({'NVIDIA T4 GPU' if compute == 'gpu' else '8 vCPU'})",
            "progress": 0,
            "createdAt": _utc_now(),
        }
        _dispatch_job(job_data)
        return JSONResponse(job_data, status_code=201)

    return api


@app.function(
    image=render_image,
    cpu=2.0,
    memory=2048,
    timeout=300,
    volumes={str(VOL_MOUNT): volume},
)
@modal.concurrent(max_inputs=16)
@modal.asgi_app()
def web_app():
    return create_web_app()

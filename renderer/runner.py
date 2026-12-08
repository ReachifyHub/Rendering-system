#!/usr/bin/env python3
"""Runs inside a disposable Modal Sandbox. Never receives application secrets."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.request import urlopen

WORKSPACE = Path("/workspace")
PROJECT_ROOT = WORKSPACE / "project"
OUTPUT_ROOT = Path("/tmp/urc")
OUTPUT_FILE = OUTPUT_ROOT / "output.mp4"
EVENT_PREFIX = "URC_EVENT:"
MAX_EXTRACTED_BYTES = 4 * 1024 * 1024 * 1024
MAX_ZIP_FILES = 50_000


def event(stage: str, progress: int, message: str, **extra: Any) -> None:
    payload = {"stage": stage, "progress": progress, "message": message, **extra}
    print(EVENT_PREFIX + json.dumps(payload, separators=(",", ":")), flush=True)


def run(command: list[str] | str, *, cwd: Path, timeout: int = 1800, env: dict[str, str] | None = None) -> None:
    printable = command if isinstance(command, str) else shlex.join(command)
    print(f"$ {printable}", flush=True)
    completed = subprocess.run(
        command,
        cwd=str(cwd),
        env=env,
        shell=isinstance(command, str),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )
    if completed.stdout:
        for line in completed.stdout.splitlines()[-250:]:
            print(line, flush=True)
    if completed.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {completed.returncode}: {printable}")


def safe_extract_zip(zip_path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    total_size = 0
    with zipfile.ZipFile(zip_path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_FILES:
            raise RuntimeError(f"ZIP contains too many files (limit {MAX_ZIP_FILES})")
        for info in entries:
            member = PurePosixPath(info.filename)
            if member.is_absolute() or ".." in member.parts or "\\" in info.filename:
                raise RuntimeError("ZIP contains an unsafe path")
            # Reject Unix symlinks to prevent archive extraction escaping the project directory.
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise RuntimeError("ZIP contains a symbolic link; symlinks are not accepted")
            total_size += info.file_size
            if total_size > MAX_EXTRACTED_BYTES:
                raise RuntimeError("ZIP expands beyond the 4 GiB extraction limit")
        archive.extractall(destination)

    # Most archives contain a single enclosing directory. Move its contents up
    # when that is clearly the project root.
    children = list(destination.iterdir())
    if len(children) == 1 and children[0].is_dir():
        nested = children[0]
        for child in list(nested.iterdir()):
            shutil.move(str(child), str(destination / child.name))
        nested.rmdir()


def clone_repo(request: dict[str, Any]) -> None:
    repo_url = request.get("repo_url") or ""
    if not repo_url.startswith("https://github.com/"):
        raise RuntimeError("Only public GitHub HTTPS repositories are supported in this release")
    if PROJECT_ROOT.exists():
        shutil.rmtree(PROJECT_ROOT)
    command = ["git", "clone", "--depth", "1"]
    if request.get("branch"):
        command += ["--branch", request["branch"]]
    command += [repo_url, str(PROJECT_ROOT)]
    run(command, cwd=WORKSPACE, timeout=900)


def load_project_config() -> dict[str, Any]:
    config_path = PROJECT_ROOT / "render.config.json"
    if not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"render.config.json is invalid JSON: {exc}")
    if not isinstance(data, dict):
        raise RuntimeError("render.config.json must contain a JSON object")
    return data


def resolve_project_root(config: dict[str, Any]) -> None:
    global PROJECT_ROOT
    project_dir = config.get("project_dir")
    if not project_dir:
        return
    relative = PurePosixPath(str(project_dir))
    if relative.is_absolute() or ".." in relative.parts:
        raise RuntimeError("project_dir must be a safe relative path")
    candidate = (PROJECT_ROOT / str(relative)).resolve()
    if PROJECT_ROOT.resolve() not in candidate.parents and candidate != PROJECT_ROOT.resolve():
        raise RuntimeError("project_dir resolves outside the repository")
    if not candidate.is_dir():
        raise RuntimeError(f"Configured project_dir does not exist: {project_dir}")
    PROJECT_ROOT = candidate


def detect_engine(request: dict[str, Any], config: dict[str, Any]) -> str:
    requested = request.get("engine", "auto")
    configured = config.get("engine", "auto")
    if requested != "auto":
        return requested
    if configured != "auto":
        return configured
    package_path = PROJECT_ROOT / "package.json"
    package: dict[str, Any] = {}
    if package_path.exists():
        try:
            package = json.loads(package_path.read_text("utf-8"))
        except json.JSONDecodeError:
            pass
    dependencies = {}
    dependencies.update(package.get("dependencies", {}) or {})
    dependencies.update(package.get("devDependencies", {}) or {})
    if "remotion" in dependencies or "@remotion/cli" in dependencies:
        return "remotion"
    if (PROJECT_ROOT / "render.sh").is_file() or config.get("ffmpeg_command"):
        return "ffmpeg"
    if (PROJECT_ROOT / "index.html").is_file() or list(PROJECT_ROOT.glob("*.html")) or package:
        return "playwright"
    raise RuntimeError("Could not detect the project type. Add render.config.json with an explicit engine.")


def install_project_dependencies() -> dict[str, str]:
    env = os.environ.copy()
    python_venv = PROJECT_ROOT / ".urc-venv"
    requirements = PROJECT_ROOT / "requirements.txt"
    if requirements.is_file():
        run(["python3", "-m", "venv", str(python_venv)], cwd=PROJECT_ROOT, timeout=120)
        pip = python_venv / "bin" / "pip"
        run([str(pip), "install", "--disable-pip-version-check", "-r", str(requirements)], cwd=PROJECT_ROOT, timeout=1800)
        env["PATH"] = str(python_venv / "bin") + os.pathsep + env.get("PATH", "")

    package_json = PROJECT_ROOT / "package.json"
    if package_json.is_file():
        lock = PROJECT_ROOT / "package-lock.json"
        if lock.is_file():
            run(["npm", "ci", "--no-audit", "--no-fund"], cwd=PROJECT_ROOT, timeout=1800, env=env)
        else:
            run(["npm", "install", "--no-audit", "--no-fund"], cwd=PROJECT_ROOT, timeout=1800, env=env)
    return env


def wait_for_server(url: str, timeout_seconds: int = 90) -> None:
    deadline = time.time() + timeout_seconds
    last_error = "not started"
    while time.time() < deadline:
        try:
            with urlopen(url, timeout=2) as response:
                if 200 <= response.status < 500:
                    return
        except Exception as exc:
            last_error = str(exc)
        time.sleep(1)
    raise RuntimeError(f"Web project did not start at {url}: {last_error}")


def start_web_project(config: dict[str, Any], env: dict[str, str]) -> tuple[subprocess.Popen[Any], str, str]:
    package: dict[str, Any] = {}
    package_path = PROJECT_ROOT / "package.json"
    if package_path.exists():
        try:
            package = json.loads(package_path.read_text("utf-8"))
        except json.JSONDecodeError:
            pass
    scripts = package.get("scripts", {}) or {}
    port = int(config.get("port", 4173))
    base_url = f"http://127.0.0.1:{port}"
    server_log = open(OUTPUT_ROOT / "web-server.log", "w", encoding="utf-8")

    custom_command = config.get("start_command")
    if custom_command:
        command: list[str] | str = str(custom_command)
        process = subprocess.Popen(command, cwd=PROJECT_ROOT, env=env, shell=True, stdout=server_log, stderr=subprocess.STDOUT)
        return process, base_url, str(config.get("entrypoint", ""))

    if "dev" in scripts:
        command = ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", str(port)]
        process = subprocess.Popen(command, cwd=PROJECT_ROOT, env=env, stdout=server_log, stderr=subprocess.STDOUT)
        return process, base_url, str(config.get("entrypoint", ""))

    if "build" in scripts:
        run(["npm", "run", "build"], cwd=PROJECT_ROOT, timeout=1800, env=env)
        build_dir = next((PROJECT_ROOT / name for name in ("dist", "build", "out") if (PROJECT_ROOT / name).is_dir()), PROJECT_ROOT)
    else:
        build_dir = PROJECT_ROOT

    process = subprocess.Popen(
        ["python3", "-m", "http.server", str(port), "--bind", "0.0.0.0", "--directory", str(build_dir)],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=server_log,
        stderr=subprocess.STDOUT,
    )
    return process, base_url, str(config.get("entrypoint", ""))


def render_playwright(request: dict[str, Any], config: dict[str, Any], env: dict[str, str]) -> None:
    from playwright.sync_api import sync_playwright

    duration = int(config.get("duration_seconds", request["duration_seconds"]))
    fps = int(config.get("fps", request["fps"]))
    width = int(config.get("width", request["width"]))
    height = int(config.get("height", request["height"]))
    if not (1 <= duration <= 900 and 1 <= fps <= 60 and 320 <= width <= 3840 and 240 <= height <= 2160):
        raise RuntimeError("render.config.json contains invalid duration, FPS or dimensions")
    total_frames = duration * fps

    process, base_url, entrypoint = start_web_project(config, env)
    try:
        wait_for_server(base_url)
        page_url = base_url
        if entrypoint:
            page_url = base_url.rstrip("/") + "/" + entrypoint.lstrip("/")
        elif (PROJECT_ROOT / "index.html").is_file() and process.args and "http.server" in str(process.args):
            page_url = base_url.rstrip("/") + "/index.html"

        event("Rendering frames", 10, f"Opening browser at {page_url}", engine="playwright")
        OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
        frames_dir = OUTPUT_ROOT / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        compute = request.get("compute", "cpu")
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage", "--enable-webgl", "--ignore-gpu-blocklist"]
        if compute == "gpu":
            launch_args += ["--enable-gpu", "--enable-gpu-rasterization", "--use-gl=angle", "--use-angle=gl"]
        else:
            launch_args += ["--use-gl=angle", "--use-angle=swiftshader"]

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=launch_args)
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=1,
                ignore_https_errors=True,
            )
            page = context.new_page()
            page.goto(page_url, wait_until="domcontentloaded", timeout=120_000)
            page.wait_for_timeout(int(config.get("initial_wait_ms", 1000)))
            page.evaluate(
                """() => {
                    for (const animation of document.getAnimations()) {
                      try { animation.pause(); animation.currentTime = 0; } catch (_) {}
                    }
                    window.__URC_RENDERING__ = true;
                }"""
            )

            report_every = max(1, total_frames // 50)
            for frame in range(total_frames):
                time_ms = (frame / fps) * 1000
                page.evaluate(
                    """async ({frame, fps, timeMs}) => {
                        const hook = window.__URC_RENDER_FRAME__ || window.renderFrame || window.setFrame;
                        if (typeof hook === 'function') {
                          await hook({frame, fps, timeMs, time: timeMs / 1000});
                        } else {
                          for (const animation of document.getAnimations()) {
                            try { animation.pause(); animation.currentTime = timeMs; } catch (_) {}
                          }
                        }
                        await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                    }""",
                    {"frame": frame, "fps": fps, "timeMs": time_ms},
                )
                frame_path = frames_dir / f"frame_{frame:06d}.png"
                page.screenshot(path=str(frame_path), type="png")
                if frame % report_every == 0 or frame == total_frames - 1:
                    pct = 10 + int((frame + 1) / total_frames * 72)
                    event("Rendering frames", pct, f"Captured frame {frame + 1:,} of {total_frames:,}", engine="playwright")
            browser.close()

        event("Encoding video", 84, "Encoding captured frames with FFmpeg", engine="playwright")
        audio_file = config.get("audio_file")
        ffmpeg = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-framerate", str(fps), "-i", str(frames_dir / "frame_%06d.png"),
        ]
        if audio_file:
            audio_path = (PROJECT_ROOT / str(audio_file)).resolve()
            if PROJECT_ROOT.resolve() not in audio_path.parents or not audio_path.is_file():
                raise RuntimeError("Configured audio_file must be an existing file inside the project")
            ffmpeg += ["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
        else:
            ffmpeg += ["-t", str(duration)]
        ffmpeg += [
            "-c:v", "libx264", "-preset", str(config.get("preset", "veryfast")),
            "-crf", str(config.get("crf", 20)), "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(OUTPUT_FILE),
        ]
        run(ffmpeg, cwd=PROJECT_ROOT, timeout=1800, env=env)
    finally:
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass


def render_remotion(request: dict[str, Any], config: dict[str, Any], env: dict[str, str]) -> None:
    remotion = config.get("remotion", {}) or {}
    entrypoint = str(remotion.get("entrypoint", config.get("entrypoint", "src/index.ts")))
    composition_id = str(remotion.get("composition_id", config.get("composition_id", ""))).strip()
    if not composition_id:
        raise RuntimeError(
            "Remotion needs a composition ID. Add remotion.composition_id to render.config.json; see the included README."
        )
    entry_file = (PROJECT_ROOT / entrypoint).resolve()
    if PROJECT_ROOT.resolve() not in entry_file.parents and entry_file != PROJECT_ROOT.resolve():
        raise RuntimeError("Remotion entrypoint must be inside the project directory")
    if not entry_file.exists():
        raise RuntimeError(f"Remotion entrypoint not found: {entrypoint}")

    output = OUTPUT_FILE
    command = [
        "npx", "--no-install", "remotion", "render", entrypoint, composition_id, str(output),
        f"--codec=h264",
        f"--fps={request['fps']}",
        f"--width={request['width']}",
        f"--height={request['height']}",
        f"--duration={int(request['duration_seconds']) * int(request['fps'])}",
        "--pixel-format=yuv420p",
        "--log=info",
        "--concurrency=4",
    ]
    if request.get("compute") == "gpu":
        command += ["--hardware-acceleration=if-possible", "--chrome-mode=chrome-for-testing"]
    else:
        command += ["--hardware-acceleration=disable"]

    event("Rendering Remotion composition", 12, f"Rendering Remotion composition '{composition_id}'", engine="remotion")
    # Run with streamed output so the orchestrator receives useful diagnostics.
    process = subprocess.Popen(command, cwd=PROJECT_ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    frame_pattern = re.compile(r"(?:Rendered|rendered)\s+(\d+)\s+(?:of|/)\s+(\d+)", re.IGNORECASE)
    if process.stdout:
        for line in process.stdout:
            print(line.rstrip(), flush=True)
            match = frame_pattern.search(line)
            if match and int(match.group(2)) > 0:
                progress = 12 + int(int(match.group(1)) / int(match.group(2)) * 72)
                event("Rendering Remotion composition", progress, f"Rendered frame {match.group(1)} of {match.group(2)}", engine="remotion")
    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(f"Remotion renderer exited with code {return_code}")
    if not OUTPUT_FILE.is_file():
        raise RuntimeError("Remotion completed without creating the expected MP4")


def render_ffmpeg(request: dict[str, Any], config: dict[str, Any], env: dict[str, str]) -> None:
    command = config.get("ffmpeg_command")
    script = PROJECT_ROOT / "render.sh"
    local_env = env.copy()
    local_env["URC_PROJECT_DIR"] = str(PROJECT_ROOT)
    local_env["URC_OUTPUT_PATH"] = str(OUTPUT_FILE)
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    if command:
        event("Running FFmpeg pipeline", 15, "Executing configured FFmpeg command", engine="ffmpeg")
        run(str(command), cwd=PROJECT_ROOT, timeout=3 * 60 * 60, env=local_env)
    elif script.is_file():
        event("Running FFmpeg pipeline", 15, "Executing render.sh", engine="ffmpeg")
        run(["bash", str(script)], cwd=PROJECT_ROOT, timeout=3 * 60 * 60, env=local_env)
    else:
        raise RuntimeError("FFmpeg project needs render.config.json with ffmpeg_command, or a render.sh script")

    if not OUTPUT_FILE.is_file():
        # Convenience fallback: accept a project-generated MP4 and normalize its path.
        candidates = [p for p in PROJECT_ROOT.rglob("*.mp4") if "node_modules" not in p.parts and ".git" not in p.parts]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            raise RuntimeError("FFmpeg command finished but no output was found. Write to $URC_OUTPUT_PATH.")
        shutil.copy2(candidates[0], OUTPUT_FILE)


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: runner.py /path/to/request.json", file=sys.stderr)
        return 2
    request = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    if request["source_type"] == "zip":
        event("Extracting project", 7, "Extracting uploaded ZIP into temporary sandbox storage")
        safe_extract_zip(Path("/tmp/source.zip"), PROJECT_ROOT)
    else:
        event("Cloning repository", 7, "Cloning public GitHub repository into temporary sandbox storage")
        clone_repo(request)

    config = load_project_config()
    resolve_project_root(config)
    engine = detect_engine(request, config)
    event("Installing dependencies", 9, "Preparing framework dependencies", engine=engine)
    env = install_project_dependencies()

    if engine == "playwright":
        render_playwright(request, config, env)
    elif engine == "remotion":
        render_remotion(request, config, env)
    elif engine == "ffmpeg":
        render_ffmpeg(request, config, env)
    else:
        raise RuntimeError(f"Unsupported rendering engine: {engine}")

    size = OUTPUT_FILE.stat().st_size if OUTPUT_FILE.exists() else 0
    if size <= 0:
        raise RuntimeError("The renderer produced an empty video")
    event("Render finished", 92, f"Render completed ({size / (1024 * 1024):.1f} MiB); transferring output", engine=engine, output_bytes=size)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.TimeoutExpired as exc:
        print(f"A rendering command timed out: {exc}", file=sys.stderr, flush=True)
        sys.exit(124)
    except Exception as exc:
        print(f"RENDER_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)

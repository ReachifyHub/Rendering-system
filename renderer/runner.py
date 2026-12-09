#!/usr/bin/env python3
"""Prepare an isolated project and invoke the single Remotion rendering pipeline."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

WORKSPACE = Path(os.environ.get("URC_WORKSPACE", "/workspace"))
PROJECT_ROOT = WORKSPACE / "project"
OUTPUT_ROOT = Path(os.environ.get("URC_TEMP_ROOT", "/tmp/urc"))
OUTPUT_FILE = Path(os.environ.get("URC_OUTPUT_FILE", str(OUTPUT_ROOT / "output.mp4")))
REQUEST_FILE = Path(os.environ.get("URC_REQUEST_FILE", "/tmp/urc-request.json"))
EVENT_PREFIX = "URC_EVENT:"
MAX_EXTRACTED_BYTES = 4 * 1024 * 1024 * 1024
MAX_ZIP_FILES = 50_000


def event(stage: str, progress: int, message: str, **extra: Any) -> None:
    payload = {"stage": stage, "progress": progress, "message": message, **extra}
    print(EVENT_PREFIX + json.dumps(payload, separators=(",", ":")), flush=True)


def run(command: list[str], *, cwd: Path, timeout: int = 1800, env: dict[str, str] | None = None) -> None:
    print("$ " + " ".join(command), flush=True)
    completed = subprocess.run(
        command,
        cwd=str(cwd),
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )
    if completed.stdout:
        for line in completed.stdout.splitlines()[-300:]:
            print(line, flush=True)
    if completed.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {completed.returncode}: {' '.join(command)}")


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
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise RuntimeError("ZIP contains a symbolic link; symlinks are not accepted")
            total_size += info.file_size
            if total_size > MAX_EXTRACTED_BYTES:
                raise RuntimeError("ZIP expands beyond the 4 GiB extraction limit")
        archive.extractall(destination)

    children = list(destination.iterdir())
    if len(children) == 1 and children[0].is_dir():
        nested = children[0]
        for child in list(nested.iterdir()):
            shutil.move(str(child), str(destination / child.name))
        nested.rmdir()


def clone_repo(request: dict[str, Any]) -> None:
    repo_url = request.get("repo_url") or ""
    if not repo_url.startswith("https://github.com/"):
        raise RuntimeError("Only public GitHub HTTPS repositories are supported")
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
        raise RuntimeError(f"render.config.json is invalid JSON: {exc}") from exc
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


def validate_remotion_project() -> None:
    package_path = PROJECT_ROOT / "package.json"
    if not package_path.is_file():
        raise RuntimeError(
            "This is not a Remotion project: package.json was not found. "
            "All projects submitted to Universal Render Cloud must be authored as Remotion compositions."
        )
    try:
        package = json.loads(package_path.read_text("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"package.json is invalid JSON: {exc}") from exc
    dependencies: dict[str, str] = {}
    dependencies.update(package.get("dependencies", {}) or {})
    dependencies.update(package.get("devDependencies", {}) or {})
    if "remotion" not in dependencies:
        raise RuntimeError(
            "This project does not declare the Remotion framework. Add remotion and the official "
            "@remotion/bundler and @remotion/renderer packages to package.json, then resubmit."
        )


def install_project_dependencies() -> dict[str, str]:
    validate_remotion_project()
    env = os.environ.copy()
    env.update({"CI": "1", "NPM_CONFIG_UPDATE_NOTIFIER": "false", "NPM_CONFIG_FUND": "false", "NPM_CONFIG_AUDIT": "false"})
    lock = PROJECT_ROOT / "package-lock.json"
    if lock.is_file():
        run(["npm", "ci", "--no-audit", "--no-fund"], cwd=PROJECT_ROOT, timeout=2400, env=env)
    else:
        run(["npm", "install", "--no-audit", "--no-fund"], cwd=PROJECT_ROOT, timeout=2400, env=env)

    check = subprocess.run(
        ["node", "-e", "for (const p of ['remotion','@remotion/bundler','@remotion/renderer']) require.resolve(p)"],
        cwd=str(PROJECT_ROOT),
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if check.returncode != 0:
        raise RuntimeError(
            "Remotion dependencies could not be resolved after npm install. "
            "Ensure remotion, @remotion/bundler and @remotion/renderer are installed, "
            "and keep all Remotion package versions aligned. " + (check.stdout or "")[-1500:]
        )
    return env


def render_remotion(request: dict[str, Any], config: dict[str, Any], env: dict[str, str]) -> None:
    remotion_config = config.get("remotion", {}) or {}
    if not isinstance(remotion_config, dict):
        raise RuntimeError("render.config.json 'remotion' value must be an object")

    entrypoint = str(remotion_config.get("entrypoint", config.get("entrypoint", "src/index.ts")))
    entry_file = (PROJECT_ROOT / entrypoint).resolve()
    if PROJECT_ROOT.resolve() not in entry_file.parents or not entry_file.is_file():
        raise RuntimeError(f"Remotion entrypoint must exist inside the project directory: {entrypoint}")

    input_props = remotion_config.get("input_props", {})
    if not isinstance(input_props, dict):
        raise RuntimeError("remotion.input_props must be a JSON object")

    node_request = {
        **request,
        "project_root": str(PROJECT_ROOT),
        "entrypoint": str(entry_file),
        "input_props": input_props,
        "composition_id": remotion_config.get("composition_id", config.get("composition_id")),
        "config_duration_seconds": remotion_config.get("duration_seconds", config.get("duration_seconds")),
        "duration_in_frames": remotion_config.get("duration_in_frames"),
        "concurrency": remotion_config.get("concurrency"),
        "gl_renderer": remotion_config.get("gl_renderer"),
        "temp_root": str(OUTPUT_ROOT),
    }
    REQUEST_FILE.write_text(json.dumps(node_request), "utf-8")
    helper = Path("/opt/urc/renderer/remotion-render.cjs")
    if not helper.is_file():
        raise RuntimeError(f"Remotion rendering helper is missing from the deployed Function image: {helper}")

    event("Bundling Remotion project", 8, "Preparing the Remotion composition")
    process = subprocess.Popen(
        ["node", str(helper), str(REQUEST_FILE), str(OUTPUT_FILE)],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert process.stdout is not None
    for line in process.stdout:
        line = line.rstrip("\n")
        if line:
            print(line, flush=True)
    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(f"Remotion renderer exited with code {return_code}")
    if not OUTPUT_FILE.is_file() or OUTPUT_FILE.stat().st_size <= 0:
        raise RuntimeError("Remotion completed without creating a non-empty MP4")


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: runner.py /path/to/request.json", file=sys.stderr)
        return 2

    request = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)

    if request["source_type"] == "zip":
        source_zip = Path(request.get("source_zip_path") or "")
        if not source_zip.is_file():
            raise RuntimeError(f"Uploaded project ZIP is missing from worker storage: {source_zip}")
        event("Extracting project", 5, "Extracting the uploaded ZIP into the worker's temporary workspace")
        safe_extract_zip(source_zip, PROJECT_ROOT)
    else:
        event("Cloning repository", 5, "Cloning the public GitHub repository into the worker's temporary workspace")
        clone_repo(request)

    config = load_project_config()
    resolve_project_root(config)
    event("Validating Remotion project", 7, "Checking the Remotion project structure")
    env = install_project_dependencies()
    render_remotion(request, config, env)

    size = OUTPUT_FILE.stat().st_size
    event(
        "Render finished",
        92,
        f"Remotion completed the video ({size / (1024 * 1024):.1f} MiB); preparing persistent storage",
        engine="remotion",
        output_bytes=size,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.TimeoutExpired as exc:
        print(f"RENDER_ERROR: Command timed out: {exc}", file=sys.stderr, flush=True)
        sys.exit(124)
    except Exception as exc:
        print(f"RENDER_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)

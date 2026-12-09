#!/usr/bin/env python3
"""Prepare and render one trusted Remotion project inside a Modal Function."""
from __future__ import annotations
import json, os, re, shutil, subprocess, sys, zipfile
from pathlib import Path, PurePosixPath
from typing import Any

REMOTION_VERSION = "4.0.540"
EVENT_PREFIX = "URC_EVENT:"

def event(stage: str, progress: int, message: str, **extra: Any) -> None:
    print(EVENT_PREFIX + json.dumps({"stage": stage, "progress": progress, "message": message, **extra}, separators=(",", ":")), flush=True)

def run(command: list[str], *, cwd: Path, timeout: int = 1800, env: dict[str, str] | None = None) -> None:
    print("$ " + " ".join(command), flush=True)
    proc = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line.rstrip(), flush=True)
    code = proc.wait(timeout=timeout)
    if code:
        raise RuntimeError(f"Command exited with code {code}: {' '.join(command)}")

def safe_extract(zip_path: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        infos = archive.infolist()
        if len(infos) > 50_000:
            raise RuntimeError("ZIP contains more than 50,000 files")
        expanded = 0
        for info in infos:
            p = PurePosixPath(info.filename)
            if p.is_absolute() or ".." in p.parts or "\\" in info.filename:
                raise RuntimeError("ZIP contains an unsafe path")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise RuntimeError("ZIP symbolic links are not accepted")
            expanded += info.file_size
            if expanded > 4 * 1024**3:
                raise RuntimeError("ZIP expands beyond the 4 GiB limit")
        archive.extractall(dest)
    children = list(dest.iterdir())
    if len(children) == 1 and children[0].is_dir():
        nested = children[0]
        for child in list(nested.iterdir()):
            shutil.move(str(child), dest / child.name)
        nested.rmdir()

def clone_repo(url: str, branch: str | None, dest: Path) -> None:
    if not url.startswith("https://github.com/") or "@" in url:
        raise RuntimeError("Only public GitHub HTTPS repositories are supported")
    cmd = ["git", "clone", "--depth", "1"]
    if branch:
        cmd += ["--branch", branch]
    cmd += [url, str(dest)]
    event("Cloning repository", 8, "Cloning public GitHub repository")
    run(cmd, cwd=dest.parent, timeout=900)

def read_config(root: Path) -> dict[str, Any]:
    path = root / "render.config.json"
    if not path.exists(): return {}
    obj = json.loads(path.read_text("utf-8"))
    if not isinstance(obj, dict): raise RuntimeError("render.config.json must be a JSON object")
    project_dir = obj.get("project_dir")
    if project_dir:
        rel = PurePosixPath(str(project_dir))
        if rel.is_absolute() or ".." in rel.parts: raise RuntimeError("project_dir must be a safe relative path")
        root = (root / str(rel)).resolve()
        if not root.is_dir(): raise RuntimeError(f"Configured project_dir does not exist: {project_dir}")
        obj["__project_root"] = str(root)
    return obj

def browser_path(mode: str) -> Path:
    base = Path("/opt/urc/remotion-runtime/node_modules/.remotion")
    patterns = ["chrome-headless-shell/**/chrome-headless-shell*", "chrome-headless-shell/**/chrome"] if mode == "headless-shell" else ["chrome-for-testing/**/chrome", "chrome-for-testing/**/chrome-linux64/chrome"]
    for pattern in patterns:
        for candidate in base.glob(pattern):
            if candidate.is_file() and os.access(candidate, os.X_OK): return candidate
    raise RuntimeError(f"Preinstalled Remotion browser missing for mode {mode}; rebuild the Modal image")

def main() -> int:
    if len(sys.argv) != 2: raise RuntimeError("Usage: runner.py request.json")
    req = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    workspace = Path(req["workspace"]).resolve(); project = workspace / "project"; output = Path(req["output"])
    workspace.mkdir(parents=True, exist_ok=True); output.parent.mkdir(parents=True, exist_ok=True)
    if req["source_type"] == "zip":
        event("Extracting project", 7, "Extracting uploaded ZIP")
        safe_extract(Path(req["source_zip"]), project)
    else:
        clone_repo(req["repo_url"], req.get("branch"), project)
    config = read_config(project)
    if config.get("__project_root"): project = Path(config["__project_root"])
    package = project / "package.json"
    if not package.is_file(): raise RuntimeError("Remotion project package.json was not found")
    data = json.loads(package.read_text("utf-8"))
    deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
    for name in ("remotion", "@remotion/bundler", "@remotion/renderer"):
        if name not in deps: raise RuntimeError(f"Remotion project must declare {name}")
    event("Installing dependencies", 10, "Installing project npm dependencies")
    env = os.environ.copy(); env["PYTHONUNBUFFERED"] = "1"
    if (project / "package-lock.json").exists(): run(["npm", "ci", "--no-audit", "--no-fund"], cwd=project, timeout=2400, env=env)
    else: run(["npm", "install", "--no-audit", "--no-fund"], cwd=project, timeout=2400, env=env)
    # Browser binaries are baked into the image. Enforce the matching Remotion
    # version so a project cannot silently trigger a runtime browser download.
    mode = "chrome-for-testing" if req.get("compute") == "gpu" else "headless-shell"
    executable = browser_path(mode)
    env["URC_CHROME_EXECUTABLE"] = str(executable)
    env["URC_REMOTION_VERSION"] = REMOTION_VERSION
    render_cfg = config.get("remotion") or {}
    entry = str(render_cfg.get("entrypoint", config.get("entrypoint", "src/index.ts")))
    entry_file = (project / entry).resolve()
    if project.resolve() not in entry_file.parents or not entry_file.is_file(): raise RuntimeError(f"Remotion entrypoint not found or outside project: {entry}")
    composition = str(render_cfg.get("composition_id", config.get("composition_id", ""))).strip()
    props = render_cfg.get("input_props", {})
    event("Preparing Chromium", 13, f"Using preinstalled {mode} browser", log=f"Browser executable: {executable}")
    event("Bundling Remotion project", 16, "Bundling project and discovering composition metadata")
    render_options = {
        "inputProps": props,
        "width": req.get("width") or render_cfg.get("width") or config.get("width"),
        "height": req.get("height") or render_cfg.get("height") or config.get("height"),
        "fps": req.get("fps") or render_cfg.get("fps") or config.get("fps"),
        "duration_seconds": req.get("duration_seconds") or render_cfg.get("duration_seconds") or config.get("duration_seconds"),
        "duration_in_frames": render_cfg.get("duration_in_frames") or config.get("duration_in_frames"),
    }
    command = ["node", "/opt/urc/renderer/remotion-render.cjs", str(project), entry, composition, str(output), json.dumps(render_options)]
    run(command, cwd=project, timeout=3600, env=env)
    if not output.is_file() or output.stat().st_size <= 0: raise RuntimeError("Remotion did not produce a non-empty MP4")
    event("Render finished", 93, f"Render completed ({output.stat().st_size / 1048576:.1f} MiB)", output_bytes=output.stat().st_size)
    return 0

if __name__ == "__main__":
    try: sys.exit(main())
    except Exception as exc:
        print(f"RENDER_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)

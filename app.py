"""
Repo -> MP4 render farm on Modal (L4 GPU).

Deploy:   modal deploy app.py
CLI test: modal run app.py --repo-url https://github.com/ReachifyHub/Video-render
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import modal

APP_NAME = "repo-video-renderer"
VOL_MOUNT = "/renders"
WARMUP = "/opt/warmup"
BROWSER_CACHE = "/opt/browser-cache"
MAX_PARALLEL_JOBS = 3
ACTIVE = {"queued", "cloning", "installing", "preparing", "rendering", "saving"}

app = modal.App(APP_NAME)
volume = modal.Volume.from_name("repo-render-outputs", create_if_missing=True)
jobs = modal.Dict.from_name("repo-render-jobs", create_if_missing=True)

# ---------------------------------------------------------------- image ----
render_image = (
    modal.Image.from_registry("node:22-bookworm-slim", add_python="3.12")
    .apt_install(
        "git", "ffmpeg", "ca-certificates", "curl", "procps",
        "fontconfig", "fonts-liberation", "fonts-noto-color-emoji",
        # Chrome Headless Shell shared libs (Remotion's Debian list)
        "libnss3", "libdbus-1-3", "libatk1.0-0", "libgbm-dev", "libasound2",
        "libxrandr2", "libxkbcommon-dev", "libxfixes3", "libxcomposite1",
        "libxdamage1", "libpango-1.0-0", "libcairo2", "libcups2",
        "libatk-bridge2.0-0", "libatspi2.0-0",
        # Headless GPU: EGL/GLVND dispatch (NVIDIA driver libs come from Modal)
        "libegl1", "libgl1", "libglvnd0", "libgles2", "libegl-mesa0",
        # Chrome for Testing (GPU mode) display-surface deps
        "libx11-6", "libxcb1", "libxext6", "libxi6", "libxtst6", "libxss1",
    )
    .env({"NVIDIA_DRIVER_CAPABILITIES": "all"})
    .pip_install("modal")
    # Bake the exact dependency tree of the target repo + warm npm cache
    .copy_local_file("warmup/package.json", f"{WARMUP}/package.json")
    .run_commands(
        f"cd {WARMUP} && npm install --no-audit --no-fund",
        # Bake BOTH browser flavors so no job ever downloads Chrome
        f"cd {WARMUP} && npx remotion browser ensure",
        f"cd {WARMUP} && npx remotion browser ensure --chrome-mode=chrome-for-testing",
        f"cp -r {WARMUP}/node_modules/.remotion {BROWSER_CACHE}",
    )
)

web_image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("modal", "fastapi[standard]")
)

# ------------------------------------------------------------- helpers ----
def parse_repo_url(url: str):
    m = re.match(
        r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)"
        r"(?:\.git)?(?:/tree/([A-Za-z0-9_./-]+))?/?$",
        url.strip(),
    )
    if not m:
        raise ValueError("Use a public GitHub URL like https://github.com/owner/repo")
    return m.group(1), m.group(2), m.group(3)


def find_entry(repo: Path, override: str | None) -> str:
    if override:
        return override
    cfg = repo / "remotion.config.ts"
    if cfg.exists():
        m = re.search(r"setEntryPoint\(\s*['\"]([^'\"]+)['\"]", cfg.read_text())
        if m:
            return m.group(1)
    for cand in ("src/remotion/index.ts", "src/index.ts", "src/index.tsx",
                 "remotion/index.ts", "index.ts"):
        if (repo / cand).exists():
            return cand
    raise RuntimeError("Could not find a Remotion entry point. Set one in Advanced.")


# ---------------------------------------------------------- GPU worker ----
@app.function(
    image=render_image,
    gpu="L4",
    cpu=8.0,
    memory=16384,
    timeout=60 * 60,
    scaledown_window=300,     # keep container warm 5 min for back-to-back jobs
    retries=0,
    volumes={VOL_MOUNT: volume},
)
def render_job(job_id: str, repo_url: str, opts: dict) -> dict:
    work = Path(f"/tmp/jobs/{job_id}")
    repo = work / "repo"
    log_lines: list[str] = []

    def log(msg: str):
        log_lines.append(msg)
        del log_lines[:-500]

    def patch(**kw):
        rec = jobs.get(job_id, {})
        rec.update(kw)
        rec["log_tail"] = "\n".join(log_lines[-60:])
        jobs[job_id] = rec
        return rec

    env = {**os.environ, "CI": "1",
           "NVIDIA_DRIVER_CAPABILITIES": "all",
           "NODE_OPTIONS": "--max-old-space-size=12288"}

    def run(cmd, cwd=repo, timeout=1200):
        cmd = [str(c) for c in cmd]
        log("$ " + " ".join(cmd))
        p = subprocess.run(cmd, cwd=str(cwd), env=env,
                           capture_output=True, text=True, timeout=timeout)
        tail = (p.stdout + p.stderr)[-3000:]
        if tail.strip():
            log(tail)
        if p.returncode != 0:
            raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(cmd)}\n{tail}")
        return p.stdout

    try:
        work.mkdir(parents=True, exist_ok=True)

        # 1) Clone -------------------------------------------------------
        patch(status="cloning", stage="Cloning repository")
        owner, name, branch = parse_repo_url(repo_url)
        clone = ["git", "clone", "--depth", "1", "--single-branch"]
        if branch:
            clone += ["--branch", branch]
        clone += [f"https://github.com/{owner}/{name}.git", str(repo)]
        run(clone, cwd=work, timeout=300)
        if not (repo / "package.json").exists():
            raise RuntimeError("No package.json at repo root — not a Node project.")

        # 2) Dependencies: baked fast-path or warm-cache install ---------
        patch(status="installing", stage="Installing dependencies")
        pkg = json.loads((repo / "package.json").read_text())
        warm = json.loads(Path(WARMUP, "package.json").read_text())
        if pkg == warm:
            run(["cp", "-al", f"{WARMUP}/node_modules", str(repo / "node_modules")])
            log("Exact dependency match -> hard-linked baked node_modules (no install).")
        else:
            cmd = ["npm", "install", "--prefer-offline", "--no-audit", "--no-fund"]
            if opts.get("ignore_scripts"):
                cmd.append("--ignore-scripts")
            run(cmd)

        # 3) Baked browsers + entry/composition discovery ----------------
        patch(status="preparing", stage="Preparing browser & composition")
        run(["bash", "-lc",
             f"mkdir -p node_modules/.remotion && cp -rn {BROWSER_CACHE}/. node_modules/.remotion/"])
        entry = find_entry(repo, opts.get("entry"))
        gl = opts.get("gl") or "angle-egl"
        comp = (opts.get("composition") or "").strip()
        if not comp:
            out = run(["npx", "--no-install", "remotion", "compositions", entry,
                       "--quiet", f"--gl={gl}"], timeout=600)
            ids = [t for t in out.split() if re.fullmatch(r"[A-Za-z0-9_-]+", t)]
            if not ids:
                raise RuntimeError("No compositions found. Set a composition ID in Advanced.")
            comp = ids[0]
            log(f"Auto-detected composition: {comp}")

        # 4) Render (GPU first, software fallback) ------------------------
        patch(status="rendering", stage="Rendering frames", pct=0)
        out_mp4 = work / "out.mp4"
        attempts = ([(gl, "chrome-for-testing"), ("swangle", None)]
                    if gl == "angle-egl" else [(gl, None)])
        backend_used = attempts[0][0]
        for i, (backend, chrome_mode) in enumerate(attempts):
            backend_used = backend
            cmd = ["npx", "--no-install", "remotion", "render", entry, comp, str(out_mp4),
                   f"--gl={backend}",
                   f"--concurrency={int(opts.get('concurrency') or 4)}",
                   f"--crf={int(opts.get('crf') or 16)}",
                   "--codec=h264", "--pixel-format=yuv420p",
                   "--timeout=120000", "--log=info"]
            if chrome_mode:
                cmd.append(f"--chrome-mode={chrome_mode}")
            log("$ " + " ".join(cmd))
            proc = subprocess.Popen(cmd, cwd=str(repo), env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True)
            pending, last_push = "", 0.0
            rendered, encoded = (0, 0), (0, 0)
            while True:
                chunk = proc.stdout.read(1024)
                if not chunk:
                    break
                pending += chunk
                *segments, pending = re.split(r"[\r\n]", pending)
                for seg in segments:
                    seg = seg.strip()
                    if seg:
                        log(seg)
                    m = re.search(r"Rendered\s+(\d+)\s*/\s*(\d+)", seg)
                    if m:
                        rendered = (int(m.group(1)), int(m.group(2)))
                    m = re.search(r"Encoded\s+(\d+)\s*/\s*(\d+)", seg)
                    if m:
                        encoded = (int(m.group(1)), int(m.group(2)))
                if time.time() - last_push > 2:
                    last_push = time.time()
                    pct = int(92 * rendered[0] / rendered[1]) if rendered[1] else 0
                    if encoded[1]:
                        pct = 92 + int(7 * encoded[0] / encoded[1])
                    patch(status="rendering", stage=f"Rendering ({backend})", pct=pct,
                          frames_done=rendered[0], frames_total=rendered[1], gl=backend)
            rc = proc.wait()
            if rc == 0 and out_mp4.exists():
                break
            log(f"Render attempt with gl={backend} failed (exit {rc}).")
            if i == 0:
                log("Retrying with software rendering (swangle)...")
                patch(stage="Retrying with software GL", pct=0)
        else:
            raise RuntimeError("Render failed on all GL backends. See log below.")

        # 5) Persist to Volume -------------------------------------------
        patch(status="saving", stage="Saving video", pct=99)
        vid_dir = Path(VOL_MOUNT) / "videos"
        meta_dir = Path(VOL_MOUNT) / "meta"
        vid_dir.mkdir(parents=True, exist_ok=True)
        meta_dir.mkdir(parents=True, exist_ok=True)
        dest = vid_dir / f"{job_id}.mp4"
        shutil.copyfile(out_mp4, dest)
        volume.commit()
        rec = patch(status="done", stage="Done", pct=100, gl=backend_used,
                    size_bytes=dest.stat().st_size, finished_at=time.time(),
                    file=f"{job_id}.mp4")
        (meta_dir / f"{job_id}.json").write_text(json.dumps(rec))
        volume.commit()
        return rec

    except Exception as e:
        patch(status="error", stage="Failed", error=str(e)[-4000:])
        raise
    finally:
        # 6) Repo + temp frames always deleted; only the MP4 survives
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------ web app ----
FRONTEND_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repo to MP4 - L4 Render Farm</title>
<style>
:root{color-scheme:dark}body{margin:0;font-family:system-ui,sans-serif;background:#0b0d13;color:#e5e7eb}
header{padding:18px 24px;border-bottom:1px solid #ffffff18}h1{margin:0;font-size:18px}
h1 span{color:#f59e0b;font-weight:400;font-size:13px;margin-left:8px}
main{max-width:860px;margin:0 auto;padding:20px}
.submit{background:#121621;border:1px solid #ffffff18;border-radius:10px;padding:16px;margin-bottom:20px}
input,select{background:#0b0d13;border:1px solid #ffffff22;color:#e5e7eb;border-radius:6px;padding:9px 10px;font-size:14px}
#repo{width:100%;box-sizing:border-box;margin-bottom:10px}
button,.btn{background:#f59e0b;color:#0b0d13;border:0;border-radius:6px;padding:9px 16px;font-weight:600;cursor:pointer;font-size:14px;text-decoration:none;display:inline-block}
button:disabled{opacity:.5}details{margin:10px 0;font-size:13px;color:#9ca3af}
.adv{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}.adv label{display:flex;flex-direction:column;gap:4px;font-size:12px}
.adv input{width:130px}#msg{margin-top:8px;font-size:13px;color:#f59e0b;min-height:16px}
.card{background:#121621;border:1px solid #ffffff18;border-radius:10px;padding:14px 16px;margin-bottom:14px}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:13px;color:#9ca3af;margin-top:8px}
.top{margin-top:0}.top strong{color:#fff;font-size:14px}
.url{font-size:12px;color:#6b7280;margin-top:2px;word-break:break-all}
.status{font-size:11px;text-transform:uppercase;letter-spacing:.5px;padding:3px 8px;border-radius:20px;background:#ffffff12}
.status.done{background:#10b98133;color:#34d399}.status.error{background:#ef444433;color:#f87171}
.status.rendering{background:#f59e0b33;color:#fbbf24}
.del{background:none;color:#6b7280;padding:2px 6px;font-size:14px}
.bar{height:8px;background:#ffffff14;border-radius:6px;overflow:hidden;margin-top:10px}
.bar div{height:100%;background:linear-gradient(90deg,#f59e0b,#fbbf24);transition:width .5s}
video{width:100%;max-height:480px;border-radius:8px;margin-top:10px;background:#000}
pre{white-space:pre-wrap;font-size:11px;background:#0b0d13;padding:10px;border-radius:6px;max-height:260px;overflow:auto}
</style></head><body>
<header><h1>Repo &rarr; MP4 <span>Modal L4 render farm</span></h1></header>
<main>
<div class="submit">
  <input id="repo" placeholder="https://github.com/owner/repo (e.g. ReachifyHub/Video-render)">
  <button id="go">Render video</button>
  <details><summary>Advanced options</summary><div class="adv">
    <label>Entry point<input id="entry" placeholder="auto-detect"></label>
    <label>Composition ID<input id="comp" placeholder="auto-detect"></label>
    <label>Concurrency<input id="conc" type="number" value="4" min="1" max="16"></label>
    <label>CRF<input id="crf" type="number" value="16" min="0" max="51"></label>
    <label>GL backend<select id="gl"><option value="angle-egl">angle-egl (GPU)</option><option value="swangle">swangle (CPU)</option></select></label>
    <label style="justify-content:flex-end"><span><input id="noscripts" type="checkbox" style="width:auto"> --ignore-scripts (safer)</span></label>
  </div></details>
  <div id="msg"></div>
</div>
<div id="jobs"></div>
</main>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ACTIVE=new Set(["queued","cloning","installing","preparing","rendering","saving"]);
const sigs={};
function card(j){
  let body="";
  if(j.status==="done"){
    body=`<video controls preload="metadata" src="/videos/${j.id}.mp4"></video>
    <div class="row"><a class="btn" href="/videos/${j.id}.mp4?download=1" download>Download MP4</a>
    <span>${((j.size_bytes||0)/1048576).toFixed(1)} MB &middot; ${esc(j.gl||"")}</span></div>`;
  }else if(j.status==="error"){
    body=`<details open><summary>Error log</summary><pre>${esc(j.error||"")}\\n\\n${esc(j.log_tail||"")}</pre></details>`;
  }else{
    body=`<div class="bar"><div style="width:${j.pct||0}%"></div></div>
    <div class="row"><span>${esc(j.stage||j.status)}</span><span>${j.frames_done||0}/${j.frames_total||"?"} frames &middot; ${j.pct||0}%</span></div>`;
  }
  return `<div class="row top"><strong>${esc(j.repo||"")}</strong>
  <span class="status ${j.status}">${j.status}</span>
  <button class="del" onclick="del('${j.id}')" title="Delete">&#10005;</button></div>
  <div class="url">${esc(j.repo_url||"")}</div>${body}`;
}
async function refresh(){
  let list; try{list=await (await fetch('/api/jobs')).json();}catch{return;}
  const seen=new Set();
  for(const j of list){
    seen.add(j.id);
    const sig=j.status+":"+(j.pct||0)+":"+(j.stage||"");
    if(sigs[j.id]===sig)continue;   // don't touch unchanged cards (keeps video playing)
    sigs[j.id]=sig;
    let el=document.getElementById('job-'+j.id);
    if(!el){el=document.createElement('div');el.id='job-'+j.id;el.className='card';$('#jobs').prepend(el);}
    el.innerHTML=card(j);
  }
  for(const id of Object.keys(sigs))if(!seen.has(id)){document.getElementById('job-'+id)?.remove();delete sigs[id];}
}
async function del(id){if(!confirm("Delete this video permanently?"))return;
  await fetch('/api/jobs/'+id,{method:'DELETE'});delete sigs[id];refresh();}
$('#go').onclick=async()=>{
  const payload={repo_url:$('#repo').value.trim(),entry:$('#entry').value.trim(),
    composition:$('#comp').value.trim(),concurrency:+$('#conc').value||4,
    crf:+$('#crf').value||16,gl:$('#gl').value,ignore_scripts:$('#noscripts').checked};
  $('#go').disabled=true;
  const r=await fetch('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const j=await r.json();
  $('#msg').textContent=r.ok?("Queued job "+j.job_id):(j.detail||"Failed to queue job");
  $('#go').disabled=false;refresh();
};
refresh();setInterval(refresh,2000);
</script></body></html>"""


@app.function(image=web_image, volumes={VOL_MOUNT: volume},
              timeout=3600, scaledown_window=300)
@modal.concurrent(max_inputs=64)
@modal.asgi_app()
def web():
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import HTMLResponse, StreamingResponse

    api = FastAPI()

    @api.get("/")
    def index():
        return HTMLResponse(FRONTEND_HTML)

    @api.post("/api/jobs")
    async def create_job(request: Request):
        body = await request.json()
        url = (body.get("repo_url") or "").strip()
        try:
            owner, name, _ = parse_repo_url(url)
        except ValueError as e:
            raise HTTPException(400, str(e))
        index = jobs.get("__index__", [])
        active = sum(1 for j in index if (jobs.get(j) or {}).get("status") in ACTIVE)
        if active >= MAX_PARALLEL_JOBS:
            raise HTTPException(429, "Too many active jobs — wait for one to finish.")
        jid = uuid.uuid4().hex[:12]
        opts = {k: body.get(k) for k in
                ("entry", "composition", "concurrency", "crf", "gl", "ignore_scripts")}
        jobs[jid] = {"status": "queued", "stage": "Queued", "pct": 0,
                     "repo": f"{owner}/{name}", "repo_url": url,
                     "created_at": time.time(), "opts": opts}
        jobs["__index__"] = index + [jid]
        render_job.spawn(jid, url, opts)
        return {"job_id": jid}

    @api.get("/api/jobs")
    def list_jobs():
        volume.reload()
        out = []
        for jid in reversed(jobs.get("__index__", [])[-100:]):
            rec = jobs.get(jid)
            if rec is None:
                p = Path(VOL_MOUNT) / "meta" / f"{jid}.json"
                if p.exists():
                    rec = json.loads(p.read_text())
            if rec:
                out.append({**rec, "id": jid})
        return out

    @api.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str):
        if not re.fullmatch(r"[0-9a-f]{12}", job_id):
            raise HTTPException(404)
        volume.reload()
        for p in (Path(VOL_MOUNT) / "videos" / f"{job_id}.mp4",
                  Path(VOL_MOUNT) / "meta" / f"{job_id}.json"):
            p.unlink(missing_ok=True)
        volume.commit()
        jobs.pop(job_id, None)
        jobs["__index__"] = [i for i in jobs.get("__index__", []) if i != job_id]
        return {"ok": True}

    def iter_range(path: Path, start: int, end: int, chunk=1024 * 1024):
    if(sigs[j.id]===sig)continue;   // don't touch unchanged cards (keeps video playing)
        active = sum(1 for j in index if (jobs.get(j) or {}).get("status") in ACTIVE)
            raise HTTPException(404, "Video not found")
                if p.exists():
        out = []
                if not data:
    <span>${((j.size_bytes||0)/1048576).toFixed(1)} MB &middot; ${esc(j.gl||"")}</span></div>`;
    api = FastAPI()
        try:
            raise HTTPException(404)
    from fastapi.responses import HTMLResponse, StreamingResponse
                ("entry", "composition", "concurrency", "crf", "gl", "ignore_scripts")}
    def delete_job(job_id: str):
<script>
  const seen=new Set();
        body = await request.json()

    def index():
        with open(path, "rb") as f:
    sigs[j.id]=sig;
        size = path.stat().st_size
                    rec = json.loads(p.read_text())
        for jid in reversed(jobs.get("__index__", [])[-100:]):
                    break
            owner, name, _ = parse_repo_url(url)
        volume.reload()
        jobs[jid] = {"status": "queued", "stage": "Queued", "pct": 0,
        if not re.fullmatch(r"[0-9a-f]{12}", job_id):
  for(const j of list){
    @api.get("/api/jobs")
        return HTMLResponse(FRONTEND_HTML)
            f.seek(start)
    let el=document.getElementById('job-'+j.id);
        disp = "attachment" if download else "inline"
            if rec:
            rec = jobs.get(jid)
                remaining -= len(data)
        except ValueError as e:
                     "repo": f"{owner}/{name}", "repo_url": url,
            raise HTTPException(404)
    seen.add(j.id);

            remaining = end - start + 1
    if(!el){el=document.createElement('div');el.id='job-'+j.id;el.className='card';$('#jobs').prepend(el);}
        headers = {"Accept-Ranges": "bytes",
                out.append({**rec, "id": jid})
            if rec is None:
                yield data
            raise HTTPException(400, str(e))
        volume.reload()
            while remaining > 0:
    el.innerHTML=card(j);
                   "Content-Disposition": f'{disp}; filename="{job_id}.mp4"'}
        return out

  }
        rng = request.headers.get("range")
  for(const id of Object.keys(sigs))if(!seen.has(id)){document.getElementById('job-'+id)?.remove();delete sigs[id];}
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            start = int(m.group(1)) if m and m.group(1) else 0
            end = int(m.group(2)) if m and m.group(2) else size - 1
            end = min(end, size - 1)
            if start > end:
                raise HTTPException(416)
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            headers["Content-Length"] = str(end - start + 1)
            return StreamingResponse(iter_range(path, start, end), status_code=206,
                                     media_type="video/mp4", headers=headers)
        headers["Content-Length"] = str(size)
        return StreamingResponse(iter_range(path, 0, size - 1),
                                 media_type="video/mp4", headers=headers)

    return api


# --------------------------------------------------------- CLI testing ----
@app.local_entrypoint()
def main(repo_url: str = "https://github.com/ReachifyHub/Video-render",
         composition: str = "", concurrency: int = 4):
    jid = uuid.uuid4().hex[:12]
    jobs[jid] = {"status": "queued", "stage": "Queued", "pct": 0,
                 "repo_url": repo_url, "created_at": time.time()}
    jobs["__index__"] = jobs.get("__index__", []) + [jid]
    render_job.spawn(jid, repo_url,
                     {"composition": composition, "concurrency": concurrency})
    print(f"Job {jid} spawned. Watching progress...")
    while True:
        rec = jobs.get(jid, {})
        print(f"  {rec.get('status'):<10} {rec.get('pct', 0):>3}%  {rec.get('stage', '')}")
        if rec.get("status") in ("done", "error"):
            break
        time.sleep(5)
    if rec.get("status") == "done":
        print(f"Saved to Volume 'repo-render-outputs' at videos/{jid}.mp4")
        print(f"Download: modal volume get repo-render-outputs videos/{jid}.mp4 .")
    else:
        print(rec.get("error", "failed"))

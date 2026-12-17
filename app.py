"""YouTube / SOOP VOD 다운로더 (구간 자르기 지원)

실행:  python app.py   ->  http://localhost:5000
필요:  pip install -r requirements.txt  /  ffmpeg 설치 (PATH에 있어야 함)
"""
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.utils import download_range_func
from flask import Flask, abort, jsonify, render_template_string, request, send_file
import os
import subprocess

print("DENO EXISTS:", os.path.exists("/opt/render/.deno/bin/deno"))

try:
    print("DENO VERSION:", subprocess.check_output(
        ["/opt/render/.deno/bin/deno", "--version"],
        text=True
    ))
except Exception as e:
    print("DENO ERROR:", e)
app = Flask(__name__)

DOWNLOAD_DIR = Path(__file__).parent / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

# 허용 도메인 (아무 URL이나 서버가 열지 않도록 제한)
ALLOWED_HOSTS = (
    "youtube.com", "youtu.be",
    "sooplive.co.kr", "sooplive.com", "afreecatv.com",
)
FILE_TTL_SECONDS = 60 * 60  # 1시간 뒤 자동 삭제

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


# ---------- 유틸 ----------
def host_allowed(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    h = u.hostname.lower()
    return any(h == d or h.endswith("." + d) for d in ALLOWED_HOSTS)


def parse_time(text: str):
    """'83', '1:23', '01:02:03' -> 초(float). 빈 문자열은 None."""
    text = (text or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?(:\d{1,2}(\.\d+)?){0,2}", text):
        raise ValueError(f"시간 형식이 올바르지 않습니다: {text}")
    seconds = 0.0
    for part in text.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def format_selector(quality: str) -> str:
    if quality == "audio":
        return "bestaudio/best"
    if quality == "best":
        return "bv*+ba/b"
    h = int(quality)
    return f"bv*[height<={h}]+ba/b[height<={h}]/b"


def set_job(job_id, **kw):
    with jobs_lock:
        jobs[job_id].update(kw)


# ---------- 다운로드 작업 ----------
def run_job(job_id, url, quality, start, end):
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(exist_ok=True)

    def hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                set_job(job_id, progress=round(d["downloaded_bytes"] / total * 100, 1),
                        message="다운로드 중")
        elif d["status"] == "finished":
            set_job(job_id, progress=99, message="변환 중")

    try:
        set_job(job_id, status="running", message="영상 정보 확인 중")
     
        with yt_dlp.YoutubeDL({
            "quiet": True,
            "noplaylist": True,
            "js_runtimes": {"deno": {"path": "/opt/render/.deno/bin/deno"}},
            "remote_components": ["ejs:github"],
        }) as ydl:
            info = ydl.extract_info(url, download=False)

        duration = info.get("duration")

        opts = {
            "outtmpl": str(job_dir / "%(title).80B.%(ext)s"),
            "format": format_selector(quality),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "progress_hooks": [hook],
            "js_runtimes": {"deno": {"path": "/opt/render/.deno/bin/deno"}},
            "remote_components": ["ejs:github"],
        }
        if quality == "audio":
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        if start is not None or end is not None:
            s = start or 0
            e = end if end is not None else (duration or float("inf"))
            if duration and s >= duration:
                raise ValueError("시작 시간이 영상 길이보다 깁니다.")
            if e <= s:
                raise ValueError("종료 시간은 시작 시간보다 커야 합니다.")
            if duration:
                e = min(e, duration)
            opts["download_ranges"] = download_range_func(None, [(s, e)])
            opts["force_keyframes_at_cuts"] = True  # 정확한 컷 (재인코딩)
            set_job(job_id, message="구간 추출 중 (시간이 걸릴 수 있어요)")

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])

        files = [p for p in job_dir.iterdir() if p.is_file()]
        if not files:
            raise RuntimeError("파일이 생성되지 않았습니다.")
        out = max(files, key=lambda p: p.stat().st_size)
        set_job(job_id, status="done", progress=100, message="완료", filename=out.name)
    except Exception as exc:  # noqa: BLE001
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))  # ANSI 색상 제거
        set_job(job_id, status="error", message=msg[:300])


def cleanup_loop():
    while True:
        time.sleep(300)
        now = time.time()
        for d in DOWNLOAD_DIR.iterdir():
            try:
                if d.is_dir() and now - d.stat().st_mtime > FILE_TTL_SECONDS:
                    shutil.rmtree(d, ignore_errors=True)
                    with jobs_lock:
                        jobs.pop(d.name, None)
            except OSError:
                pass


# ---------- 라우트 ----------
@app.get("/")
def index():
    return render_template_string(PAGE)


@app.post("/api/info")
def api_info():
    url = (request.json or {}).get("url", "").strip()
    if not host_allowed(url):
        return jsonify(error="지원하지 않는 주소입니다. (YouTube / SOOP만 가능)"), 400
    try:
        with yt_dlp.YoutubeDL({
            "quiet": True,
            "noplaylist": True,
            "js_runtimes": {"deno": {"path": "/opt/render/.deno/bin/deno"}},
            "remote_components": ["ejs:github"],
        }) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=re.sub(r"\x1b\[[0-9;]*m", "", str(exc))[:300]), 400
    return jsonify(title=info.get("title"), duration=info.get("duration"),
                   thumbnail=info.get("thumbnail"), uploader=info.get("uploader"))


@app.post("/api/download")
def api_download():
    data = request.json or {}
    url = data.get("url", "").strip()
    quality = str(data.get("quality", "720"))
    if not host_allowed(url):
        return jsonify(error="지원하지 않는 주소입니다."), 400
    if quality not in {"best", "1080", "720", "480", "360", "audio"}:
        return jsonify(error="화질 값이 올바르지 않습니다."), 400
    start = end = None
    if data.get("mode") == "clip":
        try:
            start, end = parse_time(data.get("start")), parse_time(data.get("end"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if start is None and end is None:
            return jsonify(error="시작 또는 종료 시간을 입력하세요."), 400

    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"status": "queued", "progress": 0, "message": "대기 중"}
    threading.Thread(target=run_job, args=(job_id, url, quality, start, end),
                     daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/status/<job_id>")
def api_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        abort(404)
    return jsonify(job)


@app.get("/api/file/<job_id>")
def api_file(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        abort(404)
    path = DOWNLOAD_DIR / job_id / job["filename"]
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=job["filename"])


# ---------- 화면 ----------
PAGE = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>영상 다운로더</title>
<style>
  :root { --bg:#0f1115; --card:#181b22; --line:#2a2f3a; --fg:#e8eaf0; --sub:#9aa3b2; --accent:#4f8cff; --err:#ff6b6b; --ok:#4cd694; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--fg); font:16px/1.5 -apple-system,"Malgun Gothic","Apple SD Gothic Neo",sans-serif; }
  .wrap { max-width:640px; margin:0 auto; padding:32px 16px 64px; }
  h1 { font-size:24px; margin:0 0 4px; }
  p.sub { color:var(--sub); margin:0 0 24px; font-size:14px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:20px; margin-bottom:16px; }
  label { display:block; font-size:13px; color:var(--sub); margin-bottom:6px; }
  input[type=text], select { width:100%; padding:11px 12px; background:#0f1115; color:var(--fg); border:1px solid var(--line); border-radius:8px; font-size:15px; }
  input:focus, select:focus { outline:2px solid var(--accent); border-color:transparent; }
  .row { display:flex; gap:12px; }
  .row > div { flex:1; }
  .modes { display:flex; gap:8px; margin-bottom:14px; }
  .modes label { flex:1; margin:0; padding:10px; text-align:center; border:1px solid var(--line); border-radius:8px; cursor:pointer; color:var(--fg); font-size:14px; }
  .modes input { display:none; }
  .modes input:checked + span { color:var(--accent); font-weight:600; }
  .modes label:has(input:checked) { border-color:var(--accent); background:#4f8cff14; }
  button { width:100%; padding:13px; border:0; border-radius:10px; background:var(--accent); color:#fff; font-size:16px; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.5; cursor:default; }
  button.ghost { background:transparent; border:1px solid var(--line); color:var(--fg); }
  .meta { display:flex; gap:12px; align-items:center; }
  .meta img { width:120px; border-radius:8px; }
  .meta .t { font-weight:600; }
  .meta .d { color:var(--sub); font-size:13px; }
  .bar { height:8px; background:#0f1115; border-radius:99px; overflow:hidden; margin:10px 0 6px; }
  .bar > i { display:block; height:100%; width:0; background:var(--accent); transition:width .3s; }
  .msg { font-size:14px; color:var(--sub); }
  .msg.err { color:var(--err); } .msg.ok { color:var(--ok); }
  .hint { font-size:12px; color:var(--sub); margin-top:6px; }
  .hidden { display:none; }
  .notice { font-size:12px; color:var(--sub); line-height:1.6; }
  a.dl { display:block; text-align:center; text-decoration:none; padding:13px; border-radius:10px; background:var(--ok); color:#06210f; font-weight:700; margin-top:12px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>영상 다운로더</h1>
  <p class="sub">YouTube · SOOP 다시보기 — 전체 또는 원하는 구간만 저장</p>

  <div class="card">
    <label for="url">영상 주소</label>
    <div class="row">
      <div style="flex:4"><input id="url" type="text" placeholder="https://www.youtube.com/watch?v=... / https://vod.sooplive.co.kr/player/..."></div>
      <div style="flex:1;min-width:84px"><button id="btnInfo" class="ghost" style="padding:11px">확인</button></div>
    </div>
    <div id="info" class="meta hidden" style="margin-top:14px"></div>
    <div id="infoErr" class="msg err"></div>
  </div>

  <div class="card">
    <div class="modes">
      <label><input type="radio" name="mode" value="full" checked><span>전체 다운로드</span></label>
      <label><input type="radio" name="mode" value="clip"><span>구간 다운로드</span></label>
    </div>

    <div id="clipBox" class="hidden" style="margin-bottom:14px">
      <div class="row">
        <div><label for="start">시작 (분:초)</label><input id="start" type="text" placeholder="예) 1:30"></div>
        <div><label for="end">종료 (분:초)</label><input id="end" type="text" placeholder="예) 5:45"></div>
      </div>
      <div class="hint">형식: 90 / 1:30 / 1:02:30 (시:분:초). 시작만 넣으면 끝까지, 종료만 넣으면 처음부터 잘라냅니다.</div>
    </div>

    <label for="quality">화질</label>
    <select id="quality">
      <option value="best">최고화질</option>
      <option value="1080">1080p</option>
      <option value="720" selected>720p</option>
      <option value="480">480p</option>
      <option value="360">360p</option>
      <option value="audio">음성만 (MP3)</option>
    </select>
    <div style="height:16px"></div>
    <button id="btnGo">다운로드 시작</button>

    <div id="prog" class="hidden">
      <div class="bar"><i id="barFill"></i></div>
      <div id="status" class="msg"></div>
      <a id="dlLink" class="dl hidden">파일 저장</a>
    </div>
  </div>

  <div class="notice">본인이 올린 영상이거나 저작권자의 허락을 받은 영상, 다운로드가 허용된 영상에만 사용하세요.
  유료·구독자 전용 영상의 제한을 우회하는 기능은 없으며, 저작물 이용에 대한 책임은 사용자에게 있습니다.
  변환된 파일은 1시간 후 서버에서 삭제됩니다.</div>
</div>

<script>
const $ = id => document.getElementById(id);
const fmt = s => { if(!s) return ""; s=Math.floor(s); const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60;
  return (h?h+":"+String(m).padStart(2,"0"):m)+":"+String(x).padStart(2,"0"); };
let timer = null;

document.querySelectorAll("input[name=mode]").forEach(r => r.onchange = () =>
  $("clipBox").classList.toggle("hidden", document.querySelector("input[name=mode]:checked").value !== "clip"));

$("btnInfo").onclick = async () => {
  $("infoErr").textContent = ""; $("info").classList.add("hidden");
  $("btnInfo").disabled = true; $("btnInfo").textContent = "...";
  try {
    const r = await fetch("/api/info", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({url:$("url").value})});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error);
    $("info").innerHTML = (d.thumbnail ? `<img src="${d.thumbnail}">` : "") +
      `<div><div class="t"></div><div class="d"></div></div>`;
    $("info").querySelector(".t").textContent = d.title || "";
    $("info").querySelector(".d").textContent = [d.uploader, d.duration ? "길이 " + fmt(d.duration) : ""].filter(Boolean).join(" · ");
    $("info").classList.remove("hidden");
  } catch (e) { $("infoErr").textContent = e.message; }
  $("btnInfo").disabled = false; $("btnInfo").textContent = "확인";
};

$("btnGo").onclick = async () => {
  clearInterval(timer);
  $("dlLink").classList.add("hidden");
  $("prog").classList.remove("hidden");
  $("status").className = "msg"; $("status").textContent = "요청 중...";
  $("barFill").style.width = "0";
  $("btnGo").disabled = true;
  const mode = document.querySelector("input[name=mode]:checked").value;
  try {
    const r = await fetch("/api/download", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({url:$("url").value, quality:$("quality").value, mode, start:$("start").value, end:$("end").value})});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error);
    timer = setInterval(() => poll(d.job_id), 1000);
  } catch (e) { fail(e.message); }
};

async function poll(id) {
  const j = await (await fetch("/api/status/" + id)).json();
  $("barFill").style.width = (j.progress || 0) + "%";
  $("status").textContent = j.message + (j.progress ? ` (${Math.round(j.progress)}%)` : "");
  if (j.status === "done") {
    clearInterval(timer); $("btnGo").disabled = false;
    $("status").className = "msg ok"; $("status").textContent = "완료! 아래 버튼으로 저장하세요.";
    $("dlLink").href = "/api/file/" + id; $("dlLink").classList.remove("hidden");
  } else if (j.status === "error") { fail(j.message); }
}
function fail(m) { clearInterval(timer); $("btnGo").disabled = false; $("status").className = "msg err"; $("status").textContent = m; }
</script>
</body>
</html>
"""

if __name__ == "__main__":
    threading.Thread(target=cleanup_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, threaded=True)

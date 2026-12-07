"""YouTube playlist -> MP3 web service (yt-dlp), with Jellyfin-friendly naming.

Output layout:  /music/<Artist>/<Artist> - <Title> (<Year>).mp3
Artist/title/year are also written as ID3 tags.
"""
import hmac
import json
import os
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, Response, jsonify, request, send_from_directory
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import DownloadCancelled

MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "/music"))
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
AUTH_USER = os.environ.get("BASIC_AUTH_USER", "")
AUTH_PASS = os.environ.get("BASIC_AUTH_PASS", "")
WORKERS = int(os.environ.get("CONCURRENT_JOBS", "2"))
ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com",
                 "music.youtube.com", "youtu.be"}
MAX_JOBS = 50
MAX_LOG = 200
FINISHED = {"completed", "completed_with_errors", "failed", "cancelled", "interrupted"}

os.umask(int(os.environ.get("UMASK", "002"), 8))
MUSIC_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_DIR.mkdir(parents=True, exist_ok=True)

OUTTMPL = str(MUSIC_DIR / "%(jf_artist)s" / "%(jf_artist)s - %(jf_title)s%(jf_year|)s.%(ext)s")

# ---------------------------------------------------------------- metadata cleanup
NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(official|lyrics?|audio|video|visuali[sz]er|hd|hq|4k)\b[^\)\]]*[\)\]]",
    re.I)


def clean_artist(s):
    s = re.sub(r"\s*-\s*Topic$", "", s or "", flags=re.I)
    s = re.sub(r"(?<=[a-z])VEVO$", "", s)
    return s.strip()


class CleanMetadataPP(PostProcessor):
    """Derive artist / title / year before the filename is computed."""

    def run(self, info):
        artist = ""
        for key in ("artist", "creator", "channel", "uploader"):
            artist = clean_artist(info.get(key) or "")
            if artist:
                break
        artist = artist or "Unknown Artist"

        title = info.get("track")
        if not title:
            title = NOISE.sub("", info.get("title") or "").strip() or "Unknown Title"
            m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", title)
            if m:
                left, right = m.group(1).strip(), m.group(2).strip()
                if not info.get("artist") or left.lower() == artist.lower():
                    artist, title = left, right

        year = str(info.get("release_year") or (info.get("release_date") or "")[:4]
                   or (info.get("upload_date") or "")[:4])
        year = year if re.fullmatch(r"\d{4}", year) else ""

        info["jf_artist"], info["jf_title"] = artist, title
        info["jf_year"] = f" ({year})" if year else ""
        # tags written by FFmpegMetadata
        info["artist"], info["album_artist"], info["track"] = artist, artist, title
        if year and not info.get("release_date"):
            info["release_date"] = f"{year}0101"
        return [], info


# ---------------------------------------------------------------- job store
jobs, order = {}, []
lock = threading.RLock()
work = queue.Queue()
JOBS_FILE = CONFIG_DIR / "jobs.json"


def save():
    with lock:
        data = json.dumps([jobs[i] for i in order])
        tmp = JOBS_FILE.with_suffix(".tmp")
        tmp.write_text(data)
        tmp.replace(JOBS_FILE)


def load():
    try:
        for j in json.loads(JOBS_FILE.read_text()):
            if j["status"] in ("queued", "running"):
                j["status"] = "interrupted"
            jobs[j["id"]] = j
            order.append(j["id"])
    except (OSError, ValueError, KeyError):
        pass


def log(job, msg):
    with lock:
        job["log"].append(msg.rstrip())
        del job["log"][:-MAX_LOG]


def view(job):
    with lock:
        return {**job, "log": list(job["log"])}


# ---------------------------------------------------------------- download worker
def run_job(job):
    class Logger:
        def debug(self, m):
            if m.startswith("[debug]"):
                return
            if "has already been recorded in the archive" in m:
                job["skipped"] += 1
            log(job, m)

        def warning(self, m):
            log(job, "WARN: " + m)

        def error(self, m):
            job["errors"] += 1
            log(job, "ERROR: " + m)

    def progress(d):
        if job["cancel"]:
            raise DownloadCancelled("cancelled")
        info = d.get("info_dict") or {}
        name = " - ".join(x for x in (info.get("jf_artist"),
                                      info.get("jf_title") or info.get("title")) if x)
        job["current"] = name
        job["index"] = info.get("playlist_index") or job["index"]
        job["total"] = info.get("n_entries") or info.get("playlist_count") or job["total"]
        tot = d.get("total_bytes") or d.get("total_bytes_estimate")
        if tot and d.get("downloaded_bytes"):
            job["percent"] = round(d["downloaded_bytes"] / tot * 100)

    def pp_hook(d):
        if d.get("status") == "finished" and d.get("postprocessor") == "FFmpegExtractAudio":
            job["done"] += 1

    opts = {
        "format": "bestaudio/best",
        "outtmpl": OUTTMPL,
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
             "preferredquality": str(job["quality"])},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "ignoreerrors": True,
        "retries": 5,
        "windowsfilenames": True,
        "cachedir": False,
        "noprogress": True,
        "logger": Logger(),
        "progress_hooks": [progress],
        "postprocessor_hooks": [pp_hook],
    }
    if not job["force"]:
        opts["download_archive"] = str(CONFIG_DIR / "archive.txt")

    job["status"], job["started"] = "running", time.time()
    save()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.add_post_processor(CleanMetadataPP(ydl), when="pre_process")
            ydl.download([job["url"]])
        job["status"] = ("cancelled" if job["cancel"] else
                         "completed" if job["errors"] == 0 else "completed_with_errors")
    except DownloadCancelled:
        job["status"] = "cancelled"
    except Exception as e:  # noqa: BLE001
        log(job, f"FAILED: {e}")
        job["status"] = "failed"
    job["current"], job["percent"], job["finished"] = "", 0, time.time()
    save()


def worker():
    while True:
        job = jobs.get(work.get())
        if job and job["status"] == "queued":
            run_job(job)


load()

for _ in range(WORKERS):
    threading.Thread(target=worker, daemon=True).start()

# ---------------------------------------------------------------- web
app = Flask(__name__)


@app.before_request
def require_auth():
    if not AUTH_USER or request.path == "/healthz":
        return None
    a = request.authorization
    if (a and hmac.compare_digest((a.username or "").encode(), AUTH_USER.encode())
            and hmac.compare_digest((a.password or "").encode(), AUTH_PASS.encode())):
        return None
    return Response("Authentication required", 401,
                    {"WWW-Authenticate": 'Basic realm="yt-mp3"'})


@app.get("/")
def index():
    return send_from_directory(Path(__file__).parent, "index.html")


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/api/jobs")
def list_jobs():
    with lock:
        return jsonify([view(jobs[i]) for i in reversed(order)])


@app.post("/api/jobs")
def add_job():
    body = request.get_json(silent=True) or {}
    url = (body.get("url") or "").strip()
    p = urlparse(url)
    if p.scheme not in ("http", "https") or (p.hostname or "").lower() not in ALLOWED_HOSTS:
        return jsonify(error="Only YouTube URLs are accepted."), 400
    quality = int(body.get("quality") or 192)
    if quality not in (128, 192, 256, 320):
        return jsonify(error="Invalid quality."), 400
    job = {"id": uuid.uuid4().hex[:10], "url": url, "quality": quality,
           "force": bool(body.get("force")), "status": "queued", "cancel": False,
           "created": time.time(), "started": None, "finished": None,
           "current": "", "index": 0, "total": 0, "percent": 0,
           "done": 0, "skipped": 0, "errors": 0, "log": []}
    with lock:
        jobs[job["id"]] = job
        order.append(job["id"])
        while len(order) > MAX_JOBS:  # drop oldest finished job
            old = next((i for i in order if jobs[i]["status"] in FINISHED), None)
            if not old:
                break
            order.remove(old)
            del jobs[old]
    save()
    work.put(job["id"])
    return jsonify(view(job)), 201


@app.post("/api/jobs/<jid>/cancel")
def cancel(jid):
    job = jobs.get(jid)
    if not job:
        return jsonify(error="Not found."), 404
    job["cancel"] = True
    if job["status"] == "queued":
        job["status"] = "cancelled"
        save()
    return jsonify(view(job))


@app.post("/api/jobs/clear")
def clear():
    with lock:
        for i in [i for i in order if jobs[i]["status"] in FINISHED]:
            order.remove(i)
            del jobs[i]
    save()
    return jsonify(ok=True)

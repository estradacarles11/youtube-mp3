"""YouTube playlist -> MP3 web service (yt-dlp + ffmpeg), with Jellyfin-friendly naming.

Output layout:  /music/<Artist>/<Artist> - <Title> (<Year>).mp3
Artist/title/year are also written as ID3 tags.

Pipeline (per playlist):
    list tracks -> [download pool: DOWNLOAD_SLOTS at a time, rate-limit friendly]
                -> [transcode pool: TRANSCODE_SLOTS ffmpeg processes in parallel]
                -> /music
A bounded buffer stops downloads from running far ahead of conversion.
"""
import hmac
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, Response, jsonify, request, send_from_directory
from yt_dlp.utils import DownloadCancelled, sanitize_filename


def env_int(name, default, lo, hi):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = default
    return max(lo, min(hi, value))


MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "/music"))
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
TEMP_ROOT = Path(os.environ.get("TEMP_DIR", "/tmp/yt-mp3-work"))
CACHE_DIR = CONFIG_DIR / "cache"
AUTH_USER = os.environ.get("BASIC_AUTH_USER", "")
AUTH_PASS = os.environ.get("BASIC_AUTH_PASS", "")

DOWNLOAD_SLOTS = env_int("DOWNLOAD_SLOTS", 2, 1, 4)        # simultaneous YouTube downloads
TRANSCODE_SLOTS = env_int("TRANSCODE_SLOTS", max(1, (os.cpu_count() or 2) - 2), 1, 16)
TRANSCODE_NICE = env_int("TRANSCODE_NICE", 10, 0, 19)       # ffmpeg priority (higher = politer)
CONCURRENT_JOBS = env_int("CONCURRENT_JOBS", 1, 1, 4)

ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com",
                 "music.youtube.com", "youtu.be"}
MAX_JOBS = 50
MAX_LOG = 200
FINISHED = {"completed", "completed_with_errors", "failed", "cancelled", "interrupted"}

os.umask(int(os.environ.get("UMASK", "002"), 8))
for d in (MUSIC_DIR, CONFIG_DIR, CACHE_DIR, TEMP_ROOT):
    d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- metadata cleanup
NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(official|lyrics?|audio|video|visuali[sz]er|hd|hq|4k)\b[^\)\]]*[\)\]]",
    re.I)


def clean_artist(s):
    s = re.sub(r"\s*-\s*Topic$", "", s or "", flags=re.I)
    s = re.sub(r"(?<=[a-z])VEVO$", "", s)
    return s.strip()


def derive_tags(info):
    """Return (artist, title, year) from a yt-dlp info dict."""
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
    return artist, title, year


def _clip(s, nbytes):
    return s.encode()[:nbytes].decode(errors="ignore")


def target_path(artist, title, year):
    a = _clip(sanitize_filename(artist).strip(" ."), 80) or "Unknown Artist"
    t = _clip(sanitize_filename(title).strip(" ."), 150) or "Unknown Title"
    suffix = f" ({year})" if year else ""
    return MUSIC_DIR / a / f"{a} - {t}{suffix}.mp3"


# ---------------------------------------------------------------- download archive
class Archive:
    """Same file format as yt-dlp's --download-archive ("youtube <id>")."""

    def __init__(self, path):
        self.path, self.lock, self.ids = path, threading.Lock(), set()
        try:
            for line in path.read_text().splitlines():
                parts = line.split()
                if len(parts) == 2:
                    self.ids.add(parts[1])
        except OSError:
            pass

    def has(self, vid):
        with self.lock:
            return vid in self.ids

    def add(self, vid):
        with self.lock:
            if vid in self.ids:
                return
            self.ids.add(vid)
            with open(self.path, "a") as f:
                f.write(f"youtube {vid}\n")


archive = Archive(CONFIG_DIR / "archive.txt")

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
            j["active"] = {}
            j.setdefault("total", 0)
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
        return {**job, "log": list(job["log"]), "active": list(job["active"].values())}


def bump(job, key):
    with lock:
        job[key] += 1
        finished = job["done"] + job["skipped"] + job["errors"]
        job["percent"] = round(finished / job["total"] * 100) if job["total"] else 0


def set_active(job, vid, name, stage):
    with lock:
        job["active"][vid] = {"name": name, "stage": stage}


def clear_active(job, vid):
    with lock:
        job["active"].pop(vid, None)


# ---------------------------------------------------------------- pipeline
dl_sem = threading.BoundedSemaphore(DOWNLOAD_SLOTS)          # global download cap
tc_pool = ThreadPoolExecutor(TRANSCODE_SLOTS, thread_name_prefix="transcode")


class JobLogger:
    def __init__(self, job):
        self.job = job

    def debug(self, m):
        pass

    def warning(self, m):
        log(self.job, "WARN: " + m)

    def error(self, m):
        log(self.job, "ERROR: " + m)


def list_entries(job):
    opts = {"extract_flat": "in_playlist", "ignoreerrors": True, "quiet": True,
            "no_warnings": True, "skip_download": True, "cachedir": str(CACHE_DIR),
            "logger": JobLogger(job)}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(job["url"], download=False)
    if not info:
        raise RuntimeError("Could not read this URL (private, deleted or blocked?).")
    raw = info.get("entries")
    entries, seen = [], set()
    for e in (raw if raw is not None else [info]):
        if not e or not e.get("id") or e["id"] in seen or e.get("ie_key") not in (None, "Youtube"):
            continue
        seen.add(e["id"])
        entries.append({"id": e["id"], "title": e.get("title") or e["id"]})
    return entries


def download_audio(job, vid, workdir):
    """Download the best audio stream (no conversion). Returns (info, path)."""
    def hook(_d):
        if job["cancel"]:
            raise DownloadCancelled("cancelled")

    opts = {"format": "bestaudio/best", "outtmpl": str(workdir / "%(id)s.%(ext)s"),
            "noplaylist": True, "quiet": True, "no_warnings": True, "noprogress": True,
            "retries": 5, "cachedir": str(CACHE_DIR), "progress_hooks": [hook],
            "logger": JobLogger(job)}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=True)
    return info, Path(info["requested_downloads"][0]["filepath"])


def transcode_task(job, vid, src, artist, title, year, buffer_sem):
    part = None
    try:
        if job["cancel"]:
            return
        set_active(job, vid, f"{artist} - {title}", "converting")
        dest = target_path(artist, title, year)
        if dest.exists() and not job["force"]:
            archive.add(vid)
            log(job, f"Skipped (file exists): {dest.relative_to(MUSIC_DIR)}")
            bump(job, "skipped")
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-threads", "1", "-i", str(src), "-vn", "-map", "0:a:0", "-map_metadata", "-1",
               "-codec:a", "libmp3lame", "-b:a", f"{job['quality']}k", "-id3v2_version", "3",
               "-metadata", f"title={title}", "-metadata", f"artist={artist}",
               "-metadata", f"album_artist={artist}"]
        if year:
            cmd += ["-metadata", f"date={year}"]
        cmd += ["-f", "mp3", str(part)]
        if TRANSCODE_NICE:
            cmd = ["nice", "-n", str(TRANSCODE_NICE)] + cmd
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or not part.exists():
            last = (r.stderr.strip().splitlines() or ["ffmpeg failed"])[-1]
            raise RuntimeError(last)
        os.replace(part, dest)
        archive.add(vid)
        log(job, f"Saved: {dest.relative_to(MUSIC_DIR)}")
        bump(job, "done")
    except Exception as e:  # noqa: BLE001
        log(job, f"ERROR converting {artist} - {title}: {e}")
        bump(job, "errors")
        if part:
            part.unlink(missing_ok=True)
    finally:
        src.unlink(missing_ok=True)
        clear_active(job, vid)
        buffer_sem.release()


def process_entry(job, entry, workdir, buffer_sem):
    """Download stage for one track. Returns the transcode future, or None."""
    vid = entry["id"]
    if job["cancel"]:
        return None
    if not job["force"] and archive.has(vid):
        log(job, f"Skipped (already downloaded): {entry['title']}")
        bump(job, "skipped")
        return None
    buffer_sem.acquire()  # backpressure: don't run far ahead of the converters
    handed_off = False
    try:
        set_active(job, vid, entry["title"], "downloading")
        with dl_sem:
            if job["cancel"]:
                return None
            info, src = download_audio(job, vid, workdir)
        artist, title, year = derive_tags(info)
        set_active(job, vid, f"{artist} - {title}", "waiting")
        fut = tc_pool.submit(transcode_task, job, vid, src, artist, title, year, buffer_sem)
        handed_off = True
        return fut
    except DownloadCancelled:
        return None
    except Exception as e:  # noqa: BLE001
        if not job["cancel"]:
            log(job, f"ERROR downloading {entry['title']}: {e}")
            bump(job, "errors")
        return None
    finally:
        if not handed_off:
            clear_active(job, vid)
            buffer_sem.release()


def run_job(job):
    job["status"], job["started"] = "running", time.time()
    save()
    workdir = TEMP_ROOT / job["id"]
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        entries = list_entries(job)
        with lock:
            job["total"] = len(entries)
        log(job, f"Found {len(entries)} track(s) — {DOWNLOAD_SLOTS} download(s) and "
                 f"{TRANSCODE_SLOTS} conversion(s) in parallel.")
        buffer_sem = threading.BoundedSemaphore(TRANSCODE_SLOTS * 2)
        with ThreadPoolExecutor(DOWNLOAD_SLOTS, thread_name_prefix="download") as dl_pool:
            futures = [dl_pool.submit(process_entry, job, e, workdir, buffer_sem)
                       for e in entries]
            transcodes = [f.result() for f in futures]
        for t in transcodes:
            if t:
                t.result()
        job["status"] = ("cancelled" if job["cancel"] else
                         "completed" if job["errors"] == 0 else "completed_with_errors")
    except Exception as e:  # noqa: BLE001
        log(job, f"FAILED: {e}")
        job["status"] = "failed"
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    with lock:
        job["active"] = {}
        job["finished"] = time.time()
    save()


def worker():
    while True:
        job = jobs.get(work.get())
        if job and job["status"] == "queued":
            run_job(job)


load()
for _ in range(CONCURRENT_JOBS):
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
           "total": 0, "percent": 0, "done": 0, "skipped": 0, "errors": 0,
           "active": {}, "log": []}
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

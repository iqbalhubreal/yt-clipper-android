#!/usr/bin/env python3
"""ServerKit-compatible local video clipper.

Runs in two environments:
  * ServerKit Android (Chaquopy): yt-dlp is used in-process and all encoding goes through the
    native FFmpegKit bridge (serverkit_ffmpeg.run). No executables are launched.
  * Desktop / Termux: falls back to an ffmpeg binary found via FFMPEG_PATH, ./bin/ffmpeg or PATH.

Exposes the Flask WSGI object ``app``. Work runs as a background job so the page can poll progress:
    POST /clip            start a job            -> {"job": id}
    GET  /status/<id>     progress               -> {"state", "message", "percent", ...}
    GET  /result/<id>     download mp4 / zip
    POST /cancel/<id>     stop after current step

Use only videos you own or are authorized to download and edit.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlparse

from flask import Response, Flask, jsonify, make_response, request, send_from_directory

ROOT = Path(__file__).resolve().parent
VENDOR = ROOT / "vendor"
if VENDOR.is_dir() and str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

# Native FFmpegKit bridge: only importable inside ServerKit Android.
_native_ffmpeg_error: str | None = None
try:
    from serverkit_ffmpeg import run as _native_ffmpeg
except Exception as exc:  # ImportError on desktop; Java class errors elsewhere
    _native_ffmpeg = None
    _native_ffmpeg_error = f"{type(exc).__name__}: {exc}"

RUN_LOCK = threading.Lock()          # one encode job at a time (phones are small)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
MAX_BODY_BYTES = 100_000
MAX_CLIP_SECONDS = 4 * 60 * 60
MAX_CLIPS = 50
JOB_TTL_SECONDS = 24 * 60 * 60       # finished results are kept this long
CHUNK_BYTES = 10 * 1024 * 1024       # YouTube slows down long open-ended requests
HEIGHTS = (360, 480, 720, 1080)
DEFAULT_HEIGHT = 720

# Per codec: (encoder, arg template). "{kbps}" is filled from the source height.
# Software encoders come first when the FFmpeg build has them (desktop); on Android the LGPL
# FFmpegKit build normally only has the hardware MediaCodec encoders.
CODECS = {
    "h264": {
        "label": "H.264 / AVC",
        "candidates": [
            ("libx264", ["-preset", "veryfast", "-crf", "20", "-profile:v", "high", "-pix_fmt", "yuv420p"]),
            ("h264_mediacodec", ["-b:v", "{kbps}k"]),
            ("libopenh264", ["-b:v", "{kbps}k"]),
        ],
        "scale": 0.6,
    },
    "h265": {
        "label": "H.265 / HEVC",
        "candidates": [
            ("libx265", ["-preset", "medium", "-crf", "28", "-pix_fmt", "yuv420p", "-tag:v", "hvc1"]),
            ("hevc_mediacodec", ["-b:v", "{kbps}k", "-tag:v", "hvc1"]),
        ],
        "scale": 0.6,
    },
    "av1": {
        "label": "AV1",
        "candidates": [
            ("libsvtav1", ["-preset", "8", "-crf", "32", "-pix_fmt", "yuv420p"]),
            ("libaom-av1", ["-cpu-used", "6", "-crf", "32", "-b:v", "0", "-pix_fmt", "yuv420p"]),
            ("librav1e", ["-crf", "32", "-pix_fmt", "yuv420p"]),
            ("av1_mediacodec", ["-b:v", "{kbps}k"]),
        ],
        "scale": 0.5,
    },
}

# "none" = no re-encoding: the video stream is copied as-is (fast, lossless, but cuts snap to the
# previous keyframe). Only audio is made AAC so the MP4 plays everywhere.
CODECS["none"] = {"label": "No compression (stream copy)", "candidates": [("copy", [])], "scale": 1.0}

try:
    from . import transcript
except ImportError:      # server.py run directly on desktop
    import transcript

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 2_000_000   # cookies.txt uploads; /clip bodies are tiny


# --------------------------------------------------------------------------- parsing

def parse_time(value: object) -> int:
    if not isinstance(value, str):
        raise ValueError("Enter timestamps as MM:SS or HH:MM:SS.")
    parts = value.strip().split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        raise ValueError("Timestamp format must be MM:SS or HH:MM:SS.")
    nums = [int(p) for p in parts]
    if len(nums) == 2:
        minutes, seconds = nums
        if seconds >= 60:
            raise ValueError("Seconds must be between 00 and 59.")
        return minutes * 60 + seconds
    hours, minutes, seconds = nums
    if minutes >= 60 or seconds >= 60:
        raise ValueError("In HH:MM:SS, minutes and seconds must be between 00 and 59.")
    return hours * 3600 + minutes * 60 + seconds


def validate_youtube_url(url: object) -> str:
    if not isinstance(url, str) or len(url) > 2000:
        raise ValueError("Enter a valid YouTube video URL.")
    url = url.strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
               "youtube-nocookie.com", "www.youtube-nocookie.com"}
    if parsed.scheme not in ("http", "https") or host not in allowed:
        raise ValueError("Please enter a YouTube or youtu.be URL.")
    return url


def parse_clip_lines(text: object) -> list[dict]:
    """Parse one clip per line: ``23:38 - 24:45``.

    Older lines of the form ``23:38 - 24:45 | label | title`` still work; the label names the file.
    """
    if not isinstance(text, str):
        raise ValueError("Enter at least one clip line.")
    clips: list[dict] = []
    for line_number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|", 2)]
        parts += [""] * (3 - len(parts))
        match = re.fullmatch(r"(\d+(?::\d+){1,2})\s*[-\u2013\u2014]\s*(\d+(?::\d+){1,2})", parts[0])
        if not match:
            raise ValueError(f"Clip line {line_number} must look like 23:38 - 24:45 (start - end, as MM:SS or HH:MM:SS).")
        start, end = match.group(1), match.group(2)
        start_sec, end_sec = parse_time(start), parse_time(end)
        if start_sec >= end_sec:
            raise ValueError(f"Clip line {line_number}: end time must be later than start time.")
        if end_sec - start_sec > MAX_CLIP_SECONDS:
            raise ValueError(f"Clip line {line_number}: keep each clip under 4 hours.")
        label = parts[1] or f"{start}-{end}"   # the file is named after the time range unless a label is given
        title = parts[2] or label
        clips.append({"start": start, "end": end, "start_sec": start_sec, "end_sec": end_sec,
                      "label": label, "title": title})
    if not clips:
        raise ValueError("Enter at least one clip line.")
    if len(clips) > MAX_CLIPS:
        raise ValueError(f"You can submit at most {MAX_CLIPS} clips at once.")
    return clips


def _safe_filename(value: str, fallback: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
    return value[:90] or fallback



# --------------------------------------------------------------------------- cookies, settings, error hints

DATA_DIR = Path(os.environ.get("YT_CLIPPER_DATA_DIR") or ROOT)
DATA_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_FILE = DATA_DIR / "cookies.txt"            # optional: Netscape-format cookies from your own browser
SETTINGS_FILE = DATA_DIR / "clipper-settings.json"  # optional: {"player_clients": [...], "po_tokens": [...], "proxy": "..."}


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def valid_cookie_text(text: str) -> bool:
    """A Netscape cookie file has tab-separated lines with 7 fields."""
    rows = [l for l in text.splitlines() if l.strip() and not l.startswith("#")]
    rows += [l[10:] for l in text.splitlines() if l.startswith("#HttpOnly_")]
    return bool(rows) and sum(1 for l in rows if len(l.split("\t")) == 7) >= 1


_RETRY = "Refresh and retry."
_HINTS = [
    (r"confirm you.re not a bot|sign in to confirm you.re|po.?token|proof of origin|http error 403|403 forbidden|"
     r"http error 429|too many requests", "YouTube blocked this request. " + _RETRY),
    (r"private video|members.only|join this channel|sign in to view",
     "This video is private or members-only. Add cookies.txt from an account that can watch it."),
    (r"age.restricted|confirm your age",
     "This video is age-restricted. Add cookies.txt from an account that can watch it."),
    (r"video unavailable|this video (is|has been) (not available|removed)", "YouTube says this video is unavailable."),
    (r"urlopen error|name or service not known|timed out|network is unreachable",
     "The connection to YouTube failed. " + _RETRY),
]


def explain_error(text: str) -> str:
    clean = re.sub(r"\x1b\[[0-9;]*m", "", text or "")
    for pattern, hint in _HINTS:
        if re.search(pattern, clean, re.I):
            return hint
    detail = re.sub(r"https?://\S+", "<url>", clean).strip()[-300:]
    return "Something went wrong. " + _RETRY + (f"\n\nDetails: {detail}" if detail else "")



# --------------------------------------------------------------------------- JavaScript runtime (QuickJS)

def _native_lib_dir() -> str | None:
    """Folder where Android extracts the app's native libraries (ServerKit ships libqjs.so there)."""
    env = os.environ.get("SERVERKIT_NATIVE_LIB_DIR")
    if env and os.path.isdir(env):
        return env
    try:    # Chaquopy: reach the Android Context through the Java API
        from com.chaquo.python import Python
        return str(Python.getPlatform().getApplication().getApplicationInfo().nativeLibraryDir)
    except Exception:
        return None


def bundled_qjs() -> str | None:
    lib_dir = _native_lib_dir()
    if lib_dir:
        path = os.path.join(lib_dir, "libqjs.so")
        if os.path.isfile(path):
            return path
    return None


def js_runtimes(cfg: dict) -> dict:
    """yt-dlp runtimes to enable: the QuickJS bundled with ServerKit, plus deno/node/bun/qjs from PATH."""
    found: dict = {}
    qjs = bundled_qjs()
    if qjs:
        found["quickjs"] = {"path": qjs}
    wanted = cfg.get("js_runtimes") if isinstance(cfg.get("js_runtimes"), list) else ["deno", "node", "bun", "qjs"]
    for name in wanted:
        exe = shutil.which(str(name))
        key = "quickjs" if name == "qjs" else str(name)
        if exe and key not in found:
            found[key] = {}
    return found


def qjs_selftest() -> dict:
    """Run the bundled QuickJS once, so /health shows whether Android lets us execute it."""
    qjs = bundled_qjs()
    if not qjs:
        return {"present": False}
    try:
        r = subprocess.run([qjs, "-e", "console.log(6*7)"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, timeout=15)
        ok = r.returncode == 0 and r.stdout.strip() == "42"
        return {"present": True, "path": qjs, "ok": ok, "output": (r.stdout + r.stderr).strip()[:200]}
    except Exception as exc:
        return {"present": True, "path": qjs, "ok": False, "error": f"{type(exc).__name__}: {exc}"}

# --------------------------------------------------------------------------- ffmpeg

def _desktop_ffmpeg() -> str:
    candidates = []
    configured = os.environ.get("FFMPEG_PATH")
    if configured:
        candidates.append(Path(configured))
    candidates.extend([ROOT / "bin" / "ffmpeg", ROOT / "ffmpeg"])
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("ffmpeg")
    if not found:
        detail = f" (serverkit_ffmpeg error: {_native_ffmpeg_error})" if _native_ffmpeg_error else ""
        raise RuntimeError("FFmpeg was not found. Set FFMPEG_PATH or put ffmpeg on PATH "
                           "(inside ServerKit Android the built-in FFmpegKit is used instead)." + detail)
    return found


_ACTIVE: dict = {"job": None}      # the job that owns RUN_LOCK


def run_ffmpeg(args: list[str], timeout: int = 3600) -> str:
    """Run ffmpeg with the given arguments and return its text output. Raises RuntimeError on failure."""
    job = _ACTIVE["job"] if threading.current_thread().name == "clip-job" else None
    if job:
        _check_cancel(job)
    if _native_ffmpeg is not None:
        try:
            return str(_native_ffmpeg([str(a) for a in args]))      # stopped by _stop_job()
        finally:
            if job:
                _check_cancel(job)     # a cancelled run is not an encoder failure
    exe = _desktop_ffmpeg()
    with tempfile.TemporaryFile("w+", errors="replace") as log:
        proc = subprocess.Popen([exe, *map(str, args)], stdout=log, stderr=subprocess.STDOUT)
        deadline = time.time() + timeout
        try:
            while proc.poll() is None:
                if job:
                    _check_cancel(job)
                if time.time() > deadline:
                    raise RuntimeError("FFmpeg took too long and was stopped.")
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        log.seek(0)
        output = log.read()
    if proc.returncode != 0:
        raise RuntimeError("FFmpeg failed.\n" + output[-3000:])
    return output


_ENCODERS_CACHE: set[str] | None = None


def available_encoders() -> set[str]:
    global _ENCODERS_CACHE
    if _ENCODERS_CACHE is None:
        text = run_ffmpeg(["-hide_banner", "-encoders"], timeout=60)
        found = set(re.findall(r"^\s*[VAS][A-Z.]{5}\s+(\S+)", text, re.M))
        if not found:      # unexpected format: fall back to a loose word search
            found = {name for c in CODECS.values() for name, _ in c["candidates"]
                     if re.search(rf"\b{re.escape(name)}\b", text)}
        _ENCODERS_CACHE = found
    return _ENCODERS_CACHE


def pick_encoders(codec: str) -> list[tuple[str, list[str]]]:
    if codec not in CODECS:
        raise ValueError("Choose a compression option: No compression, H.264, H.265, or AV1.")
    if codec == "none":
        return list(CODECS["none"]["candidates"])
    have = available_encoders()
    picks = [(name, args) for name, args in CODECS[codec]["candidates"] if name in have]
    if not picks and codec == "h265":      # this FFmpeg has no HEVC encoder: use H.264 instead
        return pick_encoders("h264")
    if not picks:
        tried = ", ".join(n for n, _ in CODECS[codec]["candidates"])
        raise RuntimeError(f"This FFmpeg build has no {CODECS[codec]['label']} encoder (looked for: {tried}). "
                           "Try another codec; H.264 is the most widely available on phones.")
    return picks


def bitrate_kbps(codec: str, height: int) -> int:
    base = 2000 if height <= 480 else 4000 if height <= 720 else 8000 if height <= 1080 else 14000
    return max(500, int(base * CODECS[codec]["scale"]))


# --------------------------------------------------------------------------- jobs

class Cancelled(Exception):
    pass


def _set(job: dict, **kw) -> None:
    with JOBS_LOCK:
        if job.get("cancel") and kw.get("state") != "cancelled":
            return                       # late progress must not bring a cancelled job back
        job.update(kw)
        job["updated"] = time.time()


def _check_cancel(job: dict) -> None:
    if job.get("cancel"):
        raise Cancelled()


def _stop_job(job: dict) -> None:
    """Report the job as cancelled at once, then keep stopping its work until the thread exits."""
    with JOBS_LOCK:
        if job["state"] not in ("queued", "running"):
            return
        job.update(cancel=True, state="cancelled", message="Cancelled.", updated=time.time())

    def stopper():
        while not job.get("finished"):
            for sock in list(job.get("socks", ())):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            if _ACTIVE["job"] is job and _native_ffmpeg is not None:
                try:
                    from com.arthenica.ffmpegkit import FFmpegKit
                    FFmpegKit.cancel()
                except Exception as exc:
                    print("Could not stop FFmpeg:", exc, file=sys.stderr)
            time.sleep(0.3)

    threading.Thread(target=stopper, daemon=True).start()


def shutdown() -> None:
    """Called by the app when the server is stopped."""
    for job in list(JOBS.values()):
        _stop_job(job)


def _save_job(job: dict) -> None:
    """Remember a finished result on disk, so it survives an app restart."""
    keys = ("id", "state", "message", "percent", "path", "filename", "mime", "size", "codec", "files", "updated")
    try:
        (job["workdir"] / "job.json").write_text(json.dumps({k: job[k] for k in keys if k in job}), encoding="utf-8")
    except OSError as exc:
        print("Could not save the job:", exc, file=sys.stderr)


def _load_jobs() -> None:
    for folder in RESULTS_DIR.iterdir():
        try:
            job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
            job["workdir"] = folder
            JOBS[job["id"]] = job
        except (OSError, ValueError, KeyError):
            shutil.rmtree(folder, ignore_errors=True)      # left over from an interrupted job


def _purge_jobs() -> None:
    now = time.time()
    with JOBS_LOCK:
        old = [jid for jid, j in JOBS.items()
               if j["state"] in ("done", "error", "cancelled") and now - j.get("updated", now) > JOB_TTL_SECONDS]
        gone = [JOBS.pop(jid) for jid in old]
    for j in gone:
        shutil.rmtree(j.get("workdir", ""), ignore_errors=True)


RESULTS_DIR = DATA_DIR / "results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)
_load_jobs()
_purge_jobs()


def _ytdlp_extra_opts(workdir: Path) -> dict:
    extra_opts: dict = {}
    if COOKIES_FILE.is_file():
        jar = workdir / "cookies.txt"              # yt-dlp rewrites its cookie file, so use a copy
        shutil.copyfile(COOKIES_FILE, jar)
        extra_opts["cookiefile"] = str(jar)
    cfg = load_settings()
    yt_args: dict = {}
    if isinstance(cfg.get("player_clients"), list) and cfg["player_clients"]:
        yt_args["player_client"] = [str(x) for x in cfg["player_clients"]]
    if isinstance(cfg.get("po_tokens"), list) and cfg["po_tokens"]:
        yt_args["po_token"] = [str(x) for x in cfg["po_tokens"]]
    if yt_args:
        extra_opts["extractor_args"] = {"youtube": yt_args}
    # JavaScript runtime for YouTube's signature challenges (bundled QuickJS in ServerKit, or whatever
    # is installed on desktop / Termux). yt-dlp only enables deno unless told otherwise.
    runtimes = js_runtimes(cfg)
    if runtimes:
        extra_opts["js_runtimes"] = runtimes
    if isinstance(cfg.get("proxy"), str) and cfg["proxy"].strip():
        extra_opts["proxy"] = cfg["proxy"].strip()
    return extra_opts


def _audio_fmt(height: int, lang: str | None = None) -> str:
    """The chosen language, else the original (never an unasked auto-dub). Smallest track at 144p/240p."""
    pick = "wa" if height <= 240 else "ba"
    if lang:      # no fallback to another language; "w" covers dubs that only come with a picture
        return f"{pick}[language={lang}][ext=m4a]/{pick}[language={lang}]/w[language={lang}]"
    original = "[language_preference>=10]"
    default = "[language_preference>=5]"         # YouTube's default track, if none is marked original
    return (f"{pick}[ext=m4a]{original}/{pick}{original}/{pick}[ext=m4a]{default}/{pick}{default}/"
            f"{pick}[ext=m4a]/ba/bestaudio")


def _download_sources(url: str, workdir: Path, max_height: int, job: dict, copy_mode: bool = False, remote: bool = False, format_id: str | None = None, audio_lang: str | None = None, media_mode: str = "both") -> dict:
    """Download the video (and a separate audio stream when needed) with yt-dlp, in-process.

    Streams are fetched separately and never merged by yt-dlp, because merging needs an ffmpeg
    executable; FFmpegKit combines them during the clip encode instead.
    """
    try:
        import yt_dlp
    except Exception as exc:
        raise RuntimeError(f"yt-dlp could not be imported: {exc}")

    def hook(d: dict) -> None:
        _check_cancel(job)
        if d.get("status") == "downloading":
            done = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            pct = f" {done * 100 // total}%" if total else ""
            mb = f" ({done / 1048576:.0f} MB)" if done else ""
            _set(job, message=f"Downloading {job.get('stage', 'video')}{pct}{mb}",
                 **({"percent": max(job.get("percent", 0), 5 + int(55 * min(done / total, 1)))} if total else {}))

    extra_opts = _ytdlp_extra_opts(workdir)

    def base_opts(fmt: str, name: str) -> dict:
        return {
            "format": fmt,
            "outtmpl": str(workdir / f"{name}.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "fixup": "never",                  # fixups need an ffmpeg executable
            "postprocessors": [],
            "retries": 5,
            "fragment_retries": 5,
            "socket_timeout": 30,
            "http_chunk_size": 10 * 1024 * 1024,   # chunked requests avoid YouTube's throttling
            "concurrent_fragment_downloads": 4,
            "progress_hooks": [hook],
            "cachedir": False,
            **extra_opts,
        }

    def fetch(fmt: str, name: str) -> tuple[dict, Path]:
        with yt_dlp.YoutubeDL(base_opts(fmt, name)) as ydl:
            info = ydl.extract_info(url, download=True)
        if not info:
            raise RuntimeError("yt-dlp returned no data for this URL.")
        dls = info.get("requested_downloads") or []
        path = Path(dls[0]["filepath"]) if dls and dls[0].get("filepath") else None
        if not path or not path.is_file():
            files = [p for p in workdir.glob(f"{name}.*") if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
            if not files:
                raise RuntimeError("yt-dlp finished but created no file.")
            path = max(files, key=lambda p: p.stat().st_size)
        return info, path

    h = max_height
    # Always match the requested height BEFORE falling back to lower-height H.264 streams.
    if copy_mode:
        # Prefer exact-height H.264, then exact-height any codec, then lower-height H.264, then anything <= h.
        video_fmt = (
            f"bv[height={h}][vcodec^=avc1]/bv[height={h}]/"
            f"bv[height<={h}][vcodec^=avc1]/bv[height<={h}]/"
            f"bv*[height<={h}]/b[height<={h}]/bv/b"
        )
    else:
        video_fmt = (
            f"bv[height={h}][vcodec^=avc1]/bv[height={h}]/"
            f"bv[height<={h}]/bv*[height<={h}]/b[height<={h}]/bv/b"
        )
    if format_id and re.fullmatch(r"[A-Za-z0-9._-]+", format_id):
        video_fmt = f"{format_id}/" + video_fmt
    if remote:
        # Do not download anything: resolve direct stream URLs; FFmpeg then reads only the needed time range.
        _set(job, stage="video", message="Looking up the video…")
        def resolve(fmt: str) -> dict:
            with yt_dlp.YoutubeDL({**base_opts(fmt, "x"), "skip_download": True}) as ydl:
                inf = ydl.extract_info(url, download=False)
            if not inf or not inf.get("url"):
                raise RuntimeError("yt-dlp returned no direct stream URL.")
            return inf
        def hdrs(inf: dict) -> str:
            return "".join(f"{k}: {v}\r\n" for k, v in (inf.get("http_headers") or {}).items())
        try:
            if media_mode == "audio":
                _set(job, stage="audio", message="Looking up the audio…")
                ainfo = resolve(_audio_fmt(h, audio_lang))
                return {"video": None, "audio": ainfo["url"], "remote": True,
                        "vheaders": "", "aheaders": hdrs(ainfo),
                        "height": h, "duration": ainfo.get("duration"),
                        "source_kbps": ainfo.get("abr") or ainfo.get("tbr"),
                        "title": ainfo.get("title") or ""}
            info = resolve(video_fmt)
            ainfo = None
            if media_mode != "video" and ((info.get("acodec") or "none") == "none" or (audio_lang and info.get("language") != audio_lang)):
                ainfo = resolve(_audio_fmt(h, audio_lang))
        except yt_dlp.utils.DownloadError as exc:
            raise RuntimeError("Could not look up the video.\n\n" + explain_error(str(exc)))
        return {"video": info["url"], "audio": ainfo["url"] if ainfo else None, "remote": True,
                "vheaders": hdrs(info), "aheaders": hdrs(ainfo) if ainfo else "",
                "height": int(info.get("height") or h), "duration": info.get("duration"),
                "source_kbps": info.get("vbr") or info.get("tbr"),
                "title": info.get("title") or ""}

    if media_mode == "audio":
        _set(job, stage="audio", message="Downloading audio…")
        try:
            ainfo, apath = fetch(_audio_fmt(h, audio_lang), "audio")
        except yt_dlp.utils.DownloadError as exc:
            raise RuntimeError("Could not download the audio.\n\n" + explain_error(str(exc)))
        return {"video": None, "audio": apath, "height": h,
                "source_kbps": ainfo.get("abr") or ainfo.get("tbr"),
                "duration": ainfo.get("duration"), "title": ainfo.get("title") or ""}

    _set(job, stage="video", message="Looking up the video…")
    try:
        info, vpath = fetch(video_fmt, "video")
    except yt_dlp.utils.DownloadError as exc:
        raise RuntimeError("Could not download the video.\n\n" + explain_error(str(exc)))

    has_audio = (info.get("acodec") or "none") != "none" and (not audio_lang or info.get("language") == audio_lang)
    apath = None
    if media_mode != "video" and not has_audio:
        _set(job, stage="audio", message="Downloading audio…")
        try:
            _, apath = fetch(_audio_fmt(h, audio_lang), "audio")
        except yt_dlp.utils.DownloadError as exc:
            raise RuntimeError("Could not download the audio.\n\n" + explain_error(str(exc)))
    return {"video": vpath, "audio": apath, "height": int(info.get("height") or h),
            "source_kbps": info.get("vbr") or info.get("tbr"),
            "duration": info.get("duration"), "title": info.get("title") or ""}


def _clean_err(text: str) -> str:
    """Replace long stream URLs and keep the lines that explain the failure."""
    text = re.sub(r"https?://\S+", "<url>", text)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    key = [l for l in lines if re.search(r"error|fail|not found|invalid|refused|denied|protocol|ssl|tls|unable|forbidden|server returned|timed out|no such|unsupported|http", l, re.I)]
    return "\n".join((key or lines)[:6])


# Local pass-through: FFmpegKit builds often cannot open https URLs, but can read plain http.
# This tiny loopback server fetches the real stream (with Range support) and hands it to FFmpeg.
_PROXY = {"server": None, "routes": {}}


def _open_upstream(url: str, headers: dict, job: dict | None):
    import urllib.request

    resp = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)
    sock = getattr(getattr(resp.fp, "raw", None), "_sock", None)
    if job is not None and sock is not None:
        job.setdefault("socks", set()).add(sock)         # so cancel can interrupt a slow read
    return resp


def _count_bytes(job: dict, n: int) -> None:
    """Called for every chunk FFmpeg pulls through the loopback: updates the progress display."""
    job["bytes"] = job.get("bytes", 0) + n
    now = time.time()
    if now - job.get("_last_tick", 0) < 0.3:
        return
    job["_last_tick"] = now
    idx, total = job.get("clip_index", 1), job.get("clip_total", 1)
    seconds, done = job.get("clip_seconds") or 0, 0.0
    try:    # FFmpeg appends out_time_us=... lines as it writes the clip
        times = re.findall(r"out_time_us=(\d+)", Path(job["progress_file"]).read_text()[-600:])
        done = min(int(times[-1]) / 1e6, seconds) if times else 0.0
    except (KeyError, OSError):
        pass
    pct = 8 + int(88 * (idx - 1 + (done / seconds if seconds else 0)) / total)
    made = f"{int(done)} of {seconds} s ready" if done else "preparing"
    _set(job, percent=pct, message=f"Clip {idx} of {total}: {made} · {job['bytes'] / 1048576:.1f} MB downloaded")


def _is_hls(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".m3u8")


def _local_url(port: int, url: str, headers: dict, job: dict | None, default_ext: str = "") -> str:
    """Register an upstream URL and return its loopback address.

    FFmpeg's HLS reader rejects names without a familiar extension, so the address keeps one.
    """
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    if ext not in (".m3u8", ".ts", ".mp4", ".m4s", ".m4a", ".m4v", ".aac", ".webm", ".vtt", ".key"):
        ext = default_ext
    # Same URL, same token: re-reading a long playlist does not grow the table.
    token = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32] + ext
    _PROXY["routes"][token] = (url, headers, job)
    return f"http://127.0.0.1:{port}/{token}"


def _rewrite_playlist(text: str, base: str, port: int, headers: dict, job: dict | None) -> str:
    """Point every link in an HLS playlist back at the loopback, so FFmpeg never sees https."""
    master = "#EXT-X-STREAM-INF" in text

    def local(link: str, default_ext: str) -> str:
        return _local_url(port, urljoin(base, link), headers, job, default_ext)

    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):     # init segments, keys, alternate audio: URI="..."
            def attr(m, tag=line.split(":", 1)[0]):
                ext = {"#EXT-X-KEY": ".key", "#EXT-X-MAP": ".mp4"}.get(tag, ".m3u8")
                return f'URI="{local(m.group(1), ext)}"'
            line = re.sub(r'URI="([^"]*)"', attr, line)
        elif line:
            line = local(line, ".m3u8" if master else ".ts")
        out.append(line)
    return "\n".join(out) + "\n"


def _start_proxy() -> int:
    import http.server
    import socketserver
    import urllib.error

    if _PROXY["server"] is None:
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                import socket
                try:     # small send buffer: writes block until FFmpeg reads, which pauses the download
                    self.request.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
                except OSError:
                    pass
                super().setup()

            def log_message(self, *a):
                pass

            def _plain(self, status: int, ctype: str = "", body: bytes = b"", head: bool = False):
                self.send_response(status)
                if ctype:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body and not head:
                    self.wfile.write(body)

            def _serve(self, head: bool):
                route = _PROXY["routes"].get(self.path.strip("/"))
                if not route:
                    self.send_error(404)
                    return
                upstream, headers, pjob = route
                if pjob is not None and pjob.get("cancel"):
                    self._plain(410)
                    return
                playlist = self.path.endswith(".m3u8")
                asked = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", ""))
                start = int(asked.group(1)) if asked else 0
                last = int(asked.group(2)) if asked and asked.group(2) else None

                piece = [512 * 1024]

                def fetch(pos: int):
                    h = dict(headers)
                    if not playlist:
                        end = pos + piece[0] - 1
                        piece[0] = min(piece[0] * 2, CHUNK_BYTES)
                        h["Range"] = f"bytes={pos}-{end if last is None else min(end, last)}"
                    return _open_upstream(upstream, h, pjob)

                try:
                    resp = fetch(start)
                except urllib.error.HTTPError as e:
                    self._plain(e.code)
                    return
                except Exception:
                    self._plain(502)
                    return
                try:
                    if playlist:
                        with resp:
                            text = resp.read().decode("utf-8", "replace")
                            body = _rewrite_playlist(text, resp.geturl(), self.server.server_address[1],
                                                     headers, pjob).encode("utf-8")
                        self._plain(200, "application/vnd.apple.mpegurl", body, head)
                        return
                    total = re.search(r"/(\d+)$", resp.headers.get("Content-Range") or "")
                    stop = None
                    if resp.status == 206 and total:        # fetched in pieces, served as one stream
                        size = int(total.group(1))
                        stop = size if last is None else min(last + 1, size)
                        self.send_response(206 if asked else 200)
                        self.send_header("Content-Length", str(stop - start))
                        if asked:
                            self.send_header("Content-Range", f"bytes {start}-{stop - 1}/{size}")
                    else:
                        self.send_response(resp.status)
                        if resp.headers.get("Content-Length"):
                            self.send_header("Content-Length", resp.headers["Content-Length"])
                        else:
                            self.close_connection = True
                    if resp.headers.get("Content-Type"):
                        self.send_header("Content-Type", resp.headers["Content-Type"])
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    if head:
                        return
                    pos = start
                    while True:
                        got = 0
                        with resp:
                            while True:
                                chunk = resp.read(64 * 1024)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                got += len(chunk)
                                if pjob is not None:
                                    if pjob.get("cancel"):
                                        self.close_connection = True
                                        return
                                    _count_bytes(pjob, len(chunk))
                        pos += got
                        if stop is None or pos >= stop:
                            return
                        if not got:
                            self.close_connection = True
                            return
                        resp = fetch(pos)
                except Exception:                # FFmpeg hung up, or the connection dropped
                    self.close_connection = True
                finally:
                    resp.close()

            def do_GET(self):
                self._serve(False)

            def do_HEAD(self):
                self._serve(True)

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        _PROXY["server"] = srv
    return _PROXY["server"].server_address[1]


def _proxify(src: dict, job: dict | None = None) -> dict:
    port = _start_proxy()

    def wrap(url, header_text):
        hdrs = {}
        for line in (header_text or "").split("\r\n"):
            if ": " in line:
                k, v = line.split(": ", 1)
                hdrs[k] = v
        return _local_url(port, url, hdrs, job, ".m3u8" if _is_hls(url) else "")

    out = dict(src)
    if src.get("video"):
        out["video"] = wrap(src["video"], src.get("vheaders"))
    if src.get("audio"):
        out["audio"] = wrap(src["audio"], src.get("aheaders"))
    out["vheaders"] = out["aheaders"] = ""
    return out


def _encode_clip(src: dict, clip: dict, codec: str, encoders: list, out: Path, media_mode: str = "both") -> str:
    if media_mode == "audio":
        return _encode_clip_with(src, clip, codec, encoders, out, media_mode="audio")
    try:
        return _encode_clip_with(src, clip, codec, encoders, out, media_mode=media_mode)
    except RuntimeError as exc:
        if codec != "h265":
            raise
        print("H.265 encode failed, falling back to H.264:", _clean_err(str(exc))[:300], file=sys.stderr)
        return _encode_clip_with(src, clip, "h264", pick_encoders("h264"), out, media_mode=media_mode)


def _encode_clip_with(src: dict, clip: dict, codec: str, encoders: list, out: Path, media_mode: str = "both") -> str:
    start, end = clip["start_sec"], clip["end_sec"]
    dur = end - start
    if media_mode == "audio":
        args = ["-hide_banner", "-loglevel", "error", "-y"]
        job = _ACTIVE["job"]
        progress = out.with_suffix(".progress")
        if job is not None:
            job["clip_seconds"], job["progress_file"] = dur, str(progress)
            args += ["-progress", str(progress)]
        if src.get("remote"):
            args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
            if src.get("aheaders"):
                args += ["-headers", src["aheaders"]]
        args += ["-ss", str(start), "-i", str(src["audio"]), "-t", str(dur),
                 "-vn", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                 "-movflags", "+faststart", "-f", "mp4", str(out)]
        try:
            run_ffmpeg(args)
            if not out.is_file() or out.stat().st_size == 0:
                raise RuntimeError("FFmpeg produced an empty audio file.")
            run_ffmpeg(["-hide_banner", "-loglevel", "error", "-i", str(out), "-t", "5", "-map", "0:a:0", "-f", "null", "-"],
                       timeout=300)
            return "aac"
        except RuntimeError:
            try:
                out.unlink()
            except OSError:
                pass
            raise
        finally:
            progress.unlink(missing_ok=True)
    kbps = bitrate_kbps(codec, src["height"])
    if src.get("source_kbps"):        # never spend far more bits than the original has
        kbps = min(kbps, max(150, int(src["source_kbps"] * 1.5)))
    errors: list[str] = []
    for encoder, template in encoders:
        enc_args = [a.format(kbps=kbps) for a in template]
        if encoder == "copy":
            enc_args = ["-avoid_negative_ts", "make_zero"]
        args = ["-hide_banner", "-loglevel", "error", "-y"]
        job = _ACTIVE["job"]
        progress = out.with_suffix(".progress")
        if job is not None:
            job["clip_seconds"], job["progress_file"] = dur, str(progress)
            args += ["-progress", str(progress)]
        if src.get("remote"):
            args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
            if src.get("vheaders"):
                args += ["-headers", src["vheaders"]]
        off = float(src.get("audio_offset") or 0)      # >0: sound plays later, <0: sound plays earlier
        # A positive offset delays the audio input; a negative one delays the video input instead,
        # so no timestamp ever becomes negative.
        if off < 0:
            args += ["-itsoffset", f"{-off:.3f}"]
        args += ["-ss", str(start), "-i", str(src["video"])]
        separate_audio = bool(src["audio"]) or off != 0
        if separate_audio:
            if src.get("remote") and src.get("aheaders") and src["audio"]:
                args += ["-headers", src["aheaders"]]
            elif src.get("remote") and src.get("vheaders"):
                args += ["-headers", src["vheaders"]]
            if off > 0:
                args += ["-itsoffset", f"{off:.3f}"]
            args += ["-ss", str(start), "-i", str(src["audio"] or src["video"])]
        if media_mode == "video":
            args += ["-t", str(dur), "-map", "0:v:0", "-an",
                     "-c:v", encoder, *enc_args,
                     "-movflags", "+faststart", "-f", "mp4", str(out)]
        else:
            args += ["-t", str(dur), "-map", "0:v:0", "-map", "1:a:0" if separate_audio else "0:a:0?",
                     "-c:v", encoder, *enc_args,
                     "-c:a", "aac", "-b:a", "64k" if src["height"] <= 240 else "160k", "-ar", "48000",
                     "-movflags", "+faststart", "-f", "mp4", str(out)]
        try:
            run_ffmpeg(args)
            if not out.is_file() or out.stat().st_size == 0:
                raise RuntimeError("FFmpeg produced an empty file.")
            # Light check: the start of the output must decode.
            run_ffmpeg(["-hide_banner", "-loglevel", "error", "-i", str(out), "-t", "5", "-map", "0:v:0", "-f", "null", "-"],
                       timeout=300)
            return encoder
        except RuntimeError as exc:
            errors.append(f"[{encoder}] {_clean_err(str(exc))[-700:]}")
            try:
                out.unlink()
            except OSError:
                pass
        finally:
            progress.unlink(missing_ok=True)
    raise RuntimeError("Encoding failed with every available encoder.\n\n" + "\n\n".join(errors))


def _run_job(job: dict, url: str, clips: list[dict], codec: str, height: int, partial: bool = False, format_id: str | None = None, download_only: bool = False, audio_lang: str | None = None, media_mode: str = "both") -> None:
    if media_mode not in ("both", "audio", "video"):
        media_mode = "both"
    workdir: Path = job["workdir"]
    locked = False
    try:
        while not locked:                # a cancelled job may still be winding down
            _check_cancel(job)
            locked = RUN_LOCK.acquire(timeout=0.3)
        _ACTIVE["job"] = job
        _set(job, state="running", message="Starting…", percent=2)
        if download_only:
            if media_mode == "audio":
                _set(job, message="Downloading full audio…", percent=5)
                src = _download_sources(url, workdir, height, job, copy_mode=False, format_id=format_id, audio_lang=audio_lang, media_mode="audio")
                _check_cancel(job)
                _set(job, message="Saving M4A…", percent=82)
                safe_title = _safe_filename(src.get("title") or "audio", "audio")
                filename = f"{safe_title}.m4a"
                out = workdir / filename
                used_enc = "aac"
                try:
                    run_ffmpeg(["-hide_banner", "-loglevel", "error", "-y", "-i", str(src["audio"]),
                                "-vn", "-c:a", "copy", "-movflags", "+faststart", "-f", "mp4", str(out)])
                    if not out.is_file() or out.stat().st_size == 0:
                        raise RuntimeError("Empty audio copy")
                except RuntimeError:
                    try:
                        out.unlink()
                    except OSError:
                        pass
                    _set(job, message="Converting audio to M4A…", percent=86)
                    run_ffmpeg(["-hide_banner", "-loglevel", "error", "-y", "-i", str(src["audio"]),
                                "-vn", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", "-f", "mp4", str(out)])
                    if not out.is_file() or out.stat().st_size == 0:
                        raise RuntimeError("Could not package the downloaded audio as M4A.")
                try:
                    Path(src["audio"]).unlink()
                except OSError:
                    pass
                _set(
                    job,
                    state="done",
                    message=f"Done. Full audio ready ({used_enc}).",
                    percent=100,
                    path=str(out),
                    filename=filename,
                    mime="audio/mp4",
                    size=out.stat().st_size,
                    codec=used_enc,
                    files=[{"name": filename, "path": str(out), "size": out.stat().st_size}],
                )
                return

            _set(job, message="Downloading full video…", percent=5)
            src = _download_sources(url, workdir, height, job, copy_mode=False, format_id=format_id, audio_lang=audio_lang, media_mode=media_mode)
            _check_cancel(job)
            _set(job, message="Saving MP4…", percent=82)
            safe_title = _safe_filename(src.get("title") or "video", "video")
            filename = f"{safe_title}.mp4"
            out = workdir / filename
            args = ["-hide_banner", "-loglevel", "error", "-y", "-i", str(src["video"])]
            if media_mode == "video":
                args += ["-map", "0:v:0", "-an"]
                tail_copy = ["-c:v", "copy", "-movflags", "+faststart", "-f", "mp4", str(out)]
                tail_enc_extra = ["-movflags", "+faststart", "-f", "mp4", str(out)]
            else:
                if src["audio"]:
                    args += ["-i", str(src["audio"]), "-map", "0:v:0", "-map", "1:a:0"]
                else:
                    args += ["-map", "0:v:0", "-map", "0:a:0?"]
                tail_copy = ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-f", "mp4", str(out)]
                tail_enc_extra = ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-f", "mp4", str(out)]
            mux_args = args + tail_copy
            used_enc = "copy"
            try:
                run_ffmpeg(mux_args)
                if not out.is_file() or out.stat().st_size == 0:
                    raise RuntimeError("Empty muxed output")
            except RuntimeError:
                try:
                    out.unlink()
                except OSError:
                    pass
                _set(job, message="Remux failed — encoding video to MP4…", percent=86)
                encoders = pick_encoders("h265")
                # Encode full video without forcing -t if duration is unknown
                enc_done = False
                kbps = bitrate_kbps("h265", src["height"])
                for enc_name, enc_tpl in encoders:
                    try:
                        ea = [a.format(kbps=kbps) for a in enc_tpl]
                        run_ffmpeg(args + ["-c:v", enc_name, *ea, *tail_enc_extra])
                        if out.is_file() and out.stat().st_size > 0:
                            used_enc = enc_name
                            enc_done = True
                            break
                    except RuntimeError:
                        try:
                            out.unlink()
                        except OSError:
                            pass
                if not enc_done:
                    raise RuntimeError("Could not package the downloaded video as MP4.")
            for p in (src["video"], src["audio"]):
                if p:
                    try:
                        Path(p).unlink()
                    except OSError:
                        pass
            _set(
                job,
                state="done",
                message=f"Done. Full video ready ({used_enc}).",
                percent=100,
                path=str(out),
                filename=filename,
                mime="video/mp4",
                size=out.stat().st_size,
                codec=used_enc,
                files=[{"name": filename, "path": str(out), "size": out.stat().st_size}],
            )
            return
        encoders = pick_encoders(codec)
        copy_mode = codec == "none"

        used: list[str] = []

        def encode_all(src: dict) -> list:
            src = {**src, "audio_offset": job.get("audio_offset", 0)}
            if src["duration"]:
                late = [c for c in clips if c["start_sec"] >= src["duration"]]
                if late:
                    raise ValueError(f"A clip starts at {late[0]['start']}, but the video is only "
                                     f"{int(src['duration'] // 60)}:{int(src['duration'] % 60):02d} long.")
            outs: list[tuple[Path, str]] = []
            job["bytes"] = 0
            for index, clip in enumerate(clips, 1):
                _check_cancel(job)
                job["clip_index"], job["clip_total"] = index, len(clips)
                _set(job, message=f"{'Cutting' if copy_mode else 'Encoding'} clip {index} of {len(clips)} ({CODECS[codec]['label']})…",
                     percent=(60 + int(38 * (index - 1) / len(clips))) if job.get("full")
                     else 8 + int(88 * (index - 1) / len(clips)))
                ext = "m4a" if media_mode == "audio" else "mp4"
                name = f"{index:02d}_{_safe_filename(clip['label'], f'clip_{index:02d}')}.{ext}"
                out = workdir / name
                used.append(_encode_clip(src, clip, codec, encoders, out, media_mode=media_mode))
                outs.append((out, name))
            return outs

        outputs = None
        if partial:
            # Fetch only the requested time ranges. One more try with fresh links if it fails.
            for attempt in (1, 2):
                try:
                    rsrc = _download_sources(url, workdir, height, job, copy_mode, remote=True, format_id=format_id, audio_lang=audio_lang, media_mode=media_mode)
                    outputs = encode_all(_proxify(rsrc, job))
                    break
                except (Cancelled, ValueError):
                    raise
                except Exception as exc:
                    print("Partial fetch failed:", _clean_err(repr(exc))[:900], file=sys.stderr)
                    if attempt == 2:
                        raise RuntimeError(explain_error(str(exc)))
                    used.clear()
                    _set(job, message="Trying again with fresh links…", percent=8)
        else:
            job["full"] = True
            _set(job, message="Downloading the full video…", percent=5)
            src = _download_sources(url, workdir, height, job, copy_mode, format_id=format_id, audio_lang=audio_lang, media_mode=media_mode)
            _check_cancel(job)
            outputs = encode_all(src)
            for p in (src["video"], src["audio"]):
                if p:
                    try:
                        Path(p).unlink()
                    except OSError:
                        pass
        _set(job, message="Packaging the result…", percent=98)
        if len(outputs) == 1:
            if media_mode == "audio":
                path, name, mime = outputs[0][0], "clip.m4a", "audio/mp4"
            else:
                path, name, mime = outputs[0][0], "clip.mp4", "video/mp4"
        else:
            zname = "audio_clips.zip" if media_mode == "audio" else "video_clips.zip"
            path, name, mime = workdir / zname, zname, "application/zip"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:   # mp4 is already compressed
                archive.writestr("README.txt", f"Generated by Local Video Clipper.\nCodec: {CODECS[codec]['label']}\n")
                for file_path, n in outputs:
                    archive.write(file_path, n)
        _set(job, state="done", message="Done." + (f" Encoded with {', '.join(sorted(set(used)))}." if used else "")
             + (f" Downloaded {job['bytes'] / 1048576:.1f} MB." if job.get("bytes") else ""), percent=100, path=str(path), filename=name,
             mime=mime, size=path.stat().st_size, codec=codec,
             files=[{"name": n, "path": str(fp), "size": fp.stat().st_size} for fp, n in outputs])
    except ValueError as exc:
        _set(job, state="error", message=str(exc))
        shutil.rmtree(workdir, ignore_errors=True)
    except Cancelled:
        shutil.rmtree(workdir, ignore_errors=True)
    except Exception as exc:
        print("Clip error:", repr(exc), file=sys.stderr)
        _set(job, state="error", message=str(exc)[:5000])
        shutil.rmtree(workdir, ignore_errors=True)
    finally:
        if job["state"] == "done" and not job.get("cancel"):
            (workdir / "cookies.txt").unlink(missing_ok=True)
            _save_job(job)
        else:
            shutil.rmtree(workdir, ignore_errors=True)
        job["finished"] = True
        job.pop("socks", None)
        if locked:
            _ACTIVE["job"] = None
            RUN_LOCK.release()


# --------------------------------------------------------------------------- routes

def error_response(message: str, status: int = 400):
    response = jsonify(error=message)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
@app.get("/index.html")
def index():
    return send_from_directory(str(ROOT), "index.html", mimetype="text/html")


@app.get("/health")
def health():
    info: dict = {"cookies": COOKIES_FILE.is_file(), "native_ffmpeg": _native_ffmpeg is not None, "native_ffmpeg_error": _native_ffmpeg_error, "python": sys.version.split()[0]}
    try:
        import yt_dlp
        info["yt_dlp"] = yt_dlp.version.__version__
        try:
            import yt_dlp_ejs
            info["yt_dlp_ejs"] = yt_dlp_ejs.version
        except Exception:
            info["yt_dlp_ejs"] = None
    except Exception as exc:
        info["yt_dlp_error"] = str(exc)
    try:
        info["js_runtimes"] = sorted(js_runtimes(load_settings()))
        info["quickjs_selftest"] = qjs_selftest()
        info["encoders"] = sorted(n for c in CODECS.values() for n, _ in c["candidates"] if n != "copy" and n in available_encoders())
        info["ok"] = bool(info["encoders"]) and "yt_dlp_error" not in info
    except Exception as exc:
        info["ok"] = False
        info["ffmpeg_error"] = str(exc)
    return jsonify(info)


@app.get("/cookies")
def cookies_state():
    return jsonify(present=COOKIES_FILE.is_file(), size=COOKIES_FILE.stat().st_size if COOKIES_FILE.is_file() else 0)


@app.post("/cookies")
def cookies_save():
    text = request.get_data(as_text=True) or ""
    if not valid_cookie_text(text):
        return error_response("That does not look like a Netscape-format cookies.txt (tab-separated, 7 fields per line).")
    COOKIES_FILE.write_text(text, encoding="utf-8")
    try:
        COOKIES_FILE.chmod(0o600)
    except OSError:
        pass
    return jsonify(present=True, size=COOKIES_FILE.stat().st_size)


@app.delete("/cookies")
def cookies_delete():
    try:
        COOKIES_FILE.unlink()
    except FileNotFoundError:
        pass
    return jsonify(present=False, size=0)


def _probe(url: str, clips: list[dict]) -> dict:
    try:
        import yt_dlp
    except Exception as exc:
        raise RuntimeError(f"yt-dlp could not be imported: {exc}")
    workdir = Path(tempfile.mkdtemp(prefix="local-clipper-probe-"))
    try:
        opts = {"format": "bv*/b", "noplaylist": True, "quiet": True, "no_warnings": True, "noprogress": True,
                "socket_timeout": 30, "retries": 3, "cachedir": False, "skip_download": True,
                **_ytdlp_extra_opts(workdir)}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise RuntimeError("Could not look up the video.\n\n" + explain_error(str(exc)))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if not info:
        raise RuntimeError("yt-dlp returned no data for this URL.")
    duration = float(info.get("duration") or 0)
    if duration:
        late = [c for c in clips if c["start_sec"] >= duration]
        if late:
            raise ValueError(f"A clip starts at {late[0]['start']}, but the video is only "
                             f"{int(duration // 60)}:{int(duration % 60):02d} long.")
    fmts = info.get("formats") or []

    def rate(f: dict) -> tuple[float, bool]:      # bytes per second, exact?
        size = f.get("filesize")
        if size and duration:
            return float(size) / duration, True
        approx = f.get("filesize_approx")
        if approx and duration:
            return float(approx) / duration, False
        if f.get("tbr"):
            return float(f["tbr"]) * 125.0, False
        return 0.0, False

    def display_res(f: dict) -> tuple[int, bool]:
        """Return (label_resolution, is_portrait). Portrait 1080x1920 -> (1080, True)."""
        h = int(f.get("height") or 0)
        w = int(f.get("width") or 0)
        if w > 0 and h > w:
            return w, True
        return h, False

    def codec_label(vcodec: str) -> str:
        vc = (vcodec or "").lower()
        if vc.startswith(("avc1", "h264")):
            return "H.264"
        if vc.startswith(("vp09", "vp9")):
            return "VP9"
        if vc.startswith(("av01", "av1")):
            return "AV1"
        if vc.startswith(("hev1", "hvc1", "h265")):
            return "H.265"
        return vc.split(".")[0].upper() if vc and vc != "none" else ""

    def usable_stream(f: dict) -> bool:
        proto = (f.get("protocol") or "").lower()
        if proto in ("mhtml",):
            return False
        if not f.get("url"):
            return False
        return True

    languages: dict[str, bool] = {}                  # code -> is the original
    for f in fmts:
        code = f.get("language")
        if code and (f.get("acodec") or "none") != "none" and (f.get("language_preference") or -1) > -10:
            languages[code] = languages.get(code, False) or (f.get("language_preference") or -1) >= 10

    # Videos with dubs list each language separately: keep only the original sound.
    top = max((f.get("language_preference") or -1 for f in fmts if (f.get("acodec") or "none") != "none"), default=-1)
    fmts = [f for f in fmts
            if (f.get("acodec") or "none") == "none" or (f.get("language_preference") or -1) == top]

    videos = [
        f for f in fmts
        if usable_stream(f)
        and int(f.get("height") or 0) > 0
        and (f.get("vcodec") or "none") != "none"
    ]
    audios = [
        f for f in fmts
        if usable_stream(f)
        and (f.get("vcodec") or "none") == "none"
        and (f.get("acodec") or "none") != "none"
    ]
    audios.sort(key=lambda f: (f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0), reverse=True)
    if audios:
        a_rate, a_exact = rate(audios[0])
        if a_rate <= 0:
            a_rate, a_exact = 16000.0, False
    else:
        a_rate, a_exact = 16000.0, False

    small_rate, small_exact = rate(audios[-1]) if audios else (0.0, False)
    if small_rate <= 0:
        small_rate, small_exact = a_rate, a_exact

    grouped: dict[int, list[dict]] = {}
    for f in videos:
        label_h, _ = display_res(f)
        grouped.setdefault(label_h, []).append(f)

    options = []
    for label_h in sorted(grouped, reverse=True):
        cands = grouped[label_h]
        cands.sort(key=lambda f: (
            (f.get("vcodec") or "").startswith("avc1"),
            int(f.get("fps") or 0),
            not (f.get("protocol") or "").startswith("m3u8"),
            rate(f)[0],
        ), reverse=True)
        best = cands[0]
        actual_h = int(best.get("height") or label_h)
        _, is_portrait = display_res(best)
        v_rate, v_exact = rate(best)
        has_audio = (best.get("acodec") or "none") != "none"
        low = actual_h <= 240
        per_sec = v_rate + (0.0 if has_audio else small_rate if low else a_rate)
        exact = bool(v_exact and (has_audio or (small_exact if low else a_exact)) and per_sec > 0)
        sizes = []
        for c in clips:
            end = min(c["end_sec"], duration) if duration else c["end_sec"]
            # +5 s: fetching starts at an earlier keyframe. +0.5 MB: stream index and read-ahead.
            sizes.append(int(per_sec * (max(end - c["start_sec"], 0) + 5)) + 512 * 1024)
        options.append({
            "height": actual_h,
            "label_height": label_h,
            "width": int(best.get("width") or 0),
            "portrait": is_portrait,
            "format_id": str(best.get("format_id") or ""),
            "vcodec": codec_label(best.get("vcodec") or ""),
            "has_avc1": any((c.get("vcodec") or "").startswith("avc1") for c in cands),
            "fps": best.get("fps"),
            "total_bytes": sum(sizes),
            "clip_bytes": sizes,
            "video_bytes": int(per_sec * duration),
            "approximate": not exact,
        })
    if not options:
        raise RuntimeError("No video formats were found for this URL.")
    return {"title": info.get("title") or "", "duration": duration, "options": options,
            "languages": [{"code": c, "original": o} for c, o in sorted(languages.items(), key=lambda x: (not x[1], x[0]))]}


@app.post("/probe")
def probe():
    data = request.get_json(silent=True) or {}
    try:
        url = validate_youtube_url(data.get("url", ""))
        if bool(data.get("download_only", False)):
            clips = []
        else:
            clips = parse_clip_lines("\n".join(
                f"{i.get('start', '')} - {i.get('end', '')} | {i.get('label', '')} | {i.get('title', '')}"
                for i in data.get("clips", []) if isinstance(i, dict))) if isinstance(data.get("clips"), list) else parse_clip_lines("")
        return jsonify(_probe(url, clips))
    except ValueError as exc:
        return error_response(str(exc), 400)
    except Exception as exc:
        return error_response(str(exc)[:3000], 500)


@app.post("/clip")
def clip():
    if not request.is_json:
        return error_response("Send JSON with url, clips, and codec.")
    data = request.get_json(silent=True) or {}
    try:
        url = validate_youtube_url(data.get("url", ""))
        download_only = bool(data.get("download_only", False))
        if download_only:
            clips = []
        elif isinstance(data.get("clips"), list):
            if not data["clips"]:
                raise ValueError("Enter at least one clip.")
            if len(data["clips"]) > MAX_CLIPS:
                raise ValueError(f"You can submit at most {MAX_CLIPS} clips at once.")
            lines = []
            for i, item in enumerate(data["clips"], 1):
                if not isinstance(item, dict):
                    raise ValueError(f"Clip {i} is invalid.")
                lines.append(f"{item.get('start', '')} - {item.get('end', '')} | {item.get('label', '')} | {item.get('title', '')}")
            clips = parse_clip_lines("\n".join(lines))
        else:
            clips = parse_clip_lines(data.get("clips_text", ""))
        codec = str(data.get("codec", "h265")).lower().strip()
        try:
            height = int(data.get("height", DEFAULT_HEIGHT))
        except (TypeError, ValueError):
            height = DEFAULT_HEIGHT
        if not 100 <= height <= 4320:
            height = DEFAULT_HEIGHT
        try:
            audio_offset = max(-2.0, min(float(data.get("audio_offset", 0)), 2.0))
        except (TypeError, ValueError):
            audio_offset = 0.0
        try:
            expected = max(0, min(int(float(data.get("expected_bytes", 0))), 50 * 1024**3))
        except (TypeError, ValueError):
            expected = 0
        pick_encoders(codec)             # fail fast, before anything is downloaded
    except ValueError as exc:
        return error_response(str(exc), 400)
    except Exception as exc:
        return error_response(str(exc), 500)

    _purge_jobs()
    if any(j["state"] in ("queued", "running") for j in list(JOBS.values())):
        return error_response("A clip is already processing. Please wait for it to finish.", 429)
    job_id = uuid.uuid4().hex[:12]
    workdir = RESULTS_DIR / job_id
    workdir.mkdir(parents=True)
    job = {"id": job_id, "state": "queued", "message": "Queued…", "percent": 0, "workdir": workdir,
           "created": time.time(), "updated": time.time(), "cancel": False, "expected": expected, "audio_offset": audio_offset}
    with JOBS_LOCK:
        JOBS[job_id] = job
    raw_fmt_id = str(data.get("format_id") or "").strip()
    format_id = raw_fmt_id if re.fullmatch(r"[A-Za-z0-9._-]+", raw_fmt_id) else None
    raw_lang = str(data.get("audio_lang") or "").strip()
    audio_lang = raw_lang if re.fullmatch(r"[A-Za-z0-9-]{2,20}", raw_lang) else None
    media_mode = str(data.get("media_mode") or "both").lower().strip()
    if media_mode not in ("both", "audio", "video"):
        media_mode = "both"
    threading.Thread(target=_run_job, args=(job, url, clips, codec, height, bool(data.get("partial", True)), format_id, download_only, audio_lang, media_mode), daemon=True, name="clip-job").start()
    response = jsonify(job=job_id)
    response.status_code = 202
    return response


def _public(job: dict) -> dict:
    keys = ("state", "message", "percent", "filename", "size", "mime", "codec", "bytes", "expected", "clip_index", "clip_total")
    out = {k: job[k] for k in keys if k in job}
    if job.get("files") and len(job["files"]) > 1:
        out["files"] = [{"name": f["name"], "size": f["size"]} for f in job["files"]]
    return out


@app.get("/status/<job_id>")
def status(job_id: str):
    _purge_jobs()
    job = JOBS.get(job_id)
    if not job:
        return error_response("Unknown or expired job.", 404)
    r = jsonify(_public(job))
    r.headers["Cache-Control"] = "no-store"
    return r


@app.post("/cancel/<job_id>")
def cancel(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return error_response("Unknown or expired job.", 404)
    _stop_job(job)
    return jsonify(_public(job))


def _file_response(path: Path, mime: str, filename: str):
    """Stream a file in chunks with HTTP Range support, so large zips never sit in memory and
    Android's download manager can resume or retry."""
    from urllib.parse import quote
    size = path.stat().st_size
    start, end, status = 0, size - 1, 200
    rng = request.headers.get("Range", "")
    m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:                                   # suffix range: last N bytes
            start = max(size - int(m.group(2)), 0)
        end = min(end, size - 1)
        if start > end or start >= size:
            resp = make_response("", 416)
            resp.headers["Content-Range"] = f"bytes */{size}"
            return resp
        status = 206
    length = end - start + 1

    def generate():
        with open(path, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(256 * 1024, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk

    safe = re.sub(r'[^A-Za-z0-9._ -]', "_", filename)
    resp = Response(generate() if request.method != "HEAD" else b"", status=status, mimetype=mime)
    resp.headers["Content-Length"] = str(length)
    resp.headers["Accept-Ranges"] = "bytes"
    if status == 206:
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    resp.headers["Content-Disposition"] = f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(filename)}"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/result/<job_id>")
def result(job_id: str):
    job = JOBS.get(job_id)
    if not job or job["state"] != "done":
        return error_response("Result not ready or expired.", 404)
    path = Path(job["path"])
    if not path.is_file():
        return error_response("The result file was removed. Please run the job again.", 410)
    return _file_response(path, job["mime"], job["filename"])


@app.get("/result/<job_id>/<int:index>")
def result_clip(job_id: str, index: int):
    job = JOBS.get(job_id)
    if not job or job["state"] != "done":
        return error_response("Result not ready or expired.", 404)
    files = job.get("files") or []
    if not 1 <= index <= len(files):
        return error_response("No such clip.", 404)
    f = files[index - 1]
    path = Path(f["path"])
    if not path.is_file():
        return error_response("That clip was removed. Please run the job again.", 410)
    return _file_response(path, "video/mp4", f["name"])


# --------------------------------------------------------------------------- transcripts

TRANSCRIPT_DIR = DATA_DIR / "transcripts"
_TRANSCRIPTS: dict[str, dict] = {}       # token -> looked-up video, so each format does not look it up again


def _purge_transcripts() -> None:
    TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
    for folder in TRANSCRIPT_DIR.iterdir():
        try:
            if time.time() - folder.stat().st_mtime > JOB_TTL_SECONDS:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass


@app.post("/transcript/tracks")
def transcript_tracks():
    data = request.get_json(silent=True) or {}
    try:
        url = validate_youtube_url(data.get("url", ""))
        import yt_dlp
        with tempfile.TemporaryDirectory() as tmp:
            opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30, "retries": 3,
                    "cachedir": False, "skip_download": True, "ignore_no_formats_error": True,
                    **_ytdlp_extra_opts(Path(tmp))}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        tracks = transcript.list_tracks(info or {})
        if not tracks:
            return error_response("YouTube did not return a transcript for this video. Refresh and retry; "
                                  "some videos have no captions.", 404)
    except ValueError as exc:
        return error_response(str(exc), 400)
    except Exception as exc:
        return error_response(explain_error(str(exc)), 500)
    while len(_TRANSCRIPTS) >= 5:
        _TRANSCRIPTS.pop(next(iter(_TRANSCRIPTS)))
    token = uuid.uuid4().hex
    _TRANSCRIPTS[token] = {"url": url, "title": info.get("title") or "Transcript", "tracks": tracks, "cues": {}}
    return jsonify(token=token, title=_TRANSCRIPTS[token]["title"], tracks=[t["label"] for t in tracks])


def _fetch_captions(url: str) -> str:
    import yt_dlp
    with tempfile.TemporaryDirectory() as tmp:
        opts = {"quiet": True, "no_warnings": True, "socket_timeout": 30, **_ytdlp_extra_opts(Path(tmp))}
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.urlopen(url).read().decode("utf-8")


def _write_clip_transcripts(folder: Path, fmt: str, title: str, cues: list, code: str,
                            clips: list[dict]) -> tuple[str, list[int]]:
    """One file per clip (zipped when there are several). Returns the name and the clips without speech."""
    made: list[str] = []
    silent: list[int] = []
    for index, clip in enumerate(clips, 1):
        part = transcript.for_clip(cues, clip["start_sec"], clip["end_sec"])
        if not part:
            silent.append(index)
            continue
        if fmt == "srt":
            part = transcript.rebase(part, clip["start_sec"])
        # Same names as the video files, so players pair each subtitle with its clip.
        label = _safe_filename(clip["label"], f"clip_{index:02d}")
        name = f"clip.{fmt}" if len(clips) == 1 else f"{index:02d}_{label}.{fmt}"
        transcript.write(folder / name, fmt, f"{title} ({clip['start']} - {clip['end']})", part, code)
        made.append(name)
    if not made:
        raise ValueError("No speech was found during your clip times.")
    if len(clips) == 1:
        return made[0], silent
    archive_name = f"clip_transcripts_{fmt}.zip"
    with zipfile.ZipFile(folder / archive_name, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in made:
            archive.write(folder / name, name)
            (folder / name).unlink()
    return archive_name, silent


@app.post("/transcript/make")
def transcript_make():
    data = request.get_json(silent=True) or {}
    video = _TRANSCRIPTS.get(str(data.get("token")))
    fmt = str(data.get("format") or "")
    index = data.get("track")
    if not video:
        return error_response("Tap Get transcript again.", 404)
    if fmt not in transcript.FORMATS or not isinstance(index, int) or not 0 <= index < len(video["tracks"]):
        return error_response("Choose a language and a format.")
    clips = None
    if data.get("scope") == "clips":
        text = str(data.get("clips_text") or "")
        if not text.strip():
            return error_response("Enter your clip times in the Clip timestamps box first.")
        try:
            clips = parse_clip_lines(text)
        except ValueError as exc:
            return error_response(str(exc))
    track = video["tracks"][index]
    _purge_transcripts()
    folder = TRANSCRIPT_DIR / uuid.uuid4().hex
    silent: list[int] = []
    try:
        cues = video["cues"].get(index) or transcript.parse_json3(_fetch_captions(track["url"]))
        if not cues:
            return error_response("That transcript came back empty. Refresh and retry.", 502)
        video["cues"][index] = cues
        folder.mkdir(parents=True)
        if clips:
            name, silent = _write_clip_transcripts(folder, fmt, video["title"], cues, track["code"], clips)
        else:
            name = f"{_safe_filename(video['title'], 'transcript')}_{_safe_filename(track['code'], 'text')}.{fmt}"
            transcript.write(folder / name, fmt, video["title"], cues, track["code"])
    except ValueError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, json.JSONDecodeError):
            return error_response("That transcript could not be read. Refresh and retry.", 502)
        return error_response(str(exc))
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        print("Transcript error:", _clean_err(repr(exc))[:600], file=sys.stderr)
        return error_response(explain_error(str(exc)), 500)
    note = f"No speech in clip {', '.join(map(str, silent))}, so it has no file." if silent else ""
    return jsonify(url=f"/transcript/file/{folder.name}/{name}", filename=name, size=(folder / name).stat().st_size,
                   note=note)


@app.get("/transcript/file/<file_id>/<name>")
def transcript_file(file_id: str, name: str):
    _purge_transcripts()
    path = TRANSCRIPT_DIR / file_id / name
    if not re.fullmatch(r"[0-9a-f]{32}", file_id) or name in (".", "..") or not path.is_file():
        return error_response("This file has expired. Make it again.", 404)
    return _file_response(path, transcript.FORMATS.get(path.suffix[1:], "application/zip"), name)


_purge_transcripts()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8765")), threaded=True)
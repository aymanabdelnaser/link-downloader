# -*- coding: utf-8 -*-
"""
نزّل أي فيديو: موقع صغير تشغله على اللابتوب وتفتحه من الموبايل.

Flask + yt-dlp في ملف واحد.
شغّله بـ:  python app.py
"""

import io
import ipaddress
import os
import re
import shutil
import socket
import threading
import time
import uuid
from pathlib import Path
import urllib.request
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import Flask, jsonify, request, send_file

try:
    import yt_dlp
except ImportError:  # pragma: no cover
    raise SystemExit(
        "yt-dlp مش متثبت.\n"
        "شغل start.bat تاني، أو اكتب في الـ cmd:  pip install -r requirements.txt"
    )

APP_DIR = Path(__file__).resolve().parent
DL_DIR = APP_DIR / "downloads"
DL_DIR.mkdir(exist_ok=True)

PORT = int(os.environ.get("PORT", "5000"))
FILE_LIFETIME = 2 * 60 * 60  # الملفات بتتمسح بعد ساعتين

MODES = {
    "best": "أفضل جودة",
    "720": "720p",
    "mp3": "صوت MP3",
    "m4a": "صوت M4A",
}

app = Flask(__name__)

JOBS = {}
JOBS_LOCK = threading.Lock()
DOWNLOAD_SLOTS = threading.Semaphore(3)  # مش أكتر من 3 تحميلات في نفس الوقت


# ---------------------------------------------------------------- ffmpeg

def find_ffmpeg():
    """بندور على ffmpeg.

    لو ffmpeg متثبت على الجهاز (زي اللينكس أو الدوكر) بناخد مجلده، عشان ffprobe
    يبقى موجود معاه. لو مش موجود، بناخد الملف اللي بييجي مع imageio-ffmpeg
    (ملف واحد من غير ffprobe، وده كفاية للتحويل والدمج).
    """
    exe = shutil.which("ffmpeg")
    if exe:
        return os.path.dirname(exe)
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:
        pass
    return None


FFMPEG_DIR = find_ffmpeg()


# ---------------------------------------------------------------- helpers

def lan_ip():
    """أقرب IP لللابتوب على الواي فاي."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"
    finally:
        s.close()


PHONE_BLOCK = """  <details>
    <summary>افتح الصفحة من الموبايل (QR)</summary>
    <p class="url">%%URL%%</p>
    <div class="qrbox">%%QR%%</div>
    <p class="note">الموبايل لازم يكون على نفس الواي فاي بتاع اللابتوب.</p>
  </details>"""


def is_private_host(host):
    """هل الصفحة بتتفتح من شبكة محلية (لابتوب) ولا من النت؟"""
    host = (host or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host.endswith(".local") or "." not in host
    return addr.is_private or addr.is_loopback


def check_url(url):
    """نتأكد إن اللينك معقول قبل ما نبعت أي حاجة لـ yt-dlp."""
    if not url:
        return "حط اللينك الأول."
    if not re.match(r"^https?://", url, re.I):
        return "اللينك لازم يبدأ بـ http:// أو https://"
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return "اللينك مش مفهوم، اتأكد إنك ناسخه كامل."
    private = (
        host == "localhost"
        or host.startswith("127.")
        or host.startswith("192.168.")
        or host.startswith("10.")
        or host.startswith("169.254.")
        or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host)
    )
    if private:
        return "ده لينك داخلي على الشبكة. حط لينك من النت."
    return None


# ---------------------------------------------------------------- تجهيز اللينك

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# باراميترات بتتزود لوحدها في لينكات المشاركة ومالهاش لازمة للتحميل
TRACKING_PARAMS = {
    "fbclid", "gclid", "igsh", "igshid", "si", "mibextid", "is_from_webapp",
    "sender_device", "web_id", "share_id", "feature", "ref", "refsrc",
    "__tn__", "_nc_cat", "_rdr", "sfnsn", "app", "rdid", "share_url",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "_r", "_t",
}

# لينكات قصيرة بتحتاج نتبع التحويل بتاعها الأول
SHORTENER_HOSTS = (
    "vm.tiktok.com", "vt.tiktok.com", "fb.watch", "bit.ly", "t.co",
    "tinyurl.com", "shorturl.at", "rebrand.ly", "cutt.ly", "is.gd",
)

YOUTUBE_HOSTS = (
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
)


class LinkProblem(Exception):
    """لينك مش هينفع نبدأ بيه، والرسالة جاهزة تتعرض للمستخدم."""


def strip_tracking(url):
    """بنشيل باراميترات المشاركة والتتبع من اللينك."""
    parts = urlsplit(url)
    if not parts.query:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    keep = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(keep), ""))


def canonical_video_url(url):
    """بنحوّل أشكال اللينكات اللي yt-dlp مش بيفهمها للشكل اللي بيفهمه."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"

    if host in YOUTUBE_HOSTS:
        m = re.match(r"^/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{6,})", path)
        if m:
            return "https://www.youtube.com/watch?v=%s" % m.group(1)
    if host == "youtu.be":
        vid = path.strip("/").split("/")[0]
        if vid:
            return "https://www.youtube.com/watch?v=%s" % vid

    if host.endswith("instagram.com"):
        m = re.match(r"^/share/(reels?|p|tv)/([A-Za-z0-9_-]+)", path)
        if m:
            kind = "reel" if m.group(1).startswith("reel") else m.group(1)
            return "https://www.instagram.com/%s/%s/" % (kind, m.group(2))
        m = re.match(r"^/(reels?|p|tv)/([A-Za-z0-9_-]+)", path)
        if m:
            kind = "reel" if m.group(1).startswith("reel") else m.group(1)
            return "https://www.instagram.com/%s/%s/" % (kind, m.group(2))

    if host.endswith("facebook.com"):
        # لينك مشاركة فيديو فيه رقم الفيديو نفسه، نقدر نستخدمه على طول
        m = re.match(r"^/share/v/([0-9]{6,})", path)
        if m:
            return "https://www.facebook.com/watch/?v=%s" % m.group(1)

    return url


def fetch_final_url(url, timeout=10, read_bytes=0):
    """بنتبع التحويل لآخر لينك. بيرجع (اللينك النهائي، أول بايتات من الصفحة)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(read_bytes).decode("utf-8", "ignore") if read_bytes else ""
        return resp.geturl(), body


FB_SHARE_PATH = re.compile(r"^/share/[a-z]/[A-Za-z0-9_-]+", re.I)


def resolve_facebook_share(url):
    """لينك مشاركة فيسبوك (share/r/…) بنحاول نوصل منه لرقم الفيديو.

    لو فيسبوك رد بصفحة تسجيل دخول، مفيش رقم بنقدر نوصله، وبنرجع None.
    """
    try:
        final, body = fetch_final_url(url, timeout=12, read_bytes=400000)
    except Exception:
        return None

    for text in (final, body):
        m = re.search(r"facebook\.com/reel/(\d{6,})", text or "")
        if m:
            return "https://www.facebook.com/reel/%s" % m.group(1)
        m = re.search(r'"video_id":"(\d{6,})"', text or "")
        if m:
            return "https://www.facebook.com/watch/?v=%s" % m.group(1)
        m = re.search(r"/videos/(?:[^/\"']+/)?(\d{6,})", text or "")
        if m:
            return "https://www.facebook.com/watch/?v=%s" % m.group(1)
    return None


def path_starts_with_short(host, url):
    """لينكات تيك توك القصيرة بتبقى tiktok.com/t/CODE."""
    return (urlsplit(url).path or "").startswith("/t/")


def prepare_url(url):
    """بيرجع اللينك النهائي اللي هيتسلم لـ yt-dlp، أو يرمي LinkProblem برسالة مفهومة."""
    url = strip_tracking(url.strip())
    host = (urlsplit(url).hostname or "").lower()

    # لينكات قصيرة: نتبع التحويل الأول
    if host in SHORTENER_HOSTS or (host.endswith("tiktok.com") and path_starts_with_short(host, url)):
        try:
            final, _ = fetch_final_url(url)
        except Exception:
            final = None
        if final and final != url:
            url = strip_tracking(final)
            host = (urlsplit(url).hostname or "").lower()

    url = canonical_video_url(url)
    host = (urlsplit(url).hostname or "").lower()
    path = urlsplit(url).path or "/"

    # share/v/ اتحول فوق، فالباقي هنا هو share/r/ و share/p/ اللي محتاجين تسجيل دخول
    if host.endswith("facebook.com") and FB_SHARE_PATH.match(path):
        resolved = resolve_facebook_share(url)
        if not resolved:
            raise LinkProblem(
                "لينك المشاركة القصير ده من فيسبوك مش بيتفتح من السيرفر من غير تسجيل دخول، "
                "ومش بنسجّل دخول بحساب حد. افتح اللينك في المتصفح بتاعك، هتلاقي اللينك "
                "بقى شكله facebook.com/reel/أرقام — انسخ اللينك الطويل ده وحطه هنا."
            )
        url = resolved

    return url


def pick_file(folder, prefer_ext=None):
    """أكبر ملف اتولد في فولدر التحميل (بعد ما نشيل ملفات .part المؤقتة)."""
    files = [p for p in Path(folder).iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
    if not files:
        return None
    if prefer_ext:
        matching = [p for p in files if p.suffix.lower() == "." + prefer_ext]
        if matching:
            files = matching
    return max(files, key=lambda p: p.stat().st_size)


def arabic_error(raw, extra=()):
    """نحوّل رسالة yt-dlp لأكلة عربي مفهومة."""
    t = (" ".join([raw] + list(extra))).lower()
    if "drm" in t:
        return "المحتوى ده محمي بـ DRM، ومش ممكن ينزل بأي طريقة."
    if "sign in to confirm" in t or "not a bot" in t:
        return "يوتيوب شك إن الطلب مش من متصفح عادي وطلب تأكيد. جرّب تاني بعد شوية، أو نزّل من موقع تاني."
    if any(k in t for k in ("private video", "members-only", "login", "log in", "sign in", "cookies", "account")):
        return "المحتوى ده محتاج تسجيل دخول أو حساب، والموقع مش بيسجل دخول. جرّب لينك تاني."
    if "unsupported url" in t:
        return "الموقع ده مش مدعوم. جرّب لينك مباشر للفيديو، أو موقع مشهور زي يوتيوب وفيسبوك وتيك توك."
    if any(k in t for k in ("video unavailable", "unavailable", "not found", "404", "does not exist", "removed", "deleted")):
        return "اللينك مش شغال أو المحتوى اتشال من الموقع."
    if any(k in t for k in ("rate-limit", "rate limit", "429", "too many requests")):
        return "الموقع رفض الطلبات دلوقتي (عدد كبير من الطلبات). استنى شوية وجرّب تاني."
    if "age" in t and ("confirm" in t or "restrict" in t):
        return "المحتوى ده محتاج تأكيد سن، ومش بينزل من غير تسجيل دخول."
    if any(k in t for k in ("timed out", "timeout", "temporary failure", "connection", "network", "getaddrinfo", "ssl", "resolve")):
        return "مشكلة في الاتصال بالنت. اتأكد إن اللابتوب على النت وجرّب تاني."
    if "ffmpeg" in t:
        return "مشكلة في ffmpeg (البرنامج اللي بيحوّل الصوت). اقفل النافذة وشغّل start.bat تاني."
    if "geo" in t and "restrict" in t:
        return "المحتوى ده محجوب في بلدك."
    if "no space" in t or "disk" in t:
        return "المساحة على اللابتوب خلصت. فضّي شوية مساحة وجرّب تاني."
    return "مقدرتش أنزّل اللينك ده. جرّب لينك تاني، أو جرّب جودة تانية."


# ---------------------------------------------------------------- yt-dlp

class CollectingLogger:
    def __init__(self, job):
        self.job = job

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        with JOBS_LOCK:
            self.job.setdefault("errors", []).append(msg)


def make_progress_hook(job):
    def hook(d):
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            got = d.get("downloaded_bytes") or 0
            pct = (got * 100.0 / total) if total else 0.0
            with JOBS_LOCK:
                job.update(
                    state="downloading",
                    percent=round(pct, 1),
                    got=got,
                    total=total,
                    speed=d.get("speed"),
                    eta=d.get("eta"),
                )
        elif status == "finished":
            with JOBS_LOCK:
                job.update(state="converting", percent=100.0)

    return hook


def make_pp_hook(job):
    def hook(d):
        if d.get("status") in ("started", "processing"):
            with JOBS_LOCK:
                job.update(state="converting", percent=100.0)

    return hook


def build_opts(job, mode, outdir):
    opts = {
        "outtmpl": {"default": str(Path(outdir) / "%(title).120s.%(ext)s")},
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": CollectingLogger(job),
        "progress_hooks": [make_progress_hook(job)],
        "postprocessor_hooks": [make_pp_hook(job)],
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "windowsfilenames": True,
        "ignoreerrors": False,
        "nocheckcertificate": False,
    }

    cookies = APP_DIR / "cookies.txt"
    if cookies.exists():
        opts["cookiefile"] = str(cookies)

    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR

    if mode == "best":
        # بنفضّل mp4/h264 عشان يشتغل على أي موبايل
        opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b" if FFMPEG_DIR else "b"
        if FFMPEG_DIR:
            opts["merge_output_format"] = "mp4"
    elif mode == "720":
        opts["format"] = (
            "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]"
            "/bv*[height<=720]+ba/b[height<=720]/bv*+ba/b"
            if FFMPEG_DIR
            else "b[height<=720]/b"
        )
        if FFMPEG_DIR:
            opts["merge_output_format"] = "mp4"
    elif mode in ("mp3", "m4a"):
        opts["format"] = "ba/b"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": mode,
                "preferredquality": "192" if mode == "mp3" else "0",
            }
        ]
    return opts


def run_job(job, url, mode):
    outdir = DL_DIR / job["id"]
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        with DOWNLOAD_SLOTS:
            with JOBS_LOCK:
                job.update(state="starting", percent=0.0)
            with yt_dlp.YoutubeDL(build_opts(job, mode, outdir)) as ydl:
                info = ydl.extract_info(url, download=True)
        path = pick_file(outdir, prefer_ext=mode if mode in ("mp3", "m4a") else None)
        if not path:
            raise RuntimeError("no output file after download")
        title = (info or {}).get("title") or path.stem
        with JOBS_LOCK:
            job.update(
                state="done",
                percent=100.0,
                file=str(path),
                filename=path.name,
                title=title,
                size=path.stat().st_size,
            )
    except Exception as exc:  # noqa: BLE001 - بنعرض أي خطأ بالعربي
        with JOBS_LOCK:
            errors = list(job.get("errors") or [])
        message = arabic_error(str(exc), errors)
        detail = (" / ".join(errors[-2:]) or str(exc)).strip()
        print("[error] %s -> %s | %s" % (job["id"], exc, " / ".join(errors[-3:])))
        with JOBS_LOCK:
            job.update(state="error", error=message, detail=detail[:400])


# ---------------------------------------------------------------- routes

@app.get("/")
def index():
    host = (request.host or "").split(":")[0]
    if is_private_host(host):
        base = "http://%s:%d" % (lan_ip(), PORT)
        return render_page(base, show_phone=True)
    return render_page(request.host_url.rstrip("/"), show_phone=False)


@app.post("/api/start")
def api_start():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    mode = (data.get("mode") or "best").strip()
    if mode not in MODES:
        mode = "best"

    problem = check_url(url)
    if problem:
        return jsonify(error=problem), 400

    try:
        url = prepare_url(url)
    except LinkProblem as exc:
        return jsonify(error=str(exc)), 400

    problem = check_url(url)
    if problem:
        return jsonify(error=problem), 400

    if mode in ("mp3", "m4a") and not FFMPEG_DIR:
        return jsonify(error="تحويل الفيديو لصوت محتاج ffmpeg. اقفل النافذة وشغّل start.bat تاني."), 400

    job = {
        "id": uuid.uuid4().hex[:12],
        "state": "starting",
        "percent": 0.0,
        "mode": mode,
        "url": url,
        "started": time.time(),
        "errors": [],
    }
    with JOBS_LOCK:
        JOBS[job["id"]] = job

    threading.Thread(target=run_job, args=(job, url, mode), daemon=True).start()
    return jsonify(id=job["id"])


@app.get("/api/status/<job_id>")
def api_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="الطلب ده خلص أو مش موجود. ابدأ من الأول."), 404
    with JOBS_LOCK:
        out = {
            "state": job.get("state"),
            "percent": job.get("percent", 0.0),
            "got": job.get("got"),
            "total": job.get("total"),
            "speed": job.get("speed"),
            "eta": job.get("eta"),
            "title": job.get("title"),
            "filename": job.get("filename"),
            "size": job.get("size"),
            "error": job.get("error"),
            "detail": job.get("detail"),
        }
    return jsonify(out)


@app.get("/api/file/<job_id>")
def api_file(job_id):
    job = JOBS.get(job_id)
    if not job or job.get("state") != "done":
        return jsonify(error="الملف لسه مش جاهز."), 404
    path = Path(job.get("file") or "")
    if not path.exists():
        return jsonify(error="الملف اتمسح. نزّله تاني."), 404
    return send_file(path, as_attachment=True, download_name=job["filename"], conditional=True)


@app.get("/favicon.ico")
def favicon():
    return ("", 204)


# ---------------------------------------------------------------- cleanup

def cleaner():
    while True:
        time.sleep(600)
        cutoff = time.time() - FILE_LIFETIME
        for entry in DL_DIR.iterdir():
            try:
                if entry.is_dir() and entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except Exception:
                pass
        with JOBS_LOCK:
            for jid, job in list(JOBS.items()):
                if job.get("started", 0) < cutoff:
                    JOBS.pop(jid, None)


# ---------------------------------------------------------------- page

PAGE = """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b1220">
<title>نزّل أي فيديو</title>
<style>
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  :root{
    --bg:#0b1220; --card:#131c2e; --line:#243149; --text:#eaf0fa;
    --muted:#93a3bd; --accent:#3d7bff; --ok:#1fb673; --err:#ff5d5d;
  }
  body{
    margin:0; background:var(--bg); color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Kufi Arabic",Tahoma,Arial,sans-serif;
    font-size:17px; line-height:1.65;
    padding:22px 16px 40px;
  }
  main{max-width:520px;margin:0 auto}
  h1{font-size:26px;margin:0 0 6px;letter-spacing:-.2px}
  .sub{margin:0 0 22px;color:var(--muted);font-size:15px}
  label.fld{display:block;font-size:14px;color:var(--muted);margin-bottom:8px}
  input[type=url]{
    width:100%; padding:15px 14px; border-radius:14px; font-size:16px;
    background:#0e1626; color:var(--text); border:1px solid var(--line);
    font-family:inherit;
  }
  input[type=url]:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px rgba(61,123,255,.18)}
  .modes{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0 20px}
  .chip{position:relative}
  .chip input{position:absolute;opacity:0;pointer-events:none}
  .chip span{
    display:block;padding:10px 14px;border-radius:999px;font-size:15px;
    border:1px solid var(--line);background:#0e1626;color:var(--muted);
  }
  .chip input:checked + span{background:rgba(61,123,255,.16);border-color:var(--accent);color:#cfe0ff}
  button{
    width:100%;padding:16px;border:0;border-radius:14px;font-size:17px;font-weight:600;
    background:var(--accent);color:#fff;font-family:inherit;
  }
  button:disabled{opacity:.55}
  button.ghost{background:transparent;border:1px solid var(--line);color:var(--muted);font-weight:500;margin-top:10px}
  .card{margin-top:18px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px}
  .hide{display:none}
  .ptitle{font-size:15px;margin-bottom:12px;word-break:break-word}
  .bar{height:10px;border-radius:999px;background:#0a1120;overflow:hidden}
  .bar i{display:block;height:100%;width:0%;background:linear-gradient(90deg,#3d7bff,#5b9bff);transition:width .3s}
  .meta{display:flex;justify-content:space-between;font-size:13px;color:var(--muted);margin-top:8px;gap:10px}
  .hint{font-size:13px;color:var(--muted);margin-top:8px}
  .err{border-color:rgba(255,93,93,.4);background:rgba(255,93,93,.08)}
  .err b{color:#ffb3b3}
  .err p{margin:6px 0 0;font-size:15px}
  .det{font-size:12px;color:#8d9cb4;margin-top:8px;word-break:break-word;direction:ltr;text-align:left;line-height:1.5}
  .ok{border-color:rgba(31,182,115,.4);background:rgba(31,182,115,.08)}
  .ok b{color:#7ef0bb}
  .fname{margin:8px 0 14px;font-size:14px;color:var(--muted);word-break:break-all;direction:ltr;text-align:right}
  a.save{
    display:block;text-align:center;text-decoration:none;padding:16px;border-radius:14px;
    background:var(--ok);color:#04231a;font-weight:700;font-size:17px;
  }
  details{margin-top:22px;border-top:1px solid var(--line);padding-top:16px}
  summary{color:var(--muted);font-size:14px;cursor:pointer}
  .url{font-size:14px;color:#cfe0ff;margin:12px 0 8px;direction:ltr;text-align:right;word-break:break-all}
  .qrbox{background:#fff;border-radius:12px;padding:10px;width:190px;margin:0 auto}
  .qrbox svg{display:block;width:100%;height:auto}
  .note{font-size:13px;color:var(--muted);text-align:center}
  footer{margin-top:26px;font-size:12.5px;color:#6d7c95;text-align:center}
</style>
</head>
<body>
<main>
  <h1>نزّل أي فيديو</h1>
  <p class="sub">حط اللينك، اختار الجودة، واضغط نزّل. الملف بينزل على الموبايل على طول.</p>

  <form id="f" autocomplete="off">
    <label class="fld" for="url">لينك الفيديو</label>
    <input id="url" name="url" type="url" inputmode="url" dir="ltr"
           placeholder="https://..." required>
    <div class="modes" id="modes">
      <label class="chip"><input type="radio" name="mode" value="best" checked><span>أفضل جودة</span></label>
      <label class="chip"><input type="radio" name="mode" value="720"><span>720p</span></label>
      <label class="chip"><input type="radio" name="mode" value="mp3"><span>صوت MP3</span></label>
      <label class="chip"><input type="radio" name="mode" value="m4a"><span>صوت M4A</span></label>
    </div>
    <button id="go" type="submit">نزّل</button>
  </form>

  <section id="prog" class="card hide">
    <div class="ptitle" id="ptitle">بيجهّز...</div>
    <div class="bar"><i id="fill"></i></div>
    <div class="meta"><span id="pct">0%</span><span id="pinfo"></span></div>
    <div class="hint" id="phint"></div>
  </section>

  <section id="err" class="card err hide">
    <b>مش عارف أنزّل ده</b>
    <p id="errmsg"></p>
    <p class="det hide" id="errdetail"></p>
  </section>

  <section id="done" class="card ok hide">
    <b>الملف جاهز</b>
    <p class="fname" id="dname"></p>
    <a id="save" class="save" href="#">احفظ الملف على الموبايل</a>
    <button id="again" class="ghost" type="button">نزّل حاجة تانية</button>
  </section>

%%PHONE%%

  <footer>مش بينفع مع محتوى محمي بـ DRM أو محتاج تسجيل دخول.</footer>
</main>

<script>
const $ = s => document.querySelector(s);
const form = $('#f');
let timer = null, job = null;

function fmtBytes(n){
  if (n === null || n === undefined) return '';
  const u = ['بايت','ك.ب','ميجا','جيجا']; let i = 0; let v = n;
  while (v >= 1024 && i < u.length - 1){ v /= 1024; i++; }
  return (v < 10 && i > 0 ? v.toFixed(1) : Math.round(v)) + ' ' + u[i];
}
function fmtSpeed(n){ return n ? fmtBytes(n) + '/ث' : ''; }
function fmtEta(s){
  if (!s && s !== 0) return '';
  s = Math.round(s);
  if (s < 60) return 'باقي ' + s + ' ث';
  const m = Math.floor(s/60), r = s % 60;
  return 'باقي ' + m + ' د' + (r ? ' ' + r + ' ث' : '');
}
function show(el){ el.classList.remove('hide'); }
function hide(el){ el.classList.add('hide'); }

function reset(){
  clearTimeout(timer); job = null;
  hide($('#prog')); hide($('#err')); hide($('#done'));
  $('#go').disabled = false;
  $('#fill').style.width = '0%';
  $('#pct').textContent = '0%';
  $('#pinfo').textContent = '';
  $('#phint').textContent = '';
  $('#ptitle').textContent = 'بيجهّز...';
}

function fail(msg, detail){
  clearTimeout(timer);
  hide($('#prog'));
  $('#errmsg').textContent = msg || 'حصلت مشكلة، جرّب تاني.';
  const d = $('#errdetail');
  if (detail){ d.textContent = detail; show(d); } else { d.textContent = ''; hide(d); }
  show($('#err'));
  $('#go').disabled = false;
}

function render(d){
  const st = d.state;
  if (d.title) $('#ptitle').textContent = d.title;
  if (st === 'downloading'){
    $('#fill').style.width = (d.percent || 0) + '%';
    $('#pct').textContent = (d.percent || 0).toFixed(0) + '%';
    const bits = [];
    if (d.total) bits.push(fmtBytes(d.got) + ' من ' + fmtBytes(d.total));
    if (d.speed) bits.push(fmtSpeed(d.speed));
    if (d.eta) bits.push(fmtEta(d.eta));
    $('#pinfo').textContent = bits.join(' · ');
    $('#phint').textContent = '';
  } else if (st === 'converting' || st === 'starting'){
    $('#fill').style.width = '100%';
    $('#pct').textContent = '100%';
    $('#pinfo').textContent = '';
    $('#phint').textContent = st === 'converting' ? 'بيحوّل الصوت...' : 'بيجيب بيانات الفيديو...';
  }
}

function finish(d){
  clearTimeout(timer);
  hide($('#prog'));
  $('#dname').textContent = d.filename || '';
  const url = '/api/file/' + job;
  const a = $('#save');
  a.href = url;
  a.setAttribute('download', d.filename || '');
  show($('#done'));
  $('#go').disabled = false;
  setTimeout(() => { try { a.click(); } catch (e) {} }, 350);
}

async function poll(){
  if (!job) return;
  try {
    const r = await fetch('/api/status/' + job, {cache:'no-store'});
    const d = await r.json();
    if (!r.ok) return fail(d.error, d.detail);
    render(d);
    if (d.state === 'done') return finish(d);
    if (d.state === 'error') return fail(d.error, d.detail);
    timer = setTimeout(poll, 900);
  } catch (e) {
    fail('النت قطع بين الموبايل واللابتوب. اتأكد إنك على نفس الواي فاي وجرّب تاني.');
  }
}

form.addEventListener('submit', async e => {
  e.preventDefault();
  const url = $('#url').value.trim();
  const mode = document.querySelector('input[name=mode]:checked').value;
  if (!url) return;
  reset();
  show($('#prog'));
  $('#go').disabled = true;
  $('#ptitle').textContent = 'بيبدأ...';
  try {
    const r = await fetch('/api/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url: url, mode: mode})
    });
    const d = await r.json();
    if (!r.ok) return fail(d.error, d.detail);
    job = d.id;
    poll();
  } catch (e) {
    fail('مش قادر أوصل للابتوب. اتأكد إن النافذة السودة لسه شغالة.');
  }
});

$('#again').addEventListener('click', () => { reset(); $('#url').value = ''; $('#url').focus(); });
</script>
</body>
</html>
"""


def make_qr_svg(data):
    """QR كـ SVG عشان يشتغل من غير صور خارجية."""
    try:
        import qrcode
        import qrcode.image.svg

        img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2)
        buf = io.BytesIO()
        img.save(buf)
        svg = buf.getvalue().decode("utf-8")
        return re.sub(r"<\?xml[^>]*\?>", "", svg).strip()
    except Exception:
        return ""


def render_page(base_url, show_phone=True):
    html = PAGE.replace("%%URL%%", base_url)
    if show_phone:
        phone = PHONE_BLOCK.replace("%%URL%%", base_url).replace("%%QR%%", make_qr_svg(base_url))
    else:
        phone = ""
    return html.replace("%%PHONE%%", phone).replace("%%QR%%", "")


def print_banner(base_url):
    print("")
    print("  ============================================")
    print("   نزّل أي فيديو - شغال")
    print("  ============================================")
    print("")
    print("  افتح على الموبايل:  %s" % base_url)
    print("  افتح على اللابتوب:  http://localhost:%d" % PORT)
    print("")
    if not FFMPEG_DIR:
        print("  ! ffmpeg مش موجود: تحويل الصوت (MP3 / M4A) مش هيشتغل.")
        print("")
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(base_url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
        print("  امسح الكود ده بكاميرا الموبايل عشان تفتح الصفحة.")
    except Exception:
        pass
    print("")
    print("  عشان توقف الموقع: اقفل النافذة دي أو اضغط Ctrl+C")
    print("")


if __name__ == "__main__":
    threading.Thread(target=cleaner, daemon=True).start()
    base = "http://%s:%d" % (lan_ip(), PORT)
    print_banner(base)
    app.run(host="0.0.0.0", port=PORT, threaded=True, debug=False, use_reloader=False)

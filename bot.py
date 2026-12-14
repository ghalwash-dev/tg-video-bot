#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Personal Telegram bot: send a video link, get the video back as a file.

Modes
  MODE=polling   long polling; no public URL needed.
  MODE=webhook   small HTTP server; the host wakes on Telegram's POST.

Env
  BOT_TOKEN        required, token from @BotFather
  MODE             polling | webhook                      (default: polling)
  WEBHOOK_URL      public https base URL, e.g. https://x.onrender.com
  WEBHOOK_SECRET   path segment / Telegram secret         (default: derived from token)
  ALLOWED_IDS      comma separated Telegram user ids allowed to use the bot
  PORT             webhook port                           (default: $PORT or 10000)
  MAX_MB           hard cap for a download in MB          (default: 49)
  CACHE_MB         disk kept for instant re-send          (default: 200)
  COOKIES_FILE     optional Netscape cookies.txt for sites that need a login
  COOKIES_TEXT     same, given as text; only used when ENABLE_COOKIES=1
  ENABLE_COOKIES   "1" to actually pass cookies to yt-dlp (default: off)
  TIKTOK_FALLBACK  "1" to resolve TikTok links through tikwm when yt-dlp is blocked
  WORK_DIR         scratch dir                            (default: /tmp/tgbot)
  API_BASE         override for tests (default https://api.telegram.org)
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback

import requests

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API_BASE = os.environ.get("API_BASE", "https://api.telegram.org").rstrip("/")
MODE = os.environ.get("MODE", "polling").strip().lower()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
WORK_DIR = os.environ.get("WORK_DIR", "/tmp/tgbot")
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip()
COOKIES_TEXT = os.environ.get("COOKIES_TEXT", "").strip()
ENABLE_COOKIES = os.environ.get("ENABLE_COOKIES", "0") == "1"
TIKTOK_FALLBACK = os.environ.get("TIKTOK_FALLBACK", "1") == "1"

OPEN_TO_ALL = os.environ.get("OPEN_TO_ALL", "1") == "1"
OWNER_ID = int(re.sub(r"\D", "", os.environ.get("OWNER_ID", "") or "0") or 0)
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "10"))   # links per user per day
HOURLY_CAP = int(os.environ.get("HOURLY_CAP", "30"))     # links for everyone per hour

MAX_MB = float(os.environ.get("MAX_MB", "49"))
CACHE_MB = float(os.environ.get("CACHE_MB", "200"))
CAP_BYTES = int(MAX_MB * 1024 * 1024)
HARD_CAP_BYTES = int(MAX_MB * 1024 * 1024 * 1.35)  # kill the download well before the disk fills
TG_LIMIT = 50 * 1024 * 1024  # Bot API upload limit

SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(TOKEN.encode()).hexdigest()[:24]
ALLOWED = {int(x) for x in re.findall(r"\d+", os.environ.get("ALLOWED_IDS", ""))}
OWNER_FILE = os.path.join(WORK_DIR, "owner.json")
HISTORY_FILE = os.path.join(WORK_DIR, "history.json")
CACHE_DIR = os.path.join(WORK_DIR, "cache")

URL_RE = re.compile(r"https?://[^\s<>\"']+")
NUM_RE = re.compile(r"^[0-9\u0660-\u0669]{1,3}$")
JOB_LOCK = threading.Lock()
HIST_LOCK = threading.Lock()
HISTORY_LIMIT = 20
STARTED_AT = time.time()
BOT_USERNAME = ""

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

START_TEXT = (
    "ابعتلي أي لينك فيديو وأنا أنزّله وأبعتهولك كملف.\n"
    f"الحد {DAILY_LIMIT} لينكات في اليوم لكل واحد.\n"
    "الحد الأقصى ٥٠ ميجا (حد تليجرام للبوت).\n"
    "\n"
    "شغال مع:\n"
    "• تيك توك (vt.tiktok.com)\n"
    "• إنستجرام — الحسابات العامة بس\n"
    "• أرشيف الإنترنت (archive.org)\n"
    "• أي لينك mp4 مباشر\n"
    "\n"
    "⚠️ يوتيوب مش مدعوم حاليًا — بيطلب تسجيل دخول من السيرفر، "
    "فمش هينفع أنزّله لحد ما نظبطه.\n"
    "\n"
    "/history — آخر ٢٠ تحميل، وابعت رقم أي واحدة ترجعلك تاني."
)
HELP_TEXT = (
    "طريقة الاستخدام:\n"
    "• ابعت لينك لوحده وأنا أرجّع الفيديو كملف.\n"
    "• /history لعرض آخر ٢٠ تحميل.\n"
    "• ابعت رقم من قائمة /history وأنا أرجّعلك الملف تاني "
    "(لو مش موجود على السيرفر هعيد تنزيله من اللينك الأصلي).\n"
    "• /id لعرض رقم حسابك.\n"
    "• الفيديوهات الأكبر من ٥٠ ميجا مش هتتبعت — هقولك حجمها بالظبط."
)


# ---------------------------------------------------------------- Telegram API
def api(method, _files=None, _timeout=60, **params):
    url = f"{API_BASE}/bot{TOKEN}/{method}"
    last = "no attempt"
    for attempt in (1, 2):
        try:
            r = requests.post(url, data=params, files=_files, timeout=_timeout)
            try:
                return r.json()
            except ValueError:
                return {"ok": False, "description": f"HTTP {r.status_code}"}
        except requests.RequestException as exc:
            last = str(exc)
            print(f"api {method} attempt {attempt} failed: {exc}", flush=True)
            if _files is not None:
                break  # a file handle is already consumed; retrying would send nothing
            time.sleep(2)
    return {"ok": False, "description": f"network: {last}"}


def say(chat_id, text, reply_to=None):
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_to:
        params["reply_to_message_id"] = reply_to
    return api("sendMessage", **params)


def edit(chat_id, message_id, text):
    return api("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
               disable_web_page_preview=True)


def send_file(chat_id, path, caption="", as_video=True, thumb_path=""):
    """Send exactly one file. thumb_path only sets the preview Telegram draws on it."""
    name = os.path.basename(path)
    thumb = None
    if thumb_path and os.path.exists(thumb_path):
        try:
            thumb = open(thumb_path, "rb")
        except OSError:
            thumb = None
    try:
        with open(path, "rb") as fh:
            if as_video:
                files = {"video": (name, fh)}
                if thumb:
                    files["thumb"] = ("cover.jpg", thumb)
                res = api("sendVideo", _files=files,
                          _timeout=600, chat_id=chat_id, caption=caption[:1000],
                          supports_streaming="true")
                if res.get("ok"):
                    return res
                fh.seek(0)
                if thumb:
                    thumb.seek(0)
            files = {"document": (name, fh)}
            if thumb:
                files["thumb"] = ("cover.jpg", thumb)
            res = api("sendDocument", _files=files,
                      _timeout=600, chat_id=chat_id, caption=caption[:1000])
        return res
    finally:
        if thumb:
            thumb.close()


# ---------------------------------------------------------------- cover
COVER_PX = 320
COVER_MAX_BYTES = 200 * 1024  # Telegram's ceiling for a custom video thumbnail


def have_ffmpeg():
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def find_cover(workdir):
    """Any still image yt-dlp left beside the video, or the cover saved by the caller."""
    try:
        names = os.listdir(workdir)
    except OSError:
        return ""
    for name in names:
        if name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            return os.path.join(workdir, name)
    return ""


def make_cover(src, workdir):
    """One small JPEG Telegram accepts as the video's own thumbnail."""
    if not src or not os.path.exists(src) or not have_ffmpeg():
        return ""
    out = os.path.join(workdir, "cover.jpg")
    for quality in (3, 6, 12, 20, 31):
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", src,
                 "-vf", f"scale={COVER_PX}:{COVER_PX}:force_original_aspect_ratio=decrease",
                 "-frames:v", "1", "-q:v", str(quality), out],
                capture_output=True, timeout=90)
        except subprocess.SubprocessError:
            continue
        if os.path.exists(out) and 0 < os.path.getsize(out) <= COVER_MAX_BYTES:
            return out
    return ""


def probe_seconds(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=60)
        return float((r.stdout or "0").strip() or 0)
    except (subprocess.SubprocessError, ValueError):
        return 0.0


def embed_cover(video_path, cover_path):
    """Write the cover inside the file itself (attached picture), so the video carries it
    wherever it is played. Returns True when the file was replaced."""
    if not cover_path or not os.path.exists(cover_path) or not have_ffmpeg():
        return False
    base, ext = os.path.splitext(video_path)
    if ext.lower() not in (".mp4", ".m4v", ".mov"):
        return False
    before = probe_seconds(video_path)
    out = base + ".cover" + ext
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", video_path, "-i", cover_path,
             "-map", "0", "-map", "1", "-c", "copy",
             "-disposition:v:1", "attached_pic",
             "-metadata:s:v:1", "title=Cover",
             "-metadata:s:v:1", "comment=Cover (front)", out],
            capture_output=True, timeout=240)
    except subprocess.SubprocessError:
        return False
    ok = (r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0
          and before > 0 and abs(probe_seconds(out) - before) < 1.0)
    if ok:
        os.replace(out, video_path)
        print("cover embedded in the file", flush=True)
        return True
    if os.path.exists(out):
        os.remove(out)
    return False


# ---------------------------------------------------------------- permissions
def is_allowed(user_id):
    """Open to anyone by default. With OPEN_TO_ALL=0 only the fixed OWNER_ID
    (or the numbers in ALLOWED_IDS) get in — nobody is ever promoted automatically."""
    if OPEN_TO_ALL:
        return True
    if OWNER_ID and int(user_id) == OWNER_ID:
        return True
    return int(user_id) in ALLOWED


# ---------------------------------------------------------------- quotas
USAGE_LOCK = threading.Lock()
USAGE = {}                       # user id -> {"day": "YYYY-MM-DD", "count": n}
HOURLY = {"hour": "", "count": 0}


def quota_take(user_id):
    """Count one request. Returns (ok, message). Kept in memory: a restart resets it."""
    now = time.time()
    day = cairo_time(now).strftime("%Y-%m-%d")
    hour = cairo_time(now).strftime("%Y-%m-%d %H")
    with USAGE_LOCK:
        rec = USAGE.get(user_id)
        if not rec or rec.get("day") != day:
            rec = {"day": day, "count": 0}
            USAGE[user_id] = rec
        if rec["count"] >= DAILY_LIMIT:
            return False, (f"وصلت لحدك اليومي ({DAILY_LIMIT} لينك في اليوم). "
                           f"تقدر تبعت تاني بعد نص الليل بتوقيت مصر.")
        if HOURLY["hour"] != hour:
            HOURLY["hour"] = hour
            HOURLY["count"] = 0
        if HOURLY["count"] >= HOURLY_CAP:
            return False, ("البوت مشغول جدًا دلوقتي (حد الساعة لكل المستخدمين). "
                           "جرّب بعد شوية.")
        rec["count"] += 1
        HOURLY["count"] += 1
        if len(USAGE) > 5000:  # keep the dict small on a tiny host
            for key in [k for k, v in USAGE.items() if v.get("day") != day]:
                USAGE.pop(key, None)
    return True, ""


def quota_left(user_id):
    with USAGE_LOCK:
        rec = USAGE.get(user_id) or {}
        if rec.get("day") != cairo_time(time.time()).strftime("%Y-%m-%d"):
            return DAILY_LIMIT
        return max(0, DAILY_LIMIT - int(rec.get("count") or 0))


# ---------------------------------------------------------------- history
def _hist_read():
    try:
        with open(HISTORY_FILE) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data = data.get("items") or []
        return [e for e in data if isinstance(e, dict)]
    except (OSError, ValueError):
        return []


def _hist_write(items):
    os.makedirs(WORK_DIR, exist_ok=True)
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(items[-HISTORY_LIMIT:], fh, ensure_ascii=False)
    os.replace(tmp, HISTORY_FILE)


def hist_add(url, title, size, source, cache_path=None, user_id=0):
    with HIST_LOCK:
        items = _hist_read()
        next_id = max([int(e.get("id") or 0) for e in items] + [0]) + 1
        items.append({
            "id": next_id,
            "url": url,
            "title": title or "",
            "size": int(size or 0),
            "source": source or "",
            "ts": int(time.time()),
            "cache": os.path.basename(cache_path) if cache_path else "",
            "user": int(user_id or 0),
        })
        _hist_write(items)
        return items[-1]


def hist_find(entry_id, user_id=0):
    for e in _hist_read():
        if int(e.get("id") or 0) != int(entry_id):
            continue
        if int(e.get("user") or 0) != int(user_id):
            return None
        return e
    return None


def hist_text(user_id=0):
    items = [e for e in _hist_read() if int(e.get("user") or 0) == int(user_id)]
    if not items:
        return ("مفيش تحميلات لسه. ابعتلي أول لينك وأنا أبدأ أسجّلهم هنا.")
    lines = ["آخر التحميلات:"]
    for e in reversed(items):
        when = cairo_time(e.get("ts") or 0).strftime("%d/%m %H:%M")
        title = (e.get("title") or "").strip() or e.get("url") or "فيديو"
        if len(title) > 45:
            title = title[:45] + "…"
        bits = [title]
        src = e.get("source")
        if src:
            bits.append(src)
        if e.get("size"):
            bits.append(human(e["size"]))
        bits.append(when)
        lines.append(f"{e.get('id')}) " + " · ".join(bits))
    lines.append("")
    lines.append("ابعت رقم أي واحدة وأنا أبعتهالك تاني.")
    return "\n".join(lines)


# ---------------------------------------------------------------- cache
def cache_keep(path):
    """Move a finished file into the small cache so a later /history re-send is instant."""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        dest = os.path.join(CACHE_DIR, os.path.basename(path))
        if os.path.abspath(dest) != os.path.abspath(path):
            shutil.move(path, dest)
        _cache_trim()
        return dest
    except OSError:
        return path


def _cache_trim():
    try:
        files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)]
        files = [(os.path.getmtime(f), os.path.getsize(f), f) for f in files
                 if os.path.isfile(f)]
    except OSError:
        return
    total = sum(f[1] for f in files)
    for _mtime, size, path in sorted(files):
        if total <= CACHE_MB * 1024 * 1024:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass


# ---------------------------------------------------------------- yt-dlp
def cookies_path():
    """Cookies are off unless ENABLE_COOKIES=1; the code stays ready for YouTube later."""
    if not ENABLE_COOKIES:
        return None
    if COOKIES_TEXT:
        os.makedirs(WORK_DIR, exist_ok=True)
        path = os.path.join(WORK_DIR, "cookies.txt")
        with open(path, "w") as fh:
            fh.write(COOKIES_TEXT if COOKIES_TEXT.endswith("\n") else COOKIES_TEXT + "\n")
        return path
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        return COOKIES_FILE
    return None


def ytdlp_base():
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-warnings",
           "--no-progress", "--newline", "--restrict-filenames"]
    ck = cookies_path()
    if ck:
        cmd += ["--cookies", ck]
    return cmd


def last_error(err):
    """The line worth showing from yt-dlp's stderr (skips its own warnings)."""
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    lines = [l for l in lines
             if not l.startswith(("Deprecated Feature", "Permission error", "WARNING"))]
    errors = [l for l in lines if l.startswith("ERROR")]
    if errors:
        return errors[-1].replace("ERROR: ", "")
    return lines[-1] if lines else "download failed"


def probe(url):
    """Metadata only. Returns the info dict or raises RuntimeError."""
    cmd = ytdlp_base() + ["-J", url]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError(last_error(p.stderr))
    return json.loads(p.stdout)


def _size_of(fmt):
    for key in ("filesize", "filesize_approx"):
        if fmt.get(key):
            return int(fmt[key])
    return None


def codec_rank(vcodec):
    """Telegram plays h264 inline; vp9/av1 inside mp4 often fail or show as a file."""
    v = (vcodec or "").lower()
    if v.startswith("avc") or "h264" in v:
        return 3
    if v.startswith(("hev1", "hvc1", "h265", "hevc")):
        return 2
    if v.startswith(("vp9", "vp09", "vp8", "av01", "av1")):
        return 0
    return 1


def ext_rank(ext):
    """mp4 first (archive.org also offers ogv, which Telegram will not play inline)."""
    e = (ext or "").lower()
    if e == "mp4":
        return 3
    if e in ("mov", "m4v"):
        return 2
    if e == "webm":
        return 1
    if e in ("ogv", "ogg"):
        return 0
    return 1


def _pick(fmt_list):
    """Highest (codec, container, height, bitrate). h264 wins over a taller vp9 stream."""
    return max(fmt_list, key=lambda f: (codec_rank(f.get("vcodec")), ext_rank(f.get("ext")),
                                        f.get("height") or 0, f.get("tbr") or 0))


def choose_format(info):
    """Pick the best format that should fit under the cap. Returns (selector, est_bytes)."""
    duration = info.get("duration") or 0
    formats = [f for f in info.get("formats") or [] if f.get("url")]

    def est(f):
        size = _size_of(f)
        if size:
            return size
        tbr = f.get("tbr")
        if tbr and duration:
            return int(tbr * 1000 / 8 * duration)
        return None

    # yt-dlp marks a stream that is definitely absent with "none"; a missing key
    # means "unknown", which for archive.org style items is a complete file.
    def has_video(f):
        return f.get("vcodec") != "none"

    def has_audio(f):
        return f.get("acodec") != "none"

    # 1. one file with picture and sound: no ffmpeg merge needed
    progressive = [f for f in formats if has_video(f) and has_audio(f)]
    fitting = [(est(f), f) for f in progressive]
    fitting = [(s, f) for s, f in fitting if s and s <= CAP_BYTES]
    if fitting:
        best = _pick([f for _s, f in fitting])
        return str(best["format_id"]), est(best)

    # 2. best video-only + best audio-only
    video = [(est(f), f) for f in formats if has_video(f) and not has_audio(f)]
    video = [(s, f) for s, f in video if s and s <= CAP_BYTES * 0.92]
    audio = [(est(f), f) for f in formats if has_audio(f) and not has_video(f)]
    audio = [(s, f) for s, f in audio if s and s <= CAP_BYTES * 0.2]
    if video and audio:
        v = _pick([f for _s, f in video])
        a = max([f for _s, f in audio],
                key=lambda f: (f.get("abr") or f.get("tbr") or 0))
        vsize = dict((str(f["format_id"]), s) for s, f in video)[str(v["format_id"])]
        asize = dict((str(f["format_id"]), s) for s, f in audio)[str(a["format_id"])]
        return f"{v['format_id']}+{a['format_id']}", vsize + asize

    # 3. nothing fits: report the smallest size we know so the user hears a real number
    estimates = [s for s in (est(f) for f in formats) if s]
    if estimates:
        return None, min(estimates)

    # 4. sizes unknown: prefer a single progressive file (smaller, no merge),
    # then best video+audio. The size watchdog is the backstop.
    return f"b[filesize<{MAX_MB:g}M]/b/bv*[filesize<{MAX_MB:g}M]+ba/bv*+ba/b", None


def _dir_bytes(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def download(url, workdir, selector):
    """Run yt-dlp with a hard disk watchdog. Returns the downloaded file path."""
    os.makedirs(workdir, exist_ok=True)
    cmd = ytdlp_base() + [
        "-f", selector,
        "--merge-output-format", "mp4",
        "--write-thumbnail", "--convert-thumbnails", "jpg",
        "--max-filesize", f"{MAX_MB:g}M",
        "-o", os.path.join(workdir, "%(title).60s.%(ext)s"),
        url,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 900
    while proc.poll() is None:
        if _dir_bytes(workdir) > HARD_CAP_BYTES:
            proc.kill()
            raise RuntimeError("too_big")
        if time.time() > deadline:
            proc.kill()
            raise RuntimeError("timeout")
        time.sleep(1.5)
    out, err = proc.communicate()
    files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    files = [f for f in files if os.path.getsize(f) > 0 and not f.endswith((".part", ".ytdl"))]
    if not files:
        if "max-filesize" in (err or "") or "larger than max" in (err or ""):
            raise RuntimeError("too_big")
        raise RuntimeError(last_error(err))
    files.sort(key=os.path.getsize, reverse=True)
    return files[0]


TIKWM_HOSTS = ("https://www.tikwm.com/api/", "https://tikwm.com/api/")
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TIKTOK_STRATEGY = ""


def _json_body(text):
    """Parse JSON that may be wrapped in text (the jina proxy adds a header block)."""
    text = text or ""
    i = text.find("{")
    if i < 0:
        return None
    try:
        return json.loads(text[i:])
    except ValueError:
        return None


def _tikwm_direct(host, url):
    r = requests.get(host, params={"url": url, "hd": "1"},
                     headers={"User-Agent": BROWSER_UA,
                              "Accept": "application/json, text/plain, */*",
                              "Referer": "https://www.tikwm.com/"}, timeout=45)
    payload = _json_body(r.text)
    if not payload:
        raise RuntimeError(f"http {r.status_code} body {(r.text or '')[:100]!r}")
    return payload


def _tikwm_cffi(host, url):
    """Cloudflare fingerprints the TLS handshake, so a plain requests call gets 403
    from a datacenter IP. curl_cffi repeats a real Chrome handshake instead."""
    from curl_cffi import requests as creq
    r = creq.get(host, params={"url": url, "hd": "1"}, impersonate="chrome",
                 headers={"Referer": "https://www.tikwm.com/"}, timeout=45)
    payload = _json_body(r.text)
    if not payload:
        raise RuntimeError(f"http {r.status_code} body {(r.text or '')[:100]!r}")
    return payload


def _tikwm_jina(host, url):
    """Last resort: let a public reader fetch the API from its own IP."""
    target = f"{host}?url={url}&hd=1"
    r = requests.get("https://r.jina.ai/" + target, timeout=90,
                     headers={"User-Agent": BROWSER_UA, "Accept": "text/plain"})
    payload = _json_body(r.text)
    if not payload:
        raise RuntimeError(f"jina http {r.status_code} body {(r.text or '')[:100]!r}")
    return payload


def tiktok_resolve(url):
    """TikTok blocks datacenter IPs; resolve the play URL through a public resolver."""
    global TIKTOK_STRATEGY
    last = "no attempt"
    attempts = []
    for host in TIKWM_HOSTS:
        attempts.append((f"cffi {host}", lambda h=host: _tikwm_cffi(h, url)))
        attempts.append((f"direct {host}", lambda h=host: _tikwm_direct(h, url)))
        attempts.append((f"jina {host}", lambda h=host: _tikwm_jina(h, url)))
    for name, call in attempts:
        try:
            payload = call()
        except Exception as exc:  # noqa: BLE001
            last = f"{name}: {exc}"
            print(f"tikwm {name} failed: {exc}", flush=True)
            continue
        data = payload.get("data") or {}
        play = data.get("hdplay") or data.get("play")
        if not play:
            last = f"{name}: no play url ({str(payload.get('msg'))[:80]})"
            print(f"tikwm {name} gave no play url", flush=True)
            continue
        TIKTOK_STRATEGY = name
        print(f"tikwm ok via {name}", flush=True)
        size = data.get("hd_size") or data.get("size") or 0
        return {"play": play, "title": (data.get("title") or "tiktok").strip()[:80],
                "duration": data.get("duration") or 0, "size": int(size or 0),
                "thumb": data.get("cover") or data.get("origin_cover") or ""}
    print("tikwm gave up:", last, flush=True)
    raise RuntimeError("tiktok resolve failed")


def tiktok_download(url, workdir):
    meta = tiktok_resolve(url)
    play, title = meta["play"], meta["title"]
    os.makedirs(workdir, exist_ok=True)
    safe = re.sub(r"[^\w\u0600-\u06FF.-]+", "_", title)[:60] or "tiktok"
    path = os.path.join(workdir, f"{safe}.mp4")
    with requests.get(play, headers={"User-Agent": "Mozilla/5.0",
                                     "Referer": "https://www.tiktok.com/"},
                      stream=True, timeout=120) as r:
        r.raise_for_status()
        size = 0
        with open(path, "wb") as fh:
            for chunk in r.iter_content(256 * 1024):
                size += len(chunk)
                if size > HARD_CAP_BYTES:
                    fh.close()
                    os.remove(path)
                    raise RuntimeError("too_big")
                fh.write(chunk)
    cover_url = meta.get("thumb") or ""
    if cover_url:
        try:
            r = requests.get(cover_url, headers={"User-Agent": BROWSER_UA},
                             timeout=45, stream=True)
            if r.ok:
                with open(os.path.join(workdir, "cover_src.jpg"), "wb") as fh:
                    for chunk in r.iter_content(64 * 1024):
                        fh.write(chunk)
        except Exception as exc:  # noqa: BLE001 - a missing cover is not a failure
            print("tiktok cover fetch failed:", exc, flush=True)
    return path, title


# ---------------------------------------------------------------- diagnostics
def probe_codec(path):
    """ffprobe codec names, so a wrong container/codec is visible in /diag."""
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=codec_name,width,height",
                            "-of", "json", path],
                           capture_output=True, text=True, timeout=60)
        return json.loads(p.stdout or "{}").get("streams") or []
    except Exception:  # noqa: BLE001
        return []


def diag(url):
    """Run the real download path and report what happened, without messaging anyone."""
    workdir = os.path.join(WORK_DIR, "diag")
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir, exist_ok=True)
    t0 = time.time()
    try:
        path, title = fetch(url, workdir)
        return {"ok": True, "title": title, "bytes": os.path.getsize(path),
                "file": os.path.basename(path), "streams": probe_codec(path),
                "tiktok_strategy": TIKTOK_STRATEGY,
                "elapsed_s": round(time.time() - t0, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "elapsed_s": round(time.time() - t0, 1)}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- helpers
def human(nbytes):
    return f"{nbytes / 1048576:.1f} ميجا"


def cairo_time(ts):
    """The host runs in UTC; show history times in Egypt's clock.
    Egypt is UTC+2, plus DST from the last Friday of April to the last Thursday of October."""
    import calendar
    import datetime as dt
    t = dt.datetime.utcfromtimestamp(ts or 0)
    y = t.year

    def last_weekday(year, month, weekday):
        last = calendar.monthrange(year, month)[1]
        d = dt.date(year, month, last)
        while d.weekday() != weekday:
            d -= dt.timedelta(days=1)
        return d

    start = dt.datetime.combine(last_weekday(y, 4, 4), dt.time(0, 0))   # last Friday of April
    end = dt.datetime.combine(last_weekday(y, 10, 3), dt.time(21, 0))   # last Thursday 24:00
    offset = 3 if start <= t < end else 2
    return t + dt.timedelta(hours=offset)


def source_of(url):
    u = url.lower()
    if "tiktok.com" in u:
        return "تيك توك"
    if "instagram.com" in u or "instagr.am" in u:
        return "إنستجرام"
    if "archive.org" in u:
        return "أرشيف الإنترنت"
    if "youtube.com" in u or "youtu.be" in u:
        return "يوتيوب"
    if re.search(r"\.(mp4|m4v|mov|webm)(\?|$)", u):
        return "لينك مباشر"
    return "لينك"


def is_youtube(url):
    u = url.lower()
    return "youtube.com" in u or "youtu.be" in u


def fetch(url, workdir):
    """Download one link. Returns (path, title)."""
    is_tiktok = "tiktok.com" in url.lower()
    if is_tiktok and TIKTOK_FALLBACK:
        try:
            return tiktok_download(url, workdir)
        except Exception as exc:  # noqa: BLE001 - fall through to yt-dlp
            print(f"tikwm failed ({exc}); trying yt-dlp", flush=True)
    info = probe(url)
    title = (info.get("title") or "").strip()
    selector, est = choose_format(info)
    if selector is None:
        raise SizeError(est)
    return download(url, workdir, selector), title


class SizeError(Exception):
    def __init__(self, est=None):
        super().__init__("too_big")
        self.est = est


def deliver(chat_id, path, caption, url, source, cover="", user_id=0):
    """Send the file and record it in this user's history."""
    size = os.path.getsize(path)
    res = send_file(chat_id, path, caption, thumb_path=cover)
    if not res.get("ok"):
        raise RuntimeError(res.get("description") or "send failed")
    cached = cache_keep(path)
    hist_add(url, caption or os.path.splitext(os.path.basename(cached))[0], size, source,
             cached, user_id)
    print(f"sent {size} bytes to chat {chat_id}", flush=True)


def error_text(exc):
    err = str(exc)
    if isinstance(exc, SizeError):
        if exc.est:
            return (f"الفيديو حجمه حوالي {human(exc.est)} — أكبر من حد تليجرام "
                    f"للبوت (٥٠ ميجا). مش هينفع أبعته.")
        return "الفيديو أكبر من حد تليجرام للبوت (٥٠ ميجا). مش هينفع أبعته."
    if err == "youtube not supported":
        return ("يوتيوب مش مدعوم حاليًا — بيطلب تسجيل دخول من السيرفر. "
                "لينكات تيك توك أو إنستجرام أو mp4 مباشر شغالة.")
    if err == "too_big":
        return f"الفيديو أكبر من {MAX_MB:g} ميجا، فمش هينفع أبعته على تليجرام."
    if err == "timeout":
        return "التحميل خد وقت أطول من المسموح. جرّب لينك تاني أو فيديو أقصر."
    if "sign in to confirm" in err.lower():
        return ("الموقع بيرفض التحميل من السيرفر (بيطلب تسجيل دخول). "
                "لو يوتيوب، فهو مش مدعوم حاليًا.")
    if "private" in err.lower() or "login" in err.lower():
        return "الفيديو ده خاص أو محتاج تسجيل دخول، فمش قادر أوصله."
    if "tiktok resolve failed" in err.lower():
        return "تيك توك رافض اللينك ده دلوقتي. جرّب تاني بعد شوية."
    return "مش عارف أنزّل اللينك ده. تأكيد إنه شغال ومش خاص، وابعتلي تاني."


# ---------------------------------------------------------------- metadata first
PENDING = {}
PEND_SEQ = [0]


def pending_add(url):
    PEND_SEQ[0] += 1
    pid = str(PEND_SEQ[0])
    PENDING[pid] = {"url": url, "ts": time.time()}
    for key in [k for k, v in PENDING.items() if time.time() - v["ts"] > 3600]:
        PENDING.pop(key, None)
    return pid


def meta_of(url):
    """Title, duration and expected size, without downloading the video."""
    if "tiktok.com" in url.lower() and TIKTOK_FALLBACK:
        try:
            m = tiktok_resolve(url)
            return {"title": m["title"], "duration": m["duration"],
                    "size": m["size"], "thumb": m.get("thumb") or "",
                    "source": source_of(url)}
        except Exception as exc:  # noqa: BLE001 - fall through to yt-dlp
            print(f"meta via tikwm failed ({exc}); trying yt-dlp", flush=True)
    info = probe(url)
    _selector, est = choose_format(info)
    thumb = info.get("thumbnail") or ""
    if not thumb:
        thumbs = info.get("thumbnails") or []
        thumb = (thumbs[-1] or {}).get("url") if thumbs else ""
    return {"title": (info.get("title") or "").strip(),
            "duration": info.get("duration") or 0,
            "size": est, "thumb": thumb or "", "source": source_of(url)}


def clock(seconds):
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    return f"{seconds // 60}:{seconds % 60:02d}"


def meta_text(meta):
    lines = ["🎬 " + (meta.get("title") or "فيديو")]
    bits = []
    dur = clock(meta.get("duration"))
    if dur:
        bits.append("⏱️ المدة: " + dur)
    size = meta.get("size") or 0
    if size:
        bits.append("📦 الحجم: " + human(size))
    if bits:
        lines.append(" · ".join(bits))
    if size and size > CAP_BYTES:
        lines.append("")
        lines.append(f"الحجم أكبر من حد تليجرام للبوت (٥٠ ميجا)، فمش هينفع أبعته كملف.")
    else:
        lines.append("")
        lines.append("دوس «نزّل» وأنا أنزّله وأبعتهولك.")
    return "\n".join(lines)


def caption_text(meta):
    lines = [meta.get("title") or "فيديو"]
    bits = []
    dur = clock(meta.get("duration"))
    if dur:
        bits.append("⏱️ " + dur)
    size = meta.get("size") or 0
    if size:
        bits.append("📦 " + human(size))
    if bits:
        lines.append(" · ".join(bits))
    if size and size > CAP_BYTES:
        lines.append(f"أكبر من حد تليجرام للبوت (٥٠ ميجا) — مش هينفع أبعته كملف.")
    return "\n".join(lines)


def offer(chat_id, message_id, url):
    """Show what the video is, and wait for a tap before downloading anything."""
    status = say(chat_id, "بجيب معلومات الفيديو…", reply_to=message_id)
    status_id = (status.get("result") or {}).get("message_id")
    try:
        meta = meta_of(url)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        text = error_text(exc)
        if status_id:
            edit(chat_id, status_id, text)
        else:
            say(chat_id, text)
        return
    pid = pending_add(url)
    too_big = bool(meta.get("size")) and meta["size"] > CAP_BYTES
    rows = [[{"text": "⬇️ نزّل", "callback_data": f"dl:{pid}"},
             {"text": "✖️ إلغاء", "callback_data": f"no:{pid}"}]]
    if too_big:
        rows = [[{"text": "✖️ تمام", "callback_data": f"no:{pid}"}]]
    markup = {"inline_keyboard": rows}
    thumb = meta.get("thumb") or ""
    if thumb:
        try:
            params = {"chat_id": chat_id, "photo": thumb,
                  "caption": caption_text(meta)[:1000],
                  "reply_markup": json.dumps(markup)}
            res = api("sendPhoto", reply_to_message_id=message_id or 0, **params) if message_id else {"ok": False}
            if not res.get("ok"):
                # a reply target that no longer exists must not cost us the picture
                res = api("sendPhoto", **params)
        except Exception as exc:  # noqa: BLE001
            print("sendPhoto crashed:", exc, flush=True)
            res = {"ok": False}
        if res.get("ok"):
            print("photo card sent", flush=True)
            if status_id:
                api("deleteMessage", chat_id=chat_id, message_id=status_id)
            return
        print("sendPhoto failed:", res.get("description"), flush=True)
    text = meta_text(meta)
    if status_id:
        res = api("editMessageText", chat_id=chat_id, message_id=status_id, text=text,
                  disable_web_page_preview="true", reply_markup=json.dumps(markup))
        if not res.get("ok"):
            say(chat_id, text)
            api("sendMessage", chat_id=chat_id, text="⬇️", reply_markup=json.dumps(markup))
    else:
        api("sendMessage", chat_id=chat_id, text=text,
            disable_web_page_preview="true", reply_markup=json.dumps(markup))


def handle_callback(cb):
    cb_id = cb.get("id")
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    user_id = (cb.get("from") or {}).get("id")
    action, _, pid = data.partition(":")
    item = PENDING.pop(pid, None)
    if cb_id:
        api("answerCallbackQuery", callback_query_id=cb_id)
    if not chat_id or not user_id:
        return
    if not item:
        say(chat_id, "الطلب ده انتهى (السيرفر اتعمل له restart). ابعت اللينك تاني وأنا أعرضه.")
        return
    if action == "no":
        if message_id:
            api("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                reply_markup=json.dumps({"inline_keyboard": []}))
            api("editMessageText", chat_id=chat_id, message_id=message_id,
                text="تمام، ألغيت.", disable_web_page_preview="true")
        return
    if action == "dl":
        if message_id:
            api("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                reply_markup=json.dumps({"inline_keyboard": []}))
        threading.Thread(target=process, args=(chat_id, message_id, item["url"]),
                         daemon=True).start()


# ---------------------------------------------------------------- jobs
def process(chat_id, message_id, url, user_id=0):
    with JOB_LOCK:  # one download at a time keeps a small host alive
        workdir = os.path.join(WORK_DIR, f"job_{chat_id}_{message_id}")
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir, exist_ok=True)
        status = say(chat_id, "بنزّل…", reply_to=message_id)
        status_id = (status.get("result") or {}).get("message_id")
        try:
            if is_youtube(url):
                raise RuntimeError("youtube not supported")
            path, title = fetch(url, workdir)
            size = os.path.getsize(path)
            if size > TG_LIMIT:
                raise SizeError(size)
            if size < 1024:
                raise RuntimeError("empty file")
            cover = make_cover(find_cover(workdir), workdir)
            embed_cover(path, cover)
            deliver(chat_id, path, title, url, source_of(url), cover, user_id)
            if status_id:
                try:
                    api("deleteMessage", chat_id=chat_id, message_id=status_id)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001 - the user gets a plain answer
            if str(exc) != "youtube not supported":
                traceback.print_exc()
            text = error_text(exc)
            if status_id:
                edit(chat_id, status_id, text)
            else:
                say(chat_id, text)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


def resend(chat_id, message_id, entry):
    """Re-send one history entry, from the cache if the file is still here."""
    with JOB_LOCK:
        cached = entry.get("cache") or ""
        path = os.path.join(CACHE_DIR, cached) if cached else ""
        if path and os.path.exists(path) and os.path.getsize(path) > 0:
            try:
                res = send_file(chat_id, path, entry.get("title") or "")
                if res.get("ok"):
                    return
            except OSError:
                pass
        url = entry.get("url") or ""
        if not url:
            say(chat_id, "اللينك الأصلي مش محفوظ، فمش قادر أرجّعه.", reply_to=message_id)
            return
        status = say(chat_id,
                     "الملف مش موجود على السيرفر (النسخة المجانية بتفضّي الملفات)، "
                     "فبعيد تنزيله من اللينك الأصلي…",
                     reply_to=message_id)
        status_id = (status.get("result") or {}).get("message_id")
        workdir = os.path.join(WORK_DIR, f"resend_{chat_id}_{message_id}")
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir, exist_ok=True)
        try:
            path, title = fetch(url, workdir)
            size = os.path.getsize(path)
            if size > TG_LIMIT:
                raise SizeError(size)
            cover = make_cover(find_cover(workdir), workdir)
            embed_cover(path, cover)
            deliver(chat_id, path, title or entry.get("title") or "", url,
                    source_of(url), cover, entry.get("user") or 0)
            if status_id:
                try:
                    api("deleteMessage", chat_id=chat_id, message_id=status_id)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            text = "اللينك الأصلي مش راضي ينزّل تاني. " + error_text(exc)
            if status_id:
                edit(chat_id, status_id, text)
            else:
                say(chat_id, text)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- updates
def handle_update(update):
    if update.get("callback_query"):
        handle_callback(update["callback_query"])
        return
    msg = update.get("message") or update.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (msg.get("from") or {}).get("id")
    message_id = msg.get("message_id")
    if not chat_id or not user_id:
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()

    if text.startswith("/start"):
        say(chat_id, START_TEXT)
        return
    if text.startswith("/id"):
        say(chat_id, f"رقم حسابك: {user_id}\nرقم الشات: {chat_id}")
        return
    if text.startswith("/help"):
        say(chat_id, HELP_TEXT)
        return
    if text.startswith("/history") or text.startswith("/hist"):
        say(chat_id, hist_text(user_id))
        return
    if text.startswith("/usage"):
        say(chat_id, f"فاضلك {quota_left(user_id)} لينك النهاردة (الحد {DAILY_LIMIT}).")
        return

    # a bare number: re-send that history entry
    if NUM_RE.match(text):
        entry = hist_find(int(text.translate(ARABIC_DIGITS)), user_id)
        if not entry:
            say(chat_id, f"مفيش تحميل بالرقم {text} في /history.", reply_to=message_id)
            return
        threading.Thread(target=resend, args=(chat_id, message_id, entry),
                         daemon=True).start()
        return

    found = URL_RE.search(text)
    if not found:
        say(chat_id, "ابعتلي لينك فيديو لوحده وأنا أرجّعهولك كملف.")
        return

    url = found.group(0).rstrip(").,]")
    allowed, why = quota_take(user_id)
    if not allowed:
        say(chat_id, why, reply_to=message_id)
        return
    print(f"link from {user_id} chat {chat_id}: {url}", flush=True)
    # no preview card and no button: the download starts the moment the link lands
    threading.Thread(target=process, args=(chat_id, message_id, url), daemon=True).start()


def run_polling():
    api("deleteWebhook", drop_pending_updates="false")
    offset = 0
    print("polling…", flush=True)
    while True:
        try:
            res = api("getUpdates", _timeout=70, offset=offset, timeout=50,
                      allowed_updates=json.dumps(["message", "callback_query"]))
            if not res.get("ok"):
                time.sleep(5)
                continue
            for update in res.get("result") or []:
                offset = update["update_id"] + 1
                try:
                    handle_update(update)
                except Exception as exc:  # noqa: BLE001
                    print("handler error:", exc, flush=True)
        except requests.RequestException:
            time.sleep(5)


def run_webhook():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    port = int(os.environ.get("PORT") or 10000)
    path = f"/hook/{SECRET}"

    class Handler(BaseHTTPRequestHandler):
        def _text(self, body, code=200, ctype="text/plain; charset=utf-8"):
            raw = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802
            if self.path != path:
                self._text("not found", 404)
                return
            if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
                self._text("forbidden", 403)
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            self._text("ok")
            try:
                handle_update(json.loads(body.decode("utf-8")))
            except Exception as exc:  # noqa: BLE001
                print("handler error:", exc, flush=True)

        def do_GET(self):  # noqa: N802
            diag_path = f"/diag/{SECRET}"
            if self.path.startswith(diag_path + "?"):
                from urllib.parse import parse_qs, urlparse
                target = (parse_qs(urlparse(self.path).query).get("url") or [""])[0]
                if not target.startswith("http"):
                    self._text(json.dumps({"ok": False, "error": "need ?url="}), 400,
                               "application/json")
# -*- coding: utf-8 -*-
"""
Personal Telegram bot: send a video link, get the video back as a file.

Modes
  MODE=polling   long polling; no public URL needed.
  MODE=webhook   small HTTP server; the host wakes on Telegram's POST.

Env
  BOT_TOKEN        required, token from @BotFather
  MODE             polling | webhook                      (default: polling)
  WEBHOOK_URL      public https base URL, e.g. https://x.onrender.com
  WEBHOOK_SECRET   path segment / Telegram secret         (default: derived from token)
  ALLOWED_IDS      comma separated Telegram user ids allowed to use the bot
  PORT             webhook port                           (default: $PORT or 10000)
  MAX_MB           hard cap for a download in MB          (default: 49)
  CACHE_MB         disk kept for instant re-send          (default: 200)
  COOKIES_FILE     optional Netscape cookies.txt for sites that need a login
  COOKIES_TEXT     same, given as text; only used when ENABLE_COOKIES=1
  ENABLE_COOKIES   "1" to actually pass cookies to yt-dlp (default: off)
  TIKTOK_FALLBACK  "1" to resolve TikTok links through tikwm when yt-dlp is blocked
  WORK_DIR         scratch dir                            (default: /tmp/tgbot)
  API_BASE         override for tests (default https://api.telegram.org)
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback

import requests

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API_BASE = os.environ.get("API_BASE", "https://api.telegram.org").rstrip("/")
MODE = os.environ.get("MODE", "polling").strip().lower()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
WORK_DIR = os.environ.get("WORK_DIR", "/tmp/tgbot")
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip()
COOKIES_TEXT = os.environ.get("COOKIES_TEXT", "").strip()
ENABLE_COOKIES = os.environ.get("ENABLE_COOKIES", "0") == "1"
TIKTOK_FALLBACK = os.environ.get("TIKTOK_FALLBACK", "1") == "1"

OPEN_TO_ALL = os.environ.get("OPEN_TO_ALL", "1") == "1"
OWNER_ID = int(re.sub(r"\D", "", os.environ.get("OWNER_ID", "") or "0") or 0)
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "15"))   # links per user per day
HOURLY_CAP = int(os.environ.get("HOURLY_CAP", "30"))     # links for everyone per hour

MAX_MB = float(os.environ.get("MAX_MB", "49"))
CACHE_MB = float(os.environ.get("CACHE_MB", "200"))
CAP_BYTES = int(MAX_MB * 1024 * 1024)
HARD_CAP_BYTES = int(MAX_MB * 1024 * 1024 * 1.35)  # kill the download well before the disk fills
TG_LIMIT = 50 * 1024 * 1024  # Bot API upload limit

SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(TOKEN.encode()).hexdigest()[:24]
ALLOWED = {int(x) for x in re.findall(r"\d+", os.environ.get("ALLOWED_IDS", ""))}
OWNER_FILE = os.path.join(WORK_DIR, "owner.json")
HISTORY_FILE = os.path.join(WORK_DIR, "history.json")
CACHE_DIR = os.path.join(WORK_DIR, "cache")

URL_RE = re.compile(r"https?://[^\s<>\"']+")
NUM_RE = re.compile(r"^[0-9\u0660-\u0669]{1,3}$")
JOB_LOCK = threading.Lock()
HIST_LOCK = threading.Lock()
HISTORY_LIMIT = 20
STARTED_AT = time.time()
BOT_USERNAME = ""

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

START_TEXT = (
    "ابعتلي أي لينك فيديو وأنا أنزّله وأبعتهولك كملف.\n"
    f"الحد {DAILY_LIMIT} لينكات في اليوم لكل واحد.\n"
    "الحد الأقصى ٥٠ ميجا (حد تليجرام للبوت).\n"
    "\n"
    "شغال مع:\n"
    "• تيك توك (vt.tiktok.com)\n"
    "• إنستجرام — الحسابات العامة بس\n"
    "• أرشيف الإنترنت (archive.org)\n"
    "• أي لينك mp4 مباشر\n"
    "\n"
    "⚠️ يوتيوب مش مدعوم حاليًا — بيطلب تسجيل دخول من السيرفر، "
    "فمش هينفع أنزّله لحد ما نظبطه.\n"
    "\n"
    "/history — آخر ٢٠ تحميل، وابعت رقم أي واحدة ترجعلك تاني."
)
HELP_TEXT = (
    "طريقة الاستخدام:\n"
    "• ابعت لينك لوحده وأنا أرجّع الفيديو كملف.\n"
    "• /history لعرض آخر ٢٠ تحميل.\n"
    "• ابعت رقم من قائمة /history وأنا أرجّعلك الملف تاني "
    "(لو مش موجود على السيرفر هعيد تنزيله من اللينك الأصلي).\n"
    "• /id لعرض رقم حسابك.\n"
    "• الفيديوهات الأكبر من ٥٠ ميجا مش هتتبعت — هقولك حجمها بالظبط."
)


# ---------------------------------------------------------------- Telegram API
def api(method, _files=None, _timeout=60, **params):
    url = f"{API_BASE}/bot{TOKEN}/{method}"
    last = "no attempt"
    for attempt in (1, 2):
        try:
            r = requests.post(url, data=params, files=_files, timeout=_timeout)
            try:
                return r.json()
            except ValueError:
                return {"ok": False, "description": f"HTTP {r.status_code}"}
        except requests.RequestException as exc:
            last = str(exc)
            print(f"api {method} attempt {attempt} failed: {exc}", flush=True)
            if _files is not None:
                break  # a file handle is already consumed; retrying would send nothing
            time.sleep(2)
    return {"ok": False, "description": f"network: {last}"}


def say(chat_id, text, reply_to=None):
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_to:
        params["reply_to_message_id"] = reply_to
    return api("sendMessage", **params)


def edit(chat_id, message_id, text):
    return api("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
               disable_web_page_preview=True)


def send_file(chat_id, path, caption="", as_video=True, thumb_path=""):
    """Send exactly one file. thumb_path only sets the preview Telegram draws on it."""
    name = os.path.basename(path)
    thumb = None
    if thumb_path and os.path.exists(thumb_path):
        try:
            thumb = open(thumb_path, "rb")
        except OSError:
            thumb = None
    try:
        with open(path, "rb") as fh:
            if as_video:
                files = {"video": (name, fh)}
                if thumb:
                    files["thumb"] = ("cover.jpg", thumb)
                res = api("sendVideo", _files=files,
                          _timeout=600, chat_id=chat_id, caption=caption[:1000],
                          supports_streaming="true")
                if res.get("ok"):
                    return res
                fh.seek(0)
                if thumb:
                    thumb.seek(0)
            files = {"document": (name, fh)}
            if thumb:
                files["thumb"] = ("cover.jpg", thumb)
            res = api("sendDocument", _files=files,
                      _timeout=600, chat_id=chat_id, caption=caption[:1000])
        return res
    finally:
        if thumb:
            thumb.close()


# ---------------------------------------------------------------- cover
COVER_PX = 320
COVER_MAX_BYTES = 200 * 1024  # Telegram's ceiling for a custom video thumbnail


def have_ffmpeg():
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def find_cover(workdir):
    """Any still image yt-dlp left beside the video, or the cover saved by the caller."""
    try:
        names = os.listdir(workdir)
    except OSError:
        return ""
    for name in names:
        if name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            return os.path.join(workdir, name)
    return ""


def make_cover(src, workdir):
    """One small JPEG Telegram accepts as the video's own thumbnail."""
    if not src or not os.path.exists(src) or not have_ffmpeg():
        return ""
    out = os.path.join(workdir, "cover.jpg")
    for quality in (3, 6, 12, 20, 31):
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", src,
                 "-vf", f"scale={COVER_PX}:{COVER_PX}:force_original_aspect_ratio=decrease",
                 "-frames:v", "1", "-q:v", str(quality), out],
                capture_output=True, timeout=90)
        except subprocess.SubprocessError:
            continue
        if os.path.exists(out) and 0 < os.path.getsize(out) <= COVER_MAX_BYTES:
            return out
    return ""


def probe_seconds(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=60)
        return float((r.stdout or "0").strip() or 0)
    except (subprocess.SubprocessError, ValueError):
        return 0.0


def embed_cover(video_path, cover_path):
    """Write the cover inside the file itself (attached picture), so the video carries it
    wherever it is played. Returns True when the file was replaced."""
    if not cover_path or not os.path.exists(cover_path) or not have_ffmpeg():
        return False
    base, ext = os.path.splitext(video_path)
    if ext.lower() not in (".mp4", ".m4v", ".mov"):
        return False
    before = probe_seconds(video_path)
    out = base + ".cover" + ext
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", video_path, "-i", cover_path,
             "-map", "0", "-map", "1", "-c", "copy",
             "-disposition:v:1", "attached_pic",
             "-metadata:s:v:1", "title=Cover",
             "-metadata:s:v:1", "comment=Cover (front)", out],
            capture_output=True, timeout=240)
    except subprocess.SubprocessError:
        return False
    ok = (r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0
          and before > 0 and abs(probe_seconds(out) - before) < 1.0)
    if ok:
        os.replace(out, video_path)
        print("cover embedded in the file", flush=True)
        return True
    if os.path.exists(out):
        os.remove(out)
    return False


# ---------------------------------------------------------------- permissions
def is_allowed(user_id):
    """Open to anyone by default. With OPEN_TO_ALL=0 only the fixed OWNER_ID
    (or the numbers in ALLOWED_IDS) get in — nobody is ever promoted automatically."""
    if OPEN_TO_ALL:
        return True
    if OWNER_ID and int(user_id) == OWNER_ID:
        return True
    return int(user_id) in ALLOWED


# ---------------------------------------------------------------- quotas
USAGE_LOCK = threading.Lock()
USAGE = {}                       # user id -> {"day": "YYYY-MM-DD", "count": n}
HOURLY = {"hour": "", "count": 0}


def quota_take(user_id):
    """Count one request. Returns (ok, message). Kept in memory: a restart resets it."""
    now = time.time()
    day = cairo_time(now).strftime("%Y-%m-%d")
    hour = cairo_time(now).strftime("%Y-%m-%d %H")
    with USAGE_LOCK:
        rec = USAGE.get(user_id)
        if not rec or rec.get("day") != day:
            rec = {"day": day, "count": 0}
            USAGE[user_id] = rec
        if rec["count"] >= DAILY_LIMIT:
            return False, (f"وصلت لحدك اليومي ({DAILY_LIMIT} لينك في اليوم). "
                           f"تقدر تبعت تاني بعد نص الليل بتوقيت مصر.")
        if HOURLY["hour"] != hour:
            HOURLY["hour"] = hour
            HOURLY["count"] = 0
        if HOURLY["count"] >= HOURLY_CAP:
            return False, ("البوت مشغول جدًا دلوقتي (حد الساعة لكل المستخدمين). "
                           "جرّب بعد شوية.")
        rec["count"] += 1
        HOURLY["count"] += 1
        if len(USAGE) > 5000:  # keep the dict small on a tiny host
            for key in [k for k, v in USAGE.items() if v.get("day") != day]:
                USAGE.pop(key, None)
    return True, ""


def quota_left(user_id):
    with USAGE_LOCK:
        rec = USAGE.get(user_id) or {}
        if rec.get("day") != cairo_time(time.time()).strftime("%Y-%m-%d"):
            return DAILY_LIMIT
        return max(0, DAILY_LIMIT - int(rec.get("count") or 0))


# ---------------------------------------------------------------- history
def _hist_read():
    try:
        with open(HISTORY_FILE) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data = data.get("items") or []
        return [e for e in data if isinstance(e, dict)]
    except (OSError, ValueError):
        return []


def _hist_write(items):
    os.makedirs(WORK_DIR, exist_ok=True)
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(items[-HISTORY_LIMIT:], fh, ensure_ascii=False)
    os.replace(tmp, HISTORY_FILE)


def hist_add(url, title, size, source, cache_path=None, user_id=0):
    with HIST_LOCK:
        items = _hist_read()
        next_id = max([int(e.get("id") or 0) for e in items] + [0]) + 1
        items.append({
            "id": next_id,
            "url": url,
            "title": title or "",
            "size": int(size or 0),
            "source": source or "",
            "ts": int(time.time()),
            "cache": os.path.basename(cache_path) if cache_path else "",
            "user": int(user_id or 0),
        })
        _hist_write(items)
        return items[-1]


def hist_find(entry_id, user_id=0):
    for e in _hist_read():
        if int(e.get("id") or 0) != int(entry_id):
            continue
        if int(e.get("user") or 0) != int(user_id):
            return None
        return e
    return None


def hist_text(user_id=0):
    items = [e for e in _hist_read() if int(e.get("user") or 0) == int(user_id)]
    if not items:
        return ("مفيش تحميلات لسه. ابعتلي أول لينك وأنا أبدأ أسجّلهم هنا.")
    lines = ["آخر التحميلات:"]
    for e in reversed(items):
        when = cairo_time(e.get("ts") or 0).strftime("%d/%m %H:%M")
        title = (e.get("title") or "").strip() or e.get("url") or "فيديو"
        if len(title) > 45:
            title = title[:45] + "…"
        bits = [title]
        src = e.get("source")
        if src:
            bits.append(src)
        if e.get("size"):
            bits.append(human(e["size"]))
        bits.append(when)
        lines.append(f"{e.get('id')}) " + " · ".join(bits))
    lines.append("")
    lines.append("ابعت رقم أي واحدة وأنا أبعتهالك تاني.")
    return "\n".join(lines)


# ---------------------------------------------------------------- cache
def cache_keep(path):
    """Move a finished file into the small cache so a later /history re-send is instant."""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        dest = os.path.join(CACHE_DIR, os.path.basename(path))
        if os.path.abspath(dest) != os.path.abspath(path):
            shutil.move(path, dest)
        _cache_trim()
        return dest
    except OSError:
        return path


def _cache_trim():
    try:
        files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)]
        files = [(os.path.getmtime(f), os.path.getsize(f), f) for f in files
                 if os.path.isfile(f)]
    except OSError:
        return
    total = sum(f[1] for f in files)
    for _mtime, size, path in sorted(files):
        if total <= CACHE_MB * 1024 * 1024:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass


# ---------------------------------------------------------------- yt-dlp
def cookies_path():
    """Cookies are off unless ENABLE_COOKIES=1; the code stays ready for YouTube later."""
    if not ENABLE_COOKIES:
        return None
    if COOKIES_TEXT:
        os.makedirs(WORK_DIR, exist_ok=True)
        path = os.path.join(WORK_DIR, "cookies.txt")
        with open(path, "w") as fh:
            fh.write(COOKIES_TEXT if COOKIES_TEXT.endswith("\n") else COOKIES_TEXT + "\n")
        return path
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        return COOKIES_FILE
    return None


def ytdlp_base():
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-warnings",
           "--no-progress", "--newline", "--restrict-filenames"]
    ck = cookies_path()
    if ck:
        cmd += ["--cookies", ck]
    return cmd


def last_error(err):
    """The line worth showing from yt-dlp's stderr (skips its own warnings)."""
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    lines = [l for l in lines
             if not l.startswith(("Deprecated Feature", "Permission error", "WARNING"))]
    errors = [l for l in lines if l.startswith("ERROR")]
    if errors:
        return errors[-1].replace("ERROR: ", "")
    return lines[-1] if lines else "download failed"


def probe(url):
    """Metadata only. Returns the info dict or raises RuntimeError."""
    cmd = ytdlp_base() + ["-J", url]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError(last_error(p.stderr))
    return json.loads(p.stdout)


def _size_of(fmt):
    for key in ("filesize", "filesize_approx"):
        if fmt.get(key):
            return int(fmt[key])
    return None


def codec_rank(vcodec):
    """Telegram plays h264 inline; vp9/av1 inside mp4 often fail or show as a file."""
    v = (vcodec or "").lower()
    if v.startswith("avc") or "h264" in v:
        return 3
    if v.startswith(("hev1", "hvc1", "h265", "hevc")):
        return 2
    if v.startswith(("vp9", "vp09", "vp8", "av01", "av1")):
        return 0
    return 1


def ext_rank(ext):
    """mp4 first (archive.org also offers ogv, which Telegram will not play inline)."""
    e = (ext or "").lower()
    if e == "mp4":
        return 3
    if e in ("mov", "m4v"):
        return 2
    if e == "webm":
        return 1
    if e in ("ogv", "ogg"):
        return 0
    return 1


def _pick(fmt_list):
    """Highest (codec, container, height, bitrate). h264 wins over a taller vp9 stream."""
    return max(fmt_list, key=lambda f: (codec_rank(f.get("vcodec")), ext_rank(f.get("ext")),
                                        f.get("height") or 0, f.get("tbr") or 0))


def choose_format(info):
    """Pick the best format that should fit under the cap. Returns (selector, est_bytes)."""
    duration = info.get("duration") or 0
    formats = [f for f in info.get("formats") or [] if f.get("url")]

    def est(f):
        size = _size_of(f)
        if size:
            return size
        tbr = f.get("tbr")
        if tbr and duration:
            return int(tbr * 1000 / 8 * duration)
        return None

    # yt-dlp marks a stream that is definitely absent with "none"; a missing key
    # means "unknown", which for archive.org style items is a complete file.
    def has_video(f):
        return f.get("vcodec") != "none"

    def has_audio(f):
        return f.get("acodec") != "none"

    # 1. one file with picture and sound: no ffmpeg merge needed
    progressive = [f for f in formats if has_video(f) and has_audio(f)]
    fitting = [(est(f), f) for f in progressive]
    fitting = [(s, f) for s, f in fitting if s and s <= CAP_BYTES]
    if fitting:
        best = _pick([f for _s, f in fitting])
        return str(best["format_id"]), est(best)

    # 2. best video-only + best audio-only
    video = [(est(f), f) for f in formats if has_video(f) and not has_audio(f)]
    video = [(s, f) for s, f in video if s and s <= CAP_BYTES * 0.92]
    audio = [(est(f), f) for f in formats if has_audio(f) and not has_video(f)]
    audio = [(s, f) for s, f in audio if s and s <= CAP_BYTES * 0.2]
    if video and audio:
        v = _pick([f for _s, f in video])
        a = max([f for _s, f in audio],
                key=lambda f: (f.get("abr") or f.get("tbr") or 0))
        vsize = dict((str(f["format_id"]), s) for s, f in video)[str(v["format_id"])]
        asize = dict((str(f["format_id"]), s) for s, f in audio)[str(a["format_id"])]
        return f"{v['format_id']}+{a['format_id']}", vsize + asize

    # 3. nothing fits: report the smallest size we know so the user hears a real number
    estimates = [s for s in (est(f) for f in formats) if s]
    if estimates:
        return None, min(estimates)

    # 4. sizes unknown: prefer a single progressive file (smaller, no merge),
    # then best video+audio. The size watchdog is the backstop.
    return f"b[filesize<{MAX_MB:g}M]/b/bv*[filesize<{MAX_MB:g}M]+ba/bv*+ba/b", None


def _dir_bytes(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def download(url, workdir, selector):
    """Run yt-dlp with a hard disk watchdog. Returns the downloaded file path."""
    os.makedirs(workdir, exist_ok=True)
    cmd = ytdlp_base() + [
        "-f", selector,
        "--merge-output-format", "mp4",
        "--write-thumbnail", "--convert-thumbnails", "jpg",
        "--max-filesize", f"{MAX_MB:g}M",
        "-o", os.path.join(workdir, "%(title).60s.%(ext)s"),
        url,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 900
    while proc.poll() is None:
        if _dir_bytes(workdir) > HARD_CAP_BYTES:
            proc.kill()
            raise RuntimeError("too_big")
        if time.time() > deadline:
            proc.kill()
            raise RuntimeError("timeout")
        time.sleep(1.5)
    out, err = proc.communicate()
    files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    files = [f for f in files if os.path.getsize(f) > 0 and not f.endswith((".part", ".ytdl"))]
    if not files:
        if "max-filesize" in (err or "") or "larger than max" in (err or ""):
            raise RuntimeError("too_big")
        raise RuntimeError(last_error(err))
    files.sort(key=os.path.getsize, reverse=True)
    return files[0]


TIKWM_HOSTS = ("https://www.tikwm.com/api/", "https://tikwm.com/api/")
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TIKTOK_STRATEGY = ""


def _json_body(text):
    """Parse JSON that may be wrapped in text (the jina proxy adds a header block)."""
    text = text or ""
    i = text.find("{")
    if i < 0:
        return None
    try:
        return json.loads(text[i:])
    except ValueError:
        return None


def _tikwm_direct(host, url):
    r = requests.get(host, params={"url": url, "hd": "1"},
                     headers={"User-Agent": BROWSER_UA,
                              "Accept": "application/json, text/plain, */*",
                              "Referer": "https://www.tikwm.com/"}, timeout=45)
    payload = _json_body(r.text)
    if not payload:
        raise RuntimeError(f"http {r.status_code} body {(r.text or '')[:100]!r}")
    return payload


def _tikwm_cffi(host, url):
    """Cloudflare fingerprints the TLS handshake, so a plain requests call gets 403
    from a datacenter IP. curl_cffi repeats a real Chrome handshake instead."""
    from curl_cffi import requests as creq
    r = creq.get(host, params={"url": url, "hd": "1"}, impersonate="chrome",
                 headers={"Referer": "https://www.tikwm.com/"}, timeout=45)
    payload = _json_body(r.text)
    if not payload:
        raise RuntimeError(f"http {r.status_code} body {(r.text or '')[:100]!r}")
    return payload


def _tikwm_jina(host, url):
    """Last resort: let a public reader fetch the API from its own IP."""
    target = f"{host}?url={url}&hd=1"
    r = requests.get("https://r.jina.ai/" + target, timeout=90,
                     headers={"User-Agent": BROWSER_UA, "Accept": "text/plain"})
    payload = _json_body(r.text)
    if not payload:
        raise RuntimeError(f"jina http {r.status_code} body {(r.text or '')[:100]!r}")
    return payload


def tiktok_resolve(url):
    """TikTok blocks datacenter IPs; resolve the play URL through a public resolver."""
    global TIKTOK_STRATEGY
    last = "no attempt"
    attempts = []
    for host in TIKWM_HOSTS:
        attempts.append((f"cffi {host}", lambda h=host: _tikwm_cffi(h, url)))
        attempts.append((f"direct {host}", lambda h=host: _tikwm_direct(h, url)))
        attempts.append((f"jina {host}", lambda h=host: _tikwm_jina(h, url)))
    for name, call in attempts:
        try:
            payload = call()
        except Exception as exc:  # noqa: BLE001
            last = f"{name}: {exc}"
            print(f"tikwm {name} failed: {exc}", flush=True)
            continue
        data = payload.get("data") or {}
        play = data.get("hdplay") or data.get("play")
        if not play:
            last = f"{name}: no play url ({str(payload.get('msg'))[:80]})"
            print(f"tikwm {name} gave no play url", flush=True)
            continue
        TIKTOK_STRATEGY = name
        print(f"tikwm ok via {name}", flush=True)
        size = data.get("hd_size") or data.get("size") or 0
        return {"play": play, "title": (data.get("title") or "tiktok").strip()[:80],
                "duration": data.get("duration") or 0, "size": int(size or 0),
                "thumb": data.get("cover") or data.get("origin_cover") or ""}
    print("tikwm gave up:", last, flush=True)
    raise RuntimeError("tiktok resolve failed")


def tiktok_download(url, workdir):
    meta = tiktok_resolve(url)
    play, title = meta["play"], meta["title"]
    os.makedirs(workdir, exist_ok=True)
    safe = re.sub(r"[^\w\u0600-\u06FF.-]+", "_", title)[:60] or "tiktok"
    path = os.path.join(workdir, f"{safe}.mp4")
    with requests.get(play, headers={"User-Agent": "Mozilla/5.0",
                                     "Referer": "https://www.tiktok.com/"},
                      stream=True, timeout=120) as r:
        r.raise_for_status()
        size = 0
        with open(path, "wb") as fh:
            for chunk in r.iter_content(256 * 1024):
                size += len(chunk)
                if size > HARD_CAP_BYTES:
                    fh.close()
                    os.remove(path)
                    raise RuntimeError("too_big")
                fh.write(chunk)
    cover_url = meta.get("thumb") or ""
    if cover_url:
        try:
            r = requests.get(cover_url, headers={"User-Agent": BROWSER_UA},
                             timeout=45, stream=True)
            if r.ok:
                with open(os.path.join(workdir, "cover_src.jpg"), "wb") as fh:
                    for chunk in r.iter_content(64 * 1024):
                        fh.write(chunk)
        except Exception as exc:  # noqa: BLE001 - a missing cover is not a failure
            print("tiktok cover fetch failed:", exc, flush=True)
    return path, title


# ---------------------------------------------------------------- diagnostics
def probe_codec(path):
    """ffprobe codec names, so a wrong container/codec is visible in /diag."""
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=codec_name,width,height",
                            "-of", "json", path],
                           capture_output=True, text=True, timeout=60)
        return json.loads(p.stdout or "{}").get("streams") or []
    except Exception:  # noqa: BLE001
        return []


def diag(url):
    """Run the real download path and report what happened, without messaging anyone."""
    workdir = os.path.join(WORK_DIR, "diag")
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir, exist_ok=True)
    t0 = time.time()
    try:
        path, title = fetch(url, workdir)
        return {"ok": True, "title": title, "bytes": os.path.getsize(path),
                "file": os.path.basename(path), "streams": probe_codec(path),
                "tiktok_strategy": TIKTOK_STRATEGY,
                "elapsed_s": round(time.time() - t0, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "elapsed_s": round(time.time() - t0, 1)}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- helpers
def human(nbytes):
    return f"{nbytes / 1048576:.1f} ميجا"


def cairo_time(ts):
    """The host runs in UTC; show history times in Egypt's clock.
    Egypt is UTC+2, plus DST from the last Friday of April to the last Thursday of October."""
    import calendar
    import datetime as dt
    t = dt.datetime.utcfromtimestamp(ts or 0)
    y = t.year

    def last_weekday(year, month, weekday):
        last = calendar.monthrange(year, month)[1]
        d = dt.date(year, month, last)
        while d.weekday() != weekday:
            d -= dt.timedelta(days=1)
        return d

    start = dt.datetime.combine(last_weekday(y, 4, 4), dt.time(0, 0))   # last Friday of April
    end = dt.datetime.combine(last_weekday(y, 10, 3), dt.time(21, 0))   # last Thursday 24:00
    offset = 3 if start <= t < end else 2
    return t + dt.timedelta(hours=offset)


def source_of(url):
    u = url.lower()
    if "tiktok.com" in u:
        return "تيك توك"
    if "instagram.com" in u or "instagr.am" in u:
        return "إنستجرام"
    if "archive.org" in u:
        return "أرشيف الإنترنت"
    if "youtube.com" in u or "youtu.be" in u:
        return "يوتيوب"
    if re.search(r"\.(mp4|m4v|mov|webm)(\?|$)", u):
        return "لينك مباشر"
    return "لينك"


def is_youtube(url):
    u = url.lower()
    return "youtube.com" in u or "youtu.be" in u


def fetch(url, workdir):
    """Download one link. Returns (path, title)."""
    is_tiktok = "tiktok.com" in url.lower()
    if is_tiktok and TIKTOK_FALLBACK:
        try:
            return tiktok_download(url, workdir)
        except Exception as exc:  # noqa: BLE001 - fall through to yt-dlp
            print(f"tikwm failed ({exc}); trying yt-dlp", flush=True)
    info = probe(url)
    title = (info.get("title") or "").strip()
    selector, est = choose_format(info)
    if selector is None:
        raise SizeError(est)
    return download(url, workdir, selector), title


class SizeError(Exception):
    def __init__(self, est=None):
        super().__init__("too_big")
        self.est = est


def deliver(chat_id, path, caption, url, source, cover="", user_id=0):
    """Send the file and record it in this user's history."""
    size = os.path.getsize(path)
    res = send_file(chat_id, path, caption, thumb_path=cover)
    if not res.get("ok"):
        raise RuntimeError(res.get("description") or "send failed")
    cached = cache_keep(path)
    hist_add(url, caption or os.path.splitext(os.path.basename(cached))[0], size, source,
             cached, user_id)
    print(f"sent {size} bytes to chat {chat_id}", flush=True)


def error_text(exc):
    err = str(exc)
    if isinstance(exc, SizeError):
        if exc.est:
            return (f"الفيديو حجمه حوالي {human(exc.est)} — أكبر من حد تليجرام "
                    f"للبوت (٥٠ ميجا). مش هينفع أبعته.")
        return "الفيديو أكبر من حد تليجرام للبوت (٥٠ ميجا). مش هينفع أبعته."
    if err == "youtube not supported":
        return ("يوتيوب مش مدعوم حاليًا — بيطلب تسجيل دخول من السيرفر. "
                "لينكات تيك توك أو إنستجرام أو mp4 مباشر شغالة.")
    if err == "too_big":
        return f"الفيديو أكبر من {MAX_MB:g} ميجا، فمش هينفع أبعته على تليجرام."
    if err == "timeout":
        return "التحميل خد وقت أطول من المسموح. جرّب لينك تاني أو فيديو أقصر."
    if "sign in to confirm" in err.lower():
        return ("الموقع بيرفض التحميل من السيرفر (بيطلب تسجيل دخول). "
                "لو يوتيوب، فهو مش مدعوم حاليًا.")
    if "private" in err.lower() or "login" in err.lower():
        return "الفيديو ده خاص أو محتاج تسجيل دخول، فمش قادر أوصله."
    if "tiktok resolve failed" in err.lower():
        return "تيك توك رافض اللينك ده دلوقتي. جرّب تاني بعد شوية."
    return "مش عارف أنزّل اللينك ده. تأكيد إنه شغال ومش خاص، وابعتلي تاني."


# ---------------------------------------------------------------- metadata first
PENDING = {}
PEND_SEQ = [0]


def pending_add(url):
    PEND_SEQ[0] += 1
    pid = str(PEND_SEQ[0])
    PENDING[pid] = {"url": url, "ts": time.time()}
    for key in [k for k, v in PENDING.items() if time.time() - v["ts"] > 3600]:
        PENDING.pop(key, None)
    return pid


def meta_of(url):
    """Title, duration and expected size, without downloading the video."""
    if "tiktok.com" in url.lower() and TIKTOK_FALLBACK:
        try:
            m = tiktok_resolve(url)
            return {"title": m["title"], "duration": m["duration"],
                    "size": m["size"], "thumb": m.get("thumb") or "",
                    "source": source_of(url)}
        except Exception as exc:  # noqa: BLE001 - fall through to yt-dlp
            print(f"meta via tikwm failed ({exc}); trying yt-dlp", flush=True)
    info = probe(url)
    _selector, est = choose_format(info)
    thumb = info.get("thumbnail") or ""
    if not thumb:
        thumbs = info.get("thumbnails") or []
        thumb = (thumbs[-1] or {}).get("url") if thumbs else ""
    return {"title": (info.get("title") or "").strip(),
            "duration": info.get("duration") or 0,
            "size": est, "thumb": thumb or "", "source": source_of(url)}


def clock(seconds):
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    return f"{seconds // 60}:{seconds % 60:02d}"


def meta_text(meta):
    lines = ["🎬 " + (meta.get("title") or "فيديو")]
    bits = []
    dur = clock(meta.get("duration"))
    if dur:
        bits.append("⏱️ المدة: " + dur)
    size = meta.get("size") or 0
    if size:
        bits.append("📦 الحجم: " + human(size))
    if bits:
        lines.append(" · ".join(bits))
    if size and size > CAP_BYTES:
        lines.append("")
        lines.append(f"الحجم أكبر من حد تليجرام للبوت (٥٠ ميجا)، فمش هينفع أبعته كملف.")
    else:
        lines.append("")
        lines.append("دوس «نزّل» وأنا أنزّله وأبعتهولك.")
    return "\n".join(lines)


def caption_text(meta):
    lines = [meta.get("title") or "فيديو"]
    bits = []
    dur = clock(meta.get("duration"))
    if dur:
        bits.append("⏱️ " + dur)
    size = meta.get("size") or 0
    if size:
        bits.append("📦 " + human(size))
    if bits:
        lines.append(" · ".join(bits))
    if size and size > CAP_BYTES:
        lines.append(f"أكبر من حد تليجرام للبوت (٥٠ ميجا) — مش هينفع أبعته كملف.")
    return "\n".join(lines)


def offer(chat_id, message_id, url):
    """Show what the video is, and wait for a tap before downloading anything."""
    status = say(chat_id, "بجيب معلومات الفيديو…", reply_to=message_id)
    status_id = (status.get("result") or {}).get("message_id")
    try:
        meta = meta_of(url)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        text = error_text(exc)
        if status_id:
            edit(chat_id, status_id, text)
        else:
            say(chat_id, text)
        return
    pid = pending_add(url)
    too_big = bool(meta.get("size")) and meta["size"] > CAP_BYTES
    rows = [[{"text": "⬇️ نزّل", "callback_data": f"dl:{pid}"},
             {"text": "✖️ إلغاء", "callback_data": f"no:{pid}"}]]
    if too_big:
        rows = [[{"text": "✖️ تمام", "callback_data": f"no:{pid}"}]]
    markup = {"inline_keyboard": rows}
    thumb = meta.get("thumb") or ""
    if thumb:
        try:
            params = {"chat_id": chat_id, "photo": thumb,
                  "caption": caption_text(meta)[:1000],
                  "reply_markup": json.dumps(markup)}
            res = api("sendPhoto", reply_to_message_id=message_id or 0, **params) if message_id else {"ok": False}
            if not res.get("ok"):
                # a reply target that no longer exists must not cost us the picture
                res = api("sendPhoto", **params)
        except Exception as exc:  # noqa: BLE001
            print("sendPhoto crashed:", exc, flush=True)
            res = {"ok": False}
        if res.get("ok"):
            print("photo card sent", flush=True)
            if status_id:
                api("deleteMessage", chat_id=chat_id, message_id=status_id)
            return
        print("sendPhoto failed:", res.get("description"), flush=True)
    text = meta_text(meta)
    if status_id:
        res = api("editMessageText", chat_id=chat_id, message_id=status_id, text=text,
                  disable_web_page_preview="true", reply_markup=json.dumps(markup))
        if not res.get("ok"):
            say(chat_id, text)
            api("sendMessage", chat_id=chat_id, text="⬇️", reply_markup=json.dumps(markup))
    else:
        api("sendMessage", chat_id=chat_id, text=text,
            disable_web_page_preview="true", reply_markup=json.dumps(markup))


def handle_callback(cb):
    cb_id = cb.get("id")
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    user_id = (cb.get("from") or {}).get("id")
    action, _, pid = data.partition(":")
    item = PENDING.pop(pid, None)
    if cb_id:
        api("answerCallbackQuery", callback_query_id=cb_id)
    if not chat_id or not user_id:
        return
    if not item:
        say(chat_id, "الطلب ده انتهى (السيرفر اتعمل له restart). ابعت اللينك تاني وأنا أعرضه.")
        return
    if action == "no":
        if message_id:
            api("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                reply_markup=json.dumps({"inline_keyboard": []}))
            api("editMessageText", chat_id=chat_id, message_id=message_id,
                text="تمام، ألغيت.", disable_web_page_preview="true")
        return
    if action == "dl":
        if message_id:
            api("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                reply_markup=json.dumps({"inline_keyboard": []}))
        threading.Thread(target=process, args=(chat_id, message_id, item["url"]),
                         daemon=True).start()


# ---------------------------------------------------------------- jobs
def process(chat_id, message_id, url, user_id=0):
    with JOB_LOCK:  # one download at a time keeps a small host alive
        workdir = os.path.join(WORK_DIR, f"job_{chat_id}_{message_id}")
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir, exist_ok=True)
        status = say(chat_id, "بنزّل…", reply_to=message_id)
        status_id = (status.get("result") or {}).get("message_id")
        try:
            if is_youtube(url):
                raise RuntimeError("youtube not supported")
            path, title = fetch(url, workdir)
            size = os.path.getsize(path)
            if size > TG_LIMIT:
                raise SizeError(size)
            if size < 1024:
                raise RuntimeError("empty file")
            cover = make_cover(find_cover(workdir), workdir)
            embed_cover(path, cover)
            deliver(chat_id, path, title, url, source_of(url), cover, user_id)
            if status_id:
                try:
                    api("deleteMessage", chat_id=chat_id, message_id=status_id)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001 - the user gets a plain answer
            if str(exc) != "youtube not supported":
                traceback.print_exc()
            text = error_text(exc)
            if status_id:
                edit(chat_id, status_id, text)
            else:
                say(chat_id, text)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


def resend(chat_id, message_id, entry):
    """Re-send one history entry, from the cache if the file is still here."""
    with JOB_LOCK:
        cached = entry.get("cache") or ""
        path = os.path.join(CACHE_DIR, cached) if cached else ""
        if path and os.path.exists(path) and os.path.getsize(path) > 0:
            try:
                res = send_file(chat_id, path, entry.get("title") or "")
                if res.get("ok"):
                    return
            except OSError:
                pass
        url = entry.get("url") or ""
        if not url:
            say(chat_id, "اللينك الأصلي مش محفوظ، فمش قادر أرجّعه.", reply_to=message_id)
            return
        status = say(chat_id,
                     "الملف مش موجود على السيرفر (النسخة المجانية بتفضّي الملفات)، "
                     "فبعيد تنزيله من اللينك الأصلي…",
                     reply_to=message_id)
        status_id = (status.get("result") or {}).get("message_id")
        workdir = os.path.join(WORK_DIR, f"resend_{chat_id}_{message_id}")
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir, exist_ok=True)
        try:
            path, title = fetch(url, workdir)
            size = os.path.getsize(path)
            if size > TG_LIMIT:
                raise SizeError(size)
            cover = make_cover(find_cover(workdir), workdir)
            embed_cover(path, cover)
            deliver(chat_id, path, title or entry.get("title") or "", url,
                    source_of(url), cover, entry.get("user") or 0)
            if status_id:
                try:
                    api("deleteMessage", chat_id=chat_id, message_id=status_id)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            text = "اللينك الأصلي مش راضي ينزّل تاني. " + error_text(exc)
            if status_id:
                edit(chat_id, status_id, text)
            else:
                say(chat_id, text)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- updates
def handle_update(update):
    if update.get("callback_query"):
        handle_callback(update["callback_query"])
        return
    msg = update.get("message") or update.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (msg.get("from") or {}).get("id")
    message_id = msg.get("message_id")
    if not chat_id or not user_id:
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()

    if text.startswith("/start"):
        say(chat_id, START_TEXT)
        return
    if text.startswith("/id"):
        say(chat_id, f"رقم حسابك: {user_id}\nرقم الشات: {chat_id}")
        return
    if text.startswith("/help"):
        say(chat_id, HELP_TEXT)
        return
    if text.startswith("/history") or text.startswith("/hist"):
        say(chat_id, hist_text(user_id))
        return
    if text.startswith("/usage"):
        say(chat_id, f"فاضلك {quota_left(user_id)} لينك النهاردة (الحد {DAILY_LIMIT}).")
        return

    # a bare number: re-send that history entry
    if NUM_RE.match(text):
        entry = hist_find(int(text.translate(ARABIC_DIGITS)), user_id)
        if not entry:
            say(chat_id, f"مفيش تحميل بالرقم {text} في /history.", reply_to=message_id)
            return
        threading.Thread(target=resend, args=(chat_id, message_id, entry),
                         daemon=True).start()
        return

    found = URL_RE.search(text)
    if not found:
        say(chat_id, "ابعتلي لينك فيديو لوحده وأنا أرجّعهولك كملف.")
        return

    url = found.group(0).rstrip(").,]")
    allowed, why = quota_take(user_id)
    if not allowed:
        say(chat_id, why, reply_to=message_id)
        return
    print(f"link from {user_id} chat {chat_id}: {url}", flush=True)
    # no preview card and no button: the download starts the moment the link lands
    threading.Thread(target=process, args=(chat_id, message_id, url), daemon=True).start()


def run_polling():
    api("deleteWebhook", drop_pending_updates="false")
    offset = 0
    print("polling…", flush=True)
    while True:
        try:
            res = api("getUpdates", _timeout=70, offset=offset, timeout=50,
                      allowed_updates=json.dumps(["message", "callback_query"]))
            if not res.get("ok"):
                time.sleep(5)
                continue
            for update in res.get("result") or []:
                offset = update["update_id"] + 1
                try:
                    handle_update(update)
                except Exception as exc:  # noqa: BLE001
                    print("handler error:", exc, flush=True)
        except requests.RequestException:
            time.sleep(5)


def run_webhook():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    port = int(os.environ.get("PORT") or 10000)
    path = f"/hook/{SECRET}"

    class Handler(BaseHTTPRequestHandler):
        def _text(self, body, code=200, ctype="text/plain; charset=utf-8"):
            raw = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802
            if self.path != path:
                self._text("not found", 404)
                return
            if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
                self._text("forbidden", 403)
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            self._text("ok")
            try:
                handle_update(json.loads(body.decode("utf-8")))
            except Exception as exc:  # noqa: BLE001
                print("handler error:", exc, flush=True)

        def do_GET(self):  # noqa: N802
            diag_path = f"/diag/{SECRET}"
            if self.path.startswith(diag_path + "?"):
                from urllib.parse import parse_qs, urlparse
                target = (parse_qs(urlparse(self.path).query).get("url") or [""])[0]
                if not target.startswith("http"):
                    self._text(json.dumps({"ok": False, "error": "need ?url="}), 400,
                               "application/json")
                    return
                self._text(json.dumps(diag(target), ensure_ascii=False), 200,
                           "application/json")
                return
            if self.path.split("?")[0] in ("/health", "/healthz", "/"):
                self._text(json.dumps({
                    "ok": True,
                    "bot": BOT_USERNAME,
                    "mode": MODE,
                    "uptime_s": int(time.time() - STARTED_AT),
                    "history": len(_hist_read()),
                    "cache_files": len(os.listdir(CACHE_DIR)) if os.path.isdir(CACHE_DIR) else 0,
                }), 200, "application/json")
                return
            self._text("ok")

        def log_message(self, *_args):
            pass

    if WEBHOOK_URL:
        res = api("setWebhook", url=f"{WEBHOOK_URL}{path}", secret_token=SECRET,
                  allowed_updates=json.dumps(["message", "callback_query"]),
                  drop_pending_updates="false")
        print("setWebhook:", res.get("ok"), res.get("description", ""), flush=True)
    print(f"webhook server on :{port}{path}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def main():
    global BOT_USERNAME
    if not TOKEN:
        sys.exit("BOT_TOKEN is not set")
    os.makedirs(WORK_DIR, exist_ok=True)
    me = api("getMe")
    if not me.get("ok"):
        # Keep the web server up so a host health check passes while the token
        # is being fixed; every message just fails until it is.
        print("bad token:", me.get("description"), flush=True)
        if MODE != "webhook":
            sys.exit(f"bad token: {me.get('description')}")
    else:
        BOT_USERNAME = me["result"].get("username") or ""
        print("bot:", BOT_USERNAME, flush=True)
    if MODE == "webhook":
        run_webhook()
    else:
        run_polling()


if __name__ == "__main__":
    main()

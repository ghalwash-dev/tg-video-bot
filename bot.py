#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Personal Telegram bot: send a video link, get the video back as a file.

Modes
  MODE=polling   (default) long polling; no public URL needed.
  MODE=webhook   small HTTP server; the host wakes on Telegram's POST.

Env
  BOT_TOKEN        required, token from @BotFather
  MODE             polling | webhook                      (default: polling)
  WEBHOOK_URL      public https base URL, e.g. https://x.onrender.com
  WEBHOOK_SECRET   path segment / Telegram secret         (default: derived from token)
  ALLOWED_IDS      comma separated Telegram user ids allowed to use the bot
  PORT             webhook port                           (default: $PORT or 10000)
  MAX_MB           hard cap for a download in MB          (default: 49)
  COOKIES_FILE     optional Netscape cookies.txt for sites that need a login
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
TIKTOK_FALLBACK = os.environ.get("TIKTOK_FALLBACK", "1") == "1"

MAX_MB = float(os.environ.get("MAX_MB", "49"))
CAP_BYTES = int(MAX_MB * 1024 * 1024)
HARD_CAP_BYTES = int(MAX_MB * 1024 * 1024 * 1.35)  # kill the download well before the disk fills
TG_LIMIT = 50 * 1024 * 1024  # Bot API upload limit

SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(TOKEN.encode()).hexdigest()[:24]
ALLOWED = {int(x) for x in re.findall(r"\d+", os.environ.get("ALLOWED_IDS", ""))}
OWNER_FILE = os.path.join(WORK_DIR, "owner.json")

URL_RE = re.compile(r"https?://[^\s<>\"']+")
JOB_LOCK = threading.Lock()

START_TEXT = (
    "ابعتلي أي لينك فيديو وأنا أنزّله وأبعتهولك كملف.\n"
    "الحد الأقصى ٥٠ ميجا (حد تليجرام للبوت).\n"
    "شغال مع يوتيوب وأرشيف الإنترنت وتيك توك وأي موقع بيدعمه yt-dlp."
)
HELP_TEXT = (
    "طريقة الاستخدام:\n"
    "• ابعت لينك لوحده وأنا أرجّع الفيديو كملف.\n"
    "• /id لعرض رقم حسابك (للتقييد).\n"
    "• الفيديوهات الأكبر من ٥٠ ميجا مش هتتبعت — هقولك حجمها بالظبط."
)


# ---------------------------------------------------------------- Telegram API
def api(method, _files=None, _timeout=60, **params):
    url = f"{API_BASE}/bot{TOKEN}/{method}"
    r = requests.post(url, data=params, files=_files, timeout=_timeout)
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "description": f"HTTP {r.status_code}"}


def say(chat_id, text, reply_to=None):
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_to:
        params["reply_to_message_id"] = reply_to
    return api("sendMessage", **params)


def edit(chat_id, message_id, text):
    return api("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
               disable_web_page_preview=True)


def send_file(chat_id, path, caption="", as_video=True):
    name = os.path.basename(path)
    with open(path, "rb") as fh:
        if as_video:
            res = api("sendVideo", _files={"video": (name, fh)},
                      _timeout=600, chat_id=chat_id, caption=caption[:1000],
                      supports_streaming="true")
            if res.get("ok"):
                return res
            fh.seek(0)
        res = api("sendDocument", _files={"document": (name, fh)},
                  _timeout=600, chat_id=chat_id, caption=caption[:1000])
    return res


# ---------------------------------------------------------------- permissions
def is_allowed(user_id):
    if ALLOWED:
        return user_id in ALLOWED
    # No allow list configured: the first user to talk to the bot owns it.
    try:
        with open(OWNER_FILE) as fh:
            return json.load(fh).get("owner") == user_id
    except (OSError, ValueError):
        os.makedirs(WORK_DIR, exist_ok=True)
        with open(OWNER_FILE, "w") as fh:
            json.dump({"owner": user_id, "since": int(time.time())}, fh)
        return True


# ---------------------------------------------------------------- yt-dlp
def ytdlp_base():
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-warnings",
           "--no-progress", "--newline", "--restrict-filenames"]
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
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
        fitting.sort(key=lambda x: (x[1].get("height") or 0, x[1].get("tbr") or 0))
        size, best = fitting[-1]
        return str(best["format_id"]), size

    # 2. best video-only + best audio-only
    video = [(est(f), f) for f in formats if has_video(f) and not has_audio(f)]
    video = [(s, f) for s, f in video if s and s <= CAP_BYTES * 0.92]
    audio = [(est(f), f) for f in formats if has_audio(f) and not has_video(f)]
    audio = [(s, f) for s, f in audio if s and s <= CAP_BYTES * 0.2]
    if video and audio:
        video.sort(key=lambda x: (x[1].get("height") or 0, x[1].get("tbr") or 0))
        audio.sort(key=lambda x: (x[1].get("abr") or x[1].get("tbr") or 0))
        vsize, v = video[-1]
        asize, a = audio[-1]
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


def tiktok_resolve(url):
    """TikTok blocks datacenter IPs; resolve the play URL through a public resolver."""
    r = requests.get("https://www.tikwm.com/api/", params={"url": url},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=40)
    data = r.json().get("data") or {}
    play = data.get("hdplay") or data.get("play")
    if not play:
        raise RuntimeError("tiktok resolve failed")
    title = (data.get("title") or "tiktok").strip()[:80]
    return play, title


def tiktok_download(url, workdir):
    play, title = tiktok_resolve(url)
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
    return path


# ---------------------------------------------------------------- job
def human(nbytes):
    return f"{nbytes / 1048576:.1f} ميجا"


def process(chat_id, message_id, url):
    with JOB_LOCK:  # one download at a time keeps a small host alive
        workdir = os.path.join(WORK_DIR, f"job_{chat_id}_{message_id}")
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir, exist_ok=True)
        status = say(chat_id, "بنزّل…", reply_to=message_id)
        status_id = (status.get("result") or {}).get("message_id")
        try:
            is_tiktok = "tiktok.com" in url.lower()
            path, title = None, ""

            if is_tiktok and TIKTOK_FALLBACK:
                try:
                    path = tiktok_download(url, workdir)
                except Exception:
                    path = None

            if path is None:
                info = probe(url)
                title = (info.get("title") or "").strip()
                selector, est = choose_format(info)
                if selector is None:
                    if est:
                        text = (f"الفيديو حجمه حوالي {human(est)} — أكبر من حد تليجرام "
                                f"للبوت (٥٠ ميجا). مش هينفع أبعته.")
                    else:
                        text = "الفيديو أكبر من حد تليجرام للبوت (٥٠ ميجا). مش هينفع أبعته."
                    if status_id:
                        edit(chat_id, status_id, text)
                    else:
                        say(chat_id, text)
                    return
                path = download(url, workdir, selector)

            size = os.path.getsize(path)
            if size > TG_LIMIT:
                text = (f"نزّلته بس حجمه {human(size)} — أكبر من حد تليجرام للبوت (٥٠ ميجا). "
                        f"مش هينفع أبعته.")
                if status_id:
                    edit(chat_id, status_id, text)
                else:
                    say(chat_id, text)
                return

            if size < 1024:
                raise RuntimeError("empty file")

            caption = title[:200] if title else ""
            res = send_file(chat_id, path, caption)
            if not res.get("ok"):
                raise RuntimeError(res.get("description") or "send failed")
            print(f"sent {size} bytes to chat {chat_id}", flush=True)
            if status_id:
                try:
                    api("deleteMessage", chat_id=chat_id, message_id=status_id)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001 - the user gets a plain answer
            traceback.print_exc()
            err = str(exc)
            if err == "too_big":
                text = f"الفيديو أكبر من {MAX_MB:g} ميجا، فمش هينفع أبعته على تليجرام."
            elif err == "timeout":
                text = "التحميل خد وقت أطول من المسموح. جرّب لينك تاني أو فيديو أقصر."
            elif "sign in to confirm" in err.lower():
                text = ("يوتيوب بيرفض التحميل من السيرفر (بيطلب تسجيل دخول). "
                        "اللينك ده محتاج كوكيز من حساب جوجل أو تشغيل البوت على جهازك.")
            elif "private" in err.lower() or "login" in err.lower():
                text = "الفيديو ده خاص أو محتاج تسجيل دخول، فمش قادر أوصله."
            else:
                text = "مش عارف أنزّل اللينك ده. تأكيد إنه شغال ومش خاص، وابعتلي تاني."
            if status_id:
                edit(chat_id, status_id, text)
            else:
                say(chat_id, text)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- updates
def handle_update(update):
    msg = update.get("message") or update.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (msg.get("from") or {}).get("id")
    message_id = msg.get("message_id")
    if not chat_id or not user_id:
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()

    if text.startswith("/start"):
        if is_allowed(user_id):
            say(chat_id, START_TEXT)
        else:
            say(chat_id, "البوت ده شخصي.")
        return
    if text.startswith("/id"):
        say(chat_id, f"رقم حسابك: {user_id}\nرقم الشات: {chat_id}")
        return
    if text.startswith("/help"):
        say(chat_id, HELP_TEXT)
        return

    if not is_allowed(user_id):
        say(chat_id, "البوت ده شخصي.")
        return

    found = URL_RE.search(text)
    if not found:
        say(chat_id, "ابعتلي لينك فيديو لوحده وأنا أرجّعهولك كملف.")
        return

    url = found.group(0).rstrip(").,]")
    print(f"link from {user_id} chat {chat_id}: {url}", flush=True)
    threading.Thread(target=process, args=(chat_id, message_id, url), daemon=True).start()


def run_polling():
    api("deleteWebhook", drop_pending_updates="false")
    offset = 0
    print("polling…", flush=True)
    while True:
        try:
            res = api("getUpdates", _timeout=70, offset=offset, timeout=50,
                      allowed_updates=json.dumps(["message"]))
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
        def do_POST(self):  # noqa: N802
            if self.path != path:
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            try:
                handle_update(json.loads(body.decode("utf-8")))
            except Exception as exc:  # noqa: BLE001
                print("handler error:", exc, flush=True)

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("ok".encode())

        def log_message(self, *_args):
            pass

    if WEBHOOK_URL:
        res = api("setWebhook", url=f"{WEBHOOK_URL}{path}", secret_token=SECRET,
                  allowed_updates=json.dumps(["message"]), drop_pending_updates="false")
        print("setWebhook:", res.get("ok"), res.get("description", ""), flush=True)
    print(f"webhook server on :{port}{path}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def main():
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
        print("bot:", me["result"].get("username"), flush=True)
    if MODE == "webhook":
        run_webhook()
    else:
        run_polling()


if __name__ == "__main__":
    main()

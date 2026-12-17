#!/usr/bin/env python3
"""Clean Tube: download YouTube videos and mute profanity, from one app window.

  pythonw cleantube.py           open the app (a local page shown in an Edge app window)
  python  cleantube.py --run     download + clean without a window (what the scheduled task runs)

Lives in the same folder as clean.py, yt-dlp.conf, channels.txt, badwords.txt and settings.ini.
Only Python's standard library is needed here; cleaning needs faster-whisper (the app can install it).
"""
import csv, importlib, io, json, os, platform, re, secrets, shutil, subprocess, sys, threading, time
import urllib.error, urllib.request, webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_VERSION = "2026.12.17"  # bump together with UI_VERSION in ui.html on every change
FROZEN = getattr(sys, "frozen", False)  # running as CleanTube.exe
ROOT = (Path(sys.executable).parent if FROZEN else Path(__file__).parent).resolve()
BUNDLE = Path(getattr(sys, "_MEIPASS", ROOT))
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0
PORT = int(os.environ.get("CLEANTUBE_PORT", "8765"))
TASK_NAME = "Clean Tube"

STATUS = ROOT / ".cleantube-status.json"
CANCEL = ROOT / ".cleantube-cancel"
QUEUE = ROOT / "queue.json"
CHANNELS_TXT = ROOT / "channels.txt"
CHANNELS_JSON = ROOT / "channels.json"
SETTINGS = ROOT / "settings.ini"
REPORTS = ROOT / "reports.jsonl"
APPLOG = ROOT / "cleantube.log"
APP_CONF = ROOT / ".cleantube-yt-dlp.conf"
CLEAN_LOCK = ROOT / ".clean.lock"
INBOX = ROOT / ".clean-inbox.txt"
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov"}

FORMATS = {
    "1080p": "bv*[height<=1080]+ba/b[height<=1080]",
    "720p": "bv*[height<=720]+ba/b[height<=720]",
    "480p": "bv*[height<=480]+ba/b[height<=480]",
}
SCHEDULES = {"off": 0, "1h": 1, "3h": 3, "6h": 6, "12h": 12, "24h": 24}
MODELS = ["tiny.en", "base.en", "small.en", "medium.en", "distil-small.en", "distil-medium.en", "distil-large-v3"]
DEFAULTS = {
    "days": "7", "quality": "1080p", "schedule": "off", "clean_mode": "mute", "max_hits": "25",
    "model": "small.en", "keep_originals": "0", "min_free_gb": "10", "retention_days": "0",
    "notify_pc": "1", "notify_phone": "0", "ntfy_topic": "", "notify_runs": "1", "daily_summary": "1", "summary_hour": "20", "notify_click": "", "clean_python": "", "ready_folder": "", "use_gpu": "1",
}


# ----------------------------------------------------------------- helpers
def console_python():
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").exists():
        return str(exe.parent / "python.exe")
    return str(exe)


def windowless_python():
    exe = Path(sys.executable)
    w = exe.parent / "pythonw.exe"
    return str(w) if IS_WIN and w.exists() else str(exe)


def find_python():
    """The installed Python that runs yt-dlp and the cleaner. CleanTube.exe is only the app window,
    so updates to yt-dlp and the speech engine keep working with pip."""
    env = os.environ.get("CLEANTUBE_PYTHON")
    if env and Path(env).is_file():
        return env
    ini = ROOT / "settings.ini"
    if ini.exists():
        m = re.search(r"(?m)^\s*python\s*=\s*(.+?)\s*$", ini.read_text(encoding="utf-8", errors="ignore"))
        if m and Path(m.group(1).strip('"')).is_file():
            return m.group(1).strip('"')
    if not FROZEN:
        return console_python()
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    cands = sorted(local.glob("Python/pythoncore-3*/python.exe"), reverse=True) + \
        sorted(local.glob("Programs/Python/Python3*/python.exe"), reverse=True)
    for c in cands:
        if c.is_file():
            return str(c)
    w = shutil.which("python")
    if w and "WindowsApps" not in w:
        return w
    if shutil.which("py"):
        try:
            r = subprocess.run(["py", "-3", "-c", "import sys; print(sys.executable)"], capture_output=True,
                               text=True, timeout=20, creationflags=NO_WINDOW)
            if r.returncode == 0 and Path(r.stdout.strip()).is_file():
                return r.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


PY = find_python()


def as_int(v, default):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


def read_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(p, data):
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for _ in range(5):  # Windows can briefly lock a file another thread is reading
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            time.sleep(0.05)


_log_lock = threading.Lock()


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n"
    with _log_lock:
        try:
            if APPLOG.exists() and APPLOG.stat().st_size > 2_000_000:  # keep the log small
                APPLOG.write_bytes(APPLOG.read_bytes()[-1_000_000:])
            with APPLOG.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass


def run_quiet(cmd, timeout=120, env=None):
    try:
        return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, creationflags=NO_WINDOW, env=env)
    except (OSError, TypeError, subprocess.TimeoutExpired) as e:  # TypeError: no Python found
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def kill_tree(pid):
    if not pid:
        return
    if IS_WIN:
        run_quiet(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=20)
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def open_path(p):
    try:
        if IS_WIN:
            os.startfile(str(p))  # noqa
        else:
            subprocess.Popen(["xdg-open", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def recycle(p):
    if IS_WIN:
        env = dict(os.environ, CT_PATH=str(p))
        run_quiet(["powershell", "-NoProfile", "-Command",
                   "Add-Type -AssemblyName Microsoft.VisualBasic; "
                   "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($env:CT_PATH,'OnlyErrorDialogs','SendToRecycleBin')"],
                  timeout=60, env=env)
        if Path(p).exists():
            os.remove(p)
    else:
        os.remove(p)


def nice_title(p):
    return re.sub(r"^\d{8} - ", "", Path(p).stem)


def date_from_name(p):
    m = re.match(r"^(\d{4})(\d{2})(\d{2}) - ", Path(p).name)
    if not m:
        return ""
    try:
        return datetime(int(m[1]), int(m[2]), int(m[3])).strftime("%b %d").replace(" 0", " ")
    except ValueError:
        return ""


def ago(ts):
    s = max(0, time.time() - ts)
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} days ago"


def fmt_secs(sec):
    sec = int(sec or 0)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def mask(word):
    w = word.strip()
    return w[:1] + "*" * max(1, len(w) - 1) if w else "***"


def inside(child, parent):
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


# ----------------------------------------------------------------- settings
def read_settings():
    cfg = dict(DEFAULTS)
    if SETTINGS.exists():
        for line in SETTINGS.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                cfg[k.strip().lower()] = v.strip()
    return cfg


def write_settings(updates):
    lines = SETTINGS.read_text(encoding="utf-8", errors="ignore").splitlines() if SETTINGS.exists() else []
    for k, v in updates.items():
        pat = re.compile(rf"^\s*{re.escape(k)}\s*=", re.I)
        lines = [l for l in lines if not pat.match(l)] + [f"{k}={v}"]
    SETTINGS.write_text("\n".join(lines) + "\n", encoding="ascii", errors="replace")


def clean_python():
    p = read_settings().get("clean_python", "").strip().strip('"')
    return p if p else PY


def validate_settings(body):
    out = {}
    for k, v in body.items():
        v = str(v).strip()
        if k == "days" and 0 <= as_int(v, -1) <= 3650: out[k] = str(as_int(v, 7))
        elif k == "quality" and v in FORMATS: out[k] = v
        elif k == "schedule" and v in SCHEDULES: out[k] = v
        elif k == "clean_mode" and v in ("mute", "quarantine"): out[k] = v
        elif k == "max_hits" and 1 <= as_int(v, 0) <= 1000: out[k] = str(as_int(v, 25))
        elif k == "model" and v in MODELS: out[k] = v
        elif k in ("keep_originals", "notify_pc", "notify_phone", "use_gpu", "notify_runs", "daily_summary") and v in ("0", "1"): out[k] = v
        elif k == "summary_hour" and 0 <= as_int(v, -1) <= 23: out[k] = str(as_int(v, 20))
        elif k == "notify_click":
            if v and not re.fullmatch(r"https?://[^\s\"'<>]{1,300}", v):
                raise ValueError("Tap-to-open link must start with http:// or https://")
            out[k] = v
        elif k == "min_free_gb" and 0 <= as_int(v, -1) <= 5000: out[k] = str(as_int(v, 10))
        elif k == "retention_days" and 0 <= as_int(v, -1) <= 3650: out[k] = str(as_int(v, 0))
        elif k == "ntfy_topic" and re.fullmatch(r"[A-Za-z0-9_-]{0,64}", v): out[k] = v
        elif k == "ready_folder":
            v = v.strip('"')
            if v:
                if len(v) > 240 or "\n" in v:
                    raise ValueError("That folder path is too long.")
                p = (Path(v) if Path(v).is_absolute() else ROOT / v).resolve()
                if p == ROOT or inside(ROOT, p) or inside(p, ROOT / "_flagged") or inside(p, ROOT / "_originals"):
                    raise ValueError("Pick a different folder for cleaned videos (not the YouTube folder itself).")
                try:
                    p.mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    raise ValueError(f"Couldn't create that folder: {e}")
            out[k] = v
        else:
            raise ValueError(f"Invalid setting: {k}")
    return out


# ----------------------------------------------------------------- schedule (Windows Task Scheduler)
_next_cache = {"at": 0, "val": None}


def next_run():
    if not IS_WIN:
        return None
    if time.time() - _next_cache["at"] < 60:
        return _next_cache["val"]
    r = run_quiet(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "CSV", "/NH"], timeout=20)
    val = None
    if r.returncode == 0 and r.stdout.strip():
        try:
            row = next(csv.reader(io.StringIO(r.stdout.strip().splitlines()[0])))
            val = row[1] if len(row) > 1 else None
        except Exception:
            val = None
    _next_cache.update(at=time.time(), val=val)
    return val


def set_schedule(value):
    hours = SCHEDULES[value]
    if not IS_WIN:
        raise ValueError("Scheduling only works on Windows.")
    _next_cache["at"] = 0
    if hours == 0:
        run_quiet(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], timeout=30)
        return
    tr = f'"{sys.executable}" --run' if FROZEN else f'"{windowless_python()}" "{ROOT / "cleantube.py"}" --run'
    sched = ["/SC", "DAILY", "/ST", "18:00"] if hours == 24 else ["/SC", "HOURLY", "/MO", str(hours)]
    r = run_quiet(["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr, *sched, "/F"], timeout=30)
    if r.returncode != 0:
        raise ValueError("Couldn't create the scheduled task: " + (r.stderr or r.stdout).strip()[:200])


# ----------------------------------------------------------------- channels
def read_channel_urls():
    if not CHANNELS_TXT.exists():
        return []
    return [l.strip() for l in CHANNELS_TXT.read_text(encoding="utf-8", errors="ignore").splitlines()
            if l.strip() and not l.strip().startswith("#")]


def channel_meta():
    return read_json(CHANNELS_JSON, {}).get("channels", {})


def save_channel_meta(meta):
    data = read_json(CHANNELS_JSON, {})
    data["channels"] = meta
    write_json(CHANNELS_JSON, data)


def channel_name(url, meta):
    m = meta.get(url, {})
    if m.get("folder"):
        return m["folder"]
    h = re.search(r"@([\w.-]+)", url)
    if h:
        return h.group(1)
    if "list=" in url:
        return "Playlist"
    parts = [x for x in url.split("?")[0].rstrip("/").split("/")
             if x and x.lower() not in ("videos", "streams", "shorts", "featured", "live", "playlists")]
    last = parts[-1] if parts else url
    if re.fullmatch(r"UC[\w-]{20,}", last):
        return "Channel " + last[2:8] + "…"  # shows its real name after the first download
    return last


def list_channels():
    meta, cfg = channel_meta(), read_settings()
    out = []
    for url in read_channel_urls():
        m = meta.get(url, {})
        out.append({"url": url, "name": channel_name(url, meta), "days": str(m.get("days") or cfg["days"]),
                    "mode": m.get("mode", "default"), "folder": m.get("folder", ""),
                    "enabled": m.get("enabled", True) is not False})
    return out


def enabled_channels():
    meta = channel_meta()
    return [u for u in read_channel_urls() if meta.get(u, {}).get("enabled", True) is not False]


def add_channel(url):
    url = url.strip()
    if not re.search(r"(youtube\.com|youtu\.be)/", url):
        raise ValueError("Paste a YouTube channel or playlist link.")
    if not url.lower().startswith("http"):
        url = "https://" + url
    if url in read_channel_urls():
        raise ValueError("That channel is already in the list.")
    text = CHANNELS_TXT.read_text(encoding="utf-8", errors="ignore") if CHANNELS_TXT.exists() else \
        "# One channel/playlist URL per line. Lines starting with # are ignored.\n"
    if text and not text.endswith("\n"):
        text += "\n"
    CHANNELS_TXT.write_text(text + url + "\n", encoding="utf-8")
    return channel_name(url, {})


def remove_channel(url):
    if not CHANNELS_TXT.exists():
        return
    lines = CHANNELS_TXT.read_text(encoding="utf-8", errors="ignore").splitlines()
    CHANNELS_TXT.write_text("\n".join(l for l in lines if l.strip() != url) + "\n", encoding="utf-8")
    meta = channel_meta()
    meta.pop(url, None)
    save_channel_meta(meta)


def update_channel(url, days=None, mode=None, enabled=None):
    if url not in read_channel_urls():
        raise ValueError("Unknown channel.")
    meta = channel_meta()
    m = meta.setdefault(url, {})
    if days is not None:
        if not 0 <= as_int(days, -1) <= 3650:
            raise ValueError("Invalid number of days.")
        m["days"] = as_int(days, 7)
    if mode is not None:
        if mode not in ("default", "mute", "quarantine", "off"):
            raise ValueError("Invalid mode.")
        m["mode"] = mode
    if enabled is not None:
        m["enabled"] = bool(enabled)
    save_channel_meta(meta)


# ----------------------------------------------------------------- queue, reports, words
def read_queue():
    q = [p for p in read_json(QUEUE, []) if isinstance(p, str) and Path(p).is_file()]
    return q


def write_queue(q):
    write_json(QUEUE, q)


def read_reports(limit=2000):
    if not REPORTS.exists():
        return []
    out = []
    for l in REPORTS.read_text(encoding="utf-8", errors="ignore").splitlines()[-limit:]:
        try:
            out.append(json.loads(l))
        except ValueError:
            pass
    return out


def append_report(rec):
    rec.setdefault("time", datetime.now().isoformat(timespec="seconds"))
    with REPORTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


_mod_lock = threading.Lock()


def clean_mod():
    """Fresh copy of clean.py's logic (picks up settings and word-list changes)."""
    with _mod_lock:
        import clean
        importlib.reload(clean)
        clean.load_words()
        return clean


def ignore_file():
    for n in ("ignore.txt", "ignore.txt.txt"):
        if (ROOT / n).exists():
            return ROOT / n
    return ROOT / "ignore.txt"


def badwords_file():
    p = clean_mod().find_list("badwords.txt")
    if p and p.name.lower() == "badwords-default.txt":  # editing should make the user's own copy
        dest = ROOT / "badwords.txt"
        shutil.copyfile(p, dest)
        return dest
    return p or ROOT / "badwords.txt"


def ignore_words():
    p = ignore_file()
    if not p.exists():
        return []
    return [l.strip().lower() for l in p.read_text(encoding="utf-8", errors="ignore").splitlines()
            if l.strip() and not l.startswith("#")]


def set_ignore(word, add):
    word = word.strip().lower()
    if not word or len(word) > 60:
        raise ValueError("Type a word first.")
    p = ignore_file()
    lines = p.read_text(encoding="utf-8", errors="ignore").splitlines() if p.exists() else \
        ["# Words in badwords.txt that should NOT be muted (one per line)."]
    lines = [l for l in lines if l.strip().lower() != word]
    if add:
        lines.append(word)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def word_test(text):
    c = clean_mod()
    toks = text.split()[:200]
    words = [(t, float(i), i + 0.5) for i, t in enumerate(toks)]
    bad = set()
    for s, e, _ in c.find_hits(words):
        bad.update(range(int(s), int(e) + 1))
    out, safe = [], []
    for i, t in enumerate(toks):
        cls = "bad" if i in bad else ("safe" if c.norm(t) in c.SAFE else "")
        if cls == "safe":
            safe.append(c.norm(t))
        out.append({"text": t, "cls": cls})
    n = len([o for o in out if o["cls"] == "bad"])
    summary = "Nothing would be muted." if n == 0 else f"{n} word{'s' if n != 1 else ''} would be muted."
    if safe:
        summary += " Allowed on purpose: " + ", ".join(dict.fromkeys(safe)) + "."
    return {"tokens": out, "summary": summary}


# ----------------------------------------------------------------- setup checks
CHECKS = {"items": [], "at": None, "running": False}


def cookie_browser():
    p = ROOT / "yt-dlp.conf"
    if p.exists():
        m = re.search(r"--cookies-from-browser\s+\"?([A-Za-z]+)", p.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return m.group(1).lower()
    return None


def cookie_check():
    b = cookie_browser()
    if not b:
        return {"id": "cookies", "name": "Browser sign-in", "ok": True, "note": "Not using browser cookies"}
    appdata, local = os.environ.get("APPDATA", ""), os.environ.get("LOCALAPPDATA", "")
    if b == "firefox":
        bases = [Path(appdata) / "Mozilla/Firefox/Profiles", Path.home() / ".mozilla/firefox"]
        found = any(any(base.glob("*/cookies.sqlite")) for base in bases if base.exists())
    else:
        bases = {"chrome": Path(local) / "Google/Chrome/User Data", "edge": Path(local) / "Microsoft/Edge/User Data",
                 "brave": Path(local) / "BraveSoftware/Brave-Browser/User Data"}
        found = bases.get(b, Path("/nonexistent")).exists()
    name = b.capitalize()
    return {"id": "cookies", "name": f"{name} sign-in for YouTube", "ok": found,
            "note": f"{name} profile found; yt-dlp uses its YouTube sign-in" if found
            else f"No {name} profile found. Sign in to YouTube in {name}, or change --cookies-from-browser in yt-dlp.conf"}


def gpu_check(cp):
    smi, name = shutil.which("nvidia-smi"), None
    if smi:
        r = run_quiet([smi, "--query-gpu=name", "--format=csv,noheader"], timeout=20)
        if r.returncode == 0 and r.stdout.strip():
            name = r.stdout.strip().splitlines()[0].strip()
    if not name:
        return {"id": "gpu", "name": "Graphics card", "ok": True,
                "note": "No NVIDIA card found, so cleaning runs on the CPU (batched for speed)"}
    if read_settings().get("use_gpu", "1") == "0":
        return {"id": "gpu", "name": f"Graphics card ({name})", "ok": True,
                "note": "Turned off in Settings › Cleaning, so cleaning runs on the CPU"}
    r = run_quiet([cp, "-c", "import nvidia.cublas, nvidia.cudnn, ctranslate2; print(ctranslate2.get_cuda_device_count())"], timeout=120)
    if r.returncode == 0 and r.stdout.strip().splitlines()[-1:] and r.stdout.strip().splitlines()[-1].strip().isdigit() \
            and int(r.stdout.strip().splitlines()[-1]) > 0:
        return {"id": "gpu", "name": f"Graphics card ({name})", "ok": True, "note": "Ready: cleaning runs on the graphics card"}
    return {"id": "gpu", "name": f"Graphics card ({name})", "ok": True, "fix": "gpu",
            "note": "Found, but not set up yet. Enable it to make cleaning about 5–10× faster (about a 1 GB download)"}


def run_checks():
    if CHECKS["running"]:
        return
    CHECKS["running"] = True
    try:
        cfg, cp = read_settings(), clean_python()
        if PY:
            r = run_quiet([PY, "--version"], timeout=30)
            items = [{"id": "python", "name": (r.stdout or r.stderr).strip() or "Python", "ok": r.returncode == 0, "note": PY}]
        else:
            items = [{"id": "python", "name": "Python", "ok": False,
                      "note": "Not found. Install Python from python.org, or add python=C:\\path\\to\\python.exe to settings.ini"}]
        ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
        items.append({"id": "ffmpeg", "name": "ffmpeg", "ok": bool(ff and fp),
                      "note": "Found; used to merge and mute audio" if ff and fp
                      else "ffmpeg/ffprobe not found on PATH: downloads can't merge and muting can't run"})
        r = run_quiet([cp, "-c", "import faster_whisper; print(faster_whisper.__version__)"], timeout=180)
        ok = r.returncode == 0
        items.append({"id": "engine", "name": "Speech engine (faster-whisper)", "ok": ok,
                      "note": f"Installed (version {r.stdout.strip()}) · model {cfg['model']}" if ok
                      else "Not installed, so cleaning can't run", "fix": None if ok else "install"})
        items.append(gpu_check(cp))
        items.append(cookie_check())
        free = shutil.disk_usage(ROOT).free / 1e9
        mn = as_int(cfg["min_free_gb"], 10)
        items.append({"id": "disk", "name": "Free disk space", "ok": free >= mn,
                      "note": f"{free:.0f} GB free (downloads pause below {mn} GB)"})
        r = run_quiet([*ytdlp_cmd(), "--version"], timeout=60)
        items.append({"id": "ytdlp", "name": "yt-dlp", "ok": r.returncode == 0,
                      "note": f"Version {r.stdout.strip()} · updated automatically once a day" if r.returncode == 0
                      else "Not working: " + (r.stderr.strip().splitlines() or ["unknown error"])[-1][:160]})
        bw = clean_mod().read_list("badwords.txt")
        items.append({"id": "words", "name": "Word list", "ok": bool(bw),
                      "note": (f"{len(bw)} words and phrases" + (" (from badwords-default.txt)" if (clean_mod().find_list("badwords.txt") or Path()).name.lower() == "badwords-default.txt" else ""))
                      if bw else f"badwords.txt is missing or empty in {ROOT}"})
        CHECKS.update(items=items, at=datetime.now().strftime("%I:%M %p").lstrip("0"))
    finally:
        CHECKS["running"] = False


def ytdlp_cmd():
    fake = os.environ.get("CLEANTUBE_YTDLP")  # for testing
    return [PY, fake] if fake else [PY, "-m", "yt_dlp"]


# ----------------------------------------------------------------- notifications
def notify(body, ok=True, title="Clean Tube", priority=3, tags=None):
    """Windows notification and/or phone push (ntfy). title must be plain ASCII (an ntfy header)."""
    cfg = read_settings()
    if cfg.get("notify_pc") == "1" and IS_WIN:
        ps = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
              "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
              "$x = $t.GetElementsByTagName('text'); $x.Item(0).AppendChild($t.CreateTextNode($env:CT_TITLE)) > $null;"
              "$x.Item(1).AppendChild($t.CreateTextNode($env:CT_MSG)) > $null;"
              "$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
              "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($t))")
        run_quiet(["powershell", "-NoProfile", "-Command", ps], timeout=30, env=dict(os.environ, CT_MSG=body, CT_TITLE=title))
    topic = cfg.get("ntfy_topic", "")
    if cfg.get("notify_phone") == "1" and topic:
        headers = {"Title": title.encode("ascii", "replace").decode(), "Priority": str(priority),
                   "Tags": ",".join(tags or (["white_check_mark"] if ok else ["warning"]))}
        if cfg.get("notify_click"):
            headers["Click"] = cfg["notify_click"]
        try:
            req = urllib.request.Request(os.environ.get("CLEANTUBE_NTFY", "https://ntfy.sh") + f"/{topic}", data=body.encode("utf-8"), method="POST", headers=headers)
            urllib.request.urlopen(req, timeout=15)
        except Exception as e:
            log(f"phone notification failed: {e}")


def short_list(titles, n=3):
    titles = [t if len(t) <= 60 else t[:57] + "..." for t in titles]
    return ", ".join(titles[:n]) + (f" +{len(titles) - n} more" if len(titles) > n else "")


SUMMARY_STATE = ROOT / ".cleantube-summary.json"
_summary_lock = threading.Lock()


def maybe_daily_summary(force=False):
    """Once a day, after the chosen hour, sends what happened today (by whichever run or app check comes first)."""
    with _summary_lock:
        cfg = read_settings()
        if not force and (cfg.get("daily_summary") != "1" or datetime.now().hour < as_int(cfg.get("summary_hour"), 20)):
            return False
        today = datetime.now().strftime("%Y-%m-%d")
        if not force and read_json(SUMMARY_STATE, {}).get("last") == today:
            return False
        reps = [r for r in read_reports() if r.get("time", "").startswith(today)]
        ready = [nice_title(r["file"]) for r in reps if r.get("result") in ("clean", "muted", "skipped", "kept")]
        muted = [r for r in reps if r.get("result") == "muted"]
        words = sum(len(r.get("hits") or []) for r in muted)
        review = review_items()
        free, mn = shutil.disk_usage(ROOT).free / 1e9, as_int(cfg["min_free_gb"], 10)
        if not force:
            write_json(SUMMARY_STATE, {"last": today})
        if not ready and not review and free >= mn * 1.5 and not force:
            return False  # nothing to say: skip quiet days
        lines = []
        if ready:
            lines.append(f"{len(ready)} new video{'s' if len(ready) != 1 else ''} ready: {short_list(ready)}")
            if muted:
                lines.append(f"{words} word{'s' if words != 1 else ''} muted across {len(muted)} video{'s' if len(muted) != 1 else ''}")
        else:
            lines.append("No new videos today.")
        if review:
            lines.append(f"{len(review)} waiting for your review in Clean Tube")
        lines.append(f"{free:.0f} GB free" + (" (low: downloads pause soon)" if free < mn * 1.5 else ""))
        notify("\n".join(lines), ok=not review, title="Clean Tube: today", priority=3, tags=["tv"])
        return True


# ----------------------------------------------------------------- the job runner
def read_status():
    st = read_json(STATUS, {})
    if st.get("running") and time.time() - st.get("updated", 0) > 90:  # its process died
        st.update(running=False, phase="Stopped unexpectedly", result={"text": "The last run stopped unexpectedly.", "ok": False})
    return st


def build_app_conf():
    """yt-dlp.conf minus the bits Clean Tube controls (channel list, format)."""
    src = ROOT / "yt-dlp.conf"
    if src.exists():
        lines = src.read_text(encoding="utf-8", errors="ignore").splitlines()
    else:
        lines = ["--download-archive archive.txt", "--merge-output-format mp4", "--embed-metadata",
                 "--ignore-errors", '-o "%(channel)s/%(upload_date)s - %(title)s.%(ext)s"']
    drop = ("-a ", "--batch-file", "-f ", "--format ", "--break-match-filter", "--print", "-q", "--quiet",
            "--sleep-interval", "--min-sleep-interval", "--max-sleep-interval", "-N ", "--concurrent-fragments")
    keep = [l for l in lines if not l.strip().startswith(drop)]
    # faster: grab 4 pieces of each video at once, and pause 1-3 s between videos instead of 3-8 s
    keep += ["--concurrent-fragments 4", "--sleep-interval 1", "--max-sleep-interval 3"]
    APP_CONF.write_text("\n".join(keep) + "\n", encoding="utf-8")


JOB_LOCK = threading.Lock()


class Runner:
    def __init__(self, kind, files=None, force=False, channels=None):
        self.kind, self.files, self.force = kind, list(files or []), force
        self.only_channels = list(channels) if channels else None  # a one-off run of chosen channels
        self.proc, self.cancelled, self.done = None, False, False
        self.procs, self._plock, self._slock = set(), threading.Lock(), threading.Lock()
        self.inbox_on = False
        self.downloaded, self.dl_errors = 0, 0
        self.counts = {"clean": 0, "muted": 0, "quarantined": 0, "skipped": 0, "failed": 0}
        self.notes, self.engine_missing, self.error = [], False, None
        self.new_titles, self.signin_problem = [], False
        self.st, self._last_save = {}, 0

    # --- status
    def save(self, force=True, **kw):
        with self._slock:
            self.st.update(kw)
            now = time.time()
            if force or now - self._last_save > 0.4:
                self.st["updated"] = now
                self._last_save = now
                write_json(STATUS, self.st)

    def line(self, text):
        with self._slock:
            self.st.setdefault("log", []).append(text)
            self.st["log"] = self.st["log"][-300:]
        log(text)

    def heartbeat(self):
        while not self.done:
            time.sleep(1.5)
            if CANCEL.exists() and not self.cancelled:
                self.cancelled = True
                self.save(phase="Cancelling...")
                for p in list(self.procs):
                    if p.poll() is None:
                        kill_tree(p.pid)
            if time.time() - self._last_save > 10:
                self.save()

    def stream(self, cmd, on_line, env=None):
        if self.cancelled:
            return -1
        self.line("> " + " ".join(Path(c).name if i == 0 else c for i, c in enumerate(cmd)))
        if env is None:  # titles contain unicode; make Python children print UTF-8 into the pipe
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", env=env, creationflags=NO_WINDOW, bufsize=1)
        with self._plock:
            self.procs.add(proc)
        self.save(child_pids=[p.pid for p in self.procs])
        for raw in proc.stdout:
            text = raw.rstrip("\r\n")
            if text:
                on_line(text)
        code = proc.wait()
        with self._plock:
            self.procs.discard(proc)
        self.save(child_pids=[p.pid for p in self.procs])
        return code

    def pct(self, lo, hi, frac):
        self.save(force=False, pct=round(lo + (hi - lo) * max(0.0, min(1.0, frac)), 1))

    # --- steps
    def update_ytdlp(self):
        if time.time() - self.st.get("ytdlp_updated", 0) < 20 * 3600:
            return
        self.save(step="check", phase="Updating yt-dlp", item="Once a day, so YouTube changes don't break downloads")
        self.stream([PY, "-m", "pip", "install", "-U", "-q", "yt-dlp[default]"], self.line)
        self.save(ytdlp_updated=time.time())

    def download(self, lo=5, hi=50):
        cfg, meta = read_settings(), channel_meta()
        all_urls = read_channel_urls()
        if self.only_channels:
            urls = [u for u in all_urls if u in self.only_channels]
        else:
            urls = enabled_channels()
        if not urls:
            self.notes.append("No channels to check." if not all_urls else
                              "All channels are turned off, so nothing was downloaded (Channels page).")
            return
        skipped = len(all_urls) - len(urls)
        if skipped and not self.only_channels:
            self.line(f"Checking {len(urls)} of {len(all_urls)} channels ({skipped} turned off).")
        free = shutil.disk_usage(ROOT).free / 1e9
        mn = as_int(cfg["min_free_gb"], 10)
        if free < mn:
            self.notes.append(f"Downloads skipped: only {free:.0f} GB free (minimum {mn} GB).")
            self.line(self.notes[-1])
            return
        build_app_conf()
        fmt = FORMATS.get(cfg["quality"], FORMATS["1080p"])
        n = len(urls)
        for i, url in enumerate(urls):
            if self.cancelled:
                return
            m = meta.setdefault(url, {})
            days = as_int(m.get("days") or cfg["days"], 7)
            cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
            name = channel_name(url, meta)
            base, share = lo + (hi - lo) * i / n, (hi - lo) / n
            self.save(step="check", phase=f"Checking {name} ({i + 1} of {n})", item=f"Videos from the last {days} days", pct=round(base, 1))
            cmd = [*ytdlp_cmd(), "--config-locations", str(APP_CONF), "-f", fmt,
                   "--break-match-filters", f"upload_date>=?{cutoff}", "--newline", "--progress",
                   "--progress-template", "download:PROG|%(progress._percent_str)s",
                   "--print", "before_dl:TITLE|%(title)s", "--print", "after_move:FILE|%(filepath)s", url]

            def on_line(t, name=name, base=base, share=share, url=url):
                if t.startswith("PROG|"):
                    try:
                        p = float(t[5:].strip().rstrip("%")) / 100
                    except ValueError:
                        return
                    self.save(force=False, pct=round(base + share * (0.15 + 0.8 * p), 1))
                elif t.startswith("TITLE|"):
                    self.save(step="download", phase=f"Downloading from {name}", item=t[6:])
                    self.line("Downloading: " + t[6:])
                elif t.startswith("FILE|"):
                    fp = Path(t[5:])
                    self.downloaded += 1
                    self.new_titles.append(nice_title(fp))
                    self.line("Saved: " + fp.name)
                    if self.inbox_on:
                        with INBOX.open("a", encoding="utf-8") as f:
                            f.write(str(fp) + "\n")
                    if inside(fp, ROOT):
                        parts = fp.resolve().relative_to(ROOT).parts
                        if len(parts) > 1:
                            meta[url]["folder"] = parts[0]
                else:
                    if t.startswith("ERROR"):
                        self.dl_errors += 1
                        low = t.lower()
                        if "sign in to confirm" in low or ("cookie" in low and ("expired" in low or "no longer valid" in low or "could not" in low)):
                            self.signin_problem = True
                    self.line(t)

            self.stream(cmd, on_line)
        save_channel_meta(meta)

    def clean_env(self):
        return dict(os.environ, CLEANTUBE_MIN_AGE="0", CLEANTUBE_IGNORE_PARTS="1",
                    PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")

    def clean_handler(self, ctx):
        """ctx: lo/hi pct range, i/n position; side=True while it runs alongside downloads."""
        def show(phase, item, frac, force=False):
            if ctx.get("side") and not ctx.get("final"):
                self.save(force=force, side=f"{phase}: {item}" if item else phase)
            else:
                self.save(force=force, phase=phase, item=item)
                self.pct(ctx["lo"], ctx["hi"], frac)

        def on_line(t):
            m = re.match(r"^\[clean\] \((\d+)/(\d+)\) (.+)$", t)
            if m:
                ctx["i"], ctx["n"], ctx["title"] = int(m[1]), int(m[2]), nice_title(m[3])
                show(f"Cleaning video {ctx['i']} of {ctx['n']}", ctx["title"], (ctx["i"] - 1) / ctx["n"], True)
                self.line(t)
            elif t.startswith("PROG|"):
                p = as_int(t[5:], 0)
                show(f"Cleaning video {ctx['i']} of {ctx['n']} ({p}%)", ctx.get("title", ""),
                     (ctx["i"] - 1 + p / 100) / ctx["n"])
            elif t.startswith("DONE|"):
                for kv in t[5:].split("|"):
                    k, _, v = kv.partition("=")
                    if k in self.counts:
                        self.counts[k] += as_int(v, 0)
                self.line(t)
            else:
                if "loading speech model" in t:
                    show("Loading speech model", "", (ctx["i"] - 1) / ctx["n"], True)
                elif "speech model ready" in t:
                    self.save(device="gpu" if "graphics card" in t else "cpu")
                elif "faster-whisper is not installed" in t:
                    self.engine_missing = True
                elif "another run is in progress" in t:
                    self.notes.append("Cleaning was already running elsewhere; skipped.")
                self.line(t)
        return on_line

    def start_watcher(self, lo, hi):
        """Clean each video as soon as it's downloaded, while the next one downloads."""
        INBOX.write_text("", encoding="utf-8")
        ctx = {"side": True, "lo": lo, "hi": hi, "i": 1, "n": 1}
        args = [clean_python(), "-u", str(ROOT / "clean.py"), "--watch", str(INBOX)]
        t = threading.Thread(target=self.stream, args=(args, self.clean_handler(ctx), self.clean_env()), daemon=True)
        t.start()
        self.inbox_on = True
        return t, ctx

    def finish_watcher(self, t, ctx):
        self.inbox_on = False
        with INBOX.open("a", encoding="utf-8") as f:
            f.write("END\n")
        ctx["final"] = True
        self.save(step="clean", side=None, phase="Finishing cleaning", item=ctx.get("title", ""))
        t.join()
        INBOX.unlink(missing_ok=True)

    def clean(self, files, scan, force=False, lo=0, hi=100):
        cp = clean_python()
        batches = ([(files, force)] if files else []) + ([([], False)] if scan else [])
        for bi, (bfiles, bforce) in enumerate(batches):
            if self.cancelled or self.engine_missing:
                return
            ctx = {"lo": lo + (hi - lo) * bi / len(batches), "hi": lo + (hi - lo) * (bi + 1) / len(batches), "i": 1, "n": 1}
            self.save(step="clean", phase="Looking for videos to clean", item="", pct=round(ctx["lo"], 1))
            args = [cp, "-u", str(ROOT / "clean.py")] + (["--force"] if bforce else []) + bfiles
            self.stream(args, self.clean_handler(ctx), env=self.clean_env())
        if self.engine_missing and not any(n.startswith("Cleaning skipped") for n in self.notes):
            self.notes.append("Cleaning skipped: the speech engine isn't installed (Settings › Check setup).")

    def retention(self):
        days = as_int(read_settings()["retention_days"], 0)
        if days <= 0:
            return
        cutoff = time.time() - days * 86400
        n = 0
        folders = {m.get("folder") for m in channel_meta().values() if m.get("folder")}
        dirs = [ROOT / f for f in folders]
        ready = clean_mod().READY
        if ready:
            dirs += [ready / f for f in folders]
        for d in dirs:
            if not d.is_dir() or d in (ROOT, ready):
                continue
            for p in d.rglob("*"):
                if p.is_file() and p.suffix.lower() in VIDEO_EXT and p.stat().st_mtime < cutoff:
                    try:
                        recycle(p)
                        n += 1
                    except OSError:
                        pass
        if n:
            self.notes.append(f"Removed {n} video{'s' if n != 1 else ''} older than {days} days.")

    def install(self, pkgs=("faster-whisper",), phase="Installing the speech engine"):
        self.save(step="install", phase=phase, item="This can take a few minutes", pct=5)
        lines = [0]

        def on_line(t):
            lines[0] += 1
            self.pct(5, 95, min(1, lines[0] / 40))
            self.line(t)

        code = self.stream([clean_python(), "-m", "pip", "install", *pkgs], on_line)
        if code != 0 and not self.cancelled:
            self.error = "Install failed. Open the activity log for details."
        threading.Thread(target=run_checks, daemon=True).start()

    # --- main
    def run(self):
        if not JOB_LOCK.acquire(blocking=False):
            return False
        try:
            prev = read_status()
            if prev.get("running"):
                return False
            CANCEL.unlink(missing_ok=True)
            self.started = time.time()
            self.st = {"running": True, "kind": self.kind, "step": "check", "phase": "Starting...", "item": "",
                       "pct": 0, "started": self.started, "pid": os.getpid(), "log": [], "result": None,
                       "last_run": prev.get("last_run"), "ytdlp_updated": prev.get("ytdlp_updated", 0)}
            self.save()
            threading.Thread(target=self.heartbeat, daemon=True).start()
            log(f"===== run started: {self.kind} =====")
            try:
                queue = read_queue()
                if self.kind == "install":
                    self.install()
                elif self.kind == "gpu":
                    self.install(("nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*"), "Setting up the graphics card")
                elif self.kind == "all":
                    self.update_ytdlp()
                    w = self.start_watcher(50, 95)
                    try:
                        self.download(5, 50)
                    finally:
                        self.finish_watcher(*w)
                    self.clean(queue, scan=True, lo=95, hi=100)
                    if not self.cancelled:
                        self.retention()
                elif self.kind == "clean":
                    self.clean(queue, scan=True)
                elif self.kind == "files":
                    self.clean(self.files, scan=False, force=self.force)
                self.prune_queue()
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                self.line("ERROR " + self.error)
            finally:
                self.done = True
                if self.cancelled:
                    CLEAN_LOCK.unlink(missing_ok=True)
                text, ok = self.summary()
                self.line(text)
                fin = {"running": False, "step": "done", "side": None, "phase": "Cancelled" if self.cancelled else "Finished",
                       "item": "", "pct": 100, "child_pids": [], "result": {"text": text, "ok": ok, "at": time.time()}}
                if self.kind in ("all", "clean"):
                    fin["last_run"] = time.time()
                self.save(**fin)
                CANCEL.unlink(missing_ok=True)
                if not self.cancelled and self.kind not in ("install", "gpu"):
                    try:
                        self.send_notifications(text, ok)
                    except Exception as e:
                        log(f"notification failed: {e!r}")
            return True
        finally:
            JOB_LOCK.release()

    def send_notifications(self, text, ok):
        cfg = read_settings()
        since = datetime.fromtimestamp(self.started).isoformat(timespec="seconds")
        reps = [r for r in read_reports(500) if r.get("time", "") >= since]
        held = [nice_title(r["file"]) for r in reps if r.get("result") == "quarantined"]
        # alerts: always sent (if a notification channel is on), because they need you
        if self.signin_problem:
            notify("YouTube is asking Clean Tube to sign in again, so some videos didn't download.\n"
                   f"Open {(cookie_browser() or 'your browser').capitalize()} on the PC, go to youtube.com and make sure you're signed in.",
                   ok=False, title="Clean Tube: sign-in needed", priority=4, tags=["key"])
        if any(n.startswith("Downloads skipped") for n in self.notes):
            notify(next(n for n in self.notes if n.startswith("Downloads skipped")) + "\nFree some space or lower the minimum in Settings.",
                   ok=False, title="Clean Tube: disk almost full", priority=4, tags=["floppy_disk"])
        if self.engine_missing:
            notify("Videos downloaded but couldn't be cleaned: the speech engine isn't installed.\nOpen Clean Tube > Settings > Check setup.",
                   ok=False, title="Clean Tube: cleaning not set up", priority=4, tags=["warning"])
        if held:
            notify(f"Too much profanity to mute, so set aside: {short_list(held)}\nDecide what to do with {'it' if len(held) == 1 else 'them'} in Clean Tube > Review.",
                   ok=False, title=f"Clean Tube: {len(held)} need{'s' if len(held) == 1 else ''} review", priority=4, tags=["triangular_flag_on_post"])
        if self.error or self.counts["failed"]:
            notify(text, ok=False, title="Clean Tube: run had problems", priority=4, tags=["x"])
        # the normal "here's what's new" message
        elif cfg.get("notify_runs") == "1":
            ready = [nice_title(r["file"]) for r in reps if r.get("result") in ("clean", "muted", "skipped")]
            muted = sum(1 for r in reps if r.get("result") == "muted")
            if ready:
                body = f"Ready to watch: {short_list(ready)}" + (f"\n{muted} had words muted" if muted else "")
                notify(body, ok=True, title=f"Clean Tube: {len(ready)} new video{'s' if len(ready) != 1 else ''} ready",
                       priority=3, tags=["tv"])
        if self.kind == "all":
            maybe_daily_summary()

    def prune_queue(self):
        done = {r.get("path") for r in read_reports(500)
                if r.get("result") not in (None, "failed") and r.get("time", "") >= datetime.fromtimestamp(self.started).isoformat(timespec="seconds")}
        q = read_queue()
        left = [p for p in q if str(Path(p).resolve()) not in done and p not in done]
        if left != q:
            write_queue(left)

    def summary(self):
        if self.cancelled:
            return "Cancelled. Anything finished so far was kept.", False
        if self.kind == "install":
            return (self.error or "Speech engine installed. Cleaning is ready."), not self.error
        if self.kind == "gpu":
            return (self.error or "Graphics card set up. Cleaning will use it from the next run."), not self.error
        parts = []
        if self.kind == "all":
            parts.append(f"{self.downloaded} new video{'s' if self.downloaded != 1 else ''} downloaded")
        c = self.counts
        cleaned = c["clean"] + c["muted"] + c["quarantined"] + c["skipped"]
        if cleaned or c["failed"]:
            bits = []
            if c["muted"]: bits.append(f"{c['muted']} muted")
            if c["clean"]: bits.append(f"{c['clean']} already clean")
            if c["quarantined"]: bits.append(f"{c['quarantined']} set aside for review")
            if c["skipped"]: bits.append(f"{c['skipped']} skipped")
            if c["failed"]: bits.append(f"{c['failed']} failed")
            parts.append(", ".join(bits))
        elif self.kind != "all" and not self.engine_missing:
            parts.append("Nothing was waiting to be cleaned")
        text = "; ".join(parts) + "." if parts else "Done."
        if self.dl_errors:
            text += f" {self.dl_errors} download error{'s' if self.dl_errors != 1 else ''} (see activity log)."
        if self.notes:
            text += " " + " ".join(self.notes)
        if self.error:
            text += " " + self.error
        ok = not (self.error or self.engine_missing or c["failed"] or self.dl_errors or
                  any(n.startswith("Downloads skipped") for n in self.notes))
        return text, ok


def start_job(kind, files=None, force=False, channels=None):
    if not PY:
        raise ValueError("Python isn't installed, so Clean Tube can't download or clean. See Settings › Check setup.")
    if read_status().get("running") or JOB_LOCK.locked():
        raise ValueError("A run is already in progress.")
    threading.Thread(target=Runner(kind, files, force, channels).run, daemon=True).start()
    time.sleep(0.2)


def cancel_job():
    st = read_status()
    if not st.get("running"):
        return
    CANCEL.write_text("1")
    if st.get("pid") != os.getpid():  # a run started by the schedule: its own process also sees the cancel file
        for pid in st.get("child_pids") or []:
            kill_tree(pid)


# ----------------------------------------------------------------- review
def review_items():
    flagged = ROOT / "_flagged"
    if not flagged.exists():
        return []
    reports = {}
    for r in read_reports():
        if r.get("result") == "quarantined":
            reports[r.get("file")] = r
    out = []
    for p in sorted(flagged.rglob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXT:
            continue
        rid = p.relative_to(flagged).as_posix()
        r = reports.get(rid, {})
        hits = sorted(r.get("hits") or [], key=lambda h: h[0])
        dur = r.get("duration") or 0
        out.append({
            "id": rid, "title": nice_title(p), "channel": p.relative_to(flagged).parts[0] if len(p.relative_to(flagged).parts) > 1 else "",
            "hits": len(hits), "len": fmt_secs(dur) if dur else "",
            "marks": [round(h[0] / dur * 100, 2) for h in hits[:400]] if dur else [],
            "moments": [{"t": fmt_secs(h[0]), "w": mask(h[2] if len(h) > 2 else "")} for h in hits[:10]],
        })
    return out


def review_action(action, rid):
    flagged = (ROOT / "_flagged").resolve()
    src = (flagged / rid).resolve()
    if not inside(src, flagged) or not src.is_file():
        raise ValueError("That video is no longer there.")
    dest = (ROOT / rid).resolve()
    if action == "preview":
        open_path(src)
        return "Opening it in your video player."
    if action == "delete":
        recycle(src)
        append_report({"file": rid, "path": str(src), "result": "deleted", "hits": []})
        return "Moved to the Recycle Bin."
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    if action == "keep":
        nd = clean_mod().deliver(dest)
        append_report({"file": rid, "path": str(dest), "ready_path": str(nd) if nd else None, "result": "kept", "hits": []})
        return "Kept as is and moved to the Ready folder." if nd else "Kept as is and moved back to its channel folder."
    if action == "mute":
        start_job("files", [str(dest)], force=True)
        return "Muting every flagged word. Progress is shown at the top."
    raise ValueError("Unknown action.")


def move_existing_to_ready():
    c = clean_mod()
    if not c.READY:
        raise ValueError("Turn on the Ready folder first.")
    done_f = ROOT / "cleaned.txt"
    done = set(done_f.read_text(encoding="utf-8").splitlines()) if done_f.exists() else set()
    n = 0
    for p in list(ROOT.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXT or c.in_ready(p) or ".cleaning" in p.name:
            continue
        rel = p.relative_to(ROOT)
        if str(rel) in done and not (c.SKIP_DIRS & set(rel.parts)):
            if c.deliver(p):
                n += 1
    return n


# ----------------------------------------------------------------- state for the UI
def build_state():
    cfg, st = read_settings(), read_status()
    waiting, seen, ready_path = [], set(), ""
    try:
        c = clean_mod()
        ready_path = str(c.READY) if c.READY else ""
        c.MIN_AGE_MIN, c.IGNORE_PARTS = 0, True
        for p in c.pending():
            rel = p.relative_to(ROOT)
            seen.add(str(p.resolve()))
            waiting.append({"title": nice_title(p), "own": False, "rel": str(rel),
                            "where": f"{rel.parts[0] if len(rel.parts) > 1 else 'YouTube folder'} · downloaded {ago(p.stat().st_mtime)}"})
    except Exception as e:
        log(f"pending scan failed: {e}")
    for q in read_queue():
        if str(Path(q).resolve()) not in seen:
            waiting.append({"title": Path(q).name, "own": True, "path": q, "where": q})

    reports = read_reports()
    recent, seen_files = [], set()
    for r in reversed(reports):
        f = r.get("file")
        if not f or f in seen_files or r.get("result") in ("failed",):
            continue
        seen_files.add(f)
        if r.get("result") == "deleted":
            continue
        try:
            when = datetime.fromisoformat(r["time"])
            when_s = when.strftime("%b %d, %I:%M %p").replace(" 0", " ")
        except Exception:
            when_s = ""
        parts = f.split("/")
        recent.append({"title": nice_title(f), "channel": parts[0] if len(parts) > 1 else "Added by you",
                       "date": when_s, "result": r.get("result"), "n": len(r.get("hits") or [])})
        if len(recent) >= 12:
            break
    week_ago = (datetime.now() - timedelta(days=7)).isoformat()
    wk = [r for r in reports if r.get("time", "") >= week_ago]
    du = shutil.disk_usage(ROOT)
    st_out = {k: v for k, v in st.items() if k != "log"}
    st_out["log"] = (st.get("log") or [])[-60:]
    for key in ("last_run",):
        if st.get(key):
            st_out[key + "_text"] = datetime.fromtimestamp(st[key]).strftime("%b %d, %I:%M %p").replace(" 0", " ")
    if st.get("result") and st["result"].get("at"):
        st_out["result_at"] = ago(st["result"]["at"])
    return {
        "status": st_out,
        "settings": {k: v for k, v in cfg.items() if k != "clean_python"},
        "waiting": waiting,
        "review": review_items(),
        "recent": recent,
        "week": {"cleaned": len([r for r in wk if r.get("result") in ("clean", "muted")]),
                 "muted": len([r for r in wk if r.get("result") == "muted"])},
        "channels": list_channels(),
        "words": {"count": len(clean_mod().read_list("badwords.txt")), "ignore": ignore_words()},
        "checks": CHECKS,
        "disk": {"free_gb": round(du.free / 1e9), "total_gb": round(du.total / 1e9)},
        "next_run": next_run(),
        "is_windows": IS_WIN,
        "root": str(ROOT),
        "ready_path": ready_path,
        "app_version": APP_VERSION,
        "update": dict(UPDATE, has_token=bool(gh_token()), local=local_version(), repo=REPO),
    }


# ----------------------------------------------------------------- picker
def pick_files():
    code = ("import tkinter as tk, json\nfrom tkinter import filedialog\n"
            "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
            "p = filedialog.askopenfilenames(parent=r, title='Choose videos to clean', "
            "filetypes=[('Videos', '*.mp4 *.mkv *.webm *.mov'), ('All files', '*.*')])\n"
            "print(json.dumps(list(p)))")
    r = run_quiet([PY, "-c", code], timeout=900)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        raise ValueError("Couldn't open the file picker. Paste the file's path instead.")


def queue_add(paths):
    q, added = read_queue(), 0
    for p in paths:
        p = str(p).strip().strip('"')
        if not p:
            continue
        pp = Path(p)
        if not pp.is_file():
            raise ValueError(f"File not found: {p}")
        if pp.suffix.lower() not in VIDEO_EXT:
            raise ValueError("Only .mp4, .mkv, .webm and .mov videos can be cleaned.")
        if str(pp) not in q:
            q.append(str(pp))
            added += 1
    write_queue(q)
    return added


# ----------------------------------------------------------------- updates from GitHub
REPO = os.environ.get("CLEANTUBE_REPO", "yelsom-null/prof-filter")
BRANCH = "main"
API = os.environ.get("CLEANTUBE_API", "https://api.github.com")
VERSION_FILE = ROOT / ".cleantube-version"
TOKEN_FILE = ROOT / ".cleantube-github-token"
# Only the app's own files are ever replaced. Settings, channel lists, word lists, videos: never.
APP_FILES = ["cleantube.py", "clean.py", "ui.html", "launcher.py", "cleantube.ico", "badwords-default.txt",
             "Build CleanTube.exe.bat", "Clean Tube.bat", "README.md"]
UPDATE = {"available": False, "checking": False, "remote": None, "changes": [], "error": None, "checked_at": None}


def local_version():
    try:
        return json.loads(VERSION_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def gh_token():
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def gh_get(path, raw=False, timeout=30):
    tok = gh_token()
    if not tok:
        raise ValueError("Add your GitHub access key first (Settings › Updates).")
    req = urllib.request.Request(API + path, headers={
        "Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "CleanTube"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ValueError("GitHub didn't accept the access key. Check it can read the prof-filter repo.")
        if e.code == 404:
            raise ValueError("GitHub can't find the prof-filter repo with that key (or the repo is still empty).")
        raise ValueError(f"GitHub error {e.code}.")
    except (urllib.error.URLError, OSError) as e:
        raise ValueError(f"Couldn't reach GitHub: {getattr(e, 'reason', e)}")
    return data if raw else json.loads(data)


def check_update():
    if UPDATE["checking"]:
        return
    UPDATE.update(checking=True, error=None)
    try:
        head = gh_get(f"/repos/{REPO}/commits/{BRANCH}")
        sha = head["sha"]
        remote = {"sha": sha, "date": head["commit"]["committer"]["date"],
                  "message": head["commit"]["message"].splitlines()[0]}
        loc = local_version().get("sha")
        changes = []
        if loc and loc != sha:
            try:
                cmp_ = gh_get(f"/repos/{REPO}/compare/{loc}...{sha}")
                changes = [c["commit"]["message"].splitlines()[0] for c in cmp_.get("commits", [])][-15:]
            except ValueError:
                changes = [remote["message"]]
        elif not loc:
            changes = [remote["message"]]
        UPDATE.update(available=loc != sha, remote=remote, changes=list(reversed(changes)))
    except ValueError as e:
        UPDATE.update(error=str(e))
    finally:
        UPDATE.update(checking=False, checked_at=datetime.now().strftime("%b %d, %I:%M %p").replace(" 0", " "))


def summary_loop():
    while True:
        time.sleep(600)
        try:
            maybe_daily_summary()
        except Exception as e:
            log(f"daily summary failed: {e!r}")


def update_loop():
    time.sleep(5)
    while True:
        if gh_token():
            check_update()
        time.sleep(6 * 3600)


def save_token(tok):
    tok = tok.strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", tok):
        raise ValueError("That doesn't look like a GitHub access key (it usually starts with github_pat_).")
    TOKEN_FILE.write_text(tok, encoding="utf-8")
    check_update()
    if UPDATE["error"]:
        err = UPDATE["error"]
        TOKEN_FILE.unlink(missing_ok=True)
        raise ValueError(err)
    return "Connected to GitHub." + (" An update is available." if UPDATE["available"] else " You're up to date.")


def apply_update():
    import zipfile
    if read_status().get("running") or JOB_LOCK.locked():
        raise ValueError("Wait for the current run to finish, then update.")
    check_update()
    if UPDATE["error"]:
        raise ValueError(UPDATE["error"])
    if not UPDATE["available"]:
        return {"ok": True, "message": "You're already up to date.", "restart": False}
    sha = UPDATE["remote"]["sha"]
    data = gh_get(f"/repos/{REPO}/zipball/{sha}", raw=True, timeout=120)
    z = zipfile.ZipFile(io.BytesIO(data))
    new = {}
    for info in z.infolist():
        parts = info.filename.split("/", 1)          # zipball has one top folder
        if len(parts) == 2 and parts[1] in APP_FILES:
            new[parts[1]] = z.read(info)
    if "cleantube.py" not in new or "ui.html" not in new:
        raise ValueError("The update is missing files; nothing was changed.")
    for name, b in new.items():                      # never install code that doesn't even compile
        if name.endswith(".py"):
            try:
                compile(b.decode("utf-8"), name, "exec")
            except (SyntaxError, UnicodeDecodeError) as e:
                raise ValueError(f"The update has an error in {name} ({e}); nothing was changed.")
    old = local_version().get("sha", "unknown")[:7]
    backup = ROOT / "_archive" / f"app-before-update-{datetime.now():%Y%m%d-%H%M}-{old}"
    backup.mkdir(parents=True, exist_ok=True)
    launcher_changed = False
    for name, b in new.items():
        dest = ROOT / name
        if dest.exists():
            if dest.read_bytes() == b:
                continue
            shutil.copy2(dest, backup / name)
        if name == "launcher.py":
            launcher_changed = True
        tmp = dest.with_name(dest.name + ".new")
        tmp.write_bytes(b)
        os.replace(tmp, dest)
    write_json(VERSION_FILE, {"sha": sha, "date": UPDATE["remote"]["date"], "message": UPDATE["remote"]["message"]})
    UPDATE.update(available=False, changes=[])
    log(f"updated to {sha[:7]}: {UPDATE['remote']['message']}")
    msg = "Updated. Clean Tube is restarting..."
    if launcher_changed:
        msg += " (The launcher changed too: run Build CleanTube.exe.bat once when convenient.)"
    threading.Thread(target=restart, daemon=True).start()
    return {"ok": True, "message": msg, "restart": True}


def restart():
    time.sleep(1.0)  # let the reply reach the window
    flags = (0x00000008 | 0x00000200 | NO_WINDOW) if IS_WIN else 0  # detached, own process group
    subprocess.Popen([windowless_python(), str(ROOT / "cleantube.py"), "--restarted"], cwd=ROOT,
                     creationflags=flags, close_fds=True)
    os._exit(0)


# ----------------------------------------------------------------- HTTP server
TOKEN = secrets.token_urlsafe(24)
LAST_SEEN = {"t": time.time()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _host_ok(self):
        return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

    def _send(self, code, obj=None, body=None, ctype="application/json; charset=utf-8"):
        data = body if body is not None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            ui = ROOT / "ui.html" if (ROOT / "ui.html").exists() else BUNDLE / "ui.html"
            html = ui.read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)
            return self._send(200, body=html.encode("utf-8"), ctype="text/html; charset=utf-8")
        if path == "/api/ping":
            return self._send(200, {"app": "cleantube", "pid": os.getpid()})
        if self.headers.get("X-Token") != TOKEN:
            return self._send(403, {"error": "bad token"})
        if path == "/api/state":
            LAST_SEEN["t"] = time.time()
            try:
                return self._send(200, build_state())
            except Exception as e:
                log(f"state failed: {e!r}")
                return self._send(500, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Token") != TOKEN:
            return self._send(403, {"error": "forbidden"})
        n = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        LAST_SEEN["t"] = time.time()
        try:
            res = self.route(self.path.split("?")[0], body)
            return self._send(200, res if isinstance(res, dict) else {"ok": True, "message": res})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            log(f"error in {self.path}: {e!r}")
            return self._send(500, {"error": f"Something went wrong: {e}"})

    def route(self, path, b):
        if path == "/api/run":
            if b.get("kind") not in ("all", "clean"):
                raise ValueError("Unknown run type.")
            chans = b.get("channels")
            if chans is not None:
                known = set(read_channel_urls())
                if not isinstance(chans, list) or not chans or any(c not in known for c in chans):
                    raise ValueError("Pick at least one channel from the list.")
            start_job(b["kind"], channels=chans)
            return "Started."
        if path == "/api/cancel":
            cancel_job()
            return "Cancelling..."
        if path == "/api/restart":
            if read_status().get("running") or JOB_LOCK.locked():
                raise ValueError("Wait for the current run to finish, then restart.")
            threading.Thread(target=restart, daemon=True).start()
            return {"ok": True, "message": "Restarting...", "restart": True}
        if path == "/api/notify/test":
            cfg = read_settings()
            if cfg.get("notify_pc") != "1" and not (cfg.get("notify_phone") == "1" and cfg.get("ntfy_topic")):
                raise ValueError("Turn on Windows or phone notifications first (and set the ntfy topic for the phone).")
            if b.get("what") == "summary":
                maybe_daily_summary(force=True)
                return "Sent today's summary."
            notify("Notifications are working. You'll hear from Clean Tube after runs and when something needs you.",
                   title="Clean Tube: test", tags=["wave"])
            return "Test notification sent."
        if path == "/api/update/check":
            check_update()
            if UPDATE["error"]:
                raise ValueError(UPDATE["error"])
            return "An update is available." if UPDATE["available"] else "You're up to date."
        if path == "/api/update/apply":
            return apply_update()
        if path == "/api/update/token":
            if b.get("remove"):
                TOKEN_FILE.unlink(missing_ok=True)
                UPDATE.update(available=False, error=None, remote=None, changes=[])
                return "Disconnected from GitHub."
            return save_token(str(b.get("token", "")))
        if path == "/api/gpu":
            start_job("gpu")
            return "Setting up the graphics card (about a 1 GB download)..."
        if path == "/api/install":
            start_job("install")
            return "Installing the speech engine..."
        if path == "/api/checks":
            threading.Thread(target=run_checks, daemon=True).start()
            time.sleep(0.2)
            return "Checking..."
        if path == "/api/queue/pick":
            n = queue_add(pick_files())
            return f"Added {n} video{'s' if n != 1 else ''}." if n else "Nothing added."
        if path == "/api/queue/add":
            n = queue_add([b.get("path", "")])
            return "Added to the queue." if n else "Already in the queue."
        if path == "/api/queue/remove":
            write_queue([p for p in read_queue() if p != b.get("path")])
            return "Removed from the queue."
        if path == "/api/queue/skip":
            rel = str(b.get("rel", ""))
            if not rel or not inside(ROOT / rel, ROOT):
                raise ValueError("Unknown video.")
            with (ROOT / "cleaned.txt").open("a", encoding="utf-8") as f:
                f.write(rel + "\n")
            return "Skipped. It won't be cleaned."
        if path == "/api/review":
            return review_action(b.get("action"), str(b.get("id", "")))
        if path == "/api/channels/add":
            return f"Added {add_channel(str(b.get('url', '')))}. It will be checked on the next run."
        if path == "/api/channels/remove":
            remove_channel(str(b.get("url", "")))
            return "Removed. Videos already downloaded stay put."
        if path == "/api/channels/update":
            update_channel(str(b.get("url", "")), b.get("days"), b.get("mode"), b.get("enabled"))
            return "Saved."
        if path == "/api/words/test":
            return word_test(str(b.get("text", "")))
        if path == "/api/words/ignore":
            set_ignore(str(b.get("word", "")), bool(b.get("add")))
            return "Saved."
        if path == "/api/settings":
            upd = validate_settings(b)
            if "schedule" in upd:
                set_schedule(upd["schedule"])
            write_settings(upd)
            if "min_free_gb" in upd:
                threading.Thread(target=run_checks, daemon=True).start()
            return "Saved."
        if path == "/api/ready/move":
            n = move_existing_to_ready()
            return f"Moved {n} cleaned video{'s' if n != 1 else ''} to the Ready folder." if n else "Nothing to move: no cleaned videos are left in the channel folders."
        if path == "/api/open":
            what = b.get("what")
            target = {"folder": ROOT, "log": APPLOG, "badwords": badwords_file(), "ignore": ignore_file(),
                      "flagged": ROOT / "_flagged", "ready": clean_mod().READY}.get(what)
            if not target:
                raise ValueError("Unknown item.")
            if not Path(target).exists():
                raise ValueError("Nothing there yet.")
            open_path(target)
            return "Opened."
        raise ValueError("Unknown action.")


def open_window(url):
    if IS_WIN:
        for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "")):
            edge = Path(base) / "Microsoft/Edge/Application/msedge.exe"
            if base and edge.exists():
                subprocess.Popen([str(edge), f"--app={url}", "--window-size=1280,880"])
                return
    webbrowser.open(url)


def watchdog():
    """Close the background server a few minutes after the window is closed (never during a run)."""
    while True:
        time.sleep(30)
        if time.time() - LAST_SEEN["t"] > 300 and not JOB_LOCK.locked():
            log("window closed; app exiting")
            os._exit(0)


def main():
    args = sys.argv[1:]
    if "--run" in args:  # scheduled, no window
        if not PY:
            log("scheduled run skipped: Python not found")
            return
        if not Runner("all").run():
            log("scheduled run skipped: another run is in progress")
        return
    url = f"http://127.0.0.1:{PORT}/"
    restarted = "--restarted" in args
    server = None
    for _ in range(30 if restarted else 1):  # after an update, wait for the old copy to let go of the port
        try:
            server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
            break
        except OSError:
            if restarted:
                time.sleep(0.5)
    if server is None:
        try:  # already open: just show another window
            urllib.request.urlopen(url + "api/ping", timeout=3)
            open_window(url)
            return
        except Exception:
            raise SystemExit(f"Port {PORT} is in use by another program.")
    log(f"app started (port {PORT})" + (" after an update" if restarted else ""))
    threading.Thread(target=run_checks, daemon=True).start()
    threading.Thread(target=update_loop, daemon=True).start()
    threading.Thread(target=summary_loop, daemon=True).start()
    if "--no-browser" not in args:
        threading.Thread(target=watchdog, daemon=True).start()
        if not restarted:  # the window is already open after an update; it reloads itself
            open_window(url)
    server.serve_forever()


if __name__ == "__main__":
    main()

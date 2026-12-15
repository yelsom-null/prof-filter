#!/usr/bin/env python3
"""Mute profanity in downloaded videos (the cleaning engine behind Clean Tube).

  python clean.py                  scan this folder tree for videos not yet in cleaned.txt
  python clean.py "a.mp4" ...      process specific files (even if cleaned before)
  python clean.py --force "a.mp4"  mute even if it's over the limit or quarantine mode is on
  python clean.py --count          print how many videos are waiting (COUNT|n)

Settings come from settings.ini (Clean Tube writes them):
  clean_mode=mute|quarantine   max_hits=25   model=small.en   keep_originals=0|1
Per-channel modes come from channels.json.  Every processed video is logged to reports.jsonl.
"""
import json, os, re, shutil, subprocess, sys, time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
os.chdir(ROOT)
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # titles contain unicode; the Windows console doesn't
    except Exception:
        pass


def load_ini():
    cfg = {}
    p = ROOT / "settings.ini"
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip().lower()] = v.strip()
    return cfg


def as_int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


CFG = load_ini()
# ---------------- settings (defaults; settings.ini overrides) ----------------
MODE = "quarantine" if CFG.get("clean_mode", "mute").lower() == "quarantine" else "mute"
MAX_HITS = as_int(CFG.get("max_hits"), 25)          # more hits than this gets quarantined even in mute mode
MODEL_SIZE = CFG.get("model", "small.en")           # tiny.en = fastest ... distil-large-v3 = most accurate
KEEP_ORIGINALS = CFG.get("keep_originals", "0").lower() in ("1", "true", "yes")
PAD = 0.15                                          # seconds of extra silence around each muted word
MIN_AGE_MIN = as_int(os.environ.get("CLEANTUBE_MIN_AGE"), 5)   # skip files modified in the last N minutes
IGNORE_PARTS = os.environ.get("CLEANTUBE_IGNORE_PARTS") == "1"  # Clean Tube sets this once downloads are done
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov"}
SKIP_DIRS = {"_originals", "_flagged"}
SUFFIXES = ("s", "es", "ed", "ing", "in", "er", "ers", "y")
# Ordinary words the suffix rule would wrongly catch (spic+y, butt+er, cum+in ...)
BASE_SAFE = {"butter", "butters", "buttery", "spicy", "spices", "spiced", "cumin", "monger", "mongers"}
# -----------------------------------------------------------------------------

def ready_dir():
    """Where finished videos go (for Jellyfin / your phone). Empty setting = leave them in place."""
    v = CFG.get("ready_folder", "").strip().strip('"')
    if not v:
        return None
    p = Path(v)
    return (p if p.is_absolute() else ROOT / p).resolve()


READY = ready_dir()
QUAR, ORIG = ROOT / "_flagged", ROOT / "_originals"
DONE, LOCK, REPORTS = ROOT / "cleaned.txt", ROOT / ".clean.lock", ROOT / "reports.jsonl"
LOCK_STALE_SEC = 1800    # a lock not touched for 30 min is treated as left over from a crash
LOCK_HELD = False

SAFE, SINGLES, PHRASES, MAXLEN = set(BASE_SAFE), set(), set(), 1


def norm(t):
    return re.sub(r"[^a-z0-9'&-]", "", t.lower())


def find_list(name):
    """Finds badwords.txt / ignore.txt even when Windows hid a double extension (badwords.txt.txt)
    or the name has different capitals. For the word list, falls back to badwords-default.txt."""
    stem = name.lower().rsplit(".txt", 1)[0]
    exact = [ROOT / name, ROOT / (name + ".txt"), ROOT / stem]
    for p in exact:
        if p.is_file() and p.stat().st_size > 0:
            return p
    try:
        for p in sorted(ROOT.iterdir()):
            n = p.name.lower()
            if p.is_file() and n.startswith(stem) and n.replace(".txt", "") == stem and p.stat().st_size > 0:
                return p
    except OSError:
        pass
    if stem == "badwords" and (ROOT / "badwords-default.txt").is_file():
        return ROOT / "badwords-default.txt"
    return None


def read_text_any(p):
    b = p.read_bytes()
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):          # Notepad "Unicode"
        return b.decode("utf-16", errors="ignore")
    try:
        return b.decode("utf-8-sig")
    except UnicodeDecodeError:
        return b.decode("cp1252", errors="ignore")


def read_list(name):
    p = find_list(name)
    if not p:
        return []
    lines = read_text_any(p).splitlines()
    return [l.strip().lower() for l in lines if l.strip() and not l.strip().startswith("#")]


def load_words():
    """(Re)load badwords.txt and ignore.txt. Returns False if there are no words."""
    global SAFE, SINGLES, PHRASES, MAXLEN
    SAFE = set(BASE_SAFE) | set(read_list("ignore.txt"))
    entries = []
    for w in read_list("badwords.txt"):
        parts = tuple(p for p in (norm(x) for x in w.split()) if p)
        if parts and " ".join(parts) not in SAFE:
            entries.append(parts)
    SINGLES = {e[0] for e in entries if len(e) == 1}
    PHRASES = {e for e in entries if len(e) > 1}
    MAXLEN = max((len(p) for p in PHRASES), default=1)
    return bool(entries)


def folder_modes():
    """Per-channel cleaning modes saved by Clean Tube: {folder name: mute|quarantine|off}."""
    try:
        data = json.loads((ROOT / "channels.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for c in (data.get("channels") or {}).values():
        if isinstance(c, dict) and c.get("folder") and c.get("mode") in ("mute", "quarantine", "off"):
            out[c["folder"]] = c["mode"]
    return out


def single_hit(tok):
    if not tok or tok in SAFE:
        return False
    if tok in SINGLES:
        return True
    return any(tok.endswith(s) and tok[:-len(s)] in SINGLES and len(tok) - len(s) >= 3 for s in SUFFIXES)


def find_hits(words):
    """words: list of (text, start, end). Returns [(start, end, text)] ranges to mute."""
    toks = [norm(w[0]) for w in words]
    hits, i = [], 0
    while i < len(words):
        n = next((n for n in range(min(MAXLEN, len(words) - i), 1, -1)
                  if tuple(toks[i:i + n]) in PHRASES), 0)
        if not n and single_hit(toks[i]):
            n = 1
        if n:
            hits.append((words[i][1], words[i + n - 1][2], " ".join(w[0].strip() for w in words[i:i + n])))
            i += n
        else:
            i += 1
    return hits


def touch_lock():
    if LOCK_HELD:
        try:
            LOCK.touch()
        except OSError:
            pass


USE_GPU = CFG.get("use_gpu", "1") != "0"
CPU_THREADS = max(4, (os.cpu_count() or 8) // 2)   # roughly the number of physical cores
_model = None
_batched = None
_device = None


def add_nvidia_dlls():
    """On Windows the pip-installed CUDA libraries (Enable GPU button) live in site-packages\\nvidia\\*\\bin."""
    if os.name != "nt":
        return
    try:
        import importlib.util
        spec = importlib.util.find_spec("nvidia")
    except Exception:
        return
    for base in (spec.submodule_search_locations if spec else []) or []:
        for sub in ("cublas", "cudnn", "cuda_runtime", "cuda_nvrtc"):
            d = Path(base) / sub / "bin"
            if d.is_dir():
                try:
                    os.add_dll_directory(str(d))
                except OSError:
                    pass
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")


def gpu_available():
    if not USE_GPU:
        return False
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


def load_model(device):
    global _model, _batched, _device
    from faster_whisper import WhisperModel
    try:
        from faster_whisper import BatchedInferencePipeline
    except ImportError:          # older faster-whisper: no batching
        BatchedInferencePipeline = None
    _model = WhisperModel(MODEL_SIZE, device=device, compute_type="float16" if device == "cuda" else "int8",
                          cpu_threads=CPU_THREADS)
    _batched = BatchedInferencePipeline(model=_model) if BatchedInferencePipeline else None
    _device = device
    print(f"[clean] speech model ready ({MODEL_SIZE} on {'graphics card' if device == 'cuda' else 'CPU'})", flush=True)


def model():
    if _model is None:
        print("[clean] loading speech model...", flush=True)
        add_nvidia_dlls()
        try:
            import faster_whisper  # noqa: F401
        except ImportError:
            sys.exit("faster-whisper is not installed. Run:  python -m pip install faster-whisper")
        if gpu_available():
            try:
                load_model("cuda")
            except Exception as e:
                print(f"[clean] graphics card not usable ({str(e)[:120]}); using CPU", flush=True)
                load_model("cpu")
        else:
            load_model("cpu")
    return _model


def transcribe(src):
    """Returns (words, duration). Falls back to the CPU if the graphics card fails mid-way."""
    global _batched
    model()
    for attempt in (1, 2):
        try:
            if _batched:
                segments, info = _batched.transcribe(str(src), word_timestamps=True, language="en",
                                                     batch_size=16 if _device == "cuda" else 8)
            else:
                segments, info = _model.transcribe(str(src), word_timestamps=True, vad_filter=True, language="en")
            total_dur = getattr(info, "duration", 0) or 0
            words, last = [], -1
            for seg in segments:
                words += [(w.word, w.start, w.end) for w in (seg.words or [])
                          if w.start is not None and w.end is not None]
                pct = int(min(99, 100 * seg.end / total_dur)) if total_dur else 0
                if pct != last:
                    print(f"PROG|{pct}", flush=True)
                    last = pct
                    touch_lock()
            words.sort(key=lambda w: w[1])
            return words, total_dur
        except Exception as e:
            msg = str(e).lower()
            if attempt == 1 and _device == "cuda" and any(k in msg for k in ("cuda", "cudnn", "cublas", "dll", "library")):
                print(f"[clean] graphics card failed ({str(e)[:120]}); switching to CPU", flush=True)
                load_model("cpu")
                continue
            if attempt == 1 and _batched is not None:
                print(f"[clean] batched mode failed ({str(e)[:120]}); using standard mode", flush=True)
                _batched = None
                continue
            raise


def duration(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(p)], capture_output=True, text=True, creationflags=NO_WINDOW)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return None


def rel_of(p):
    try:
        return p.relative_to(ROOT)
    except ValueError:
        return Path(p.name)


def move(p, folder):
    dest = folder / rel_of(p)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(dest))


def build_filter(hits):
    merged = []
    for a, b in sorted((max(0.0, h[0] - PAD), h[1] + PAD) for h in hits):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return ",".join(f"volume=enable='between(t,{a:.2f},{b:.2f})':volume=0" for a, b in merged)


def mute(src, hits):
    """Re-encode only the audio, with flagged ranges silenced. Returns True on success."""
    tmp = src.with_name(src.stem + ".cleaning" + src.suffix)
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0", "-c", "copy",
                        "-c:a", "aac", "-b:a", "192k", "-af", build_filter(hits), str(tmp)],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    d_in, d_out = duration(src), duration(tmp) if tmp.exists() else None
    ok = (r.returncode == 0 and tmp.exists() and d_in and d_out and abs(d_in - d_out) < 3
          and tmp.stat().st_size > 0.5 * src.stat().st_size)
    if not ok:
        print("[clean]   ffmpeg failed:", (r.stderr or "")[-300:].strip(), flush=True)
        tmp.unlink(missing_ok=True)
        return False
    if KEEP_ORIGINALS:
        move(src, ORIG)
    else:
        src.unlink()
    tmp.rename(src)
    return True


def process(src, idx=1, total=1, force=False, modes=None):
    rel = rel_of(src)
    print(f"[clean] ({idx}/{total}) {rel}", flush=True)
    mode = MODE
    if modes and len(rel.parts) > 1 and rel.parts[0] in modes:
        mode = modes[rel.parts[0]]
    if mode == "off" and not force:
        print("[clean]   cleaning is off for this channel; skipped", flush=True)
        return {"result": "skipped", "hits": []}
    need = src.stat().st_size * 1.2 + 1e9
    if shutil.disk_usage(ROOT).free < need:
        print("[clean]   not enough free disk space; skipping for now", flush=True)
        return {"result": "failed", "hits": []}
    words, total_dur = transcribe(src)
    hits = find_hits(words)
    out = {"hits": [[round(s, 2), round(e, 2), w] for s, e, w in hits], "duration": round(total_dur, 1)}
    print(f"[clean]   {len(hits)} flagged words", flush=True)
    if not hits:
        out["result"] = "clean"
    elif not force and (mode == "quarantine" or len(hits) > MAX_HITS):
        move(src, QUAR)
        print("[clean]   quarantined -> _flagged", flush=True)
        out["result"] = "quarantined"
    else:
        print(f"[clean]   muting {len(hits)} words...", flush=True)
        out["result"] = "muted" if mute(src, hits) else "failed"
    return out


def in_ready(p):
    if not READY:
        return False
    try:
        Path(p).resolve().relative_to(READY)
        return True
    except ValueError:
        return False


def deliver(p):
    """Move a finished video into the Ready folder, keeping its channel subfolder. Returns the new path."""
    p = Path(p)
    if not READY or not p.is_file() or in_ready(p):
        return None
    try:
        rel = p.resolve().relative_to(ROOT)
    except ValueError:
        return None  # your own file from elsewhere on the PC: leave it where it is
    if SKIP_DIRS & set(rel.parts):
        return None
    dest = READY / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    shutil.move(str(p), str(dest))
    return dest


def pending():
    done = set(DONE.read_text(encoding="utf-8").splitlines()) if DONE.exists() else set()
    now = time.time()
    files = [p for p in ROOT.rglob("*")
             if p.is_file() and not (SKIP_DIRS & set(p.relative_to(ROOT).parts)) and not in_ready(p)]
    if not IGNORE_PARTS and any(p.suffix == ".part" and now - p.stat().st_mtime < 600 for p in files):
        print("[clean] a download is in progress; will try again next run", flush=True)
        return []
    todo = [p for p in files
            if p.suffix.lower() in VIDEO_EXT and ".cleaning" not in p.name
            and not re.search(r"\.f\d+\.\w+$", p.name)
            and str(p.relative_to(ROOT)) not in done
            and now - p.stat().st_mtime >= MIN_AGE_MIN * 60]
    return sorted(todo, key=lambda p: p.stat().st_mtime)


def recover_leftovers():
    """After a crash/cancel: drop half-written temp files, or restore one if the original is gone."""
    for t in list(ROOT.rglob("*.cleaning.*")):
        orig = t.with_name(t.name.replace(".cleaning", "", 1))
        if orig.exists():
            t.unlink(missing_ok=True)
        else:
            t.rename(orig)


def write_report(p, out):
    rec = {"time": datetime.now().isoformat(timespec="seconds"), "file": rel_of(p).as_posix(),
           "path": str(p), "ready_path": out.get("ready_path"), "result": out.get("result"), "hits": out.get("hits", []),
           "duration": out.get("duration")}
    try:
        with REPORTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def handle(p, i, n, force, modes, counts):
    """Clean one file and record the outcome."""
    if not p.is_file():
        print(f"[clean] ({i}/{n}) not found: {p}", flush=True)
        counts["failed"] = counts.get("failed", 0) + 1
        return
    try:
        out = process(p, i, n, force, modes)
    except Exception as e:  # keep going; this file is retried next run
        print(f"[clean]   error: {e!r}", flush=True)
        out = {"result": "failed", "hits": []}
    res = out["result"]
    counts[res] = counts.get(res, 0) + 1
    touch_lock()
    if res != "failed":
        with DONE.open("a", encoding="utf-8") as f:
            f.write(str(rel_of(p)) + "\n")
    if res in ("clean", "muted", "skipped"):
        try:
            nd = deliver(p)
            if nd:
                out["ready_path"] = str(nd)
                print("[clean]   moved to the Ready folder", flush=True)
        except OSError as e:
            print(f"[clean]   couldn't move to the Ready folder: {e}", flush=True)
    write_report(p, out)


def watch(inbox, modes, counts):
    """Clean files as their paths are appended to `inbox`, until a line END appears.
    Lets Clean Tube clean each video while the next one downloads, with the model loaded once."""
    pos, seen, i, ended, started = 0, set(), 0, False, time.time()
    todo = []
    while True:
        try:
            with open(inbox, "r", encoding="utf-8") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
        except OSError:
            chunk = ""
        for line in chunk.splitlines():
            line = line.strip()
            if line == "END":
                ended = True
            elif line and line not in seen:
                seen.add(line)
                todo.append(line)
        if todo:
            i += 1
            handle(Path(todo.pop(0)).resolve(), i, len(seen), False, modes, counts)
            continue
        if ended or time.time() - started > 12 * 3600:
            return
        touch_lock()
        time.sleep(0.5)


def main():
    global LOCK_HELD
    args = sys.argv[1:]
    force = "--force" in args
    args = [a for a in args if a != "--force"]
    inbox = None
    if "--watch" in args:
        k = args.index("--watch")
        inbox = args[k + 1] if k + 1 < len(args) else None
        args = args[:k] + args[k + 2:]
    if args == ["--count"]:
        print(f"COUNT|{len(pending())}")
        return
    if not load_words():
        sys.exit(f"badwords.txt is missing or empty. Put your word list in {ROOT} (named badwords.txt).")
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < LOCK_STALE_SEC:
        print("[clean] another run is in progress; exiting")
        return
    LOCK.write_text(str(os.getpid()))
    LOCK_HELD = True
    recover_leftovers()
    modes = folder_modes()
    counts = {}
    try:
        if inbox:
            watch(inbox, modes, counts)
        else:
            files = [Path(a).resolve() for a in args] if args else pending()
            for i, p in enumerate(files, 1):
                handle(p, i, len(files), force, modes, counts)
        print("DONE|" + "|".join(f"{k}={counts.get(k, 0)}"
                                 for k in ("clean", "muted", "quarantined", "skipped", "failed")), flush=True)
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

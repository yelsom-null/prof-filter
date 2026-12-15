"""CleanTube.exe: a small launcher that runs cleantube.py (next to it) with your installed Python.

Because the exe only starts the code files beside it, Clean Tube can update itself from GitHub
without rebuilding the exe. Build it with "Build CleanTube.exe.bat".
"""
import os, re, shutil, subprocess, sys
from pathlib import Path

ROOT = (Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent).resolve()
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0


def message(text):
    if IS_WIN:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "Clean Tube", 0x10)
    else:
        print(text, file=sys.stderr)


def find_python():
    env = os.environ.get("CLEANTUBE_PYTHON")
    if env and Path(env).is_file():
        return env
    ini = ROOT / "settings.ini"
    if ini.exists():
        m = re.search(r"(?m)^\s*python\s*=\s*(.+?)\s*$", ini.read_text(encoding="utf-8", errors="ignore"))
        if m and Path(m.group(1).strip('"')).is_file():
            return m.group(1).strip('"')
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    for c in sorted(local.glob("Python/pythoncore-3*/python.exe"), reverse=True) + \
            sorted(local.glob("Programs/Python/Python3*/python.exe"), reverse=True):
        if c.is_file():
            return str(c)
    for name in ("python", "python3"):
        w = shutil.which(name)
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


def main():
    args = sys.argv[1:]
    script = ROOT / "cleantube.py"
    if not script.is_file():
        message(f"cleantube.py is missing from {ROOT}.\nKeep CleanTube.exe in the same folder as Clean Tube's files.")
        return 1
    py = find_python()
    if not py:
        message("Python isn't installed, so Clean Tube can't start.\nInstall it from python.org, then open Clean Tube again.")
        return 1
    if "--run" in args:  # scheduled run: wait for it, no window
        return subprocess.run([py, str(script), *args], cwd=ROOT, creationflags=NO_WINDOW).returncode
    pyw = Path(py).with_name("pythonw.exe")
    exe = str(pyw) if IS_WIN and pyw.is_file() else py
    flags = (0x00000008 | 0x00000200) if IS_WIN else 0  # detached, own process group
    subprocess.Popen([exe, str(script), *args], cwd=ROOT, creationflags=flags, close_fds=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

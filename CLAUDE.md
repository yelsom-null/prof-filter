# Clean Tube: notes for development

Windows app for one user (Brent). Runs from his `C:\Users\bmosley\YouTube` folder, next to his data.

- `cleantube.py`: stdlib-only local HTTP server (127.0.0.1:8765, token-protected) + job runner. Spawns
  the installed Python for yt-dlp (`-m yt_dlp`) and for `clean.py`. Never import third-party packages here.
- `clean.py`: the cleaner. Modes: scan folder, explicit files, `--force`, `--count`, `--watch <inbox>`
  (cleans files as their paths are appended, while downloads continue). Writes `cleaned.txt`, `reports.jsonl`,
  moves finished videos to the Ready folder for Jellyfin.
- `ui.html`: single-file UI, plain JS, polls `/api/state`.
- `launcher.py` → `CleanTube.exe` via `Build CleanTube.exe.bat`. It only starts `cleantube.py` with the
  installed Python, so updates never need a rebuild. Avoid changing it.

## Shipping changes
Bump `APP_VERSION` (cleantube.py) and `UI_VERSION` (ui.html) to the same new value on every change.
If they differ, the window shows "Clean Tube needs a restart" (the backend is still the old copy).
Push to `main`. The installed app compares its `.cleantube-version` sha with `main` and offers the update.
The updater replaces only names in `APP_FILES` (cleantube.py). If you add a new app file, add it there.
User data (settings.ini, channels, word lists, videos, archive.txt) must never be in the repo or overwritten.
An update refuses to install `.py` files that don't compile, so still test before pushing.

## Testing without Windows
Run `python3 cleantube.py --no-browser` in a scratch folder with env `CLEANTUBE_PORT`, `CLEANTUBE_YTDLP`
(a fake yt-dlp script) and a stub `faster_whisper.py` in that folder; drive the UI with Playwright.
`CLEANTUBE_API` points the updater at a fake GitHub API.

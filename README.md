# Clean Tube

Downloads new videos from your YouTube channels, mutes profanity with a speech model, and hands the
cleaned videos to Jellyfin for your phone. Windows, runs locally.

## First install
1. Download this repo (Code › Download ZIP) and copy its files into `C:\Users\bmosley\YouTube`.
   Your existing settings, channels, word list and videos are not touched.
2. Double-click **Build CleanTube.exe.bat** once. It makes `CleanTube.exe`, a small launcher.
3. Open Clean Tube from `CleanTube.exe`, then go to **Settings › Updates** and connect with a
   read-only GitHub key for this repo (steps are shown there).

## Updates
Clean Tube checks this repo every 6 hours. When there's a new version, an **Update available** card
appears; **Update now** replaces only the app files, backs up the old ones to `_archive\`, and restarts.
The exe never needs rebuilding unless Clean Tube says the launcher changed.

## Files
| File | What it is |
|---|---|
| `cleantube.py` | The app: local web server, download/clean runner, scheduler, updater |
| `ui.html` | The app window |
| `clean.py` | The cleaning engine (faster-whisper + ffmpeg); also runs on its own |
| `launcher.py` | Source of `CleanTube.exe` |
| `badwords-default.txt` | Fallback word list, used only if `badwords.txt` is missing |
| `ignore.txt` | Starter "never mute" list (yours is never overwritten by updates) |

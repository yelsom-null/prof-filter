@echo off
rem Builds CleanTube.exe, a small launcher for Clean Tube. Run once from C:\Users\bmosley\YouTube.
rem Updates from GitHub don't need a rebuild; only rerun this if Clean Tube says the launcher changed.
setlocal
cd /d "%~dp0"
set "PY=C:\Users\bmosley\AppData\Local\Python\pythoncore-3.14-64\python.exe"
if not exist "%PY%" set "PY=python"

echo Installing the packaging tool (PyInstaller)...
"%PY%" -m pip install -U -q pyinstaller || goto :fail

echo Building CleanTube.exe...
if exist CleanTube.exe ren CleanTube.exe CleanTube.old.exe
"%PY%" -m PyInstaller --noconfirm --clean --onefile --windowed --name CleanTube ^
  --icon "%~dp0cleantube.ico" ^
  --distpath "%~dp0." --workpath "%TEMP%\cleantube-build" --specpath "%TEMP%\cleantube-build" ^
  "%~dp0launcher.py" || goto :fail
if exist CleanTube.old.exe del CleanTube.old.exe 2>nul

echo.
echo Done: CleanTube.exe is in this folder. Pin it to Start or make a desktop shortcut.
pause
exit /b 0

:fail
if exist CleanTube.old.exe if not exist CleanTube.exe ren CleanTube.old.exe CleanTube.exe
echo.
echo Build failed. Copy the messages above and send them to Claude.
pause
exit /b 1

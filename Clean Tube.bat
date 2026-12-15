@echo off
rem Opens the Clean Tube app. Keep this file in the same folder as cleantube.py.
set "PYDIR=C:\Users\bmosley\AppData\Local\Python\pythoncore-3.14-64"
if exist "%PYDIR%\pythonw.exe" (
  start "" "%PYDIR%\pythonw.exe" "%~dp0cleantube.py"
) else (
  start "" /min "%PYDIR%\python.exe" "%~dp0cleantube.py"
)

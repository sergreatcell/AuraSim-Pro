@echo off
setlocal
cd /d "%~dp0"
title AuraSim Pro

if not exist ".venv\Scripts\python.exe" (
  where py >nul 2>&1
  if errorlevel 1 (
    python -m venv .venv
  ) else (
    py -3.11 -m venv .venv
    if errorlevel 1 py -3.10 -m venv .venv
  )
)
if not exist ".venv\Scripts\python.exe" (
  echo Python 3.10-3.13 is required. Please install it from python.org.
  pause
  exit /b 1
)
call ".venv\Scripts\activate.bat"
python -m pip install -r requirements.txt
if errorlevel 1 echo Dependency installation was incomplete. The browser fallback will be attempted if pywebview is unavailable.
if not exist "data\autoeq_index.json" python autoeq_fetcher.py --bundle
if not exist "data\bundled_presets.json" python autoeq_fetcher.py --bundle
python desktop_app.py
if errorlevel 1 pause
endlocal

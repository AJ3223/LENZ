@echo off
setlocal
set "PROJECT_DIR=%~dp0"
set "PYTHONPATH=%PROJECT_DIR%src"

if exist "%PROJECT_DIR%.venv\Scripts\python.exe" (
  set "LENZ_PYTHON=%PROJECT_DIR%.venv\Scripts\python.exe"
) else (
  echo LENZ dependencies are not installed yet.
  echo Run setup_lenz.bat once, then launch this file again.
  pause
  exit /b 1
)

"%LENZ_PYTHON%" -m lenz.preflight
if errorlevel 1 (
  echo Run setup_lenz.bat to repair the local LENZ environment.
  pause
  exit /b 1
)

"%LENZ_PYTHON%" -m lenz.event_study.app
if errorlevel 1 pause

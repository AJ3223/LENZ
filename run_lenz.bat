@echo off
setlocal
set "PROJECT_DIR=%~dp0"
set "PYTHONPATH=%PROJECT_DIR%src"
set "LENZ_PYTHON=%PROJECT_DIR%.venv\Scripts\python.exe"
if not defined MPLCONFIGDIR set "MPLCONFIGDIR=%PROJECT_DIR%.tmp\matplotlib"

if /i "%~1"=="--demo" (
  set "LENZ_USE_SYNTHETIC_DATA=1"
  set "LENZ_USE_LIVE_IP21="
  set "LENZ_USE_SNAPSHOT="
  set "LENZ_SNAPSHOT_DB="
)

if not exist "%LENZ_PYTHON%" (
  echo Run setup_lenz.bat to install LENZ.
  pause
  exit /b 1
)

"%LENZ_PYTHON%" -m lenz.preflight
if errorlevel 1 goto :failed
"%LENZ_PYTHON%" -m lenz
if errorlevel 1 goto :failed
exit /b 0

:failed
pause
exit /b 1

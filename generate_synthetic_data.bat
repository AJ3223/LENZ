@echo off
setlocal
set "PROJECT_DIR=%~dp0"
set "PYTHONPATH=%PROJECT_DIR%src"
set "LENZ_PYTHON=%PROJECT_DIR%.venv\Scripts\python.exe"
if not exist "%LENZ_PYTHON%" (
  echo Run setup_lenz.bat to install LENZ.
  pause
  exit /b 1
)
"%LENZ_PYTHON%" -m lenz.synthetic_data --force
if errorlevel 1 exit /b 1
echo Open LENZ to use the regenerated demo.
pause

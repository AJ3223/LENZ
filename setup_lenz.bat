@echo off
setlocal
set "PROJECT_DIR=%~dp0"
set "PROJECT_PATH=%PROJECT_DIR:~0,-1%"

where py >nul 2>nul
if not errorlevel 1 (
  py -3 -m venv "%PROJECT_DIR%.venv"
) else (
  where python >nul 2>nul
  if errorlevel 1 (
    echo Python 3 was not found. Install Python 3, then run setup again.
    goto :failed
  )
  python -m venv "%PROJECT_DIR%.venv"
)
if errorlevel 1 goto :failed
"%PROJECT_DIR%.venv\Scripts\python.exe" -m pip install --disable-pip-version-check --upgrade pip
if errorlevel 1 goto :failed
"%PROJECT_DIR%.venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r "%PROJECT_DIR%requirements.txt"
if errorlevel 1 goto :failed
"%PROJECT_DIR%.venv\Scripts\python.exe" -m pip check
if errorlevel 1 goto :failed
set "PYTHONPATH=%PROJECT_DIR%src"
"%PROJECT_DIR%.venv\Scripts\python.exe" -m lenz.preflight
if errorlevel 1 goto :failed
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_DIR%scripts\create_desktop_shortcut.ps1" -ProjectDirectory "%PROJECT_PATH%"
if errorlevel 1 echo Warning: setup succeeded, but the desktop shortcut could not be created.
echo.
echo LENZ setup is complete.
echo Open LENZ from the new desktop shortcut or run run_lenz.bat.
pause
exit /b 0

:failed
echo.
echo Setup failed. Check the messages above, then try again.
pause
exit /b 1

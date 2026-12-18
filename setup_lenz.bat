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
"%PROJECT_DIR%.venv\Scripts\python.exe" -m pip install --disable-pip-version-check --cache-dir "%PROJECT_DIR%.tmp\pip-cache" -e "%PROJECT_DIR%."
if errorlevel 1 goto :failed
"%PROJECT_DIR%.venv\Scripts\python.exe" -m pip --disable-pip-version-check check
if errorlevel 1 goto :failed
powershell.exe -NoProfile -File "%PROJECT_DIR%scripts\create_desktop_shortcut.ps1" -ProjectDirectory "%PROJECT_PATH%"
if errorlevel 1 echo The desktop shortcut could not be created. Use run_lenz.bat to open LENZ again.
echo.
echo Opening the fictional LENZ demo.
call "%PROJECT_DIR%run_lenz.bat" --demo
exit /b %errorlevel%

:failed
echo.
echo Setup failed. Check the messages above, then try again.
pause
exit /b 1

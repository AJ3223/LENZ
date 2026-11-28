@echo off
setlocal
set "LENZ_USE_SYNTHETIC_DATA=1"
set "LENZ_SNAPSHOT_DB="
call "%~dp0run_event_study.bat"

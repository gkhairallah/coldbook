@echo off
rem Start the dashboard on 127.0.0.1 only (Windows). Usage: scripts\run.cmd [--reload]
rem Leave this window open while you use the app; press Ctrl+C to stop it.
setlocal
cd /d "%~dp0.."
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
set PYTHONUTF8=1
if not defined PORT set PORT=8787
uv run uvicorn app.main:app --host 127.0.0.1 --port %PORT% --no-proxy-headers --timeout-graceful-shutdown 2 %*

@echo off
rem A second copy of the app on made-up sample data, with no sign-in: for screenshots and quick demos.
rem   scripts\demo.cmd [port]   (default 8788). Never opens your own data or keys; no network, no buying or sending.
setlocal
cd /d "%~dp0.."
set "PORT=%~1"
if "%PORT%"=="" set "PORT=8788"
if not "%DEMO_AS_OF%"=="" (
  uv run python scripts\make_demo_db.py --as-of %DEMO_AS_OF%
) else if not exist data\demo.db (
  uv run python scripts\make_demo_db.py
)
echo Sample data at http://localhost:%PORT%  (Ctrl+C to stop)
set "COLDBOOK_DEMO=1"
set "COLDBOOK_DEMO_OPEN=1"
uv run uvicorn app.main:app --host 127.0.0.1 --port %PORT% --no-proxy-headers

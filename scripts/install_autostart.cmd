@echo off
rem Starts the dashboard server when you log in to Windows. Run with -Remove to undo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_autostart.ps1" %*
pause

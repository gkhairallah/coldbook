@echo off
rem Adds the app (name in scripts\app.conf) to the Start menu and the desktop. Double-click this file, or run it from the app folder.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0make_shortcut.ps1" %*
pause

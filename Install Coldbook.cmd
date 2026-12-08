@echo off
rem Double-click to install or update the app. Safe to run again: your data, keys and login are kept.
rem It runs scripts\install.ps1 with "-ExecutionPolicy Bypass" for that one script only, so PowerShell's
rem script policy never gets in the way and nothing about it is changed on this PC.
setlocal
if not exist "%~dp0scripts\install.ps1" (
  echo.
  echo   Extract the zip first: right-click it, choose Extract All, then double-click this file
  echo   in the extracted folder.
  echo.
  pause
  exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%

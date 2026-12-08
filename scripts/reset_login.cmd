@echo off
rem Forgot the app's password AND lost the recovery code? This clears the login only:
rem password, recovery code and passkeys. Your data and saved keys are kept.
rem Then open the app and it asks you to create a new password.
rem It works only from your Windows account, which can already read the app's files, so it adds no back door.
setlocal
cd /d "%~dp0.."
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
set PYTHONUTF8=1
uv run python -m app.services.auth reset-login
pause

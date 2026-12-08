# Adds a shortcut named after APP_NAME in app.conf (with the app icon) to the Start menu and the desktop.
# It starts the dashboard if it isn't running and opens it in its own window, like a normal app.
# Run it again if you move the app folder. Code updates need no rebuild: on the next click the launcher
# restarts the server if app files are newer than the running server.
#   Usage: scripts\make_shortcut.cmd            (Start menu + desktop)
#          scripts\make_shortcut.cmd -NoDesktop  (Start menu only)
param([switch]$NoDesktop)
$ErrorActionPreference = 'Stop'
# App name from scripts\app.conf (KEY="value" lines).
$AppName = 'Coldbook'
foreach ($l in Get-Content (Join-Path $PSScriptRoot 'app.conf')) { if ($l -match '^\s*APP_NAME="?([^"]*)"?\s*$') { $AppName = $Matches[1] } }
$Project = Split-Path -Parent $PSScriptRoot
$Launcher = Join-Path $PSScriptRoot 'launcher.ps1'
$Icon = Join-Path $Project 'app\static\icons\AppIcon.ico'
$Shell = New-Object -ComObject WScript.Shell
$Targets = @([Environment]::GetFolderPath('Programs'))
if (-not $NoDesktop) { $Targets += [Environment]::GetFolderPath('Desktop') }
foreach ($dir in $Targets) {
  $lnk = $Shell.CreateShortcut((Join-Path $dir "$AppName.lnk"))
  $lnk.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
  $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Launcher`""
  $lnk.WorkingDirectory = $Project
  $lnk.IconLocation = "$Icon,0"
  $lnk.WindowStyle = 7   # start minimized, so no console window flashes up
  $lnk.Description = "$AppName dashboard"
  $lnk.Save()
  Write-Host "Created: $(Join-Path $dir "$AppName.lnk")"
}
Write-Host "Open $AppName from the Start menu (you can right-click it and Pin to taskbar)."

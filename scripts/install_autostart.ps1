# Starts the dashboard server when you log in to Windows (a Task Scheduler task for your account only),
# so recurring buys and syncs happen on time even before you open the app.
#   Usage: scripts\install_autostart.cmd           install (or update)
#          scripts\install_autostart.cmd -Remove   uninstall
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
# App name from scripts\app.conf (KEY="value" lines).
$AppName = 'Coldbook'
foreach ($l in Get-Content (Join-Path $PSScriptRoot 'app.conf')) { if ($l -match '^\s*APP_NAME="?([^"]*)"?\s*$') { $AppName = $Matches[1] } }
$Name = $AppName
if ($Remove) {
  Unregister-ScheduledTask -TaskName $Name -Confirm:$false -ErrorAction SilentlyContinue
  Write-Host 'Removed. The dashboard no longer starts at log on.'
  return
}
$Project = Split-Path -Parent $PSScriptRoot
$Launcher = Join-Path $PSScriptRoot 'launcher.ps1'
$Action = New-ScheduledTaskAction -Execute 'powershell.exe' -WorkingDirectory $Project `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Launcher`" -NoBrowser"
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
# Priority 4 = normal. Task Scheduler's default (7) runs the server below normal CPU, disk and memory priority,
# which makes pages slow whenever the PC is busy.
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4
Register-ScheduledTask -TaskName $Name -Action $Action -Trigger $Trigger -Settings $Settings `
  -Description "Starts the $AppName dashboard on 127.0.0.1 at log on" -Force | Out-Null
Write-Host "Installed. The dashboard starts when you log in. Open http://localhost:8787"

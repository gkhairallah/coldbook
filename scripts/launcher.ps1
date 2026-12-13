# Windows launcher for the app (the Start menu / desktop shortcut runs this; see make_shortcut.ps1).
# Starts the dashboard server if it isn't running, restarts it if app files changed since it started,
# then opens the dashboard in its own window. -NoBrowser only makes sure the server runs (used at log on).
param([switch]$NoBrowser)
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$Project = Split-Path -Parent $PSScriptRoot
# App name from scripts\app.conf (KEY="value" lines).
$AppName = 'Coldbook'
foreach ($l in Get-Content (Join-Path $PSScriptRoot 'app.conf')) { if ($l -match '^\s*APP_NAME="?([^"]*)"?\s*$') { $AppName = $Matches[1] } }
$Data = Join-Path $Project 'data'
New-Item -ItemType Directory -Force -Path $Data | Out-Null
$env:PATH = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:PATH"
$env:PYTHONUTF8 = '1'

$Port = '8787'
$envFile = Join-Path $Project '.env'
if (Test-Path $envFile) {
  $line = Get-Content $envFile | Where-Object { $_ -match '^PORT=' } | Select-Object -Last 1
  if ($line) { $Port = ($line -replace '^PORT=', '').Trim().Trim('"', "'") }
}
$Api = "http://127.0.0.1:$Port/"   # launcher checks go straight to the loopback address
$Url = "http://localhost:$Port/"    # the browser opens localhost: passkeys need a domain
$Token = ''
$tokFile = Join-Path $Data '.launcher_token'
if (Test-Path $tokFile) { $Token = (Get-Content $tokFile -Raw).Trim() }
$Headers = @{ 'X-Launcher-Token' = $Token; 'X-Requested-With' = 'coldbook' }
$TLog = Join-Path $Data 'launcher.log'
$T0 = Get-Date
function Mark([string]$msg) {
  $s = '{0} +{1:N1}s {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), ((Get-Date) - $T0).TotalSeconds, $msg
  Add-Content -Path $TLog -Value $s
}
function Up {
  try { Invoke-WebRequest -UseBasicParsing -ErrorAction Stop -TimeoutSec 1 -Uri "${Api}api/auth/status" | Out-Null; return $true }
  catch { return $false }
}
Mark 'clicked'

# Code updates apply on the next click: if any app file is newer than the running server, restart it.
# Skipped while a sync is running (it restarts on a later click instead).
if (Up) {
  try { $info = Invoke-RestMethod -ErrorAction Stop -TimeoutSec 2 -Headers $Headers -Uri "${Api}api/server" } catch { $info = $null }
  if ($info -and $null -ne $info.uptime_s) {
    $serverStart = (Get-Date).AddSeconds(-[double]$info.uptime_s)
    $files = @(Get-ChildItem -Path (Join-Path $Project 'app') -Recurse -File |
               Where-Object { $_.FullName -notmatch '\\__pycache__\\' -and $_.Extension -ne '.pyc' })
    $files += Get-Item (Join-Path $Project 'pyproject.toml'), (Join-Path $Project 'uv.lock')
    $newest = ($files | Sort-Object LastWriteTime | Select-Object -Last 1).LastWriteTime
    if ($newest -and $newest -gt $serverStart) {
      if (@($info.warnings | Where-Object { $_.kind -eq 'sync' }).Count -gt 0) {
        Mark 'code changed, but a sync is running: not restarting now'
      } else {
        Mark 'code changed since server start: restarting'
        try {
          Invoke-RestMethod -Method Post -ErrorAction Stop -TimeoutSec 2 -Headers $Headers -ContentType 'application/json' `
            -Body '{"force":true}' -Uri "${Api}api/server/stop" | Out-Null
        } catch { }
        for ($i = 0; $i -lt 40; $i++) { if (-not (Up)) { break }; Start-Sleep -Milliseconds 250 }
      }
    }
  }
}

if (-not (Up)) {
  $started = $true
  $uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
  if (-not $uv) {
    Mark 'uv not found'
    (New-Object -ComObject WScript.Shell).Popup("uv isn't installed or isn't on PATH. See GETTING_STARTED.md.", 0, "$AppName didn't start", 16) | Out-Null
    exit 1
  }
  # Hidden and detached: keeps running after this script exits.
  Start-Process -FilePath $uv -WorkingDirectory $Project -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $Data 'server.log') -RedirectStandardError (Join-Path $Data 'server-err.log') `
    -ArgumentList @('run', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', $Port,
                    '--no-proxy-headers', '--timeout-graceful-shutdown', '2')
  for ($i = 0; $i -lt 480; $i++) { if (Up) { break }; Start-Sleep -Milliseconds 250 }   # up to 2 min: the first start after an update can be slow
  if (-not (Up)) {
    Mark 'server did not start'
    (New-Object -ComObject WScript.Shell).Popup("Details are in data\server-err.log and data\app.log in the app folder.", 0, "$AppName didn't start", 16) | Out-Null
    exit 1
  }
  Mark 'server answering'
} else {
  Mark 'server was already running'
}
if ($NoBrowser) { exit 0 }

# 0) Zen Browser, if installed: a new tab in the open Zen window.
foreach ($z in @("$env:ProgramFiles\Zen Browser\zen.exe", "$env:LOCALAPPDATA\Zen Browser\zen.exe")) {
  if (Test-Path $z) { Start-Process -FilePath $z -ArgumentList $Url; Mark 'opened in Zen'; exit 0 }
}
# 1) A Chromium browser in app mode: its own window, no tabs or address bar. Edge ships with Windows.
foreach ($b in @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
                 "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
                 "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
                 "$env:ProgramFiles\BraveSoftware\Brave-Browser\Application\brave.exe",
                 "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
                 "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe")) {
  if (Test-Path $b) { Start-Process -FilePath $b -ArgumentList "--app=$Url"; Mark "opened in $([IO.Path]::GetFileNameWithoutExtension($b))"; exit 0 }
}
# 2) Otherwise the default browser.
Start-Process $Url

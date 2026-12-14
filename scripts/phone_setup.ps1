# Phone access through Tailscale, step by step (Windows). The installer runs this when you answer yes to
# "Also open Coldbook from your phone?"; you can also run it yourself:
#   powershell -ExecutionPolicy Bypass -File scripts\phone_setup.ps1
# It never signs in for you: it installs Tailscale with winget when you agree (or opens the download page),
# waits while you sign in, then turns on the Phone access plugin and runs "tailscale serve --bg <port>".
# Press Enter at any "Waiting" line to skip that step. Settings -> Plugins -> Phone access does the same.
param([switch]$Yes)
$ErrorActionPreference = 'Continue'
$Project = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$Py = Join-Path $Project '.venv\Scripts\python.exe'
$Conf = @{}
foreach ($l in Get-Content (Join-Path $Project 'scripts\app.conf')) {
  if ($l -match '^\s*([A-Z_]+)="?([^"]*)"?\s*$') { $Conf[$Matches[1]] = $Matches[2] }
}
$AppName = $Conf['APP_NAME']
$Interactive = -not $Yes -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
function Ok([string]$m)   { Write-Host '  [ok] ' -ForegroundColor Green -NoNewline; Write-Host $m }
function Note([string]$m) { Write-Host "  $m" -ForegroundColor Gray }
function Warn([string]$m) { Write-Host '  [!] ' -ForegroundColor Yellow -NoNewline; Write-Host $m }
if (-not (Test-Path $Py)) { Warn "Run the installer first (Install $AppName.cmd)."; exit 1 }

$Port = '8787'
$envFile = Join-Path $Project '.env'
if (Test-Path $envFile) {
  $line = Get-Content $envFile | Where-Object { $_ -match '^PORT=' } | Select-Object -Last 1
  if ($line) { $Port = ($line -replace '^PORT=', '').Trim().Trim('"', "'") }
}
$Later = "Finish later in $AppName -> Settings -> Plugins -> Phone access."

function Get-TsStatus {
  Push-Location $Project
  try { $lines = & $Py -m app.services.tailscale status $Port 2>$null } finally { Pop-Location }
  $h = @{}
  foreach ($l in @($lines)) { if ($l -match '^([a-z]+)=(.*)$') { $h[$Matches[1]] = $Matches[2] } }
  return $h
}
# Wait-Until 'message' { condition }: checks every 3 s; Enter skips. Returns $true once the condition holds.
function Wait-Until([string]$msg, [scriptblock]$cond, [int]$limit = 900) {
  Note "$msg (press Enter to skip)"
  $waited = 0
  while (-not (& $cond)) {
    for ($i = 0; $i -lt 30; $i++) {
      Start-Sleep -Milliseconds 100
      if ($Interactive -and [Console]::KeyAvailable -and ([Console]::ReadKey($true).Key -eq 'Enter')) { return $false }
    }
    $waited += 3
    if ($waited -ge $limit) { return $false }
  }
  return $true
}

Write-Host ''; Write-Host 'Phone access (Tailscale)' -ForegroundColor White
$s = Get-TsStatus

# 1. Tailscale on this PC
if ($s['installed'] -ne '1') {
  Note 'Tailscale is a free private network between your own devices.'
  $winget = Get-Command winget -ErrorAction SilentlyContinue
  if ($winget -and $Interactive) {
    Note 'Installing it with winget (Windows asks for permission once)...'
    & winget install -e --id Tailscale.Tailscale --accept-package-agreements --accept-source-agreements | Out-Host
  } else {
    Start-Process 'https://tailscale.com/download/windows'
    Note 'Install it from the page that just opened, then come back.'
  }
  if (-not (Wait-Until 'Waiting for Tailscale to be installed...' { (Get-TsStatus)['installed'] -eq '1' })) { Warn "Skipped. $Later"; exit 0 }
}
Ok 'Tailscale is installed'

# 2. Signed in
if ((Get-TsStatus)['running'] -ne '1') {
  $ipn = 'C:\Program Files\Tailscale\tailscale-ipn.exe'
  if (Test-Path $ipn) { Start-Process $ipn }
  Note 'Sign in from the Tailscale icon by the clock (Google, Apple, Microsoft, GitHub or email).'
  Note 'Remember which account: your phone signs in with the same one.'
  if (-not (Wait-Until 'Waiting for Tailscale to connect...' { (Get-TsStatus)['running'] -eq '1' })) { Warn "Skipped. $Later"; exit 0 }
}
$s = Get-TsStatus
$name = $s['name']
Ok "Signed in to Tailscale as $name"

# 3. Plugin on, and share the port in the tailnet
Push-Location $Project; & $Py -m app.services.remote_access on | Out-Null; Pop-Location
Ok 'Phone access plugin is on'
if ($s['serving'] -eq '1') {
  Ok 'Already shared in your tailnet'
} else {
  $out = [IO.Path]::GetTempFileName()
  $err = [IO.Path]::GetTempFileName()
  $p = Start-Process -FilePath $s['cli'] -ArgumentList @('serve', '--bg', $Port) -NoNewWindow -PassThru `
       -RedirectStandardOutput $out -RedirectStandardError $err
  $url = $null
  for ($i = 0; $i -lt 40 -and -not $p.HasExited; $i++) {
    Start-Sleep -Milliseconds 300
    $text = (Get-Content $out, $err -Raw -ErrorAction SilentlyContinue) -join ' '
    if ($text -match '(https://login\.tailscale\.com/\S+)') { $url = $Matches[1]; break }
  }
  if ($url) {
    Note 'Your tailnet needs HTTPS turned on once. Opening the Tailscale page: click Enable there.'
    Start-Process $url
    if (-not (Wait-Until 'Waiting for HTTPS to be enabled...' { $p.HasExited })) {
      try { $p.Kill() } catch { }
      Warn "Skipped. $Later"; exit 0
    }
  } else {
    $p.WaitForExit(30000) | Out-Null
  }
  if ((Get-TsStatus)['serving'] -eq '1') { Ok 'Shared in your tailnet' }
  else {
    $text = ((Get-Content $out, $err -Raw -ErrorAction SilentlyContinue) -join ' ') -replace '\s+', ' '
    Warn "Tailscale didn't turn sharing on: $($text.Substring(0, [Math]::Min(200, $text.Length)))"; exit 0
  }
  Remove-Item $out, $err -ErrorAction SilentlyContinue
}

# 4. The phone
Write-Host ''; Write-Host 'Now on your phone:' -ForegroundColor White
Note '1. Install Tailscale: App Store (iPhone) or Google Play (Android). Sign in with the same account.'
Note "2. With Tailscale connected, open:  https://$name/"
Note "3. Sign in with your $AppName password. Tip: Add to Home Screen, and add a passkey in Settings -> Security."
Note "QR codes for all of this: $AppName -> Settings -> Plugins -> Phone access."
exit 0

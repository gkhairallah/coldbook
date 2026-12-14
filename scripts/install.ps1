# One-step install and update for Windows. Double-click "Install <app>.cmd" in the app folder, which runs this.
# Safe to run again at any time: that is also how updates are applied. It never touches data\, your keys
# or your login.
#
#   install.cmd               install or update, asks before anything optional
#   install.cmd -Yes          same, accepting every default answer without asking
#   install.cmd -Autostart    also start the server at log on (-NoAutostart removes it)
#   install.cmd -NoDesktop    no desktop shortcut (Start menu only)
#   install.cmd -Phone        also set up phone access through Tailscale (-NoPhone skips the question)
#   install.cmd -NoOpen       don't open the app at the end
#   install.cmd -Uninstall    remove the shortcuts and the log-on task; keeps this folder and data\
#
# No administrator rights are needed: uv, Python and the app's libraries all go in your own user folder.
# The .cmd runs this with "-ExecutionPolicy Bypass" for this one script, so PowerShell's policy never blocks it.
param([switch]$Yes, [switch]$Autostart, [switch]$NoAutostart, [switch]$NoDesktop, [switch]$NoOpen, [switch]$Phone, [switch]$NoPhone,
      [switch]$Uninstall, [switch]$FromUpdate)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Project = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$Scripts = Join-Path $Project 'scripts'
$Data = Join-Path $Project 'data'

# App name and ids live in scripts\app.conf (KEY="value" lines).
$Conf = @{}
foreach ($l in Get-Content (Join-Path $Scripts 'app.conf')) {
  if ($l -match '^\s*([A-Z_]+)="?([^"]*)"?\s*$') { $Conf[$Matches[1]] = $Matches[2] }
}
$AppName = $Conf['APP_NAME']
if (-not $AppName) { throw 'scripts\app.conf must set APP_NAME' }
$OldNames = @(($Conf['OLD_APP_NAMES'] -split '\|') | Where-Object { $_ })   # earlier names, cleaned up below
$Interactive = -not $Yes -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected

# ---- output helpers ------------------------------------------------------------------------------
function Step([string]$m) { Write-Host ''; Write-Host $m -ForegroundColor White }
function Ok([string]$m)   { Write-Host '  [ok] ' -ForegroundColor Green -NoNewline; Write-Host $m }
function Note([string]$m) { Write-Host "  $m" -ForegroundColor Gray }
function Warn([string]$m) { Write-Host '  [!] ' -ForegroundColor Yellow -NoNewline; Write-Host $m }
function Die([string]$m, [string[]]$more = @()) {
  Write-Host ''; Write-Host "  [x] $m" -ForegroundColor Red
  foreach ($x in $more) { Write-Host "      $x" }
  exit 1
}
# Ask 'Question' $true|$false -> the answer; the default is used with -Yes or without a keyboard.
function Ask([string]$q, [bool]$def) {
  if (-not $Interactive) { return $def }
  $hint = if ($def) { '[Y/n]' } else { '[y/N]' }
  $a = Read-Host "  $q $hint"
  if ([string]::IsNullOrWhiteSpace($a)) { return $def }
  return $a.Trim().ToLower().StartsWith('y')
}

$Port = '8787'
$envFile = Join-Path $Project '.env'
if (Test-Path $envFile) {
  $line = Get-Content $envFile | Where-Object { $_ -match '^PORT=' } | Select-Object -Last 1
  if ($line) { $Port = ($line -replace '^PORT=', '').Trim().Trim('"', "'") }
}
$Api = "http://127.0.0.1:$Port/"
$Shell = New-Object -ComObject WScript.Shell
$StartLnk = Join-Path ([Environment]::GetFolderPath('Programs')) "$AppName.lnk"
$DesktopLnk = Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk"

function Up {
  try { Invoke-WebRequest -UseBasicParsing -ErrorAction Stop -TimeoutSec 1 -Uri "${Api}api/auth/status" | Out-Null; return $true }
  catch { return $false }
}
function Headers {
  $tok = ''; $f = Join-Path $Data '.launcher_token'
  if (Test-Path $f) { $tok = (Get-Content $f -Raw).Trim() }
  return @{ 'X-Launcher-Token' = $tok; 'X-Requested-With' = 'coldbook' }
}
# Stops a running server cleanly (its files can't be updated while it runs). Waits for a running sync to
# finish (up to 3 minutes) rather than cut it off. The server is started again at the end.
$script:Stopped = $false
function Stop-Server {
  if (-not (Up)) { return }
  for ($i = 0; $i -lt 90; $i++) {
    try { $info = Invoke-RestMethod -ErrorAction Stop -TimeoutSec 2 -Headers (Headers) -Uri "${Api}api/server" } catch { $info = $null }
    if (-not $info -or @($info.warnings | Where-Object { $_.kind -eq 'sync' }).Count -eq 0) { break }
    if ($i -eq 0) { Note 'A sync is running. Waiting for it to finish (up to 3 minutes)...' }
    Start-Sleep -Seconds 2
  }
  try {
    Invoke-RestMethod -Method Post -ErrorAction Stop -TimeoutSec 3 -Headers (Headers) -ContentType 'application/json' `
      -Body '{"force":true}' -Uri "${Api}api/server/stop" | Out-Null
  } catch { }
  for ($i = 0; $i -lt 40; $i++) { if (-not (Up)) { break }; Start-Sleep -Milliseconds 250 }
  if (Up) { Die "The running $AppName server didn't stop, so its files can't be updated." @(
              "Use Settings > Sync and data > Stop server in the app, then run this installer again.") }
  $script:Stopped = $true
  Ok 'Stopped the running server (it starts again at the end)'
}
# Where an earlier install lives, from its Start menu shortcut ('' if none).
function Existing-Install {
  foreach ($n in @($AppName) + $OldNames) {
    $l = Join-Path ([Environment]::GetFolderPath('Programs')) "$n.lnk"
    if (Test-Path $l) {
      $wd = $Shell.CreateShortcut($l).WorkingDirectory
      if ($wd -and (Test-Path (Join-Path $wd 'pyproject.toml'))) { return (Resolve-Path $wd).Path }
    }
  }
  foreach ($n in @($AppName) + $OldNames) {
    $h = Join-Path $HOME $n
    if (Test-Path (Join-Path $h 'pyproject.toml')) { return (Resolve-Path $h).Path }
  }
  return ''
}
# Removes what earlier names of the app left behind: shortcuts and the log-on task. Remembers whether a
# log-on task was on, so autostart carries over under the new name.
$script:HadOldTask = $false
function Remove-OldNames {
  $did = $false
  foreach ($n in $OldNames) {
    if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) {
      Unregister-ScheduledTask -TaskName $n -Confirm:$false -ErrorAction SilentlyContinue
      $script:HadOldTask = $true; $did = $true
      Ok "Removed the old log-on task ($n)"
    }
    foreach ($dir in [Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop')) {
      $l = Join-Path $dir "$n.lnk"
      if (Test-Path $l) { Remove-Item $l -ErrorAction SilentlyContinue; Ok "Removed the old shortcut $l"; $did = $true }
    }
  }
  return $did
}
# Copies this version into another folder (keeps that folder's data\, .venv and .env), then runs its installer.
function Hand-Over([string]$dest) {
  New-Item -ItemType Directory -Force -Path $dest | Out-Null
  robocopy $Project $dest /E /XD (Join-Path $Project 'data') (Join-Path $Project '.venv') /XF .env /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { Die "Couldn't copy the files to $dest." @('Close the app and any open files there, then try again.') }
  New-Item -ItemType Directory -Force -Path (Join-Path $dest 'data') | Out-Null
  Ok "Copied this version into $dest"
  Note "You can delete this downloaded folder afterwards: $Project"
  $pass = @('-FromUpdate')
  foreach ($n in 'Yes', 'Autostart', 'NoAutostart', 'NoDesktop', 'NoOpen') { if ((Get-Variable $n).Value) { $pass += "-$n" } }
  & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $dest 'scripts\install.ps1') @pass
  exit $LASTEXITCODE
}

# ---- uninstall -----------------------------------------------------------------------------------
if ($Uninstall) {
  Step "Removing $AppName from this PC (this folder and your data stay)"
  Stop-Server
  Remove-OldNames | Out-Null
  Unregister-ScheduledTask -TaskName $AppName -Confirm:$false -ErrorAction SilentlyContinue
  Ok 'Removed the log-on task (if there was one)'
  foreach ($l in $StartLnk, $DesktopLnk) { if (Test-Path $l) { Remove-Item $l; Ok "Removed $l" } }
  Note "Your data is still in $Data."
  Note 'To remove everything: first use Settings > Sync and data > Reset database (tick "remove keys"),'
  Note 'then delete this folder.'
  exit 0
}

Write-Host "$AppName installer  ($Project)" -ForegroundColor White

# ---- checks --------------------------------------------------------------------------------------
Step 'Checking this PC'
$os = [Environment]::OSVersion.Version
if ($os.Major -lt 10) { Die "$AppName needs Windows 10 or 11." }
Ok "Windows $($os.Major).$($os.Minor) build $($os.Build)"
try { New-Item -ItemType Directory -Force -Path $Data | Out-Null; [IO.File]::WriteAllText((Join-Path $Data '.write_test'), 'x'); Remove-Item (Join-Path $Data '.write_test') }
catch { Die "Can't write to $Project." @("Move the $AppName folder into your user folder and run the installer again.") }

# ---- where the app lives (update an earlier install, or copy out of Downloads/OneDrive) ------------
if (-not $FromUpdate) {
  $old = Existing-Install
  if ($old -and $old -ne $Project) {
    Step 'Updating your existing copy'
    Note "$AppName is already installed in: $old"
    Note 'Yes copies this version into that folder. No sets this folder up as a second, separate copy'
    Note 'with an empty database, and the shortcuts then open this new copy instead.'
    if (Ask 'Update that copy with this version? Its data, keys and login are kept.' $true) {
      $saved = $Data; $script:Data = Join-Path $old 'data'   # stop the old copy's server with its token
      Stop-Server; $script:Data = $saved
      Hand-Over $old
    }
    Warn "Installing this folder as a second copy with an empty database. Your data stays in $old."
    Note "To go back, run the installer in $old."
  } else {
    $risky = @((Join-Path $HOME 'Downloads'), $env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial, $env:TEMP) |
             Where-Object { $_ -and $Project.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) }
    if ($risky) {
      Step 'Choosing where the app lives'
      Note "The folder is in $(Split-Path -Parent $Project). The shortcut will point to this folder, and the database"
      Note "doesn't like OneDrive syncing it while it's open."
      $dest = Join-Path $HOME $AppName
      if (Test-Path $dest) {
        Warn "$dest already exists, so the app stays where it is. Move it yourself later if you like."
      } elseif (Ask "Install it in $dest (recommended)?" $true) {
        Hand-Over $dest
      }
    }
  }
}

# ---- downloaded-file flag ------------------------------------------------------------------------
Step 'Clearing the "downloaded from the internet" flag'
$skip = @((Join-Path $Project '.venv') + '\', (Join-Path $Project 'data') + '\')
Get-ChildItem -LiteralPath $Project -Recurse -File -Force -ErrorAction SilentlyContinue |
  Where-Object { $f = $_.FullName; -not ($skip | Where-Object { $f.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) }) } |
  Unblock-File -ErrorAction SilentlyContinue
Ok "Windows won't block the app's own scripts"

# ---- uv and Python -------------------------------------------------------------------------------
Step "Python and the app's libraries"
$env:PATH = "$HOME\.local\bin;$HOME\.cargo\bin;$env:PATH"
$env:PYTHONUTF8 = '1'
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  Note 'Installing uv, the tool that installs the right Python for the app (into your user folder, no admin).'
  [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
  & powershell.exe -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex' | Out-Null
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Die "Couldn't install uv." @('Check the internet connection and run the installer again.',
                                'Or install it yourself: winget install --id=astral-sh.uv -e')
  }
}
Ok "uv $((& uv --version) -replace '^uv\s+', '' -replace '\s.*$', '')"
Stop-Server
# A folder that was moved or renamed keeps a Python environment with the old path baked in: start it fresh.
$act = Join-Path $Project '.venv\Scripts\activate.bat'
if ((Test-Path $act) -and -not (Select-String -LiteralPath $act -SimpleMatch -Quiet -Pattern (Join-Path $Project '.venv'))) {
  Remove-Item -Recurse -Force (Join-Path $Project '.venv')
  Ok 'The folder moved since the last install: rebuilding the Python environment'
}
# A Python environment on another Python version than .python-version asks for is rebuilt too.
$pv = Join-Path $Project '.python-version'; $cfg = Join-Path $Project '.venv\pyvenv.cfg'
if ((Test-Path $pv) -and (Test-Path $cfg)) {
  $want = (Get-Content $pv -Raw).Trim()
  $m = Select-String -LiteralPath $cfg -Pattern '^version_info\s*=\s*(\d+\.\d+)' | Select-Object -First 1
  if ($m -and $want -and $m.Matches[0].Groups[1].Value -ne $want) {
    Remove-Item -Recurse -Force (Join-Path $Project '.venv')
    Ok "Switching the app to Python $want (was $($m.Matches[0].Groups[1].Value))"
  }
}
Note 'Setting up Python and the libraries (the first time downloads about 60 MB)...'
# The Python version comes from .python-version, and only uv's own copies are used.
$env:UV_PYTHON_PREFERENCE = 'only-managed'
& uv sync --project $Project --quiet
if ($LASTEXITCODE -ne 0) { Die 'Setting up the libraries failed (the messages above say why).' @('Check the internet connection and run the installer again.') }
$ErrorActionPreference = 'Continue'   # PowerShell 5.1 turns any stderr line from a program into an error under 'Stop'
$py = & uv run --project $Project python -c "import platform; print(platform.python_version())" 2>$null
$ErrorActionPreference = 'Stop'
Ok "Python $py and libraries ready"

# ---- earlier names -------------------------------------------------------------------------------
if ($OldNames.Count -gt 0) {
  Step "Cleaning up the earlier version's name"
  if (-not (Remove-OldNames)) { Ok 'Nothing to clean up' }
}

# ---- shortcuts -----------------------------------------------------------------------------------
Step 'Start menu shortcut'
$wantDesktop = -not $NoDesktop
if ($wantDesktop -and -not (Test-Path $DesktopLnk) -and -not (Test-Path $StartLnk)) {
  $wantDesktop = Ask 'Also put a shortcut on the desktop?' $true
} elseif ($wantDesktop -and (Test-Path $StartLnk) -and -not (Test-Path $DesktopLnk)) {
  $wantDesktop = $false   # re-run: keep the earlier choice of no desktop shortcut
}
& (Join-Path $Scripts 'make_shortcut.ps1') -NoDesktop:(-not $wantDesktop) | Out-Null
Ok "$AppName is in the Start menu$(if ($wantDesktop) { ' and on the desktop' }) (right-click it there to Pin to taskbar)"

# ---- start at log on -----------------------------------------------------------------------------
Step 'Start at log on'
$hadTask = [bool](Get-ScheduledTask -TaskName $AppName -ErrorAction SilentlyContinue) -or $script:HadOldTask
$auto = if ($Autostart) { $true } elseif ($NoAutostart) { $false } elseif ($hadTask) { $true } else { $null }
if ($null -eq $auto) {
  Note 'Runs the server in the background from log on, so recurring buys and syncs happen on time'
  Note 'even before you open the app. It only listens on this PC.'
  $auto = Ask "Start $AppName when you log on to Windows?" $false
}
if ($auto) {
  & (Join-Path $Scripts 'install_autostart.ps1') | Out-Null
  Ok 'Starts at log on (turn off: run the installer with -NoAutostart)'
} elseif ($hadTask) {
  & (Join-Path $Scripts 'install_autostart.ps1') -Remove | Out-Null
  Ok 'Removed the log-on task'
} else {
  Ok 'Not starting at log on (the shortcut starts it when you open it)'
}

# ---- phone access (optional) ---------------------------------------------------------------------
Step 'Phone access'
$venvPy = Join-Path $Project '.venv\Scripts\python.exe'
$ErrorActionPreference = 'Continue'   # a native tool writing to stderr must not stop the installer
Push-Location $Project
$phoneOn = [bool](@(& $venvPy -m app.services.remote_access status 2>$null) -match '"enabled": true')
Pop-Location
if ($phoneOn -and -not $Phone) {
  Ok 'Already on (Settings -> Plugins -> Phone access)'
} else {
  $wantPhone = if ($Phone) { $true } elseif ($NoPhone) { $false } else { $null }
  if ($null -eq $wantPhone) {
    Note "Open $AppName from your own iPhone or Android phone, wherever you are, through Tailscale"
    Note "(free, private to your devices). $AppName still runs only on this PC. You can also do this later"
    Note 'in Settings -> Plugins -> Phone access.'
    $wantPhone = Ask "Also open $AppName from your phone?" $false
  }
  if ($wantPhone) {
    try { & (Join-Path $Scripts 'phone_setup.ps1') -Yes:(-not $Interactive) }
    catch { Warn 'Phone setup stopped. Finish it in Settings -> Plugins -> Phone access.' }
  } else { Ok 'Skipped (turn it on any time in Settings -> Plugins -> Phone access)' }
}
$ErrorActionPreference = 'Stop'

# ---- open ----------------------------------------------------------------------------------------
$firstRun = -not (Test-Path (Join-Path $Data 'crypto.db'))
$version = (Select-String -Path (Join-Path $Project 'pyproject.toml') -Pattern '^version\s*=\s*"(.*)"' | Select-Object -First 1).Matches[0].Groups[1].Value
Step "Done: $AppName $version is installed."
$launcher = Join-Path $Scripts 'launcher.ps1'
if (-not $NoOpen) {
  Ok "Opening $AppName..."
  & $launcher
} elseif ($script:Stopped) {
  & $launcher -NoBrowser
  Ok 'Started the server again'
}
if ($firstRun) {
  Note 'First time: create a password, then print or save the recovery code it shows you.'
  Note 'Then open Settings (sliders icon) to add your accounts. GETTING_STARTED.md walks through it.'
}
Note 'To update later: extract the new version and double-click its installer. Your data is kept.'
exit 0

#!/usr/bin/env bash
# One-step install and update for macOS. Double-click "Install <app>.command" in the app folder, which runs this.
# Safe to run again at any time: that is also how updates are applied. It never touches data/, your keys
# or your login.
#
#   scripts/install.sh               install or update, asks before anything optional
#   scripts/install.sh --yes         same, accepting every default answer without asking
#   scripts/install.sh --autostart   also start the server at log in (--no-autostart removes it)
#   scripts/install.sh --phone       also set up phone access through Tailscale (--no-phone skips the question)
#   scripts/install.sh --no-open     don't open the app at the end
#   scripts/install.sh --uninstall   remove the app icon and the login item; keeps this folder and data/
#
# No administrator password is needed: uv, Python and the app's libraries all go in your own user folder.
set -euo pipefail
cd "$(dirname "$0")/.."
PROJECT="$(pwd -P)"
# shellcheck source=app.conf
. scripts/app.conf
: "${APP_NAME:?scripts/app.conf must set APP_NAME}" "${LAUNCHD_LABEL:?}"

ASSUME_YES=0; AUTOSTART=""; PHONE=""; OPEN_APP=1; UNINSTALL=0; FROM_UPDATE=0
for a in "$@"; do
  case "$a" in
    --yes|-y) ASSUME_YES=1 ;;
    --autostart) AUTOSTART=yes ;;
    --no-autostart) AUTOSTART=no ;;
    --phone) PHONE=yes ;;
    --no-phone) PHONE=no ;;
    --no-open) OPEN_APP=0 ;;
    --uninstall) UNINSTALL=1 ;;
    --from-update) FROM_UPDATE=1 ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $a (try --help)" >&2; exit 2 ;;
  esac
done
[ -t 0 ] || ASSUME_YES=1
# Never fail silently: any unexpected error says where it happened.
trap 'printf "\n  ✗ The installer stopped unexpectedly (scripts/install.sh line %s). Please send this window'"'"'s text.\n" "$LINENO" >&2' ERR   # no keyboard attached (e.g. run from another script): take the defaults

# ---- output helpers ------------------------------------------------------------------------------
if [ -t 1 ]; then B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; D=$'\033[2m'; N=$'\033[0m'
else B=""; G=""; Y=""; R=""; D=""; N=""; fi
step() { printf '\n%s%s%s\n' "$B" "$1" "$N"; }
ok()   { printf '  %s✓%s %s\n' "$G" "$N" "$1"; }
note() { printf '  %s%s%s\n' "$D" "$1" "$N"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$1"; }
die()  { printf '\n  %s✗ %s%s\n' "$R" "$1" "$N" >&2; shift; for l in "$@"; do printf '    %s\n' "$l" >&2; done; exit 1; }
# ask "Question" Y|N  -> returns 0 for yes. The default is used with --yes or without a keyboard.
ask() {
  local q="$1" def="$2" hint ans
  [ "$def" = Y ] && hint="[Y/n]" || hint="[y/N]"
  if [ "$ASSUME_YES" = 1 ]; then [ "$def" = Y ]; return; fi
  read -r -p "  $q $hint " ans || ans=""
  ans="${ans:-$def}"
  case "$ans" in [Yy]*) return 0 ;; *) return 1 ;; esac
}

PORT=$( { sed -n 's/^PORT=//p' "$PROJECT/.env" 2>/dev/null || true; } | tail -1 | tr -d '"'"'"' \r')
PORT="${PORT:-8787}"
API="http://127.0.0.1:$PORT/"
APP_BUNDLE="$APP_NAME.app"
AGENT="gui/$(id -u)/$LAUNCHD_LABEL"
PLIST="$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist"

up() { curl -fsS -o /dev/null --max-time 1 "${API}api/auth/status" 2>/dev/null; }
token_hdr() { printf 'X-Launcher-Token: %s' "$(cat "$PROJECT/data/.launcher_token" 2>/dev/null)"; }

# Stops a running server cleanly. Waits for a running sync to finish (up to 3 minutes) rather than cut it off.
# Open orders and recurring buys are fine: the server is started again a few seconds later.
STOPPED=0
stop_server() {
  up || return 0
  local info i
  for i in $(seq 1 90); do
    info=$(curl -fsS --max-time 2 -H "$(token_hdr)" "${API}api/server" 2>/dev/null || true)
    case "$info" in *'"kind":"sync"'*) ;; *) break ;; esac
    [ "$i" = 1 ] && note "A sync is running. Waiting for it to finish (up to 3 minutes)..."
    sleep 2
  done
  curl -fsS -o /dev/null --max-time 3 -H 'Content-Type: application/json' -H 'X-Requested-With: coldbook' \
       -H "$(token_hdr)" -d '{"force":true}' "${API}api/server/stop" 2>/dev/null || true
  for i in $(seq 1 40); do up || break; sleep 0.25; done
  if up; then warn "The running server didn't stop. It will pick up the new code the next time you open the app."
  else STOPPED=1; ok "Stopped the running server (it starts again at the end)"; fi
}

# Where an earlier install lives, from the app icon it built (empty if none).
existing_install() {
  local app p n
  local names=("$APP_NAME"); IFS='|' read -r -a old <<<"${OLD_APP_NAMES:-}"; names+=("${old[@]}")
  local apps=()
  for n in "${names[@]}"; do [ -n "$n" ] && apps+=("/Applications/$n.app" "$HOME/Applications/$n.app"); done
  for app in "${apps[@]}"; do
    [ -d "$app" ] || continue
    if [ -f "$app/Contents/Resources/project-path" ]; then
      p=$(cat "$app/Contents/Resources/project-path")
    else  # icons built before this installer: PROJECT=... line written with printf %q
      p=$( { sed -n 's/^PROJECT=//p' "$app/Contents/MacOS/launcher" 2>/dev/null || true; } | head -1)
      p="${p//\\/}"; p="${p#\'}"; p="${p%\'}"
    fi
    if [ -n "$p" ] && [ -f "$p/pyproject.toml" ]; then printf '%s' "$(cd "$p" && pwd -P)"; return; fi
  done
  for n in "${names[@]}"; do
    if [ -n "$n" ] && [ -f "$HOME/$n/pyproject.toml" ]; then printf '%s' "$(cd "$HOME/$n" && pwd -P)"; return; fi
  done
}

# Removes what earlier names of the app left behind: app icons and login agents. Sets HAD_OLD_AGENT=1 if a
# login agent was on, so autostart carries over under the new name.
HAD_OLD_AGENT=0
cleanup_old_names() {
  local n l app
  IFS='|' read -r -a names <<<"${OLD_APP_NAMES:-}"
  IFS='|' read -r -a labels <<<"${OLD_LAUNCHD_LABELS:-}"
  for l in "${labels[@]}"; do
    [ -n "$l" ] || continue
    if launchctl print "gui/$(id -u)/$l" >/dev/null 2>&1 || [ -f "$HOME/Library/LaunchAgents/$l.plist" ]; then
      HAD_OLD_AGENT=1
      launchctl bootout "gui/$(id -u)/$l" 2>/dev/null || true
      rm -f "$HOME/Library/LaunchAgents/$l.plist"
      ok "Removed the old login item ($l)"
    fi
  done
  for n in "${names[@]}"; do
    [ -n "$n" ] || continue
    for app in "/Applications/$n.app" "$HOME/Applications/$n.app"; do
      if [ -d "$app" ]; then
        if rm -rf "$app"; then ok "Removed the old app icon: $app"; else warn "Couldn't remove $app. Drag it to the Trash."; fi
        OLD_ICON_REMOVED="$n"
      fi
    done
  done
}

# ---- uninstall -----------------------------------------------------------------------------------
if [ "$UNINSTALL" = 1 ]; then
  step "Removing $APP_NAME from this Mac (this folder and your data stay)"
  stop_server
  cleanup_old_names
  if launchctl print "$AGENT" >/dev/null 2>&1; then launchctl bootout "$AGENT" 2>/dev/null || true; fi
  [ -f "$PLIST" ] && rm -f "$PLIST" && ok "Removed the login item"
  for app in "/Applications/$APP_BUNDLE" "$HOME/Applications/$APP_BUNDLE"; do
    [ -d "$app" ] && rm -rf "$app" && ok "Removed $app"
  done
  note "If it's still in your Dock, drag it off. Your data is still in $PROJECT/data."
  note "To remove everything: first use Settings → Sync and data → Reset database (tick \"remove keys\"),"
  note "then delete this folder."
  exit 0
fi

printf '%s%s installer%s  %s(%s)%s\n' "$B" "$APP_NAME" "$N" "$D" "$PROJECT" "$N"

# ---- 1. checks -----------------------------------------------------------------------------------
step "Checking this Mac"
[ "$(uname -s)" = Darwin ] || die "This installer is for macOS." \
  "On Windows, double-click \"Install $APP_NAME.cmd\" instead. On Linux, run: uv sync && scripts/run.sh"
MACOS=$(sw_vers -productVersion); MAJOR=${MACOS%%.*}
[ "$MAJOR" -ge 11 ] 2>/dev/null || die "macOS $MACOS is too old. $APP_NAME needs macOS 11 (Big Sur) or later."
ok "macOS $MACOS"
mkdir -p "$PROJECT/data" 2>/dev/null && [ -w "$PROJECT/data" ] || die "Can't write to $PROJECT." \
  "Move the $APP_NAME folder into your home folder (not a disk image or read-only drive) and run this again."
command -v curl >/dev/null || die "curl is missing, which ships with macOS. Something is unusual about this Mac."

# ---- 2. where the app lives (update an earlier install, or move out of Downloads) ------------------
if [ "$FROM_UPDATE" = 0 ]; then
  OLD="$(existing_install)"
  if [ -n "$OLD" ] && [ "$OLD" != "$PROJECT" ]; then
    step "Updating your existing copy"
    note "$APP_NAME is already installed in: $OLD"
    note "Yes copies this version into that folder. No sets this folder up as a second, separate copy"
    note "with an empty database, and the app icon then opens this new copy instead."
    if ask "Update that copy with this version? Its data, keys and login are kept." Y; then
      # Copy everything except data/, the Python environment and settings. Nothing in the old copy is deleted.
      rsync -a --exclude '/data/' --exclude '/.venv/' --exclude '/.env' --exclude '.DS_Store' "$PROJECT/" "$OLD/"
      xattr -dr com.apple.quarantine "$OLD" 2>/dev/null || true
      ok "Copied the new version into $OLD"
      note "You can delete this downloaded folder afterwards: $PROJECT"
      exec /bin/bash "$OLD/scripts/install.sh" --from-update "$@"
    fi
    warn "Installing this folder as a second copy with an empty database. Your data stays in $OLD."
    note "To go back, run the installer in $OLD."
  else
    case "$PROJECT/" in
      "$HOME/Downloads/"*|"$HOME/Desktop/"*|"$HOME/Documents/"*|"$HOME/Library/Mobile Documents/"*|/Volumes/*|/private/var/folders/*)
        step "Choosing where the app lives"
        note "The folder is in $(dirname "$PROJECT"). The app icon will point to this folder, and the database"
        note "doesn't like iCloud syncing Desktop or Documents while it's open."
        DEST="$HOME/$APP_NAME"
        if [ -e "$DEST" ]; then
          warn "$DEST already exists, so the app stays where it is. Move it yourself later if you like."
        elif ask "Move it to $DEST (recommended)?" Y; then
          mv "$PROJECT" "$DEST" || die "Couldn't move the folder." "Move it yourself, then run the installer again."
          ok "Moved to $DEST"
          exec /bin/bash "$DEST/scripts/install.sh" --from-update "$@"
        fi ;;
    esac
  fi
fi

# ---- 3. downloaded-file flag ---------------------------------------------------------------------
step "Clearing the \"downloaded from the internet\" flag"
xattr -dr com.apple.quarantine "$PROJECT" 2>/dev/null || true
chmod +x "$PROJECT"/scripts/*.sh "$PROJECT"/*.command 2>/dev/null || true
ok "macOS won't block the app's own scripts"

# ---- 4. uv and Python ----------------------------------------------------------------------------
step "Python and the app's libraries"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v uv >/dev/null; then
  note "Installing uv, the tool that installs the right Python for the app (into ~/.local/bin, no password)."
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 || die "Couldn't download uv." \
    "Check the internet connection and run the installer again." \
    "Or install it yourself: brew install uv"
  export PATH="$HOME/.local/bin:$PATH"
  command -v uv >/dev/null || die "uv was installed but can't be found. Close this window and run the installer again."
fi
ok "uv $(uv --version 2>/dev/null | awk '{print $2}')"
stop_server
# A folder that was moved or renamed keeps a Python environment with the old path baked in: start it fresh.
if [ -f "$PROJECT/.venv/bin/activate" ] && ! grep -qF "$PROJECT/.venv" "$PROJECT/.venv/bin/activate"; then
  rm -rf "$PROJECT/.venv" && ok "The folder moved since the last install: rebuilding the Python environment"
fi
# A Python environment on another Python version than .python-version asks for is rebuilt too.
WANT_PY=$(tr -d ' \r\n' < "$PROJECT/.python-version" 2>/dev/null || true)
HAVE_PY=$( { sed -n 's/^version_info *= *\([0-9]*\.[0-9]*\).*/\1/p' "$PROJECT/.venv/pyvenv.cfg" 2>/dev/null || true; } | head -1)
if [ -n "$WANT_PY" ] && [ -n "$HAVE_PY" ] && [ "$WANT_PY" != "$HAVE_PY" ]; then
  rm -rf "$PROJECT/.venv" && ok "Switching the app to Python $WANT_PY (was $HAVE_PY)"
fi
note "Setting up Python and the libraries (the first time downloads about 60 MB)..."
# The Python version comes from .python-version, and only uv's own copies are used: a Homebrew or system
# Python can be upgraded or removed under the app.
export UV_PYTHON_PREFERENCE=only-managed
uv sync --project "$PROJECT" --quiet || die "Setting up the libraries failed (the messages above say why)." \
  "Check the internet connection and run the installer again."
ok "Python $(uv run --project "$PROJECT" python -c 'import platform; print(platform.python_version())' 2>/dev/null) and libraries ready"
# Build Python's compiled cache now, so the first start after an install or update is quick (never fatal).
"$PROJECT/.venv/bin/python" -m compileall -q -j 0 "$PROJECT/app" >/dev/null 2>&1 || true

# ---- 5. earlier names ----------------------------------------------------------------------------
OLD_ICON_REMOVED=""
if [ -n "${OLD_APP_NAMES:-}${OLD_LAUNCHD_LABELS:-}" ]; then
  step "Cleaning up the earlier version's name"
  cleanup_old_names
  [ "$HAD_OLD_AGENT" = 1 ] || [ -n "$OLD_ICON_REMOVED" ] || ok "Nothing to clean up"
fi

# ---- 5. app icon ---------------------------------------------------------------------------------
step "App icon"
if [ -w /Applications ]; then OUT=/Applications; else OUT="$HOME/Applications"; fi
OTHER=$([ "$OUT" = /Applications ] && echo "$HOME/Applications" || echo /Applications)
"$PROJECT/scripts/make_app.sh" "$OUT" >/dev/null
APP="$OUT/$APP_BUNDLE"
[ -w "$OTHER" ] && [ -d "$OTHER/$APP_BUNDLE" ] && rm -rf "$OTHER/$APP_BUNDLE" 2>/dev/null || true   # one icon only
xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" 2>/dev/null || true
ok "$APP_NAME is in $OUT"
APP_URL="file://$(printf '%s/' "$APP" | sed 's/ /%20/g')"
if defaults read com.apple.dock persistent-apps 2>/dev/null | grep -F "$(printf '%s' "$APP_BUNDLE" | sed 's/ /%20/g')" >/dev/null; then
  ok "Already in the Dock"
elif ask "Add it to the Dock? (the Dock restarts for a second)" Y; then
  defaults write com.apple.dock persistent-apps -array-add \
    "<dict><key>tile-data</key><dict><key>file-data</key><dict><key>_CFURLString</key><string>$APP_URL</string><key>_CFURLStringType</key><integer>15</integer></dict></dict></dict>"
  killall Dock 2>/dev/null || true
  ok "Added to the Dock"
fi

# ---- 6. start at log in --------------------------------------------------------------------------
step "Start at log in"
HAD_AGENT=0; { [ -f "$PLIST" ] || [ "$HAD_OLD_AGENT" = 1 ]; } && HAD_AGENT=1
if [ -z "$AUTOSTART" ]; then
  if [ "$HAD_AGENT" = 1 ]; then AUTOSTART=yes
  else
    note "Runs the server in the background from log in, so recurring buys and syncs happen on time"
    note "even before you open the app. It only listens on this Mac."
    if ask "Start $APP_NAME when you log in?" N; then AUTOSTART=yes; else AUTOSTART=no; fi
  fi
fi
if [ "$AUTOSTART" = yes ]; then
  if "$PROJECT/scripts/install_launchd.sh" >/dev/null; then
    ok "Starts at log in (turn off: run this installer with --no-autostart)"
  else
    warn "Couldn't set up start at log in this time. The app icon still starts it. Run the installer again later to retry."
  fi
else
  if [ "$HAD_AGENT" = 1 ]; then
    launchctl bootout "$AGENT" 2>/dev/null || true; rm -f "$PLIST"; ok "Removed the login item"
  else ok "Not starting at log in (the app icon starts it when you open it)"; fi
fi

# ---- 7. phone access (optional) ------------------------------------------------------------------
step "Phone access"
PHONE_ON=$( { (cd "$PROJECT" && "$PROJECT/.venv/bin/python" -m app.services.remote_access status 2>/dev/null) || true; } | grep -c '"enabled": true' || true)
if [ "$PHONE_ON" = 1 ] && [ "$PHONE" != yes ]; then
  ok "Already on (Settings → Plugins → Phone access)"
else
  if [ -z "$PHONE" ]; then
    note "Open $APP_NAME from your own iPhone or Android phone, wherever you are, through Tailscale"
    note "(free, private to your devices). $APP_NAME still runs only on this Mac. You can also do this later"
    note "in Settings → Plugins → Phone access."
    if ask "Also open $APP_NAME from your phone?" N; then PHONE=yes; else PHONE=no; fi
  fi
  if [ "$PHONE" = yes ]; then "$PROJECT/scripts/phone_setup.sh" || warn "Phone setup stopped. Finish it in Settings → Plugins → Phone access."
  else ok "Skipped (turn it on any time in Settings → Plugins → Phone access)"; fi
fi

# ---- 8. open -------------------------------------------------------------------------------------
FIRST_RUN=0; [ -f "$PROJECT/data/crypto.db" ] || FIRST_RUN=1
VERSION=$(sed -n 's/^version *= *"\(.*\)"/\1/p' "$PROJECT/pyproject.toml" | head -1)
step "Done: $APP_NAME $VERSION is installed."
if [ "$OPEN_APP" = 1 ]; then
  open "$APP"
  ok "Opening $APP_NAME..."
elif [ "$STOPPED" = 1 ] && ! up; then   # it was running before: start it again, without a window
  if launchctl print "$AGENT" >/dev/null 2>&1; then launchctl kickstart "$AGENT" >/dev/null 2>&1 || true
  else (cd "$PROJECT" && nohup scripts/run.sh >>"$PROJECT/data/server.log" 2>&1 &); fi
  ok "Started the server again"
fi
if [ "$FIRST_RUN" = 1 ]; then
  note "First time: create a password, then print or save the recovery code it shows you."
  note "Then open Settings (sliders icon) to add your accounts. GETTING_STARTED.md walks through it."
fi
[ -z "$OLD_ICON_REMOVED" ] || note "If the old $OLD_ICON_REMOVED icon is still in your Dock (it shows a question mark), drag it off."
note "To update later: unzip the new version and double-click its installer. Your data is kept."

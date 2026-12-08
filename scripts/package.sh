#!/usr/bin/env bash
# Builds a clean, shareable zip of the app with none of your data in it.
#   Usage: scripts/package.sh [output folder]   -> "dist/<APP_NAME>_<version>.build<N>.zip" (APP_NAME from scripts/app.conf) by default
# The version comes from pyproject.toml and the build number from the newest entry in app/release_notes.py.
#
# Only an allow-list of app files goes in: app code, scripts, pyproject.toml, uv.lock, the guides.
# Never included: data/ (database, backups, logs), .env, .venv, caches, tests, _to_delete/, built .app bundles.
# Keychain keys are never in files, so they can't travel with the zip.
#
# After building, the zip is checked and the build FAILS if it contains a database or log file, a secret
# (.env, PEM key, xpub/zpub, Coinbase key name), your name, or any address, account id or label that is in
# your own database. Matches are reported masked, never printed in full.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
VERSION=$(sed -n 's/^version *= *"\(.*\)"/\1/p' pyproject.toml | head -1)
. scripts/app.conf
NAME="$APP_NAME"
OUTDIR="${1:-$ROOT/dist}"
mkdir -p "$OUTDIR" && OUTDIR="$(cd "$OUTDIR" && pwd)"   # absolute: zip runs from a temp folder
# Build number and version of the newest release notes entry (the first in RELEASES).
BUILD=$(sed -n 's/^ *"build": *\([0-9][0-9]*\).*/\1/p' app/release_notes.py | head -1)
NOTES_VERSION=$(sed -n 's/^ *"version": *"\([^"]*\)".*/\1/p' app/release_notes.py | head -1)
if [ -z "$VERSION" ] || [ -z "$BUILD" ]; then
  echo "Couldn't read the version (pyproject.toml) or build number (app/release_notes.py)." >&2; exit 1
fi
if [ "$NOTES_VERSION" != "$VERSION" ]; then
  echo "pyproject.toml says $VERSION but the newest release notes entry is $NOTES_VERSION." >&2
  echo "Add a RELEASES entry for $VERSION in app/release_notes.py (or fix the version) first." >&2; exit 1
fi
ZIP="$OUTDIR/${NAME}_${VERSION}.build${BUILD}.zip"

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
PKG="$WORK/$NAME"
mkdir -p "$PKG/data" "$OUTDIR"

# 1) Copy the allow-list --------------------------------------------------------------------------
INCLUDE=(app scripts deploy pyproject.toml uv.lock .python-version README.md GETTING_STARTED.md .env.example .gitignore
         "Install $APP_NAME.command" "Install $APP_NAME.cmd")
# Included when present (the open-source files).
for p in LICENSE DISCLAIMER.md SECURITY.md CONTRIBUTING.md; do [ -e "$p" ] && INCLUDE+=("$p"); done
for p in "${INCLUDE[@]}"; do
  [ -e "$p" ] || { echo "missing: $p" >&2; exit 1; }
  # tar honours the excludes and keeps file modes (scripts stay executable)
  tar -cf - --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' --exclude='*.app' \
      --exclude='*.db' --exclude='*.db-*' --exclude='*.sqlite*' --exclude='*.log' --exclude='.env' \
      --exclude='scripts/package.sh' "$p" | tar -xf - -C "$PKG"
done
# The made-up sample data for demo mode (app/demo.py) is the one database that ships; it's checked below.
SAMPLE="app/sample/demo.db"
[ -f "$SAMPLE" ] && { mkdir -p "$PKG/app/sample"; cp "$SAMPLE" "$PKG/$SAMPLE"; }
: > "$PKG/data/.gitkeep"
chmod +x "$PKG"/scripts/*.sh "$PKG"/*.command

# 2) Privacy check ---------------------------------------------------------------------------------
fail=0
problem() { echo "  ✗ $1" >&2; fail=1; }
mask() { local s="$1"; printf '%s…(%d chars)' "${s:0:4}" "${#s}"; }

# Files that must never ship
bad_files=$(cd "$PKG" && find . \( -name '*.db' -o -name '*.db-*' -o -name '*.sqlite*' -o -name '*.log' \
            -o -name '.env' -o -name '*.pem' -o -name '*.key' -o -name '*.app' -o -path './data/backups*' \
            -o -path './.venv*' -o -path './_to_delete*' -o -name 'auth.json*' -o -name '.launcher_token' \) \
            ! -path "./$SAMPLE" -print)
[ -z "$bad_files" ] || problem "personal or secret files: $(echo $bad_files)"

# Secret-shaped text (text files only)
TEXT_FILES=$(cd "$PKG" && find . -type f \( -name '*.py' -o -name '*.js' -o -name '*.html' -o -name '*.css' \
             -o -name '*.json' -o -name '*.md' -o -name '*.sh' -o -name '*.ps1' -o -name '*.cmd' -o -name '*.command' -o -name '*.conf' -o -name '*.toml' -o -name '*.plist' \
             -o -name '*.example' -o -name '*.txt' -o -name '*.lock' -o -name '*.svg' -o -name '.gitignore' \
             -o -name 'LICENSE' \))
scan() {  # scan <label> <grep -E pattern>
  local hits
  hits=$(cd "$PKG" && echo "$TEXT_FILES" | xargs grep -EIo "$2" 2>/dev/null | sort -u || true)
  [ -z "$hits" ] && return 0
  while IFS= read -r h; do problem "$1 in ${h%%:*}: $(mask "${h#*:}")"; done <<<"$hits"
}
scan "extended public key" '\b[xyzXYZt]pub[1-9A-HJ-NP-Za-km-z]{100,}'
scan "Litecoin key"        '\b(Ltub|Mtub)[1-9A-HJ-NP-Za-km-z]{100,}'
scan "private key"         'BEGIN (EC |RSA |OPENSSH )?PRIVATE KEY-----[A-Za-z0-9+/=]'
scan "Coinbase key name"   'organizations/[0-9a-f-]{36}/apiKeys/[0-9a-f-]{36}'
scan "Ledger account id"   'js:2:[a-z]+:[A-Za-z0-9]{20,}'
scan "home folder path"    '/Users/[a-z]+'
# The shipped sample database is binary: search its raw bytes for the same kinds of text.
scan_sample() {  # scan_sample <label> <grep option> <pattern or -f file>
  [ -f "$PKG/$SAMPLE" ] || return 0
  local hits
  hits=$(grep -ao $2 "$3" "$PKG/$SAMPLE" 2>/dev/null | sort -u || true)
  [ -z "$hits" ] && return 0
  while IFS= read -r h; do problem "$1 in $SAMPLE: $(mask "$h")"; done <<<"$hits"
}
scan_sample "extended public key" -E '[xyzXYZt]pub[1-9A-HJ-NP-Za-km-z]{100,}|(Ltub|Mtub)[1-9A-HJ-NP-Za-km-z]{100,}'
scan_sample "private key" -E 'PRIVATE KEY|[xyz]prv[1-9A-HJ-NP-Za-km-z]{100,}'
scan_sample "home folder path" -E '/Users/[a-z]+'
# Your own words that must never ship (your name, business, street...), one per line, in a local file that is
# never packaged or committed (data/ is ignored). Matched case-insensitively. Skipped if the file is missing.
# LICENSE is exempt: its copyright line names the author on purpose.
WORDS="$ROOT/data/privacy_words.txt"
if [ -s "$WORDS" ]; then
  grep -Ev '^\s*(#|$)' "$WORDS" > "$WORK/words.txt" || true
  if [ -s "$WORK/words.txt" ]; then
    hits=$(cd "$PKG" && echo "$TEXT_FILES" | grep -vx './LICENSE' | xargs grep -FIoi -f "$WORK/words.txt" 2>/dev/null | sort -u || true)
    if [ -n "$hits" ]; then
      while IFS= read -r h; do problem "private word in ${h%%:*}: $(mask "${h#*:}")"; done <<<"$hits"
    fi
    scan_sample "private word" -Fi "-f$WORK/words.txt"
  fi
  echo "Checked the package against $(wc -l < "$WORK/words.txt" | tr -d ' ') word(s) from data/privacy_words.txt."
else
  echo "No data/privacy_words.txt; skipped the private-words check (add your name, business, etc. one per line)."
fi

# Anything from your own database: addresses, account ids, labels, names of accounts and properties.
DB="$ROOT/data/crypto.db"
# Labels the app itself writes into the database (not personal); they also appear in the code.
APP_CONSTANTS=("Coinbase (2nd login)" "Coinbase Pro" "Outside wallets")
if [ -f "$DB" ] && ! command -v sqlite3 >/dev/null; then
  echo "sqlite3 is needed for the privacy check (it ships with macOS)." >&2; exit 1
fi
if [ -f "$DB" ]; then
  NEEDLES="$WORK/needles.txt"
  tables=$(sqlite3 -readonly "$DB" "SELECT name FROM sqlite_master WHERE type='table'")
  for t in $tables; do
    for c in $(sqlite3 -readonly "$DB" "SELECT name FROM pragma_table_info('$t') WHERE type LIKE '%CHAR%' OR type LIKE '%TEXT%' OR type=''"); do
      # Long values with a digit (addresses, hashes, ids) and every name/label/address field.
      case "$c" in
        *name*|*label*|*address*|*institution*|*subject*) min=5 ;;
        *) min=14 ;;
      esac
      sqlite3 -readonly "$DB" "SELECT DISTINCT \"$c\" FROM \"$t\" WHERE length(\"$c\") >= $min
                               AND (\"$c\" GLOB '*[0-9]*' OR $min = 5)" 2>/dev/null || true
    done
  done | grep -Ev '^\s*$|^[0-9.:T +-]+$' \
       | grep -E '[0-9]|^.*[^ ] [^ ].{6,}$' | grep -vxF -f <(printf '%s\n' "${APP_CONSTANTS[@]}") \
       | sort -u > "$NEEDLES"
  # Kept: values with a digit (addresses, ids, street addresses) and multi-word values of 10+ characters
  # (labels, account names). Single generic words like "Coinbase" are skipped: they're in the code anyway.
  n=$(wc -l < "$NEEDLES" | tr -d ' ')
  if [ "$n" -gt 0 ]; then
    hits=$(cd "$PKG" && echo "$TEXT_FILES" | xargs grep -FIo -f "$NEEDLES" 2>/dev/null | sort -u || true)
    if [ -n "$hits" ]; then
      while IFS= read -r h; do problem "value from your database in ${h%%:*}: $(mask "${h#*:}")"; done <<<"$hits"
    fi
    scan_sample "value from your database" -F "-f$NEEDLES"
  fi
  echo "Checked the package against $n value(s) from your database."
else
  echo "No local database found; skipped the database comparison."
fi

if [ "$fail" -ne 0 ]; then
  echo "Package NOT built: fix the items above first (or add a generic exclusion in this script)." >&2
  exit 1
fi

# 3) Zip ------------------------------------------------------------------------------------------
rm -f "$ZIP"
(cd "$WORK" && zip -qrX "$ZIP" "$NAME")
echo "Built: $ZIP ($(du -h "$ZIP" | cut -f1 | tr -d ' '), $(cd "$PKG" && find . -type f | wc -l | tr -d ' ') files)"
echo "Privacy check passed: no database, logs, keys, or values from your database inside."

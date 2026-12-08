#!/bin/bash
# Double-click to install or update the app. Safe to run again: your data, keys and login are kept.
# macOS blocks it the first time because it was downloaded. See GETTING_STARTED.md, or open Terminal,
# type "bash " (with a space), drag this file into the window and press Return.
cd "$(dirname "$0")" || exit 1
/bin/bash scripts/install.sh "$@"
status=$?
echo
[ -t 0 ] && read -r -p "Press Return to close this window. " _
exit $status

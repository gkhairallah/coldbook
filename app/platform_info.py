"""Words that depend on the operating system the server runs on (macOS, Windows, or other).

Templates get them as the Jinja global `P` (e.g. {{ P.keystore }}); Python messages import them directly.
Keep every value plain text: templates insert it as is.
"""
from __future__ import annotations

import sys

IS_MAC = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
OS = "mac" if IS_MAC else "windows" if IS_WINDOWS else "linux"

_WORDS = {
    "mac": {
        "keystore": "macOS Keychain",        # where keys are saved
        "keystore_short": "Keychain",
        "your_keystore": "your Mac's Keychain",
        "machine": "Mac",
        "this_machine": "this Mac",
        "unlock": "Touch ID",                # what a passkey unlock looks like here
        "passkey_store": "your iCloud Keychain",
        "launcher": "the Dock icon",
        "launcher_cap": "The Dock icon",
        "os_account": "Mac account",
        "launcher_long": "the Coldbook app in your Dock",
        "launcher_click": "Click Coldbook in your Dock",
        "shell": "Terminal",
        "reset_cmd": "scripts/reset_login.sh",
        "launcher_cmd": "scripts/make_app.sh",
        "match_system": "Match macOS",
        "sleep_how": "Closing the lid or putting the Mac to sleep",
        "copilot_missing": "The Copilot Mac app's data wasn't found. Install Copilot from the App Store and sign in, then come back here.",
        "copilot": True,
    },
    "windows": {
        "keystore": "Windows Credential Manager",
        "keystore_short": "Credential Manager",
        "your_keystore": "Windows Credential Manager",
        "machine": "PC",
        "this_machine": "this PC",
        "unlock": "Windows Hello",
        "passkey_store": "Windows Hello on this PC",
        "launcher": "the Start menu shortcut",
        "launcher_cap": "The Start menu shortcut",
        "os_account": "Windows account",
        "launcher_long": "the Coldbook shortcut in your Start menu",
        "launcher_click": "Open Coldbook from the Start menu",
        "shell": "PowerShell",
        "reset_cmd": "scripts\\reset_login.cmd",
        "launcher_cmd": "scripts\\make_shortcut.cmd",
        "match_system": "Match Windows",
        "sleep_how": "Closing the lid or putting the PC to sleep",
        "copilot_missing": "Copilot Money has no Windows app, so its balances can't be read on this PC.",
        "copilot": False,
    },
    "linux": {
        "keystore": "system keyring",
        "keystore_short": "keyring",
        "your_keystore": "your system keyring",
        "machine": "computer",
        "this_machine": "this computer",
        "unlock": "your device's passkey prompt",
        "passkey_store": "your passkey provider",
        "launcher": "the start script",
        "launcher_cap": "The start script",
        "os_account": "user account",
        "launcher_long": "scripts/run.sh",
        "launcher_click": "Run scripts/run.sh",
        "shell": "a terminal",
        "reset_cmd": "scripts/reset_login.sh",
        "launcher_cmd": "scripts/run.sh",
        "match_system": "Match system",
        "sleep_how": "Putting the computer to sleep",
        "copilot_missing": "Copilot Money's data wasn't found on this computer.",
        "copilot": True,  # no Copilot app here either, but this keeps the data-folder check (and tests) working
    },
}

P: dict = {"os": OS, **_WORDS[OS]}

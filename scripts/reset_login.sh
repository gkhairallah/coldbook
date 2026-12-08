#!/usr/bin/env bash
# Forgot the app's password AND lost the recovery code? This clears the login only:
# password, recovery code and passkeys. Your data and Keychain keys are kept.
# Then open the app and it asks you to create a new password.
# It works only from your Mac account, which can already read the app's files, so it adds no back door.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
exec uv run python -m app.services.auth reset-login

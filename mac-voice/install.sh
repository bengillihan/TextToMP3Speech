#!/bin/bash
# Installs the voice service as a LaunchAgent in YOUR user account (starts at sign-in,
# restarts if it stops). Nothing personal is stored in this repo: paths are filled in here.
set -euo pipefail
PROJECT="$(cd "$(dirname "$0")" && pwd)"
UV="$(command -v uv)" || { echo "uv not found"; exit 1; }
LOGS="$HOME/Library/Logs/mac-voice"
PLIST="$HOME/Library/LaunchAgents/local.mac-voice.plist"
security find-generic-password -s mac-voice-key >/dev/null 2>&1 || {
  echo "No key in the Keychain yet. Run once (the key is never shown):"
  echo "  security add-generic-password -U -a \"\$USER\" -s mac-voice-key -w \"\$(openssl rand -hex 32)\""
  exit 1; }
mkdir -p "$LOGS" "$HOME/Library/LaunchAgents"
sed -e "s|@UV@|$UV|g" -e "s|@PROJECT@|$PROJECT|g" -e "s|@LOGS@|$LOGS|g" "$PROJECT/launchd/mac-voice.plist.template" > "$PLIST"
plutil -lint "$PLIST"
launchctl bootout "gui/$(id -u)/local.mac-voice" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed. Check: curl -s http://127.0.0.1:8770/health   (logs: $LOGS/mac-voice.log)"

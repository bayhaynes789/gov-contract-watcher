#!/bin/bash
# Runs the watcher every 15 minutes on this Mac (while it's awake) using launchd.
# Undo with: launchctl unload ~/Library/LaunchAgents/com.govcontractwatcher.plist && rm ~/Library/LaunchAgents/com.govcontractwatcher.plist
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$(command -v python3)"
PLIST="$HOME/Library/LaunchAgents/com.govcontractwatcher.plist"
mkdir -p "$DIR/logs" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.govcontractwatcher</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$DIR/watch.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>StartInterval</key><integer>900</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$DIR/logs/watch.log</string>
  <key>StandardErrorPath</key><string>$DIR/logs/watch.log</string>
</dict></plist>
PLIST
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "Scheduled every 15 minutes. Log: $DIR/logs/watch.log"

#!/bin/sh
# Install (or reinstall) the daily WorldPulse LaunchAgent for the current user.
#   ops/install.sh [HH:MM]      default 06:30 local time
#   ops/install.sh --uninstall
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL=com.worldpulse.daily
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$DEST"
  echo "removed $LABEL"
  exit 0
fi

TIME="${1:-06:30}"
HOUR=$(echo "$TIME" | cut -d: -f1 | sed 's/^0//'); HOUR=${HOUR:-0}
MINUTE=$(echo "$TIME" | cut -d: -f2 | sed 's/^0//'); MINUTE=${MINUTE:-0}
CLAUDE_BIN="$(command -v claude || echo "$HOME/.local/bin/claude")"
[ -x "$CLAUDE_BIN" ] || { echo "claude CLI not found" >&2; exit 1; }
[ -x "$ROOT/.venv/bin/wp" ] || { echo "$ROOT/.venv/bin/wp not found; pip install -e . first" >&2; exit 1; }

mkdir -p "$ROOT/data/logs" "$HOME/Library/LaunchAgents"
sed -e "s#__ROOT__#$ROOT#g" -e "s#__CLAUDE_BIN__#$CLAUDE_BIN#g" -e "s#__CLAUDE_DIR__#$(dirname "$CLAUDE_BIN")#g" \
    -e "s#__HOME__#$HOME#g" -e "s#__HOUR__#$HOUR#g" -e "s#__MINUTE__#$MINUTE#g" \
    "$ROOT/ops/$LABEL.plist.template" > "$DEST"
plutil -lint "$DEST" >/dev/null
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$DEST"
echo "installed $LABEL: daily at $HOUR:$(printf %02d "$MINUTE"); logs in $ROOT/data/logs/"
echo "run it once now with: launchctl kickstart $DOMAIN/$LABEL"

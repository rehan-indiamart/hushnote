#!/bin/bash
# Install (or remove) the HushNote call watcher as a systemd *user* service that starts at login.
#
#   scripts/install-service.sh              install, enable and start now
#   scripts/install-service.sh --no-start   install and enable; starts at next login
#   scripts/install-service.sh --remove     stop, disable and remove
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/hushnote-watch.service"

if [ "${1:-}" = "--remove" ]; then
    systemctl --user disable --now hushnote-watch.service 2>/dev/null || true
    rm -f "$UNIT"
    systemctl --user daemon-reload
    echo "Removed hushnote-watch.service"
    exit 0
fi

for dep in pactl notify-send; do
    command -v "$dep" >/dev/null || { echo "Missing dependency: $dep" >&2; exit 1; }
done
command -v wmctrl >/dev/null || echo "Note: wmctrl not found; browser calls (Meet) can't be recognised without it." >&2

mkdir -p "$UNIT_DIR"
sed "s|@HUSHNOTE@|$ROOT|g" "$ROOT/systemd/hushnote-watch.service" > "$UNIT"
systemctl --user daemon-reload
if [ "${1:-}" = "--no-start" ]; then
    systemctl --user enable hushnote-watch.service
    echo "Enabled; it will start at your next login (start now: systemctl --user start hushnote-watch)"
else
    systemctl --user enable --now hushnote-watch.service
fi
echo "Installed $UNIT"
echo "Status:  systemctl --user status hushnote-watch"
echo "Logs:    journalctl --user -u hushnote-watch -f"

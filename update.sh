#!/usr/bin/env bash
# Update to the latest version:  sudo /opt/watchdesk/update.sh
set -euo pipefail
APP=/opt/watchdesk
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
git -C "$APP" pull --ff-only
"$APP/venv/bin/pip" install -q -r "$APP/requirements.txt"
cp "$APP/deploy/"*.service "$APP/deploy/"*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl restart watchdesk
sleep 2
systemctl is-active --quiet watchdesk && echo "Updated and running." || { echo "Not running. journalctl -u watchdesk -n 50"; exit 1; }

#!/usr/bin/env bash
# Watch Desk core installer. Run as root on a fresh Ubuntu/Debian machine or LXC:
#   curl -fsSL https://raw.githubusercontent.com/corey-bello/watchdesk-core/main/install.sh | bash
# Safe to run again: it updates an existing install instead of replacing it.
set -euo pipefail

REPO="${WATCHDESK_REPO:-https://github.com/corey-bello/watchdesk-core.git}"
PORT="${WATCHDESK_PORT:-8044}"
APP=/opt/watchdesk
DATA=/var/lib/watchdesk

[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }

echo "==> Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv git sqlite3 curl ca-certificates tzdata >/dev/null

echo "==> Creating the watchdesk user and folders"
id watchdesk >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin watchdesk
mkdir -p "$DATA" /etc/watchdesk
chown watchdesk:watchdesk "$DATA"
chmod 750 "$DATA"

echo "==> Getting the code"
if [ -d "$APP/.git" ]; then
  git -C "$APP" pull --ff-only
else
  git clone --depth 1 "$REPO" "$APP"
fi

echo "==> Python packages"
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q -r "$APP/requirements.txt"

if [ ! -f /etc/watchdesk/watchdesk.env ]; then
  cat > /etc/watchdesk/watchdesk.env <<EOF
# Watch Desk settings. Restart after changing: systemctl restart watchdesk
WATCHDESK_DATA=$DATA
WATCHDESK_PORT=$PORT
EOF
fi

echo "==> Service and nightly backup"
cp "$APP/deploy/watchdesk.service" "$APP/deploy/watchdesk-backup.service" "$APP/deploy/watchdesk-backup.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q --now watchdesk-backup.timer
systemctl enable -q watchdesk
systemctl restart watchdesk

sleep 2
PORT_NOW=$(grep -E '^WATCHDESK_PORT=' /etc/watchdesk/watchdesk.env | cut -d= -f2)
if curl -fsS "http://127.0.0.1:${PORT_NOW}/api/health" >/dev/null 2>&1; then
  IP=$(hostname -I | awk '{print $1}')
  echo
  echo "Watch Desk is running: http://${IP}:${PORT_NOW}"
  echo "Open it in a browser to create the station and the admin login."
else
  echo "The service didn't answer. Check: journalctl -u watchdesk -n 50"
  exit 1
fi

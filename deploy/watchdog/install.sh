#!/usr/bin/env bash
# Server watchdog: Uptime Kuma + Healthchecks.io heartbeat. Run as root inside its own container.
#   curl -fsSL https://raw.githubusercontent.com/corey-bello/watchdesk-core/main/deploy/watchdog/install.sh | bash
set -euo pipefail
KUMA_VERSION=1.23.16
REPO_RAW=https://raw.githubusercontent.com/corey-bello/watchdesk-core/main/deploy/watchdog
export DEBIAN_FRONTEND=noninteractive
echo "== packages"
apt-get update -qq
apt-get install -y -qq nodejs npm git curl cron python3-venv iputils-ping >/dev/null
echo "== Uptime Kuma $KUMA_VERSION"
id kuma >/dev/null 2>&1 || useradd -r -d /opt/uptime-kuma -s /usr/sbin/nologin kuma
if [ ! -d /opt/uptime-kuma/.git ]; then
  rm -rf /opt/uptime-kuma
  git clone -q --depth 1 --branch "$KUMA_VERSION" https://github.com/louislam/uptime-kuma.git /opt/uptime-kuma
fi
cd /opt/uptime-kuma
npm ci --omit=dev --no-audit --no-fund --loglevel=error
npm run download-dist --silent
chown -R kuma:kuma /opt/uptime-kuma
cat > /etc/systemd/system/uptime-kuma.service <<EOF
[Unit]
Description=Uptime Kuma (server watchdog)
After=network-online.target
Wants=network-online.target

[Service]
User=kuma
WorkingDirectory=/opt/uptime-kuma
ExecStart=/usr/bin/node server/server.js --port=3001
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
echo "== Healthchecks.io heartbeat (every minute)"
mkdir -p /etc/watchdog && chmod 700 /etc/watchdog
cat > /usr/local/bin/hc-ping <<'EOF'
#!/usr/bin/env bash
# Tell Healthchecks.io we're alive. If pings stop, Healthchecks alerts you (email / its app).
#   hc_server_url    : the watchdog is running here, so the server, power and internet are up
#   hc_watchdesk_url : Watch Desk answers. It's also how Kuma's alerts reach phones, so it gets its own outside check.
ping_hc() { [ -s "/etc/watchdog/$1" ] && curl -fsS -m 10 --retry 3 -o /dev/null "$(head -1 /etc/watchdog/$1)" || true; }
systemctl is-active --quiet uptime-kuma && ping_hc hc_server_url
WD=$(cat /etc/watchdog/watchdesk_health 2>/dev/null || echo http://192.168.1.132:8044/api/health)
curl -fsS -m 5 -o /dev/null "$WD" && ping_hc hc_watchdesk_url
exit 0
EOF
chmod 755 /usr/local/bin/hc-ping
echo '* * * * * root /usr/local/bin/hc-ping' > /etc/cron.d/hc-ping
echo "== monitor setup tool"
python3 -m venv /opt/kuma-setup
/opt/kuma-setup/bin/pip install -q "uptime-kuma-api==1.2.1"
curl -fsSL "$REPO_RAW/setup_monitors.py" -o /opt/kuma-setup/setup_monitors.py
[ -f /etc/watchdog/monitors.json ] || curl -fsSL "$REPO_RAW/monitors.hereford.json" -o /etc/watchdog/monitors.json
cat > /usr/local/bin/kuma-setup <<'EOF'
#!/usr/bin/env bash
exec /opt/kuma-setup/bin/python /opt/kuma-setup/setup_monitors.py "$@"
EOF
chmod 755 /usr/local/bin/kuma-setup
systemctl daemon-reload
systemctl enable --now uptime-kuma cron >/dev/null
sleep 5
systemctl is-active --quiet uptime-kuma && echo "== DONE: Uptime Kuma running on port 3001. Next: kuma-setup" || { echo "Uptime Kuma not running: journalctl -u uptime-kuma -n 50"; exit 1; }

#!/usr/bin/env bash
# Optional: publish Scout at https://$HOSTNAME through a free named Cloudflare Tunnel (outbound-only from the server,
# no open ports, TLS handled by Cloudflare). No Cloudflare Access: the app does its own auth (public read-only tier,
# admin tools behind RW_ADMIN_TOKEN). Any other HTTPS reverse proxy (Caddy, nginx) in front of 127.0.0.1:8787 works too.
# Prereq (once, interactive): `cloudflared tunnel login` and pick your zone -> ~/.cloudflared/cert.pem
# Usage: deploy/setup_tunnel.sh scout.example.com root@your-server   (or set RW_PUBLIC_URL / RW_SSH_HOST)
set -euo pipefail
DEFAULT_HOSTNAME=${RW_PUBLIC_URL:-}; DEFAULT_HOSTNAME=${DEFAULT_HOSTNAME#https://}; DEFAULT_HOSTNAME=${DEFAULT_HOSTNAME#http://}; DEFAULT_HOSTNAME=${DEFAULT_HOSTNAME%%/*}
HOSTNAME=${1:-$DEFAULT_HOSTNAME}
HOST=${2:-${RW_SSH_HOST:-}}
[ -n "$HOSTNAME" ] && [ -n "$HOST" ] || { echo "usage: $0 scout.example.com root@your-server"; exit 1; }
NAME=${RW_TUNNEL_NAME:-route-watch}
[ -f ~/.cloudflared/cert.pem ] || { echo "run: cloudflared tunnel login   (choose the zone that holds $HOSTNAME)"; exit 1; }
cloudflared tunnel list -o json | grep -q "\"name\":\"$NAME\"" || cloudflared tunnel create "$NAME"
ID=$(cloudflared tunnel list -o json | python3 -c "import sys,json; print([t['id'] for t in json.load(sys.stdin) if t['name']=='$NAME'][0])")
cloudflared tunnel route dns --overwrite-dns "$NAME" "$HOSTNAME"
scp -q ~/.cloudflared/"$ID".json "$HOST":/etc/cloudflared-"$ID".json 2>/dev/null || { ssh "$HOST" mkdir -p /etc/cloudflared; scp -q ~/.cloudflared/"$ID".json "$HOST":/etc/cloudflared/"$ID".json; }
ssh "$HOST" "bash -s" <<REMOTE
set -euo pipefail
mkdir -p /etc/cloudflared
[ -f /etc/cloudflared-$ID.json ] && mv /etc/cloudflared-$ID.json /etc/cloudflared/$ID.json
chmod 600 /etc/cloudflared/$ID.json
cat > /etc/cloudflared/config.yml <<CFG
tunnel: $ID
credentials-file: /etc/cloudflared/$ID.json
no-autoupdate: true
ingress:
  - hostname: $HOSTNAME
    service: http://127.0.0.1:8787
  - service: http_status:404
CFG
command -v cloudflared >/dev/null || { curl -sL -o /tmp/cf.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb && dpkg -i /tmp/cf.deb >/dev/null; }
systemctl list-unit-files cloudflared.service >/dev/null 2>&1 || cloudflared service install
mkdir -p /etc/systemd/system/cloudflared.service.d
printf '[Unit]\nStartLimitIntervalSec=0\n[Service]\nRestart=always\nRestartSec=5\n' > /etc/systemd/system/cloudflared.service.d/restart.conf
sed -i "s#^RW_PUBLIC_URL=.*#RW_PUBLIC_URL=https://$HOSTNAME#" /etc/route-watch.env
systemctl daemon-reload && systemctl enable -q --now cloudflared && systemctl restart cloudflared route-watch-server
sleep 6; systemctl is-active cloudflared
REMOTE
for i in $(seq 1 20); do curl -sf -m 5 "https://$HOSTNAME/health" && break; sleep 3; done; echo
echo "Tunnel up: https://$HOSTNAME/mcp  (connect clients: docs/CONNECT.md)"

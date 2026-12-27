#!/usr/bin/env bash
# Deploy/update Scout (route-watch units) to your server. Idempotent; safe to re-run.
# Usage: deploy/deploy.sh root@your-server   (or set RW_SSH_HOST). RW_PUBLIC_URL seeds the server env on first deploy.
# RW_SLACK_WEBHOOK (Slack incoming-webhook URL for ops alerts), when set locally, is written into /etc/route-watch.env.
set -euo pipefail
HOST=${1:-${RW_SSH_HOST:?pass the ssh host (root@your-server) as the first argument or set RW_SSH_HOST}}
PUBLIC_URL=${RW_PUBLIC_URL:-http://localhost:8787}
cd "$(dirname "$0")/.."
# secrets: the local environment wins, then the repo's .env (gitignored, never rsynced, never exported publicly)
envval() { [ -f .env ] && sed -n "s/^$1=//p" .env | tail -1 | tr -d '"'"'"'"' || true; }
SLACK_WEBHOOK=${RW_SLACK_WEBHOOK:-$(envval RW_SLACK_WEBHOOK)}
# Optional secrets: each one found is written (replaced) in /etc/route-watch.env; missing ones are left as they are.
# RW_ORIGIN_KEY = shared secret with the Cloudflare Worker (Worker secret ORIGIN_KEY); *511_KEY etc. = free 511
# developer keys (providers stay "needs_key" without them). Each is taken from the local environment, else from .env.
# Secrets travel over ssh stdin, never argv.
SECRET_VARS="RW_ORIGIN_KEY AZ511_KEY ID511_KEY NV511_KEY UT511_KEY NC511_KEY CT511_KEY AK511_KEY GA511_KEY WI511_KEY LA511_KEY OHGO_KEY VDOT_SMARTERROADS_KEY WSDOT_ACCESS_CODE"
EXTRA_ENV=""
for v in $SECRET_VARS; do
  val=${!v:-}
  [ -n "$val" ] || val=$(envval "$v")
  if [ -n "$val" ]; then
    case "$val" in *[!A-Za-z0-9._~:/+=-]*) echo "refusing $v: unexpected characters" >&2; exit 1;; esac
    EXTRA_ENV+="$v=$val"$'\n'
    echo "secret $v: found" >&2
  fi
done
cd "$(dirname "$0")/.."
ssh "$HOST" 'bash -s' < deploy/provision.sh
rsync -az --delete --exclude .git --exclude data --exclude .cache --exclude cameras --exclude radar --exclude reports \
  --exclude 'eval/results_*' --exclude __pycache__ --exclude archive --exclude .env --exclude '.env.*' --exclude .mcp.json \
  --exclude .ntfy_topic ./ "$HOST":/opt/route-watch/app/
# secrets go to a root-only file over stdin (not on any command line); the remote step merges and deletes it
printf '%s' "$EXTRA_ENV" | ssh "$HOST" 'umask 077; cat > /root/.rw-extra-env'
if [ -n "$SLACK_WEBHOOK" ]; then printf 'RW_SLACK_WEBHOOK=%s\n' "$SLACK_WEBHOOK" | ssh "$HOST" 'umask 077; cat >> /root/.rw-extra-env'; fi
ssh "$HOST" "PUBLIC_URL='$PUBLIC_URL' bash -s" <<'REMOTE'
set -euo pipefail
cd /opt/route-watch/app
chown -R routewatch: /opt/route-watch
chmod +x deploy/*.sh
if [ ! -f /etc/route-watch.env ]; then
  umask 077
  cat > /etc/route-watch.env <<ENV
RW_ADMIN_TOKEN=$(openssl rand -hex 24)
RW_TOKEN=$(openssl rand -hex 24)
RW_FRAME_SECRET=$(openssl rand -hex 32)
RW_DATA=/var/lib/route-watch
RW_PORT=8787
RW_PUBLIC_URL=$PUBLIC_URL
TZ=America/Los_Angeles
ENV
  chgrp routewatch /etc/route-watch.env && chmod 640 /etc/route-watch.env
fi
# secrets from stdin file: RW_SLACK_WEBHOOK (ops alerts), RW_ORIGIN_KEY, 511 keys (validated locally)
if [ -s /root/.rw-extra-env ]; then
  while IFS= read -r kv; do
    [ -n "$kv" ] || continue
    sed -i "/^${kv%%=*}=/d" /etc/route-watch.env && printf '%s\n' "$kv" >> /etc/route-watch.env
  done < /root/.rw-extra-env
fi
rm -f /root/.rw-extra-env
# warm dependency caches from the lockfiles (first start then needs no network resolve)
sudo -u routewatch -H uv sync -q --frozen --script service/collector.py
sudo -u routewatch -H uv sync -q --frozen --script service/server.py
install -m 644 deploy/*.service deploy/*.timer /etc/systemd/system/  # (cp kept the umask 077 above: 0600 units)
systemctl daemon-reload
systemctl enable -q --now route-watch-collector route-watch-server route-watch-health.timer route-watch-backup.timer route-watch-alerts.timer
systemctl restart route-watch-collector route-watch-server
# Caddy (if installed) fronts the server: keep it enabled and running across deploys
if systemctl list-unit-files caddy.service >/dev/null 2>&1; then systemctl enable -q --now caddy; fi
# unattended security updates with automatic reboot at 04:15 (services come back on boot)
cat > /etc/apt/apt.conf.d/52route-watch <<APT
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:15";
APT
sleep 8
systemctl --no-pager -l status route-watch-collector route-watch-server caddy 2>/dev/null | grep -E "Active:|Main PID" || true
curl -s -m 10 http://127.0.0.1:8787/health; echo
REMOTE

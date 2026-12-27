#!/usr/bin/env bash
# Runs every 2 min (timer). Self-heals: restarts the server if /health fails, the collector if its heartbeat is stale,
# and emergency-prunes frames if the data filesystem (where frames live) is nearly full.
set -u
log(){ logger -t route-watch-health "$*"; }
DATA=${RW_DATA:-/var/lib/route-watch}
GRACE_S=${RW_HEALTH_GRACE_S:-180}  # a unit that (re)started less than this long ago is still warming up: leave it alone

# seconds since a unit last entered 'active' (large if unknown)
up_s(){
  local t; t=$(systemctl show -p ActiveEnterTimestampMonotonic --value "$1" 2>/dev/null)
  [ -n "$t" ] && [ "$t" -gt 0 ] || { echo 999999; return; }
  echo $(( $(awk '{print int($1)}' /proc/uptime) - t / 1000000 ))
}

H=$(curl -s -m 10 http://127.0.0.1:8787/health || true)
if ! echo "$H" | grep -q '"ok":true'; then
  UP=$(up_s route-watch-server)
  if [ "$UP" -lt "$GRACE_S" ]; then
    log "server /health not ok yet, but it started ${UP}s ago (grace ${GRACE_S}s); waiting"
  else
    log "server /health failed ($H); restarting server"; systemctl restart route-watch-server
  fi
fi
AGE=$(echo "$H" | sed -n 's/.*"collector_heartbeat_age_s":\([0-9]*\).*/\1/p')
if [ -n "$AGE" ] && [ "$AGE" -gt 600 ] && [ "$(up_s route-watch-collector)" -ge 600 ]; then
  log "collector heartbeat ${AGE}s old; restarting collector"; systemctl restart route-watch-collector
fi
USE=$(df --output=pcent "$DATA" | tail -1 | tr -dc 0-9)
if [ -n "$USE" ] && [ "$USE" -ge 95 ]; then
  log "data filesystem ($DATA) ${USE}% - emergency prune of frame images older than 6h"
  find "$DATA/frames" -type f -mmin +360 -delete
fi
ROOT=$(df --output=pcent / | tail -1 | tr -dc 0-9)
if [ -n "$ROOT" ] && [ "$ROOT" -ge 95 ]; then
  log "root filesystem ${ROOT}% - vacuuming journal to 200M"
  journalctl --vacuum-size=200M >/dev/null 2>&1 || true
fi

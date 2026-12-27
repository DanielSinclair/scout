# Self-hosting Scout

Everything needed to run your own Scout instance from scratch. Secret **values** never appear in this repo; every
setting is listed in [`.env.example`](../.env.example). Internal names still say `route-watch` (units, paths, env file).

## 1. What runs where

| Piece | Value |
|---|---|
| Host | Any Ubuntu 24.04 box. Recommended: DigitalOcean 1 GB / 1 vCPU / 25 GB ($7/mo). 512 MB works for a few routes. |
| OS setup | `deploy/provision.sh`: 1 GB swapfile, ufw allowing only 22/tcp, unattended upgrades, the `routewatch` user, `uv` |
| Runtime | `uv` + Python 3.12; each service is a PEP 723 script (`uv run --script`) with a lockfile (`service/*.lock`) |
| Code | `/opt/route-watch/app` (rsync of this repo, see `deploy/deploy.sh`) |
| Data | `/var/lib/route-watch`: `route_watch.db` (SQLite, WAL), `frames/` (camera images), `backup/` (nightly, newest 3), `.cache/` (HTTP cache) |
| Config + secrets | `/etc/route-watch.env` (mode 640, root:routewatch), read by all units |
| Public URL | `RW_PUBLIC_URL`, served through Cloudflare Tunnel or any HTTPS reverse proxy to `127.0.0.1:8787` |

### systemd units (all in `deploy/`)
| Unit | What it does |
|---|---|
| `route-watch-collector.service` | `service/collector.py`: cameras, conditions, weather, hazards, ZIPs, trips, alerts. Watchdog plus `Restart=always`. |
| `route-watch-server.service` | `service/server.py`: remote MCP, dashboard and API on `127.0.0.1:8787` |
| `route-watch-health.timer` | Every 2 min, `deploy/route-watch-health.sh` restarts a dead or hung service |
| `route-watch-backup.timer` | 03:30 UTC nightly SQLite `.backup` into `/var/lib/route-watch/backup` |
| `cloudflared.service` | Optional named tunnel to `http://127.0.0.1:8787` |

## 2. Install, step by step

1. **Create the server** (Ubuntu 24.04, your SSH key).
2. **Deploy:** `RW_PUBLIC_URL=https://scout.example.com deploy/deploy.sh root@SERVER`. This provisions the box, rsyncs
   the code, writes `/etc/route-watch.env` on first run (random `RW_ADMIN_TOKEN`, `RW_TOKEN`, `RW_FRAME_SECRET`),
   installs the units, starts them and checks `/health`. Re-run it for every update.
3. **Settings:** edit `/etc/route-watch.env` on the server for anything optional (telemetry, state API keys); see
   `.env.example`. Then `systemctl restart route-watch-collector route-watch-server`.
4. **HTTPS:** either `deploy/setup_tunnel.sh scout.example.com root@SERVER` (needs `cloudflared tunnel login` on your
   laptop first; creates the tunnel and DNS record, installs `cloudflared` on the server) or put Caddy/nginx in front
   of `127.0.0.1:8787`. No Cloudflare Access is needed: the app does its own auth.
5. **Camera "offline" cards:** provisioning installs `tesseract-ocr` (apt) so the collector can read placeholder
   cards ("Temporarily Unavailable", "camera is offline", ...) locally, with no external API (`tools/camocr.py`). It is
   optional: without it (or with `RW_OCR=0`) detection falls back to known-card hashes and flat-frame heuristics. On a
   Mac for tests: `brew install tesseract`.
6. **Check:** `curl https://scout.example.com/health` returns `{"ok":true,...}`. Then connect a client
   ([CONNECT.md](CONNECT.md)) and call `machine_health` and `data_sources`.

Your admin token: `ssh root@SERVER grep RW_ADMIN_TOKEN /etc/route-watch.env`.

### Moving to a new server
Copy the newest `backup/rw-YYYYMMDD.db` to `/var/lib/route-watch/route_watch.db` on the new host (plus `frames/` if you
want old images), `chown -R routewatch: /var/lib/route-watch`, copy `/etc/route-watch.env`, and for a tunnel copy
`/etc/cloudflared/<TUNNEL_ID>.json` and `config.yml`. Clients don't change if the hostname stays the same.

## 3. Routes and regions
- Routes live in `config/routes.json`. There is no default route. Trip routes (no `kind`) are polled only on demand
  (someone asks about or views them, or an explicit watch) or while their region is in the active storm set
  (`config/regions.json`); `kind: corridor` routes also get a coarser standing watch. Admins can also use the MCP tools `upsert_route` / `delete_route`.
- State data providers live in `config/providers.json`. How to add a state or region: [PROVIDERS.md](PROVIDERS.md).

## 4. Day-to-day
- Deploy: `deploy/deploy.sh root@SERVER` (run the tests first; command in the README).
- Logs: `journalctl -u route-watch-collector -u route-watch-server -f`. Events and errors live in the `events` table,
  client calls in `client_log` (MCP `mcp_activity`, admin).
- Health: MCP `machine_health`, `data_sources`; dashboard at `/`.
- What changed: MCP `changelog` (from `docs/CHANGELOG.json`).
- Disk: collected data is kept; disk alerts fire at 70/80/90% and new camera images stop at 97% to protect the DB.
  Resize the disk or prune old frames when alerted.

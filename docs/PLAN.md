# Scout: architecture, robustness, costs

## What it is
Scout is an open-source winter road-conditions service for drivers. An always-on collector watches official road
status, weather, road sensors and traffic cameras along configured routes and passes; a remote **MCP** server
(Grok Bot, ChatGPT, Claude) and a small **dashboard** answer questions from that stored data. Routes, states and
cameras are config (`config/*.json`). The code still uses the internal name `route-watch` (systemd units, paths, env).

## Architecture (deployed)
```
 Grok Bot / ChatGPT / Claude ──MCP──┐
 Browser (dashboard) ───────────────┤  https://<RW_PUBLIC_URL>   (public instance: scout.danielsinclair.me)
                                    ▼
             Cloudflare Tunnel (optional, free; outbound only, no open web ports) or any HTTPS reverse proxy
                                    ▼
 DigitalOcean droplet (1 vCPU, 1 GB RAM + 1 GB swap, 25 GB disk, $7/mo)
   route-watch-server     uvicorn: /mcp, / dashboard, /api, /f signed frame URLs, /health
                          auth in the app: anonymous = read-only tools; admin = Bearer <RW_ADMIN_TOKEN>
   route-watch-collector  loop: cameras (watched only), chain controls/511/NWS alerts, Open-Meteo, sensors, machine metrics
   SQLite (WAL) /var/lib/route-watch/route_watch.db  +  frames/
   timers: health check every 2 min (self-healing), nightly DB backup, unattended upgrades + 04:15 reboot
```

### Data captured (SQLite)
| table | what |
|---|---|
| `cameras` | catalog of **6,357 cameras** (UT 2,091 · NV 650 · CA 3,616 + custom), refreshed daily |
| `route_cameras` | which cameras sit on each route, with route mile (cached per route geometry) |
| `watches` | what gets polled: a route section or specific cameras, interval, **sticky** or expiring |
| `frames` | every poll: quality gates (placeholder / blank / frozen / stale / night), image path, optional classifier result |
| `conditions`, `chain_controls` | full official-conditions snapshot every 10 min per watched route + flattened chain-control history |
| `weather` | 72 h hourly forecast at points every 40 mi along each watched route (snow, gusts, visibility, temp) |
| `machine`, `events` | disk / memory / swap / load / DB and frame size / heartbeat lag every minute; errors and warnings |

### Robustness (built to avoid getting stuck)
- systemd `Restart=always` on both services. The collector is `Type=notify` with **`WatchdogSec=300`**: a wedged loop gets killed and restarted.
- Every collector job runs in its own thread with its own deadline and DB connection, so one hung feed can't block the others.
- All HTTP calls have timeouts, plus a 45 s socket default.
- `MemoryMax` per service. The 1 GB swap absorbs spikes.
- Disk guard: pruning starts above 80%. New images stop above 92%, while metadata keeps flowing. The health timer deletes frames older than 6 h above 95%. Journald is capped at 200 MB.
- **Self-healing timer** (every 2 min): restarts the server if `/health` fails, the collector if its heartbeat is over 10 min old (both after a start-up grace period), and prunes old frames if the data filesystem is nearly full.
- Dependencies are pinned with uv lockfiles (`service/*.lock`) and `--frozen`. Restarts don't re-resolve packages.
- Feeds fail independently. One state's feed being down never empties the catalog: cameras are marked inactive, never deleted.
- Unattended security upgrades with an automatic reboot at 04:15. Services come back up on boot.
- Nightly `sqlite .backup`, keeping 3 copies.
- Deploys are one idempotent command: `deploy/deploy.sh`.

### Bad-data protection (cameras)
1. **Quality gates before anything classifies a frame** (`tools/camquality.py`). Unusable frames are never shown or classified:
   - placeholder cards (Caltrans "Temporarily Unavailable", NDOT "No live camera feed")
   - blank or test cards, corrupt or tiny images
   - frozen feeds (the same picture 3 polls in a row, by pixel signature)
   - stale timestamps
   - night or twilight lowers confidence (sun elevation computed per camera)
2. **No server-side classifier by default.** MCP clients get the frames as images plus signed URLs and judge them themselves.
3. An optional classifier (`RW_CLASSIFIER=openai|xai|anthropic`) may only be enabled after `eval/run_eval.py` prints PASS: 0 gate errors, **0 dangerous understatements** (calling snow "wet" or "dry"), and ≥ 85% accepted, on labeled frames from a December 2026 Sierra storm.
4. Tests (see README for the full command). They cover the gates (synthetic and real frames), chain-control parsing on a captured storm feed, truck-only codes, road-name matching (I-805 ≠ I-80), and the stale pavement-sensor filter.
   - Status: the gate eval PASSES (0 gate errors).
   - **Grok (via the Grok Build CLI) FAILS the vision eval:**
     - 4 dangerous understatements, for example snow-covered Donner Lake read as "wet" and the snowy Hwy 267 junction read as "dry"
     - only 56% of answers acceptable, against an 85% bar
   - The OpenAI eval is not run: the account has no credits.
   - **Cloudflare Workers AI** (run 2026-12-03):
     - Llama 4 Scout: FAIL, 1 dangerous misread, 85% accepted.
     - **Mistral Small 3.1 24B: PASS**: 0 gate errors, 0 dangerous misreads, 23/27 = 85% accepted.
     - Caveat: 27 frames is a small set, and 85% is exactly the bar. Mistral also tends to call wet roads "dry".
   - The server-side classifier code supports `RW_CLASSIFIER=workers-ai`:
     - model calls are capped per hour
     - an outage returns `unknown`
     - its output is advisory only, and official data still overrides it
   - It is off unless `RW_CLASSIFIER` and a provider token are set.
5. **Consequence (now built in):**
   - Every camera result from `camera_snapshot` and `camera_frames` carries the nearest **OFFICIAL** chain control.
   - The MCP instructions tell the client model that official data overrides what an image appears to show.
   - Images may only be used to report conditions *worse* than the official data, never better.
   - Server-side classification stays off.

## MCP tools (30)
| group | tools |
|---|---|
| see the road | `camera_snapshot` (live raw grab, full resolution), `camera_frames` (latest stored + signed URLs), `search_cameras` |
| conditions | `route_status`, `road_conditions` (live), `conditions_history`, `recent_alerts`, `weather_radar`, `model_agreement` |
| plan | `drive_timeline` (forecast at your ETA per point, darkness, chains), `best_departure` (ranks leave times), `compare_routes`, `ev_charge_plan`, `find_superchargers` |
| monitor | `watch_route`, `watch_camera`, `list_watches`, `unwatch`, `refresh_camera_catalog` |
| configure | `list_routes`, `upsert_route`, `delete_route`, `add_provider`, `add_camera`, `remove_camera` |
| ops | `machine_health`, `query_database` (read-only SQL) |

Coverage: UT, NV, CA, ID, AZ built in (**7,765 cameras**). GA, PA, WI, LA, CT and AK are verified to use the same
511 system and can be added with `add_provider`.

## Verified (first deployment)
- Signed frame URLs return 200 without auth; a tampered signature gets 404.
- `query_database` refuses writes twice: the SQL check rejects DELETE, and the read-only connection rejects a write hidden in a WITH query.
- A multi-minute upstream TLS stall was logged and survived; this led to concurrent jobs with deadlines.
- Found and fixed by these tests: the MCP library's DNS-rebinding protection rejected the public hostname (now an
  allow-list); sequential jobs let one slow API stall the heartbeat; the CARTO basemap started requiring a key (now OSM).

## Auth
No Cloudflare Access or other identity provider: the app authenticates on its own.

| caller | access |
|---|---|
| Anonymous (Grok Bot, ChatGPT, Claude, browsers) | Read-only tools, answered mostly from collector data, with per-client rate limits so one caller can't drive upstream traffic. |
| Owner / admin | `Authorization: Bearer <RW_ADMIN_TOKEN>`: watches, route/provider/camera edits, requests, raw SQL, live refreshes. |
| `/f/*` frame URLs | HMAC-signed (`RW_FRAME_SECRET`) and unguessable, expire with the frame. Models open them without auth. |
| `/health` | Public liveness probe. |

`RW_TOKEN` is the legacy bearer from the private era. DNS-rebinding protection stays on: only the `RW_PUBLIC_URL`
host (plus `RW_ALLOWED_HOSTS`) is accepted.

## Cost (per month)
| item | monthly | notes |
|---|---|---|
| **DigitalOcean droplet, 1 GB / 1 vCPU / 25 GB** | **$7** | Collector + server fit in ~300 MB; 1 GB swap absorbs spikes. Per-second billing. |
| Cloudflare Tunnel (optional) | $0 | Free; gives TLS and hides the server IP. Caddy on the droplet works too. |
| PostHog telemetry (optional) | $0 | Free tier; no secrets, images or tool arguments are sent. |
| Data sources | $0 | Caltrans, 511 DOT feeds, NWS, NOAA MRMS, Open-Meteo, avalanche.org, OSRM: keyless and free. A few states (WA, OR) want a free signup key. |
| Vision classification (optional) | ≈ $0.0003–0.001 per frame | Off by default: the MCP client looks at the frames itself. |

Cheaper is possible ($4, 512 MB) for a handful of routes; more routes or long frame history want 1 GB and more disk.
Serverless (Workers, Fly) does not fit a 24/7 Python poller with SQLite.

## Upstream etiquette (all feeds are free public services)
- **One HTTP layer** (`tools/lib.get`) is used by the collector, the MCP server and the CLI tools.
- **Shared on-disk TTL cache per feed:**

  | Feed | Cache time |
  |---|---|
  | Caltrans chain controls | 3 min |
  | Caltrans lane closures | 10 min |
  | Caltrans RWIS | 5 min |
  | 511 conditions and incidents | 5 min |
  | NWS alerts | 3 min |
  | Open-Meteo forecast | 15 min |
  | Camera catalogs | 1 h |
  | Elevation and geocoding | 30 days |

  Live camera images are never cached, but `camera_snapshot` reuses a frame taken less than 60 s ago.
- **Per host:** at most 4 requests in flight, with starts at least 250 ms apart.
- **When a host returns 429 or 503:** pause the *whole host* for its `Retry-After` value, at least 60 s and at most 30 min.
- **Errors:** a 4xx is never retried. A feed failing with a 5xx is not asked again for 2 min (negative cache).
- **NWS alert points:** snapped to a 0.1° grid, one every 60 mi, so routes share cached answers.
- **Accounting:** `machine_health` reports `upstream_requests_last_hour` per host (network fetches vs cache hits).
- **Measured on the first deployment,** including the startup burst: about 1 request per 15–20 s per host, mostly camera images. That's comparable to one person with a camera page open.
- **Public tier:** anonymous tools answer from stored data, so more users do not mean more upstream requests.

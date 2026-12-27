# Scout

**Winter road conditions for your AI assistant.** Scout watches chain controls, closures, weather alerts, road
sensors and traffic cameras on Sierra/Tahoe and other Western passes, and answers from Grok Bot, ChatGPT or Claude:
*"Do I need chains on Echo Summit right now?"*

Public instance: **https://scout.danielsinclair.me/mcp** (free, no account, read-only).

## Connect in 1 minute
| Client | Where | Settings |
|---|---|---|
| Grok Bot | Connect apps → Add a custom connector | Remote MCP, URL above, auth **None** |
| ChatGPT | Settings → Apps & Connectors → Advanced → Developer mode → Create | URL above, **No authentication** |
| Claude | Settings → Connectors → Add custom connector | URL above |
| Claude Code | terminal | `claude mcp add --transport http scout https://scout.danielsinclair.me/mcp` |

Then ask: *"Using Scout, what are conditions on Snoqualmie Pass and I-70 through the Eisenhower Tunnel?"* or *"Driving
Sacramento to Reno tomorrow morning: do I need chains over Donner?"* Answers start with one short sentence you can
listen to, so it also works by voice (for example Grok Bot from a Tesla). Scout has no default route: name the road,
pass, region or trip (origin and destination), and it asks when you haven't.
Details and admin access: [docs/CONNECT.md](docs/CONNECT.md).

Public tools: `pass_status`, `route_status`, `list_routes`, `find_superchargers`, `data_sources`, camera and alert
tools and more, all read-only, plus three feedback tools. `camera_page` answers "build me a live traffic camera page and
open it": it returns a ready-made drive view (`/cams?pass=donner`, big current image plus a thumbnail strip in route
order) and, per camera, a stable `latest_image_url` (`/cam/<id>/latest.jpg`, CORS-open, native resolution, any format via
`?format=avif|webp|jpeg|png|original`) for assistants that build their own HTML page. The feedback tools:
`report_issue` (something broken, wrong or missing data, a suggestion), `request_route` (cover a new drive) and
`request_data` (missing data for a state, pass or road). Feedback is stored for the owner (`list_feedback` /
`update_feedback` on the admin connection); it never includes IPs and asks for no personal info.

## REST API, docs and llms.txt

Everything the MCP tools answer is also plain HTTP + JSON, no key: `GET /api/v1/passes/donner`,
`/api/v1/routes/i80`, `/api/v1/regions/sierra-tahoe`, `/api/v1/cameras?route_or_pass=donner`, `/api/v1/coverage`, and
`POST /api/v1/feedback` for reports. Same arguments and same text as the MCP tool, plus `stale` and data-age fields
(stale data means unknown, never clear). [Docs](https://scout.danielsinclair.me/docs) list every tool and endpoint with
examples; the [OpenAPI 3.1 spec](https://scout.danielsinclair.me/api/v1/openapi.json) is generated from the tool schemas.
Every page is also Markdown (add `.md`, or send `Accept: text/markdown`), and
[llms.txt](https://scout.danielsinclair.me/llms.txt) indexes it all for LLMs. Endpoint paths live in
`config/rest_api.json`, shared by the Worker (`worker/src/rest.ts`) and the droplet (`service/rest_api.py`).

## Live map and region pages

Open the [live map](https://scout.danielsinclair.me/map), [routes](https://scout.danielsinclair.me/routes)
or [Sierra and Tahoe](https://scout.danielsinclair.me/r/sierra-tahoe). Search for a town, pass or highway.
Camera counts zoom in. Select a camera for a thumbnail and the nearest official report, or a highlighted road for the source and time.
The dark basemap uses [OpenFreeMap](https://openfreemap.org/), © OpenMapTiles, data from OpenStreetMap.

Public links use hyphens. Examples include `/map?region=sierra-tahoe`, `/map?route=i80`,
`/map?at=39.32,-120.33&z=11` and `/og/pacific-northwest.jpg`. Previously shared underscore links redirect permanently.
Use `?car=1` to preview the larger controls.

## Coverage
- **Tahoe/Sierra:** I-80 Donner, US-50 Echo Summit, CA-89, CA-267, CA-28, NV SR-431 Mt Rose, CA-20, CA-88, CA-70,
  plus California, Nevada and Utah interstates.
- **Other Western passes:** I-90 Snoqualmie, US-2 Stevens, I-84 Blue Mountains, I-70 Eisenhower/Vail, I-80 Wyoming,
  I-15 Monida, I-5 Siskiyou. Weather and NWS alerts everywhere; DOT conditions and cameras where a state provider is
  configured (see `config/providers.json`).

## Self-host in 5 steps
1. Create an Ubuntu 24.04 server (a 1 GB / $7 DigitalOcean droplet is plenty) with your SSH key.
2. Clone this repo and read [`.env.example`](.env.example).
3. `RW_PUBLIC_URL=https://scout.example.com deploy/deploy.sh root@SERVER` (provisions, installs, starts, generates tokens).
4. HTTPS: `deploy/setup_tunnel.sh scout.example.com root@SERVER` (free Cloudflare Tunnel) or any reverse proxy to `127.0.0.1:8787`.
5. `curl https://scout.example.com/health`, then connect a client. Full guide: [docs/SETUP.md](docs/SETUP.md).

Run locally: `uv run --script service/server.py` (and `service/collector.py` in another shell), then use `http://localhost:8787/mcp`.

## Architecture
- `service/collector.py`: always-on loop polling DOT 511 / Caltrans / NWS / Open-Meteo / road sensors / cameras into SQLite.
- `service/server.py`: uvicorn + FastMCP remote MCP at `/mcp`, dashboard at `/`, `/api`, signed camera-frame links `/f`.
- `tools/*.py`: shared library (`tools/lib.py`: polite cached HTTP) and CLIs the server runs as subprocesses.
- `config/*.json`: routes, state providers, extra cameras. Editable by hand or by admin MCP tools.
- Auth in the app: anonymous = read-only tools from stored data; admin = `Authorization: Bearer $RW_ADMIN_TOKEN`.
- `deploy/`: idempotent deploy script, systemd units with watchdog, self-healing health timer, nightly backup.

More: [docs/PLAN.md](docs/PLAN.md) (robustness, costs), [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md).

## Data sources and etiquette
Caltrans CWWP2, state 511 systems (UDOT, NDOT, Idaho, Arizona, ...), NWS api.weather.gov, NOAA MRMS radar, WPC Winter
Storm Severity Index, avalanche.org, Open-Meteo, OSRM. All free; almost all keyless. Every upstream call goes through
one HTTP layer with a shared on-disk cache, per-host rate limits, and back-off on 429/503. Public users are served from
stored data, so more users do not mean more upstream traffic. Please keep it that way if you fork.

## Safety
Scout is an information aid, not a safety system. Data can be late, wrong or missing, and camera images can mislead.
Official chain controls and closures always win; check Caltrans QuickMap or the state 511, carry chains, and obey road
signs and officers. You are responsible for your driving decisions.

## Privacy and analytics

Scout keeps no accounts, sets no cookies and loads no third-party scripts. To see whether it works and what people
use, the Worker and the droplet send anonymous, server-side events to PostHog (only when `POSTHOG_KEY` /
`RW_POSTHOG_KEY` is set; forks and local runs send nothing):

- tool calls (tool name, ok/error code, latency, cache/stale), page views (page template like `/r/:region`,
  referrer domain, device class, country), REST requests, rate-limit hits, feedback kind, and a few landing-page
  clicks (Copy address, assistant tab) beaconed to Scout's own `/t` endpoint
- the id is a salted hash of IP + user agent + date, so it changes every day; the raw IP and user agent are never
  sent or stored
- never sent: what you typed (places, messages, feedback text, contact details), tool arguments or answers, precise
  coordinates. A route, pass or region is sent only as its configured key (`i80`, `donner`), anything else as `other`

Event schema, sampling and the dashboard: [docs/ANALYTICS.md](docs/ANALYTICS.md).

## Contributing
- **Add a region or state:** see [docs/PROVIDERS.md](docs/PROVIDERS.md), then add routes to `config/routes.json`.
- Tests: `uv run --with pytest --with pillow --with "mcp>=1.2,<2" --with uvicorn --with "pyjwt[crypto]" --with httpx pytest -q tests`
- Keep upstream etiquette intact and never commit secrets (`scripts/export_public.sh` checks for common ones).

## License
MIT. See [LICENSE](LICENSE).

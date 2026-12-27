# Scout origin contract (droplet ⇄ Cloudflare Worker)

The Worker at `https://scout.danielsinclair.me` serves every public request. The droplet is the back office at
`ORIGIN_URL` (default `https://scout-origin.danielsinclair.me`). The Worker calls it rarely:

- the snapshot, about once a minute per Cloudflare colo
- a camera frame the first time anyone asks for it (after that the edge cache serves it for a year)
- anonymous map data cached for 60 s and place searches cached by query for 10 minutes
- `/admin/*`, passed through for the owner

OG images are **rendered on the Worker**. The origin has no OG endpoint.

> The droplet side is already implemented in `service/server.py` and documented in `docs/ORIGIN_API.md`. This file
> describes what the Worker relies on. Gaps found while reconciling the two, which the droplet still needs:
> 1. `closures[].to_mi` for segment closures, e.g. US-50 "1.5 mi west of Kyburz to Meyers". Without it, a summit
>    that sits inside a long closed segment but more than 15 mi from its start is not reported as closed.
> 2. `superchargers[]` per route, which `find_superchargers` needs. It is optional; without it the tool says it has
>    no list.
> 3. `official` must be `false` for routes with no official chain-control or closure feed. The Worker then never says
>    "no chain controls" for them.
>
> The Worker already handles `cold`, `storm`, `sources`, null `latest_frame.path`, `POST /internal/demand` and
> `POST /internal/feedback`.

## Authentication

Every Worker→origin request carries `X-Scout-Origin-Key: <ORIGIN_KEY>`. The value is a Worker secret and the same value
lives in the droplet's environment (suggested name `RW_ORIGIN_KEY`). Without the header, `/internal/*` must return
403/404; compare with `hmac.compare_digest`. `/admin/*` keeps its own `Authorization: Bearer $RW_ADMIN_TOKEN` check;
the Worker forwards that header unchanged and does **not** add the origin key (the bearer is the only credential).

Hardening (recommended): make the droplet reachable only from Cloudflare, with a Cloudflare Tunnel (no public port)
or a firewall allow-list of Cloudflare IP ranges.

## Endpoints the droplet implements

### `GET /internal/snapshot.json`

- 200 with `Content-Type: application/json`. Schema: [`snapshot.schema.json`](snapshot.schema.json). Realistic example:
  [`test/fixtures/snapshot.sample.json`](test/fixtures/snapshot.sample.json); the sample validates against the schema.
- Build the snapshot every ~60 s in the background (collector loop or a thread) and serve the prebuilt bytes, so no
  request queries SQLite live. Keep it under ~1 MB.
- Send any cache headers you like (`no-store` is fine): the Worker does its own caching. It keeps the snapshot 60 s
  in isolate memory and one copy per colo in the edge cache (fresh for 60 s, kept 7 days as the "last good" copy for
  when the origin is down). Only one isolate per colo refreshes it, so expect about one fetch per minute per active
  colo; while the origin is down, each colo retries about every 20 s.

Top level:

| field | type | source |
|---|---|---|
| `schema_version` | `1` | constant |
| `generated_at` / `generated_ts` | ISO UTC / unix s | build time |
| `collector_heartbeat_ts` | unix s or null | `kv['heartbeat']` |
| `routes[]` | Route | below; warm routes plus the storm set |
| `cold[]` | `{key, label, states}` | every other configured route. When a user asks for one, the Worker answers "just starting to collect, ask again in a few minutes" and calls `POST /internal/demand`. |
| `storm[]` | string | route keys in the storm set (informational) |
| `regions[]` | Region | `config/regions.json` → `regions`, passed through unchanged |
| `passes[]` | Pass | `server._passes()` plus `server._pass_routes(c, p)` → `{key, name, hwy, region, lat, lon, seasonal, aliases, routes: [{route, mi, off_mi}]}`. `routes: []` means the pass is not covered. The Worker also has a built-in copy of PASSES for name resolution. |
| `data_sources[]` | `{name, what, url?, attribution?}` | static list: Caltrans, NDOT/UDOT/WSDOT/ODOT/CDOT 511, NWS, Open-Meteo, supercharge.info, … |
| `attribution` | string | one line of credits |

Route (`routes[]`), built from the newest `conditions` row for the route (its `data` JSON) and related tables:

| field | notes |
|---|---|
| `key`, `label` (routes.json `name`), `kind`, `states[]`, `miles` | `lib.load_routes()` / `lib.Route(key).miles` |
| `official` | `true` when Scout has an official chain-control or closure feed for the route (for example a CA route with chain-control districts, or a state DOT provider). When it is `false`, the Worker never says "no chain controls". |
| `checked_ts` | `conditions.ts`, or null when nothing has been collected yet |
| `worst` | `conditions.worst` normalized to `none \| R-1 \| R-2 \| R-3 \| HT \| CLOSED`; null when there are no conditions |
| `worst_reason` | `data.worst_reason` |
| `feed_down` | true when any `chain_controls[].status` is `FEED_DOWN` (status unknown, never treated as clear) |
| `chain_controls[]` | `data.chain_controls` → `{status, mi, road: x.route, location: x.where, dir, since, lat?, lon?}`. `status` keeps the existing codes: `R-0`…`R-3`, `HT`, `TS`/`MAX`/`MIN` (trucks only), `FEED_DOWN`, `CLOSED`. |
| `closures[]` | `data.closures`, skipping `FEED_DOWN` → `{type, full, active_now, mi, to_mi?, road, location: where, dir, start, end, text?}`. Set `full = true` for full closures and for Caltrans `caltrans_items` of kind `CLOSED`/`HELD`. **Give `to_mi` for segment closures** (for example "Kyburz to Meyers"), so a summit inside the segment counts as closed. |
| `alerts[]` | `data.nws_alerts` → `{event, headline?, severity?, from_mi, to_mi, ends (ISO), areas?}` |
| `incidents[]` | `data.incidents`, at most 15 → `{mi, type, road, desc}` |
| `weather` | newest `weather` rows → `{checked_ts, points: [{mi, name?, elev_ft, lat, lon, now, temp_f, snow_next_12h_in, snow_next_24h_in, max_gust_next_12h_mph, min_visibility_mi}]}`. Same rules as `server._pass_weather`: `now` is `snowing`, `freezing rain`, `raining` or null. Visibility is null when unknown (never "unlimited"). |
| `cameras[]` | `route_cameras` (`off_mi <= 0.5`) joined with `cameras` → `{id, name, road, state, route_mile: rc.mi, off_mi, lat, lon, latest_frame, last_good_frame}` |
| `superchargers[]` | optional: `superchargers.along(key, 1.5)` → `{name, mi, off_mi, stalls, kw, lat, lon, status}` |

Frame objects: `latest_frame` is the newest `frames` row and `last_good_frame` is the newest row with
`usable = 1 AND path`. Each is `{path, ts, usable, confidence, flags: flags.split(','), surface, bytes}`, or null.

### `GET /internal/frame/<path>`

- `<path>` is `frames.path` exactly as it appears in the snapshot: `YYYYMMDD/<cam_id>_HHMMSS.jpg`. The Worker only
  requests paths matching `^\d{8}/[A-Za-z0-9._~@:+-]{1,120}\.(jpe?g|png)$`. The origin keeps its own realpath check
  under `store.FRAMES`, as the current `frame()` handler does.
- 200 with `Content-Type: image/jpeg` (or `image/png`) and the bytes; 404 when the file is missing or pruned.
- **Immutable:** a path never gets different bytes, because the Worker caches each path for a year. The collector
  already writes a new timestamped name for every frame; keep it that way.
- Keep files under about 3 MB. The Worker attaches an image inline to MCP results only when it is ≤ 200 KB (total
  ≤ 900 KB); larger images are sent as URL only.

Variants: the Worker also asks for `<stem>.<ext>` where `<stem>` is the stored path without its extension and
`ext` ∈ `jpg|webp|avif|png` (e.g. `20261227/CA-ab_022600.webp`). **Images are never resized:** every variant has the
source's exact pixel dimensions (owner rule). A legacy `<stem>.w<W>.<ext>` path or `?w=` is accepted and ignored.
The origin makes each variant once with Pillow at visually lossless quality (AVIF q75, WebP q90, JPEG q92), keeps it only
when it is smaller than the original (otherwise it serves the original bytes), stores it under `$RW_DATA/variants/`,
and serves it immutable like the original. An origin without variant support 404s and the Worker
falls back to the original.

### `GET /internal/drive-match?from=&to=`

From/to place names (normalized by the Worker: lower case, letters/digits/commas, ≤ 80 chars) → `{route, from_mi,
to_mi, from_label, to_label, off_mi}` for the configured route passing closest to both (text match on route endpoints
first, else geocode + `Route.locate`). 404 `{error}` when nothing matches, 429 when the droplet's own budget for
uncached lookups (`RW_DRIVE_LOOKUPS_PER_MIN`, default 20/min overall) is spent. Cached on the droplet a day (errors
60 s); the Worker edge-caches matches a day and failures 60 s by the normalized pair, and limits cache misses per client
(`DRIVE_LIMITER`, 6/min).

### `POST /internal/demand`

Body: `{"kind": "route" | "region" | "pass", "key": "..."}`. The Worker sends this, fire-and-forget with a 5 s
timeout and at most once per key per 5 min per isolate, in these cases:

- an MCP tool names a cold route, or a pass whose route is cold
- `region_status` runs for a region with cold routes
- someone opens `/r/<key>` for a region with cold routes

Any 2xx is fine.

### `POST /internal/feedback`

The three write tools on the Worker's `/mcp` (`report_issue`, `request_route`, `request_data`) forward their arguments
here, plus `tool` and `anon_id` (the Worker's daily-rotating salted hash; never the IP). Timeout 8 s. The Worker shows
`text` from a `201` reply; a `400`/`429` `error` is shown as a tool error; anything else (or origin down) becomes
"couldn't save that report right now". Edge limit first: `FEEDBACK_LIMITER`, 5 submissions per minute per hashed IP.
The droplet validates, de-duplicates and caps per anon id and globally. Details: docs/ORIGIN_API.md.

### `POST /internal/resolve`

For `watch_route(origin, destination)` (any drive). Body `{"origin": "Reno, NV", "destination": "Sacramento"}`
(towns or `lat,lon`, each up to 120 characters). `200 {origin: {label, lat, lon}, destination: {...}, miles, hours,
points: [[lat, lon], ...] (≤ 401, simplified), matched_routes: [route keys matched by name]}`; `404 {error}` when a
place can't be found (the text is safe to speak); `503 {error}` when the router is down. Implemented in
`service/resolve.py` (geocoder + one OSRM route, cached 7 days on disk). The Worker caches the result 7 days per query
and per trip, and keeps the trip descriptor in its RouteHub, so the droplet sees about one call per new drive. The
droplet never logs the place names.

### Map and public links

`/map` uses the shared dashboard HTML. Only the selected region box is injected from Cloudflare location data.
The response is private and uncached. Never log or forward the coordinates. The browser resolves
`?region=sierra-tahoe`, `?route=i80` or `?at=39.32,-120.33&z=11` before creating the map.
Proxy anonymous `/api/state` and `/api/chain-controls` for 60 s. Cache `/api/search?q=Truckee` by normalized
query for 600 s and use the drive lookup budget on misses.

Use hyphens in region and route links, including `/r/pacific-northwest` and `/og/sierra-tahoe.jpg`.
Old underscore URLs return 301, preserving the requested size and format. In camera IDs an underscore becomes
two hyphens. A single hyphen precedes the frame time, e.g. `/f/20261227/CA--ab-022600.jpg`.
The Worker strips any 24-hex legacy signature and uses the same immutable cache entry for each variant.
Only the origin API and storage use `20261227/CA_ab_022600.jpg`.

### `/admin/*` (existing)

Passed through as-is: method, body and query, plus the `Authorization`, `Content-Type`, `Accept`, `Mcp-Session-Id`,
`MCP-Protocol-Version` and `Last-Event-ID` headers. The Worker adds `X-Forwarded-For` (the client IP), not the origin
key. It applies `ADMIN_LIMITER` (60/min per client network) and no caching here, and waits up to 120 s for a response. The droplet keeps its
bearer check.

## Endpoints the Worker implements for the droplet

### `POST /internal/events` (optional)

Same `X-Scout-Origin-Key` header (404 without it). Tells the Worker that conditions changed, so it runs the route-watch
tick now instead of at the next cron minute. Body ignored; at most one tick per 20 s (`202 {"ok": true, "ran":
false, "reason": "debounced"}`). The droplet may call it after each conditions collection; nothing breaks if it never
does (the cron runs every minute).

## Route watches (Worker only)

Tools `watch_route` and `route_updates`, resources `scout://route|pass|region|trip/<key>` and the MCP Events type
`route.conditions_changed` exist only on the Worker's `/mcp` (not on the droplet's public MCP; the droplet's admin MCP
keeps its own `events/poll` feed with the same event payload).

**Any drive.** A watch is a configured route key, a pass, a region, or origin + destination (resolved once through
`POST /internal/resolve`, then reduced on the Worker to mile windows on the snapshot's routes). Its id is a
deterministic URI with hyphens only: `scout://route/i80`, `scout://pass/mt-rose`, `scout://region/sierra-tahoe`,
`scout://trip/<12 hex>` (endpoints rounded to ~1 km, so agents watching the same drive share it). Cold routes on a
watch are warmed with `POST /internal/demand`.

**Who keeps state.**

| state | where | lifetime |
|---|---|---|
| what the agent last saw | **the agent's cursor**: `c1.<deflated JSON of the watch state>.<HMAC tag>` (signed with `CURSOR_SECRET`, else `ORIGIN_KEY`). `route_updates(watch, since)` and `events/poll` diff the current snapshot against it and return a new cursor. | as long as the agent keeps it |
| live push (`subscriptions/listen` → `notifications/resources/updated`, `events/stream`) | the open HTTP request on the Worker; it re-checks the colo-cached snapshot every 60 s | until the client disconnects |
| trip descriptor, last published state, last 100 changes per watch | `RouteHub` Durable Object (SQLite), one per watch id | 6 h after the last `watch_route` / history read, then an alarm wipes it |
| which watches are active, their last state hash | `WatchIndex` Durable Object (SQLite), singleton | rows expire with the watch |

No accounts, no per-user rows, no webhooks or callback URLs. The per-watch log exists only so `route_updates`
without a cursor can answer "what happened in the last 3 hours", and so the cron diffs only watched drives.

**Watch state** (what changes are detected): car-relevant chain-control checkpoints, active closures, NWS alerts,
precipitation now at weather points, camera surface guesses (recent usable frames only, ≤ 24), and whether each
route's official data is fresh (stale or feed-down data is announced as unknown, never clear). Event payload, shared
with `service/mcp_events.py`: `{kind, severity, message, route, cam_id, mi, old, new, watch}`; kinds
`chain_control`, `incident` (closures), `advisory` (NWS), `rain` (snow/rain/freezing rain now), `camera_surface`,
`service` (official data stale/back). Severity 0 improving … 3 dangerous; `message` is one speakable sentence.

**MCP surfaces.**

- 2025-era clients: tools, `resources/list|read`, and `events/list` / `events/poll` answered by the Worker itself in
  the droplet's shapes (`resultType`, `events[{eventId, name, timestamp, data, cursor}]`, `cursor`, `truncated`,
  `hasMore`, `nextPollMs: 60000`); `arguments.route` is required. `initialize` advertises
  `capabilities.extensions["io.modelcontextprotocol/events"]`.
- 2026-07-28 clients: the SDK's Events extension (poll and push; webhook delivery is off) and
  `subscriptions/listen` with `resourceSubscriptions` (≤ 8 per stream) → `notifications/resources/updated`, with a
  speakable summary in `_meta["scout/summary"]`.

**Cron.** `* * * * *`: `WatchIndex.active()` (1 DO request), then a `RouteHub.publish()` only for watches whose
state hash changed (debounced to one change per watch per 30 s, at most 20 events per change, at most 200 hubs per
tick).

## Public URLs served by the Worker

| path | caching |
|---|---|
| `/` (ported from `service/landing.html`) | edge 600 s |
| `/api/sign` → `[{pass, route, route_key, status, text, closed, rank, updated}]` | edge 60 s. `text` is ≤ 24 characters, `rank` is 5 closed / 4 R-3 or held / 3 R-2 / 2 R-1 / 0 none, `updated` is unix seconds. Sorted worst first. 503 when no pass has official data (the page reads `[]` as "no chain controls"). |
| `/routes`, `/routes.md`, `/routes.json` | Rendered from the origin’s `/routes.json` cached for 60 s. `/regions` redirects permanently to `/routes`. |
| `/api/v1/regions/{key}/live` | Simplified route segments and camera metadata from the origin, cached for 60 s with ETag. |
| `/r/<key>` | edge 180 s (60 s while data is stale) |
| `/og.png`, `/og.jpg`, `/og/<key>.png`, `/og/<key>.jpg` | always a 1200×630 PNG; re-rendered at most every 5 min per colo; up to 1 h stale served while it re-renders |
| `/f/<path>`, legacy `/f/<sig>/<path>` | edge 1 year, `immutable`; one origin fetch per path per colo; concurrent misses coalesced; origin 404s cached 10 min; cache misses limited per client (`FRAME_LIMITER`, 429 over it) and to 24 concurrent origin fetches per isolate |
| `/f/<path>?w=&format=` | variants: `w` snapped to 160/320/640/1280 (larger = native), `format` = avif, webp, jpeg, png or original; without `format` the `Accept` header picks AVIF/WebP (`Vary: Accept`), else the original. Cached per variant like `/f/` |
| `/cam/<id>/latest.jpg` (`.webp`, `.avif`, `.png` pick that format; `?w=`, `?format=` pass through) | 302 to the newest usable `/f/` frame from the snapshot; `Cache-Control: public, max-age=60`, `Access-Control-Allow-Origin: *`; 404 (60 s) when the camera has no recent usable image |
| `/cams?pass=donner` (or `route=`, `region=`, `ids=a,b`, `from=&to=`; `dir=east\|west\|north\|south`, `cam=<id>`, `view=grid`, `car=1`) | the drive view, one static file (`service/static/cams.html`, also served by the droplet), edge 300 s by path; all data comes from `/cams.json` |
| `/cams.json?…` (same parameters) | the `camera_page` payload (see `src/cams.ts`); `ETag` over frames/statuses, `If-None-Match` → 304; `max-age=30`, CORS-open. from/to misses limited per client (`DRIVE_LIMITER`) |
| `/mcp` (also route watches: see above) | not cached; 300 requests/min per client network (hashed IP, IPv6 by /64); AI-platform egress gets its own 1800/min bucket per address, chosen by `SHARED_ASNS` only (never by User-Agent); feedback tools also 5/min per client network (shared with REST); JSON-RPC batch bodies are refused (400) |
| `/api/v1/*` (REST) | every public MCP tool 1:1 (paths in `config/rest_api.json`, shared with the droplet's `service/rest_api.py`; schemas and handlers from the MCP registry). Not edge-cached (answers come from the cached snapshot); `ETag`, `Cache-Control: max-age=60` (15 while stale); `REST_LIMITER` 120/min per client network; errors `{"error":{"code","message"}}`. `/api/v1/openapi.json` is generated from the same schemas |
| `/docs`, `/docs.md`, `/llms.txt`, `/llms-full.txt` | generated from the tool registry and snapshot, edge 300 s (llms.txt 1 h) |
| `/.md`, `/index.md`, `/map.md`, `/r/<key>.md`, `/cams.md` (and `Accept: text/markdown` on the HTML path) | Markdown from the snapshot / tool text, 60 s (15 s stale); HTML pages send `Link: <….md>; rel="alternate"; type="text/markdown"` |
| `/mcp/server-card` | MCP Server Card (SEP-2127), 1 h |
| `/admin/*` | pass-through with the owner's bearer only (**no** origin key attached); `ADMIN_LIMITER` 60/min per client network |
| `/health` | `{ok, snapshot_age_s, source}`, no-store; on failure `{ok:false, error, request_id}` with a generic error (or the name of a missing required secret) |

# Scout origin API (droplet -> Cloudflare Worker)

Implemented in `service/server.py`. Tests: `tests/test_origin.py`. TypeScript types: `worker/src/types.ts` (Snapshot).

## Auth

Every `/internal/*` request needs `X-Scout-Origin-Key: <RW_ORIGIN_KEY>` (constant-time compare). A missing or wrong
key, or an unset `RW_ORIGIN_KEY` on the droplet, returns a plain `404 not found` (not 401) so the endpoints are not
advertised. The admin bearer token is not accepted here. `/internal/*` skips the per-IP rate limits (the Worker caches
at the edge).

Setup: generate one secret (`openssl rand -hex 32`), set `RW_ORIGIN_KEY` in the droplet's service env and `ORIGIN_KEY`
as a Worker secret (`wrangler secret put ORIGIN_KEY`).

## GET /internal/snapshot.json

Built from the SQLite DB and local caches only; never calls an upstream site. Rebuilt at most every 30 s
(`RW_SNAPSHOT_CACHE_S`); concurrent requests share one build. Gzipped when the request has `Accept-Encoding: gzip`.
`Cache-Control: public, max-age=30`.

Top level (matches `Snapshot` in worker/src/types.ts, plus `cold` and `storm`):

| field | type | notes |
|---|---|---|
| schema_version | 1 | |
| generated_at / generated_ts | ISO UTC / unix s | |
| collector_heartbeat_ts | unix s or null | |
| routes | Route[] | only routes that are **warm** or in the **storm set** (below) |
| cold | {key, label, states}[] | every other configured route; POST /internal/demand to warm one |
| storm | string[] | route keys in the storm set |
| regions | config/regions.json `regions`, verbatim | |
| passes | PassInfo[] | {key, name, hwy, region, lat, lon, seasonal, aliases, routes:[{route, mi, off_mi}]}; computed only from route geometry already cached locally |
| data_sources | {name, what, url}[] | from tools/lib.py SOURCES |
| attribution | string | |

Route: `key, label, kind, states, miles, official, checked_ts, worst ("none"|"R-1"|"R-2"|"R-3"|"HT"|"CLOSED"|null),
worst_reason, feed_down, chain_controls[{status, mi, road, location, dir, since, lat, lon}] (every checkpoint, R-0
included), closures[{type, full, active_now, mi, road, location, dir, start, end, text}] (active, feed-down, or starting
within 36 h), alerts[{event, headline, severity, from_mi, to_mi, ends}], incidents[{mi, type, road, desc}] (max 15),
weather {checked_ts, points[WeatherPoint]} | null (points nearest each pass on the route, named, plus hazard points:
24 h snow >= 0.5 in, gusts >= 40 mph, visibility < 1 mi or precipitation now; max 20; the 3 highest points when
nothing is notable), cameras[{id, name, road, state, route_mile, off_mi, lat, lon, latest_frame, last_good_frame}]
(cameras within 0.5 mi of the route with a frame in the last 6 h), sources[{source, fetched_at, via, errors}]
(per-source status of the last conditions collection)`.

Frame: `{path: "YYYYMMDD/<cam_id>_HHMMSS.jpg", ts, usable, confidence, flags[], surface, bytes}`. `path` can be null
when the latest poll stored no image (placeholder/unusable); use `last_good_frame` for an image.

Warm = a route watch exists, official conditions were collected in the last 3 h, or service/demand.py says so
(`warm_routes()` or `warm("route")`, whichever exists). Storm = the latest conditions snapshot (last 6 h) has a
chain-control level above none, a closure, or an NWS alert.

Superchargers are not included yet (optional in the type).

## POST /internal/demand

Body `{"kind": "route"|"region"|"pass", "key": "<key>"}`. Calls `demand.touch(kind, key)` from service/demand.py when
that module exists (no-op otherwise). Unknown kind: 400. Unknown key (not configured): 404. Success: `202
{"ok": true, "kind", "key", "recorded": bool}`. The Worker should call this when a user asks for a cold route; the
collector decides when (and whether) to fetch.

Public `/mcp` tool calls on the droplet also call `demand.touch` for the configured route(s), pass (`pass_name`) or
region they name.

## POST /internal/resolve

Body `{"origin", "destination"}` (towns or `lat,lon`, ≤ 120 chars each). Geocodes both (`superchargers.geocode`),
routes the drive once with OSRM (`lib.Route`, cached 7 days), and answers `200 {origin: {label, lat, lon},
destination, miles, hours, points: [[lat, lon], ...] (≤ 401), matched_routes}`; unknown place `404 {error}` (safe to
speak); router down `503 {error}`; bad body `400`. `service/resolve.py`; tests `tests/test_resolve.py`. Used by the
Worker's `watch_route(origin, destination)`; place names are not logged or stored.

The Worker also accepts `POST {PUBLIC_URL}/internal/events` with the same origin key: an optional nudge after a
conditions collection so route watches update before the next cron minute (see worker/CONTRACT.md).

## GET /internal/frame/<path>

`path` must match `^\d{8}/[A-Za-z0-9._~@:+-]{1,120}\.(jpe?g|png)$` and resolve inside the frames directory; anything
else, or a missing file, is 404. Response: the image with `Cache-Control: public, max-age=31536000, immutable`.

## GET /internal/usage

`usage_report()` from tools/lib.py (per-upstream usage, back-off and budget ledger) as JSON, or
`{"error": "usage_report not available ..."}`. The same report is the admin MCP tool `usage_report` and is included in
`machine_health` as `upstream_usage`.

## POST /internal/feedback

The Worker's `report_issue`, `request_route` and `request_data` MCP tools forward here (same names and argument
schemas on the droplet's public `/mcp`). Body: `{"tool": "report_issue"|"request_route"|"request_data", "anon_id":
"<Worker's daily-rotating salted hash>", ...tool arguments}`:

| tool | required | optional |
|---|---|---|
| report_issue | `kind` (broken, wrong_data, missing_data, suggestion, other), `message` (≤1000 chars) | `route`, `pass_name`, `location`, `camera_id`, `contact` |
| request_route | `origin`, `destination` | `name`, `why` |
| request_data | `region_or_state`, `what` | `why` |

Implemented in `service/feedback.py`; rows go to the `feedback` table (`source="worker"`, `anon_id="w:<hash>"`, never
an IP or user agent). Control characters are stripped and every field is truncated. Limits: 10 submissions per anon id
per hour, 200 per hour overall; the same message from the same caller within 10 min returns the existing id.
`request_route` that matches a configured route (start/end labels, either direction, or `name` = a route key) is
stored as `resolved` with a note, and `demand.touch("route", key)` warms the match. Responses: `201 {"ok": true, "id",
"text" (short, speakable), "duplicate", "matched_routes"}`; `400 {"error"}` invalid; `429 {"error"}` over a limit.
The text in `error` is safe to show or speak.

Slack (`RW_SLACK_WEBHOOK`): at most one digest message per 5 min across processes, text escaped, no contact details.
Telemetry: `scout_feedback` (tool, kind, source, flags; no message text). Owner triage: admin MCP tools
`list_feedback(status, kind, limit)` and `update_feedback(id, status, note)`; statuses open, investigating,
resolved, wont_fix.

## GET /internal/feedback-summary

`{"counts": {status: n}, "kinds_open", "last_24h", "items": [latest 20 open]}`, without `contact` or `anon_id`. For
local ops tooling (the ops dashboard reads the same data through the admin `list_feedback` tool).

## Droplet fallback pages

The droplet serves `/`, `/map`, `/mcp`, `/routes`, `/r/sierra-tahoe` (region cache lifetime 120 s),
`/og.jpg` and `/og/sierra-tahoe.jpg` (JPEG cards cached for five minutes). Public keys use hyphens.
Legacy underscore links return 301. The canonical signed path `/f/<sig>/20261227/CA--ab-022600.jpg`
maps to the stored `20261227/CA_ab_022600.jpg`. Verify the signature against the stored name.
Snapshot keys, files and `/internal/frame/<path>` retain the storage spelling.

`GET /api/state` includes per-route reports, with the report point and highlighted road geometry in longitude,
latitude order. The existing route line uses latitude, longitude order. `image_ts` dates the selected usable
image. `GET /api/chain-controls` returns checkpoint data. `GET /api/search?q=Donner+Pass` returns an array of
named route slugs or coordinates. Search checks configured passes, routes and camera names first and uses the
shared, cached Open-Meteo geocoder on a miss.

### Public route reports

The homepage reads `GET /api/v1/regions/sierra-tahoe/live`. Substitute a region slug for other areas. Each route has `segments` of the form `[status, [[longitude, latitude], ...]]`. Only cached geometry is used. Lines are cut at report boundaries before simplification to about 100 metres. A checkpoint with no end mile colours a mile either side. Treat expired, unobserved and stale segments as unknown. The camera list contains metadata only. Resolve images through `/cam/{id}/latest.jpg` when `image` is true and `offline` is false.

`GET /routes.json` returns the ranked problems, regional storm summaries and all configured routes. The same object appears in `data` on `GET /api/v1/routes` when available. Both HTML and Markdown use these reports. The Worker caches the JSON at the edge for 60 seconds. Send `If-None-Match` on subsequent requests for either feed. Opening the index does not initiate upstream checks. The collector writes `road_impacts:{route}` on a hazard poll, so a new installation needs a successful poll before avalanche or WSSI reports appear.

# Scout on Cloudflare Workers

`worker/` is the public front end at `https://scout.danielsinclair.me`. The DigitalOcean droplet is the back office:
it runs the collector, the image crawler, SQLite, and the owner-only admin MCP. The droplet is reachable only through the
Worker, at `ORIGIN_URL`, with the `X-Scout-Origin-Key` header. The interface between them is in
[`worker/CONTRACT.md`](../worker/CONTRACT.md) (Worker side) and [`ORIGIN_API.md`](ORIGIN_API.md) (droplet side).

```
Grok / ChatGPT / Claude / browsers / Tesla
            │  https://scout.danielsinclair.me
            ▼
   Cloudflare Worker "scout"          caches.default (per colo)
   /, /r/<key>           ──────────► pages 3-10 min
   /routes               ──────────► ranked reports cached for 60 s
   /og*.png|jpg (satori+resvg) ─────► rendered ≤ once / 5 min / region, stale ≤ 1 h
   /f/<path>  ──────────────────────► frames 1 year, immutable
   /mcp (stateless, read-only)        snapshot 60 s (+ 7-day last-good copy)
   /api/sign                ────────► 60 s
   /api/v1/*, /docs, *.md, /llms.txt ► from the same snapshot (REST: ETag, 60 s / 15 s stale)
   /map, /api/state, /api/chain_controls ► proxied, 60-300 s
   /admin/*  ── pass-through, no cache ──┐
            │ X-Scout-Origin-Key        │
            ▼                           ▼
   Droplet: /internal/snapshot.json, /internal/frame/<path>, /internal/demand, /admin/mcp
```

## Files

| path | what |
|---|---|
| `worker/src/index.ts` | router, page cache, `/admin` pass-through, 429 handling |
| `worker/src/origin.ts` | origin fetch, snapshot cache (memory → edge → origin → last good), frame cache with coalescing, demand |
| `worker/src/mcp.ts` | public MCP server: 9 read-only tools, voice-first instructions; `createMcpHandler` from `@modelcontextprotocol/server` v2 (stateless, no Durable Objects; serves both 2025-era and 2026-07-28 clients) |
| `worker/src/status.ts`, `passes.ts` | resolution of routes, passes and regions; speakable sentences (ported from `server.py` `_pass_report`) |
| `worker/src/og.ts` | OG cards (layout and selection rules ported from `service/og.py`), Inter font bundled (OFL, `worker/assets/fonts`) |
| `worker/src/sign.ts` | `/api/sign` for the homepage sign |
| `worker/src/templates/landing.ts` | **generated** from `service/landing.html` by `npm run port:landing` |
| `worker/src/templates/region.ts` | port of `service/region.html` + `regions.py` |
| `worker/src/telemetry.ts`, `analytics.ts` | optional PostHog |
| `worker/src/rest.ts`, `openapi.ts`, `docs.ts`, `site.ts`, `mdhtml.ts`, `config.ts` | REST API v1, OpenAPI, /docs, Markdown pages, llms.txt, required-secret checks |
| `worker/CONTRACT.md`, `snapshot.schema.json`, `test/fixtures/snapshot.sample.json` | origin contract, schema, sample (the sample validates against the schema) |

## Public MCP tools

`pass_status`, `route_status`, `list_routes`, `regions`, `region_status`, `road_cameras`, `alerts`,
`find_superchargers`, `data_sources`. All of them have `readOnlyHint: true`. The first line of each answer is a
sentence that can be spoken. When the data is old the line adds "(data as of 6:42 PM PT)".

`road_cameras` returns up to 6 inline JPEGs (each ≤ 200 KB, ≤ 900 KB in total), read through the same edge cache as
`/f/`. Each image also has its public URL and the nearest official chain control or closure, with the rule that the
assistant judges the image and official data overrides it. A cold route (in `snapshot.cold`) gets the answer "just
starting to collect, ask again in a few minutes" and triggers `POST /internal/demand`.

## Route watches

`watch_route` / `route_updates`, `scout://` resources, MCP Events (`route.conditions_changed`) and
`subscriptions/listen`: see worker/CONTRACT.md "Route watches". Files: `src/watch.ts` (pure state/diff/cursor),
`src/watch-mcp.ts` (tools, resources, events), `src/watch-http.ts` (/mcp front), `src/watch-cron.ts` (tick),
`src/hub.ts` (RouteHub + WatchIndex Durable Objects, SQLite), `src/watch-http-internal.ts` (`POST /internal/events`).
Required secret: `npx wrangler secret put CURSOR_SECRET` (no fallback; without it the watch tools fail closed. Rotating it
invalidates outstanding cursors, which then restart cleanly). Deploying applies the `v1-route-watches` DO migration.

## Caching: keeping load off the droplet

- **Frames:** paths are immutable. `/f/<path>` responses carry `Cache-Control: public, max-age=31536000, immutable`.
  The Worker stores each frame in `caches.default` under one normalized key, `PUBLIC_URL/f/<path>`, with the query
  string dropped and nothing varying by user. Legacy `/f/<sig>/<path>` URLs map to the same key. Concurrent misses
  in one isolate share a single origin fetch. MCP inline images and OG tiles use the same cache. Result: at most
  one origin fetch per frame per colo, ever (test: "the second request never reaches origin").
- **Snapshot:** 60 s in isolate memory and at the edge, then refreshed in the background
  (stale-while-revalidate). If the origin is down, the Worker serves the 7-day last-good copy, says "data as of
  …", and retries the origin at most every 15 s.
- **Pages:** 3 min (landing 10 min); `/api/sign` 60 s; OG 5 min with stale-while-revalidate.

### Optional belt-and-braces Cache Rule

The Worker already caches through the Cache API, which keeps the droplet safe on its own. To also let Cloudflare's
CDN tier answer frame requests before the Worker runs, add a Cache Rule in the zone (Caching → Cache Rules → Create
rule):

- **When:** `(http.host eq "scout.danielsinclair.me" and starts_with(http.request.uri.path, "/f/"))`
- **Then:** eligible for cache; Edge TTL "use cache-control header if present", fallback 1 year; Browser TTL
  "respect origin"; Cache key: **ignore query string**.

Optionally, add a second rule for `/og` with Edge TTL 5 min. Do not add rules for `/mcp` or `/admin`.

## CPU and plan (owner decision)

OG rendering (satori + resvg-wasm, four JPEG tiles) is CPU-heavy. Measured with `wrangler dev` (local workerd) against
the fixture origin:

| request | wall time |
|---|---|
| first 4-tile card, including wasm init and 4 frame fetches | ~490 ms |
| next 4-tile card | ~320 ms |
| text-only card | ~60 ms |
| cached card | ~4 ms |

Wall time is an upper bound on CPU time. Expect on the order of 100-300 ms of CPU per render.

**This needs Workers Paid ($5/month).** The free plan allows 10 ms of CPU per request, so renders would fail with
error 1102 (cached hits would still work). Paid allows 30 s by default, so `limits.cpu_ms` can stay unset. Renders
happen at most once per region per colo per 5 min, so cost stays negligible. Paid also lifts the free plan's
100k requests/day cap, which an MCP plus image site can reach in a storm.

Bundle: about 3.4 MB raw / 980 KB gzip (mostly the resvg and yoga wasm). That is under the free 3 MB gzip limit and
well under Paid's 10 MB.

## Rate limiting and telemetry

All limits are Workers Rate Limiting bindings (free, counted per colo, approximate), keyed by
`sha256(TELEMETRY_SALT|kind|clientNet)` where `clientNet` is the IPv4 address or the IPv6 /64 (`src/limits.ts`).
`TELEMETRY_SALT` is **required**: without it `/mcp` and `/api/v1` fail closed and `/health` names the missing secret.
If a limiter binding itself errors, the request is let through (fail open on the limiter, never on the salt).

| binding | scope | limit |
|---|---|---|
| `MCP_LIMITER` | `/mcp` per client network | 300 / min (raised from 60 until platform egress ASNs are confirmed) |
| `MCP_SHARED_LIMITER` | `/mcp` and `/api/v1` from AI-platform egress, per address | 1800 / min. Chosen by ASN only (`SHARED_ASNS`, `request.cf.asn`); a User-Agent is spoofable and only labels telemetry |
| `REST_LIMITER` | `/api/v1/*` per client network | 120 / min (falls back to `MCP_LIMITER` if the binding is missing) |
| `FEEDBACK_LIMITER` | `report_issue` / `request_route` / `request_data`, MCP and REST share one bucket | 5 / min (the droplet also caps 10 / h per anon id, 200 / h overall) |
| `DRIVE_LIMITER` | from/to drive lookups that miss the edge cache | 6 / min |
| `FRAME_LIMITER` | `/f/` cache misses (origin fetches) | 60 / min |
| `ADMIN_LIMITER` | every `/admin/*` request (caps bearer guessing before the droplet sees it) | 60 / min |

Over a limit: HTTP 429 with `Retry-After: 60` (a JSON-RPC error on `/mcp`, `{"error":{"code":"rate_limited",…}}` on
`/api/v1`). JSON-RPC batches (array bodies) are refused on `/mcp` with 400, so one counted request is one message.
`/admin/*` is passed through with the owner's bearer token only: the Worker does **not** attach `X-Scout-Origin-Key`
there. Tool and `/health` failures return a generic message with a short reference id; details go to the Worker log.

Snapshot: isolate memory (< 60 s) → the colo's edge copy (< 60 s) → origin, with one refresh per colo at a time (an
edge-cache refresh lock) and a 7-day last-good copy when the origin is down. REST, Markdown pages and `/docs` all read
this same snapshot through `getSnapshot`; there is no other fetch path.

Analytics (PostHog, optional; `POSTHOG_KEY` secret, no-op without it): `src/analytics.ts` is the one module that
builds events. `withAnalytics` wraps the Worker's `fetch` and, after the response, counts page views, REST requests,
frames (1 %) and 429s; `/mcp` tool calls go out as PostHog MCP Analytics `$mcp_tool_call` events (session starts as
`$mcp_initialize`); `POST /t` takes allowlisted click beacons from the landing page. One `/batch/` POST per request via
`ctx.waitUntil`, sampled per event (`ANALYTICS_SAMPLE` in `wrangler.jsonc`, each event carries `weight`), capped at
`ANALYTICS_MAX_PER_MIN` (600) events per isolate per minute. Every event has a property allowlist and string values
must be short tokens, so raw IPs, user agents, tool arguments and free text cannot be sent. Schema, volume estimate and
dashboard: `docs/ANALYTICS.md`. Other modules: `analyticsOf(req, env, ctx).capture(...)`.

## REST API, docs, Markdown and llms.txt

| path | file | notes |
|---|---|---|
| `/api/v1/*` | `src/rest.ts` | every public MCP tool, 1:1. Paths from `config/rest_api.json` (shared with the droplet), schemas and handlers from the MCP registry (`toolDefs` in `src/mcp.ts`), so answers are the same function call as `/mcp`. Also `/api/v1/tools/{tool-name}` and REST-only `/api/v1/coverage` |
| `/api/v1/openapi.json` | `src/openapi.ts` | OpenAPI 3.1 generated from the same zod schemas |
| `/docs`, `/docs.md` | `src/docs.ts`, `src/mdhtml.ts`, `service/static/docs.css` | generated from the registry + snapshot; examples are live tool answers (writes never run). HTML is rendered from the Markdown |
| `/index.md`, `/map.md`, `/routes.md`, `/r/<region>.md`, `/cams.md?…` | `src/site.ts` | Markdown from the snapshot / tool text; also on the HTML path with `Accept: text/markdown`. HTML pages get a `Link: <….md>; rel="alternate"; type="text/markdown"` header |
| `/llms.txt`, `/llms-full.txt`, `/robots.txt` | `src/docs.ts`, `src/site.ts` | llmstxt.org format |
| `/mcp/server-card` | `src/docs.ts` | MCP Server Card (SEP-2127; `<streamable-http-url>/server-card`) |

REST responses: `{tool, ok, text, content, data, generated_at, age_s, stale, source, warning?}`; errors
`{"error":{"code","message"}}`. `ETag` + `If-None-Match` → 304; `Cache-Control: max-age=60` fresh, `15` stale.
Tests: `test/rest.test.ts` (parity MCP vs REST, OpenAPI, negotiation, llms.txt, undocumented-tool guard).

## Local development and tests

```sh
cd worker
npm install
npm test                 # vitest in workerd (@cloudflare/vitest-plugin): pages, /api/sign, frames cache, MCP, REST, docs, 429, stale fallback, OG
npm run typecheck
npm run check            # wrangler deploy --dry-run (bundles, prints bindings)
npm run port:landing     # after editing service/landing.html
# against a real or fake origin:
portless scout-worker sh -c 'npx wrangler dev --port $PORT --var ORIGIN_URL:https://scout-origin.danielsinclair.me'
# dev secrets go in worker/.dev.vars (gitignored): ORIGIN_KEY=..., TELEMETRY_SALT=dev, CURSOR_SECRET=dev
```

## Deploy (lead / owner)

```sh
cd worker
npx wrangler login                        # or CLOUDFLARE_API_TOKEN with Workers + Zone edit on danielsinclair.me
npx wrangler secret put ORIGIN_KEY        # same value as RW_ORIGIN_KEY on the droplet (openssl rand -hex 32)
npx wrangler secret put TELEMETRY_SALT    # REQUIRED, any long random string (anonymous ids + rate-limit keys)
npx wrangler secret put POSTHOG_KEY       # optional: Scout project API key (phc_...), see docs/ANALYTICS.md
# in wrangler.jsonc uncomment: "routes": [{ "pattern": "scout.danielsinclair.me", "custom_domain": true }]
npx wrangler deploy                       # creates the custom domain + DNS record on first deploy
```

Do these before switching `scout.danielsinclair.me` over:

1. Expose the droplet at `scout-origin.danielsinclair.me`, ideally as a Cloudflare Tunnel hostname so it has no
   public port. If you use a Tunnel and Access, add a bypass for the Worker or rely on the origin key alone.
2. Set `RW_ORIGIN_KEY` on the droplet.
3. Check `/internal/snapshot.json` with the key, then deploy the Worker to `*.workers.dev` first (`workers_dev` is
   on) and smoke test: `/health`, `/`, `/r/sierra_tahoe`, `/og.png`, and an MCP `initialize`.
4. Move the custom domain. The existing DNS record for `scout` must be removed or replaced, since a Custom Domain
   cannot coexist with a proxied A/CNAME on the same name.

Rollback: `npx wrangler rollback`, or remove the custom domain and point DNS back at the droplet. The droplet still
serves `/`, `/map`, `/mcp` and the region pages.

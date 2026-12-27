# Analytics (PostHog)

Scout counts usage server-side and anonymously. No cookies, no consent banner needed, no third-party script on any
page. Everything is a no-op until a PostHog key is set, so local runs and forks of the open-source repo send nothing.

| where | module | key |
|---|---|---|
| Cloudflare Worker (public site, `/mcp`, `/api/v1`, frames) | `worker/src/analytics.ts` | `POSTHOG_KEY` secret, `POSTHOG_HOST` var |
| Droplet (origin; serves the site directly until the Worker fronts it; collector) | `service/analytics.py` on top of `service/telemetry.py` | `RW_POSTHOG_KEY`, `RW_POSTHOG_HOST` in `/etc/route-watch.env` |

Other code calls these modules; nothing else builds analytics events. (`service/telemetry.py` still sends the
droplet's operational events: collector heartbeat, jobs, camera polling, classifier calls, machine health.)

## Privacy rules (enforced in the two modules, not by callers)

- **Anonymous only.** `distinct_id` = `sha256(TELEMETRY_SALT | IP | User-Agent | UTC date)[:16]`: it changes every day
  and the raw IP and user agent are never sent or stored. `$process_person_profile: false` on every event (no person
  profiles). MCP sessions are grouped by a salted hash of the `Mcp-Session-Id`, nothing else.
- **Allowlist per event** (`SCHEMA` in both modules). Unknown properties are dropped. String values must match
  `^[A-Za-z0-9_.:/-]{1,64}$` (keys, enums, path templates, host names), so sentences, places, messages, feedback text
  and contact details cannot pass even by mistake.
- **No tool arguments or answers.** A route/pass/region argument is sent only as its configured key (`canonicalKey()` /
  `canonical_route()`); anything else becomes `other`. `$mcp_parameters`, `$mcp_response`, `$mcp_intent` and
  `$mcp_client_user_agent` are never sent. Errors are sent as a code, never the message.
- **No precise location.** No coordinates at all; country comes from Cloudflare (`request.cf.country` /
  `CF-IPCountry`). Referrers are reduced to the domain (`x.com`), never path or query.
- **Never blocks.** Worker: one `/batch/` POST per request through `ctx.waitUntil`, after the response. Droplet: a
  bounded queue and a background thread. Any analytics error is swallowed.

## Event schema

Shared properties on every event: `surface` (`web` / `mcp` / `rest` / `origin` / `public` / `admin`),
`client_family` (`grok` / `chatgpt` / `claude` / `other`: a label from the User-Agent, MCP `clientInfo.name`, or
`CLIENT_ASNS`), `country`, `colo`, `session` (hashed MCP session), `weight` (= 1 / sample rate; use `sum(weight)` for
counts).

| event (wire name) | when | properties | default rate |
|---|---|---|---|
| `$mcp_tool_call` (schema name `mcp_tool_call`) | every MCP tool call, and every REST call that runs a tool | `tool`, `ok`, `error_code`, `latency_ms`, `cache_hit`, `snapshot`, `stale`, `key`, `key_kind`, plus PostHog MCP Analytics fields (below) | 1 (failures always kept) |
| `$mcp_initialize` (`mcp_session_start`) | MCP `initialize` | `protocol`, `client_family` + MCP Analytics fields | 1 |
| `rest_request` | `/api/v1/*`, `/api/sign`, `/api/state`, `/api/search`, `/api/chain-controls`, `/cams.json` | `endpoint` (template, e.g. `/api/v1/passes/:id`), `method`, `status`, `latency_ms`, `tool`, `cache_hit` | 0.25 |
| `page_view` | `/`, `/routes`, `/r/:region`, `/map`, `/cams`, `/cam/:id`, `/docs`, `/docs/:page`, `/llms.txt` (and `.md` twins) | `path` (template), `format` (`html` / `md`), `status`, `referrer_domain` (`direct` / `internal` / domain), `car_mode`, `device` (`car` / `mobile` / `tablet` / `desktop` / `bot`), `cache_hit` | 0.5 (bots 0.05) |
| `frame_served` | `/f/*`, `/cam/:id/latest` | `kind`, `status`, `cache_hit`, `format`, `width` | 0.01 |
| `feedback_submitted` | a stored report_issue / request_route / request_data (sent once, by the droplet) | `kind`, `tool`, `via`, `has_route`, `has_location`, `matched` | 1 |
| `rate_limited` | any 429 | `limiter` (`mcp` / `rest` / `frame` / `drive` / `public`), `endpoint` | 0.1 |
| `ui_click` | landing-page beacon to `POST /t` | `action` (`copy_mcp_url`, `copy_cc_cmd`, `assistant_tab`, `open_map`, `open_docs`, `open_cams`), `value` (tab: `grok`, `grok_bot`, `chatgpt`, `claude`, `mcp_client`, …), `path` | 1 |
| `upstream_blocked` / `upstream_error` | droplet collector: an agency feed answers 403/429, or 5xx / network error (`tools/lib.py`) | `host`, `status` | at most 1 per host+kind per 10 min |
| `route_watch` | reserved for the watch hub (watch creation is already visible as `$mcp_tool_call` `tool=watch_route`, `key_kind=trip/pass/region/route`) | `action`, `watch_kind`, `ok` | 1 |

### PostHog MCP Analytics

PostHog's MCP Analytics product reads `$mcp_tool_call` / `$mcp_initialize` events with `$mcp_*` properties
([event spec](https://posthog.com/docs/mcp-analytics/installation/other-languages)), so Scout's tool calls show up there
with no SDK. Sent: `$mcp_source: "posthog_mcp_analytics"`, `$mcp_tool_name`, `$mcp_resource_name`, `$mcp_is_error`,
`$mcp_duration_ms`, `$session_id` (`ses_` + hashed MCP session, else the daily anonymous id), `$mcp_server_name:
"scout"`, `$mcp_server_version`, `$mcp_client_name` (the family label, not the raw client string),
`$mcp_protocol_version` (initialize), and on failure `$mcp_error_type` (`api_5xx`, `validation`, `internal`, `Error`)
and `$mcp_error_message` (the error **code**, never text). The event timestamp is the call's start time.
MCP Analytics does not read `weight`, which is why tool calls are not sampled by default.

## Volume estimate (PostHog free tier: 1M events / month)

Assumptions for a busy winter month after launch:

| source | per day | rate | events / month |
|---|---|---|---|
| MCP tool calls | 5,000 | 1 | 150,000 |
| MCP sessions (`$mcp_initialize`) | 1,500 | 1 | 45,000 |
| REST requests | 10,000 | 0.25 | 75,000 |
| page views: people / bots | 3,000 / 5,000 | 0.5 / 0.05 | 45,000 + 7,500 |
| frames | 100,000 | 0.01 | 30,000 |
| clicks (`/t`) | 500 | 1 | 15,000 |
| 429s, feedback, upstream | – | – | ~10,000 |
| droplet ops telemetry (existing) | – | – | ~80,000 |
| **total** | | | **~460,000** |

Guards: per-event sampling (`ANALYTICS_SAMPLE` in `worker/wrangler.jsonc`, `RW_ANALYTICS_SAMPLE` on the droplet,
format `event=rate,event=rate`), a cap of `ANALYTICS_MAX_PER_MIN` (default 600) events per Worker isolate per minute,
throttled upstream events. If MCP traffic passes ~20,000 calls/day, set `mcp_tool_call=0.5` (Product Analytics stays
exact through `weight`; the MCP Analytics view then shows half the calls). The "Monthly event volume" insight on the
dashboard tracks the budget. As the absolute cap, keep the project on the free plan without a card, or set a $0
billing limit for product analytics: PostHog then drops events past the quota instead of billing.

## What the owner sets up

1. **PostHog project**: in the existing US-cloud organization, create a project named **Scout** (US cloud,
   `us.posthog.com`). Leave session replay, autocapture and the web snippet off: Scout sends server-side events only.
   Turn on MCP Analytics if it is listed under products.
2. **Project API key** (Project settings → Project API key, `phc_...`; it can only write events):
   - Worker: `cd worker && npx wrangler secret put POSTHOG_KEY` (`POSTHOG_HOST` is already
     `https://us.i.posthog.com` in `wrangler.jsonc`).
   - Droplet: add `RW_POSTHOG_KEY=phc_...` (and `RW_POSTHOG_HOST=https://us.i.posthog.com`) to
     `/etc/route-watch.env`, then restart `route-watch-server` and `route-watch-collector`. Remove any old
     `RW_POSTHOG_KEY` that points at another project first.
   - `TELEMETRY_SALT` (Worker) / `RW_TELEMETRY_SALT` (droplet) must already be set; they salt the anonymous ids.
3. **Dashboard**: with a personal API key (scopes `dashboard:write`, `insight:write`, `query:read`; the `hog` CLI login
   in `~/.posthog/credentials.json` works if it can reach the Scout project):

   ```bash
   export SCOUT_POSTHOG_PROJECT_ID=<the new project id>
   uv run ops/posthog_dashboard.py --dry-run     # look at the spec
   uv run ops/posthog_dashboard.py               # creates/updates the "Scout" dashboard (idempotent)
   ```

   The ops page (`ops/serve.py`, "Usage (24 h)") reads the same headline numbers from PostHog when
   `SCOUT_POSTHOG_PROJECT_ID` and a personal key are present, and falls back to the droplet's own `client_log` otherwise.
   There is no default project id on purpose: a personal key can reach the org's other projects.

### Dashboard spec ("Scout")

All counts are `sum(weight)`; HogQL in `ops/posthog_dashboard.py`.

| insight | shows |
|---|---|
| Daily MCP calls by tool | `$mcp_tool_call` per day, by `tool` (30 d) |
| Daily MCP calls by client | same, by `client_family` |
| Unique daily users (rotating ids) | distinct ids and MCP sessions per day (ids rotate daily: AI platforms on shared egress count as few ids, sessions count conversations) |
| Landing views → Copy MCP URL | weighted `/` views, copy clicks and the share of daily ids that viewed and copied |
| Assistant tab chosen | `ui_click` `assistant_tab` by value |
| Top routes / passes / regions (7 d) | `key_kind`, `key` |
| Error rate & stale-answer rate | % of tool calls with `$mcp_is_error`, % answered from a stale snapshot |
| Rate-limit hits | `rate_limited` by `limiter` |
| Upstream blocks & errors | `upstream_blocked` / `upstream_error` by host and status (7 d) |
| Page views by page & referrer (7 d) | template, referrer domain, device |
| REST requests by endpoint (7 d) | endpoint, status, avg latency |
| Monthly event volume (budget) | raw events this month vs the 1M free tier |

## Tests

- Worker: `worker/test/analytics.test.ts` (no-op without key, MCP Analytics shape, canonical keys only, free text
  dropped, page-view properties, sampling + weight, per-isolate cap, `rate_limited`, `/t` allowlist, PostHog down).
- Droplet: `tests/test_analytics.py` (same rules, ASGI middleware, upstream throttling), `tests/test_feedback.py`.

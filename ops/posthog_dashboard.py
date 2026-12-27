# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Create (or update) the "Scout" dashboard in PostHog from the spec below, and run its headline queries.

    uv run ops/posthog_dashboard.py --dry-run                 # print the spec, no network
    uv run ops/posthog_dashboard.py --project 123456          # create/update the dashboard in project 123456
    uv run ops/posthog_dashboard.py --project 123456 --headline   # print the headline numbers (ops page uses this)

Needs a PostHog PERSONAL API key (phx_..., scopes: dashboard:write, insight:write, query:read) in
POSTHOG_PERSONAL_API_KEY (or HOG_PERSONAL_API_KEY, or the `hog` CLI login in ~/.posthog/credentials.json), and the
Scout project id in --project or SCOUT_POSTHOG_PROJECT_ID. There is deliberately no default project: a personal key
can reach other projects of the same org. Host: POSTHOG_API_HOST (default https://us.posthog.com).

Event schema: docs/ANALYTICS.md. Counts use sum(weight) because frames / page views / REST are sampled.
Idempotent: insights are matched by name on the dashboard and updated in place.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DASHBOARD = "Scout"
DESCRIPTION = "Scout MCP + website usage (server-side, anonymous; docs/ANALYTICS.md). Counts are sum(weight)."
W = "sum(toFloat(ifNull(properties.weight, 1)))"
D7 = "timestamp > now() - INTERVAL 7 DAY"
D30 = "timestamp > now() - INTERVAL 30 DAY"
SCOUT_EVENTS = ("'$mcp_tool_call','$mcp_initialize','rest_request','page_view','ui_click','feedback_submitted'")

# name, description, HogQL, display (PostHog DataVisualizationNode display type)
INSIGHTS: list[dict] = [
    {"name": "Daily MCP calls by tool", "display": "ActionsLineGraph",
     "description": "Tool calls a day (MCP + REST tool endpoints), by tool.",
     "hogql": f"SELECT toDate(timestamp) AS day, properties.tool AS tool, {W} AS calls FROM events "
              f"WHERE event = '$mcp_tool_call' AND {D30} GROUP BY day, tool ORDER BY day, calls DESC"},
    {"name": "Daily MCP calls by client", "display": "ActionsLineGraph",
     "description": "grok / chatgpt / claude / other (User-Agent or clientInfo family label).",
     "hogql": f"SELECT toDate(timestamp) AS day, properties.client_family AS client, {W} AS calls FROM events "
              f"WHERE event = '$mcp_tool_call' AND {D30} GROUP BY day, client ORDER BY day"},
    {"name": "Unique daily users (rotating ids)", "display": "ActionsLineGraph",
     "description": "Distinct anonymous ids a day. Ids rotate daily, so only daily uniques are meaningful; AI platforms "
                    "calling from shared egress count as few ids (see MCP sessions for those).",
     "hogql": f"SELECT toDate(timestamp) AS day, uniq(distinct_id) AS users, "
              f"uniqIf(properties.$session_id, event = '$mcp_tool_call') AS mcp_sessions FROM events "
              f"WHERE event IN ({SCOUT_EVENTS}) AND {D30} GROUP BY day ORDER BY day"},
    {"name": "Landing views -> Copy MCP URL", "display": "ActionsTable",
     "description": "Weighted landing page views, Copy clicks and the share of daily ids that viewed and then copied.",
     "hogql": "SELECT toDate(timestamp) AS day, "
              "sumIf(toFloat(ifNull(properties.weight, 1)), event = 'page_view' AND properties.path = '/') AS landing_views, "
              "countIf(event = 'ui_click' AND properties.action IN ('copy_mcp_url', 'copy_cc_cmd')) AS copies, "
              "round(100 * uniqIf(distinct_id, event = 'ui_click' AND properties.action IN ('copy_mcp_url', 'copy_cc_cmd')) "
              "/ greatest(1, uniqIf(distinct_id, event = 'page_view' AND properties.path = '/')), 1) AS conversion_pct "
              f"FROM events WHERE event IN ('page_view', 'ui_click') AND {D30} GROUP BY day ORDER BY day"},
    {"name": "Assistant tab chosen", "display": "ActionsBarValue",
     "description": "Which setup tab people open on the landing page.",
     "hogql": f"SELECT properties.value AS tab, count() AS clicks FROM events WHERE event = 'ui_click' "
              f"AND properties.action = 'assistant_tab' AND {D30} GROUP BY tab ORDER BY clicks DESC"},
    {"name": "Top routes / passes / regions (7d)", "display": "ActionsTable",
     "description": "Configured keys asked about. Free text is never sent: unknown places show as 'other'.",
     "hogql": f"SELECT properties.key_kind AS kind, properties.key AS key, {W} AS calls FROM events "
              f"WHERE event = '$mcp_tool_call' AND properties.key IS NOT NULL AND {D7} GROUP BY kind, key ORDER BY calls DESC LIMIT 25"},
    {"name": "Error rate & stale-answer rate", "display": "ActionsLineGraph",
     "description": "Share of tool calls that failed, and that answered from a stale snapshot.",
     "hogql": "SELECT toDate(timestamp) AS day, "
              "round(100 * sumIf(toFloat(ifNull(properties.weight, 1)), properties.$mcp_is_error = true) / greatest(1, " + W + "), 2) AS error_pct, "
              "round(100 * sumIf(toFloat(ifNull(properties.weight, 1)), properties.stale = true) / greatest(1, " + W + "), 2) AS stale_pct "
              f"FROM events WHERE event = '$mcp_tool_call' AND {D30} GROUP BY day ORDER BY day"},
    {"name": "Rate-limit hits", "display": "ActionsLineGraph",
     "description": "429s by limiter (mcp / rest / frame / drive / public).",
     "hogql": f"SELECT toDate(timestamp) AS day, properties.limiter AS limiter, {W} AS hits FROM events "
              f"WHERE event = 'rate_limited' AND {D30} GROUP BY day, limiter ORDER BY day"},
    {"name": "Upstream blocks & errors", "display": "ActionsTable",
     "description": "Agency feeds answering 403/429 (blocked) or 5xx/network errors, from the droplet collector (throttled: "
                    "at most one event per host per 10 min, so this counts bad 10-minute windows).",
     "hogql": f"SELECT event, properties.host AS host, properties.status AS status, count() AS windows FROM events "
              f"WHERE event IN ('upstream_blocked', 'upstream_error') AND {D7} GROUP BY event, host, status ORDER BY windows DESC LIMIT 30"},
    {"name": "Page views by page & referrer (7d)", "display": "ActionsTable",
     "description": "Server-counted page views (templates only), referrer domain, device class.",
     "hogql": f"SELECT properties.path AS page, properties.referrer_domain AS referrer, properties.device AS device, {W} AS views "
              f"FROM events WHERE event = 'page_view' AND {D7} GROUP BY page, referrer, device ORDER BY views DESC LIMIT 30"},
    {"name": "REST requests by endpoint (7d)", "display": "ActionsTable",
     "description": "/api/v1 and public JSON endpoints, with status.",
     "hogql": f"SELECT properties.endpoint AS endpoint, properties.status AS status, {W} AS requests, "
              f"round(avg(toFloat(properties.latency_ms))) AS avg_ms FROM events WHERE event = 'rest_request' AND {D7} "
              f"GROUP BY endpoint, status ORDER BY requests DESC LIMIT 30"},
    {"name": "Monthly event volume (budget)", "display": "BoldNumber",
     "description": "Raw events this month across Scout (PostHog free tier: 1M).",
     "hogql": "SELECT count() FROM events WHERE timestamp >= toStartOfMonth(now()) AND "
              "(properties.$mcp_server_name = 'scout' OR properties.surface IS NOT NULL OR properties.service = 'scout')"},
]

# headline numbers for the ops page (last 24 h)
HEADLINE = {
    "mcp_calls_24h": f"SELECT {W} FROM events WHERE event = '$mcp_tool_call' AND timestamp > now() - INTERVAL 1 DAY",
    "mcp_errors_24h": f"SELECT sumIf(toFloat(ifNull(properties.weight, 1)), properties.$mcp_is_error = true) FROM events "
                      "WHERE event = '$mcp_tool_call' AND timestamp > now() - INTERVAL 1 DAY",
    "mcp_sessions_24h": "SELECT uniq(properties.$session_id) FROM events WHERE event = '$mcp_tool_call' AND timestamp > now() - INTERVAL 1 DAY",
    "users_24h": f"SELECT uniq(distinct_id) FROM events WHERE event IN ({SCOUT_EVENTS}) AND timestamp > now() - INTERVAL 1 DAY",
    "landing_views_24h": f"SELECT {W} FROM events WHERE event = 'page_view' AND properties.path = '/' AND timestamp > now() - INTERVAL 1 DAY",
    "copies_24h": "SELECT count() FROM events WHERE event = 'ui_click' AND properties.action IN ('copy_mcp_url','copy_cc_cmd') "
                  "AND timestamp > now() - INTERVAL 1 DAY",
    "rate_limited_24h": f"SELECT {W} FROM events WHERE event = 'rate_limited' AND timestamp > now() - INTERVAL 1 DAY",
    "upstream_blocked_24h": "SELECT count() FROM events WHERE event = 'upstream_blocked' AND timestamp > now() - INTERVAL 1 DAY",
    "events_this_month": INSIGHTS[-1]["hogql"],
}
TOOLS_24H = (f"SELECT properties.tool AS tool, properties.client_family AS client, {W} AS calls FROM events "
             "WHERE event = '$mcp_tool_call' AND timestamp > now() - INTERVAL 1 DAY GROUP BY tool, client ORDER BY calls DESC LIMIT 20")


def personal_key() -> str | None:
    for k in ("POSTHOG_PERSONAL_API_KEY", "HOG_PERSONAL_API_KEY"):
        if os.environ.get(k):
            return os.environ[k]
    f = Path.home() / ".posthog" / "credentials.json"
    try:
        tok = json.loads(f.read_text()).get("token")
        return tok if isinstance(tok, str) and tok.startswith("phx_") else None
    except (OSError, ValueError):
        return None


def project_id(arg: str | None = None) -> str | None:
    return arg or os.environ.get("SCOUT_POSTHOG_PROJECT_ID") or None


def host() -> str:
    return os.environ.get("POSTHOG_API_HOST", "https://us.posthog.com").rstrip("/")


def api(method: str, path: str, key: str, body: dict | None = None, timeout: float = 30):
    req = urllib.request.Request(f"{host()}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def query(sql: str, key: str, project: str) -> list[list]:
    r = api("POST", f"/api/projects/{project}/query/", key, {"query": {"kind": "HogQLQuery", "query": sql}, "name": "scout-ops"})
    return r.get("results") or []


def headline(key: str, project: str) -> dict:
    out: dict = {}
    for name, sql in HEADLINE.items():
        try:
            rows = query(sql, key, project)
            v = rows[0][0] if rows and rows[0] else 0
            out[name] = round(float(v or 0))
        except Exception as e:  # noqa: BLE001
            out[name] = None
            out.setdefault("errors", {})[name] = str(e)[:160]
    try:
        out["tools_24h"] = [{"tool": t, "client": c, "calls": round(float(n or 0))} for t, c, n in query(TOOLS_24H, key, project)]
    except Exception as e:  # noqa: BLE001
        out["tools_24h"] = []
        out.setdefault("errors", {})["tools_24h"] = str(e)[:160]
    return out


def _insight_body(spec: dict, dashboard_id: int) -> dict:
    return {"name": spec["name"], "description": spec["description"], "dashboards": [dashboard_id],
            "query": {"kind": "DataVisualizationNode", "source": {"kind": "HogQLQuery", "query": spec["hogql"]},
                      "display": spec["display"]}}


def apply(key: str, project: str) -> dict:
    p = f"/api/projects/{project}"
    dashes = api("GET", f"{p}/dashboards/?limit=200", key).get("results", [])
    dash = next((d for d in dashes if d.get("name") == DASHBOARD and not d.get("deleted")), None)
    if not dash:
        dash = api("POST", f"{p}/dashboards/", key, {"name": DASHBOARD, "description": DESCRIPTION, "pinned": True})
    existing = {i.get("name"): i for i in api("GET", f"{p}/insights/?dashboards=[{dash['id']}]&limit=200", key).get("results", [])}
    done = []
    for spec in INSIGHTS:
        body = _insight_body(spec, dash["id"])
        if spec["name"] in existing:
            api("PATCH", f"{p}/insights/{existing[spec['name']]['id']}/", key, body)
            done.append(("updated", spec["name"]))
        else:
            api("POST", f"{p}/insights/", key, body)
            done.append(("created", spec["name"]))
    return {"dashboard_id": dash["id"], "url": f"{host()}/project/{project}/dashboard/{dash['id']}", "insights": done}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", help="Scout's PostHog project id (or SCOUT_POSTHOG_PROJECT_ID)")
    ap.add_argument("--dry-run", action="store_true", help="print the dashboard spec and exit (no network)")
    ap.add_argument("--headline", action="store_true", help="print the 24 h headline numbers as JSON")
    a = ap.parse_args(argv)
    if a.dry_run:
        print(json.dumps({"dashboard": DASHBOARD, "description": DESCRIPTION, "insights": INSIGHTS, "headline": HEADLINE}, indent=1))
        return 0
    key, project = personal_key(), project_id(a.project)
    if not key or not project:
        print("need a personal API key (POSTHOG_PERSONAL_API_KEY / hog login) and --project / SCOUT_POSTHOG_PROJECT_ID; see docs/ANALYTICS.md",
              file=sys.stderr)
        return 2
    try:
        print(json.dumps(headline(key, project) if a.headline else apply(key, project), indent=1))
    except urllib.error.HTTPError as e:
        print(f"PostHog API error {e.code}: {e.read()[:300]!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

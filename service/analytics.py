"""Product analytics schema for the droplet (same events as worker/src/analytics.ts; docs/ANALYTICS.md).

Sends through telemetry.capture (batched background thread; no-op without RW_POSTHOG_KEY). Privacy rules enforced
here, not by callers:
- anonymous only: distinct ids come from telemetry.anon_id (salted, daily-rotating hash); raw IP / UA never sent
- per-event property allowlist (SCHEMA); string values must be short tokens (keys, enums, path templates, hosts),
  so free text (places, messages, errors with user input) cannot pass; no coordinates
- sampled per event type (RATES, RW_ANALYTICS_SAMPLE="event=rate,..."), every event carries weight = 1/rate
- MCP tool calls / session starts go out as PostHog MCP Analytics events ($mcp_tool_call / $mcp_initialize)

Never raises, never blocks.
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse

COMMON = ("surface", "client_family", "country", "colo", "session", "weight")
SCHEMA: dict[str, tuple[str, ...]] = {
    "mcp_tool_call": ("tool", "ok", "error_code", "latency_ms", "cache_hit", "snapshot", "stale", "key", "key_kind"),
    "mcp_session_start": ("protocol",),
    "rest_request": ("endpoint", "method", "status", "latency_ms", "tool", "cache_hit"),
    "page_view": ("path", "format", "status", "referrer_domain", "car_mode", "device", "cache_hit"),
    "frame_served": ("kind", "status", "cache_hit", "format", "width"),
    "feedback_submitted": ("kind", "tool", "via", "has_route", "has_location", "matched"),
    "rate_limited": ("limiter", "endpoint"),
    "ui_click": ("action", "value", "path"),
    "route_watch": ("action", "watch_kind", "ok"),
    "upstream_blocked": ("host", "status"),
    "upstream_error": ("host", "status"),
}
RATES: dict[str, float] = {
    "mcp_tool_call": 1.0, "mcp_session_start": 1.0, "rest_request": 0.25, "page_view": 0.5, "frame_served": 0.01,
    "feedback_submitted": 1.0, "rate_limited": 0.1, "ui_click": 1.0, "route_watch": 1.0,
    "upstream_blocked": 1.0, "upstream_error": 1.0,  # these two are throttled per host instead (upstream())
}
BOT_FACTOR = 0.1
UPSTREAM_EVERY_S = 600  # at most one upstream event per host+kind per 10 minutes
MCP_SERVER_NAME, MCP_SERVER_VERSION = "scout", "1"
_TOKEN = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_MCP_ERROR_TYPES = {"validation", "permission", "missing_context", "timeout", "rate_limited", "api_4xx", "api_5xx",
                    "cancelled", "input_required", "internal"}
_rand = random.random


def _tel():
    """The current telemetry module (looked up per call so a re-imported telemetry, e.g. in tests, is honored)."""
    import telemetry  # noqa: PLC0415
    return telemetry


def _rates() -> dict[str, float]:
    out = dict(RATES)
    for part in os.environ.get("RW_ANALYTICS_SAMPLE", "").split(","):
        k, _, v = part.partition("=")
        k = k.strip()
        try:
            if k in out and v.strip():
                out[k] = min(1.0, max(0.0, float(v)))
        except ValueError:
            pass
    return out


def sanitize(event: str, props: dict) -> dict:
    allowed = set(COMMON) | set(SCHEMA.get(event, ()))
    out = {}
    for k, v in (props or {}).items():
        if k not in allowed or v is None:
            continue
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (int, float)):
            if v == v and abs(v) != float("inf"):
                out[k] = round(v, 2)
        elif isinstance(v, str) and _TOKEN.match(v.strip()):
            out[k] = v.strip()
    return out


def mcp_error_type(code) -> str:
    c = str(code or "")
    if c in _MCP_ERROR_TYPES:
        return c
    if c in ("unavailable", "upstream"):
        return "api_5xx"
    if c in ("not_found", "invalid_request"):
        return "validation"
    return "Error"


def to_wire(event: str, p: dict, session: str | None = None) -> tuple[str, dict]:
    """Tool calls / session starts in PostHog MCP Analytics shape (plus our own properties)."""
    if event not in ("mcp_tool_call", "mcp_session_start"):
        return event, p
    base = {**p, "$mcp_source": "posthog_mcp_analytics", "$mcp_server_name": MCP_SERVER_NAME,
            "$mcp_server_version": MCP_SERVER_VERSION, "$mcp_client_name": p.get("client_family") or "other",
            "$session_id": f"ses_{session or 'none'}"}
    if event == "mcp_session_start":
        return "$mcp_initialize", {**base, "$mcp_protocol_version": p.get("protocol")}
    err = p.get("ok") is False
    out = {**base, "$mcp_tool_name": p.get("tool"), "$mcp_resource_name": p.get("tool"), "$mcp_is_error": err,
           "$mcp_duration_ms": p.get("latency_ms") or 0}
    if err:
        out["$mcp_error_type"] = mcp_error_type(p.get("error_code"))
        out["$mcp_error_message"] = str(p.get("error_code") or "tool_error")
    return "$mcp_tool_call", out


def track(event: str, props: dict | None = None, distinct_id: str | None = None, force: bool = False) -> bool:
    """Sample, sanitize and queue one event. Returns True when queued."""
    try:
        if not _tel().enabled() or event not in SCHEMA:
            return False
        props = dict(props or {})
        rate = 1.0 if force else _rates().get(event, 1.0)
        if event == "page_view" and props.get("device") == "bot":
            rate *= BOT_FACTOR
        if rate <= 0 or _rand() >= rate:
            return False
        clean = sanitize(event, {"surface": "origin", **props, "weight": round(1 / rate, 2)})
        did = distinct_id or _tel().DISTINCT
        name, wire = to_wire(event, clean, clean.get("session") or (did if distinct_id else None))
        _tel().capture(name, wire, distinct_id=did)
        return True
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------------------------------------------------------------- labels


def client_family(ua: str | None = "", client_info_name: str | None = "") -> str:
    s = f"{ua or ''} {client_info_name or ''}".lower()
    if re.search(r"grok|xai\b|x\.ai", s):
        return "grok"
    if "openai" in s or "chatgpt" in s:
        return "chatgpt"
    if "claude" in s or "anthropic" in s:
        return "claude"
    return "other"


def device_class(ua: str | None) -> str:
    ua = ua or ""
    if re.search(r"tesla|qtcarbrowser", ua, re.I):
        return "car"
    if not ua or re.search(r"bot|crawl|spider|slurp|preview|facebookexternalhit|curl|wget|python|httpx|node-fetch|go-http|headless", ua, re.I):
        return "bot"
    if re.search(r"ipad|tablet", ua, re.I):
        return "tablet"
    if re.search(r"mobi|iphone|android", ua, re.I):
        return "mobile"
    return "desktop"


def referrer_domain(ref: str | None, own_host: str = "") -> str:
    if not ref:
        return "direct"
    try:
        h = (urlparse(ref).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return "other"
    if not h:
        return "direct"
    if own_host and h == own_host.lower().split(":")[0].removeprefix("www."):
        return "internal"
    return h if _TOKEN.match(h) else "other"


_PAGES = {"/", "/routes", "/map", "/cams", "/docs", "/llms.txt", "/llms-full.txt"}
_REST = {"/api/sign", "/api/state", "/api/search", "/api/chain-controls", "/cams.json", "/api/coverage", "/api/changelog"}


def classify_path(path: str) -> tuple[str, str, str | None] | None:
    """(event, template, format) for counted paths; None for internal/admin/assets/probes."""
    p = path.rstrip("/") or "/"
    fmt = None
    if p.endswith(".md") and not p.startswith("/api/"):
        fmt, p = "md", (p[:-3] or "/")
    if p.startswith("/f/"):
        return "frame_served", "/f/:frame", None
    if re.match(r"^/cam/[^/]+/latest", p):
        return "frame_served", "/cam/:id/latest", None
    if re.match(r"^/cam/[^/]+/[^/]+$", p):  # droplet: /cam/{cid}/{name}
        return "frame_served", "/cam/:id/latest", None
    if p in _REST or p.startswith("/api/v1"):
        if p.startswith("/api/v1/"):
            seg = p.split("/")[1:]
            p = "/" + "/".join(s for s in seg[:3] if _TOKEN.match(s)) + ("/:id" if len(seg) > 3 else "")
        return "rest_request", p, None
    if p in _PAGES:
        return "page_view", p, fmt
    if re.match(r"^/r/[a-z0-9_-]{1,64}$", p):
        return "page_view", "/r/:region", fmt
    if re.match(r"^/docs/[a-z0-9_-]{1,64}$", p):
        return "page_view", "/docs/:page", fmt
    return None


_ROUTE_KEYS: set[str] | None = None


def _route_keys() -> set[str]:
    global _ROUTE_KEYS
    if _ROUTE_KEYS is None:
        try:
            root = Path(__file__).resolve().parent.parent
            d = json.loads((root / "config" / "routes.json").read_text())
            _ROUTE_KEYS = {str(k).lower() for k in (d.get("routes") or {})}
        except Exception:  # noqa: BLE001
            _ROUTE_KEYS = set()
    return _ROUTE_KEYS


def canonical_route(raw) -> str | None:
    """A configured route key, or "other" (never the text the caller typed)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    q = raw.strip().lower()
    return q if q in _route_keys() else "other"


def upstream(host: str, status: int | None) -> bool:
    """upstream_blocked (403/429) or upstream_error (5xx / network), at most once per host+kind per 10 min."""
    try:
        if not _tel().enabled() or not host:
            return False
        kind = "upstream_blocked" if status in (403, 429) else "upstream_error"
        if not _tel().throttle(f"{kind}:{host}", UPSTREAM_EVERY_S):
            return False
        return track(kind, {"host": host.lower()[:64], "status": int(status or 0)}, force=True)
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------------------------------------------------------------- ASGI middleware


class AnalyticsMiddleware:
    """Counts page views / REST / frames / 429s served directly by the droplet (before the Worker fronts the site).
    /internal/* (the Worker's own calls), /admin and /mcp are skipped: the Worker or the tool audit counts those."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not _tel().enabled():
            return await self.app(scope, receive, send)
        path = scope.get("path") or "/"
        if path.startswith(("/internal/", "/admin", "/health")):
            return await self.app(scope, receive, send)
        t0 = time.monotonic()
        status = {"code": 0}

        async def _send(msg):
            if msg.get("type") == "http.response.start":
                status["code"] = msg.get("status", 0)
            await send(msg)

        try:
            await self.app(scope, receive, _send)
        finally:
            try:
                observe(scope, status["code"], round((time.monotonic() - t0) * 1000))
            except Exception:  # noqa: BLE001
                pass


def _headers(scope) -> dict:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}


def observe(scope, status: int, latency_ms: int):
    path = scope.get("path") or "/"
    h = _headers(scope)
    peer = (scope.get("client") or (None,))[0]
    aid = _tel().anon_id(h, peer=peer)
    country = (h.get("cf-ipcountry") or "").upper() or None
    if status == 429:
        lim = "mcp" if path.rstrip("/").endswith("/mcp") else "frame" if path.startswith(("/f/", "/cam/")) else "public"
        c = classify_path(path)
        track("rate_limited", {"limiter": lim, "endpoint": c[1] if c else ("/mcp" if lim == "mcp" else "other"), "country": country}, aid)
        return
    if path.rstrip("/").endswith("/mcp"):
        return
    c = classify_path(path)
    if not c:
        return
    event, template, fmt = c
    method = scope.get("method", "GET")
    if event == "page_view":
        if method == "HEAD" or not (status < 300 or status in (304, 404)):
            return
        ua = h.get("user-agent", "")
        dev = device_class(ua)
        qs = (scope.get("query_string") or b"").decode("latin-1")
        track("page_view", {"path": template, "format": fmt or ("md" if "text/markdown" in h.get("accept", "") else "html"),
                            "status": status, "referrer_domain": referrer_domain(h.get("referer"), h.get("host", "")),
                            "car_mode": dev == "car" or "car=1" in qs.split("&"), "device": dev, "country": country}, aid)
    elif event == "rest_request":
        track("rest_request", {"endpoint": template, "method": method, "status": status, "latency_ms": latency_ms, "country": country}, aid)
    else:
        ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else None
        track("frame_served", {"kind": "frame" if template == "/f/:frame" else "latest", "status": status,
                               "format": "jpg" if ext == "jpeg" else ext}, aid)

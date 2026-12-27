"""service/analytics.py: event schema, privacy allowlist, sampling, MCP Analytics shape, ASGI middleware, no-op."""
import asyncio
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
PERSONAL = ("203.0.113", "Mozilla", "Main St", "my house", "38.12345")


@pytest.fixture
def an(monkeypatch):
    monkeypatch.setenv("RW_POSTHOG_KEY", "phc_test")
    monkeypatch.setenv("RW_TELEMETRY_SALT", "salt")
    monkeypatch.delenv("RW_ANALYTICS_SAMPLE", raising=False)
    for m in ("telemetry", "analytics"):
        sys.modules.pop(m, None)
    if os.path.join(ROOT, "service") not in sys.path:
        sys.path.insert(0, os.path.join(ROOT, "service"))
    import analytics
    import telemetry
    sent = []
    monkeypatch.setattr(telemetry, "capture", lambda ev, props=None, distinct_id=None: sent.append((ev, props, distinct_id)))
    analytics._rand = lambda: 0.0
    analytics.sent = sent
    return analytics


def _anonymous(sent):
    for ev, props, did in sent:
        blob = json.dumps([ev, props, did])
        assert not any(p in blob for p in PERSONAL), blob
        for k in props:
            assert k not in ("ip", "ua", "user_agent", "lat", "lon", "message", "contact", "query", "error")


def test_noop_without_key(monkeypatch):
    monkeypatch.delenv("RW_POSTHOG_KEY", raising=False)
    for m in ("telemetry", "analytics"):
        sys.modules.pop(m, None)
    sys.path.insert(0, os.path.join(ROOT, "service"))
    import analytics
    assert analytics.track("page_view", {"path": "/"}) is False
    assert analytics.upstream("example.com", 403) is False


def test_tool_call_mcp_analytics_shape(an):
    assert an.track("mcp_tool_call", {"tool": "route_status", "ok": True, "latency_ms": 42, "surface": "public",
                                      "key": an.canonical_route("i80"), "key_kind": "route", "args": {"x": "Main St"}},
                    distinct_id="abcdef0123456789")
    ev, p, did = an.sent[-1]
    assert ev == "$mcp_tool_call" and did == "abcdef0123456789"
    assert p["$mcp_source"] == "posthog_mcp_analytics" and p["$mcp_tool_name"] == "route_status"
    assert p["$mcp_is_error"] is False and p["$mcp_duration_ms"] == 42 and p["$mcp_server_name"] == "scout"
    assert p["$session_id"] == "ses_abcdef0123456789" and p["key"] == "i80" and p["weight"] == 1
    assert "args" not in p and "$mcp_parameters" not in p and "$mcp_response" not in p
    an.track("mcp_tool_call", {"tool": "route_status", "ok": False, "error_code": "tool_error"}, distinct_id="x", force=True)
    p = an.sent[-1][1]
    assert p["$mcp_is_error"] is True and p["$mcp_error_type"] == "Error" and p["$mcp_error_message"] == "tool_error"
    _anonymous(an.sent)


def test_free_text_never_passes(an):
    assert an.canonical_route("the road behind 12 Main St") == "other"
    assert an.canonical_route(None) is None
    p = an.sanitize("page_view", {"path": "/r/:region", "referrer_domain": "my house", "lat": 38.12345, "device": "car"})
    assert p == {"path": "/r/:region", "device": "car"}
    for keys in an.SCHEMA.values():
        assert not set(keys) & {"lat", "lon", "ip", "ua", "message", "contact", "text"}


def test_sampling_and_weight(an, monkeypatch):
    monkeypatch.setenv("RW_ANALYTICS_SAMPLE", "frame_served=0.25")
    seq = iter([0.1, 0.9, 0.2, 0.3])
    an._rand = lambda: next(seq)
    got = [an.track("frame_served", {"kind": "frame"}) for _ in range(4)]
    assert got == [True, False, True, False]
    assert all(p["weight"] == 4 for _, p, _ in an.sent)


def test_upstream_throttled_per_host(an):
    assert an.upstream("511.example.gov", 403) is True
    assert an.upstream("511.example.gov", 403) is False
    assert an.upstream("511.example.gov", 503) is True
    assert [e[0] for e in an.sent] == ["upstream_blocked", "upstream_error"]
    assert an.sent[0][1] == {"surface": "origin", "host": "511.example.gov", "status": 403, "weight": 1}


def test_labels(an):
    assert an.client_family("openai-mcp/1.0") == "chatgpt"
    assert an.client_family("", "claude-ai") == "claude"
    assert an.client_family("Grok/2") == "grok"
    assert an.device_class("Mozilla/5.0 (X11) Tesla/2026.44") == "car"
    assert an.device_class("Googlebot") == "bot"
    assert an.referrer_domain("https://www.x.com/u/status/1?s=2", "scout.test") == "x.com"
    assert an.referrer_domain("https://scout.test/regions", "scout.test") == "internal"
    assert an.classify_path("/r/sierra-tahoe") == ("page_view", "/r/:region", None)
    assert an.classify_path("/internal/snapshot.json") is None
    assert an.classify_path("/api/v1/passes/donner")[1] == "/api/v1/passes/:id"


def test_middleware_counts_page_view(an):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = an.AnalyticsMiddleware(app)
    out = []

    async def send(m):
        out.append(m)

    async def receive():
        return {"type": "http.request"}

    def scope(path, qs=b"", ua=b"Mozilla/5.0 (iPhone)"):
        return {"type": "http", "path": path, "method": "GET", "query_string": qs, "client": ("203.0.113.9", 1),
                "headers": [(b"user-agent", ua), (b"referer", b"https://news.ycombinator.com/item?id=1"), (b"host", b"scout.test"),
                            (b"cf-ipcountry", b"US")]}

    asyncio.run(mw(scope("/r/sierra-tahoe", b"car=1"), receive, send))
    asyncio.run(mw(scope("/internal/snapshot.json"), receive, send))
    assert out[0]["status"] == 200
    (ev, p, did), = an.sent
    assert ev == "page_view" and p["path"] == "/r/:region" and p["car_mode"] is True and p["device"] == "mobile"
    assert p["referrer_domain"] == "news.ycombinator.com" and p["country"] == "US" and len(did) == 16
    _anonymous(an.sent)


def test_never_raises(an, monkeypatch):
    import telemetry

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(telemetry, "capture", boom)
    assert an.track("page_view", {"path": "/"}) is False

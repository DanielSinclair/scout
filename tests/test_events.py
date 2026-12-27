"""Condition events: rain detection, camera surface changes, subscriptions, the MCP Events poll feed and its HTTP wiring."""
import datetime as dt
import json
import os
import sys
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")


@pytest.fixture
def col(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("RW_DATA", d)
    monkeypatch.delenv("RW_PUSH_URL", raising=False)
    monkeypatch.delenv("RW_NTFY_URL", raising=False)
    monkeypatch.delenv("RW_POSTHOG_KEY", raising=False)
    for m in ("store", "collector", "catalog", "classify", "mcp_events", "telemetry", "server"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import collector
    pushed = []
    monkeypatch.setattr(collector, "push", pushed.append)
    collector.pushed = pushed
    yield collector


NOW = dt.datetime(2026, 12, 6, 18, tzinfo=dt.timezone.utc)


def hourly(rain, temp=45.0):
    t = [(NOW + dt.timedelta(hours=i - 2)).strftime("%Y-%m-%dT%H:00") for i in range(6)]
    return {"hourly": {"time": t, "rain": [rain] * 6, "showers": [0] * 6, "temperature_2m": [temp] * 6}}


def test_rain_segments_and_events(col):
    pts = [(m, (0, 0)) for m in (0, 40, 80, 120)]
    data = [hourly(0), hourly(0.05), hourly(0.3), hourly(0)]
    assert col.rain_segments(pts, data, NOW) == [(40, 80, 0.3, False)]
    c = col.store.connect()
    col.rain_check(c, "i80", pts, [hourly(0)] * 4, NOW)          # baseline: dry, no event
    col.rain_check(c, "i80", pts, data, NOW)                     # rain starts -> event + push
    col.rain_check(c, "i80", pts, data, NOW)                     # unchanged -> nothing
    col.rain_check(c, "i80", pts, [hourly(0)] * 4, NOW)          # stops -> event
    ev = c.execute("SELECT kind, severity, msg FROM cond_events ORDER BY id").fetchall()
    assert [e["kind"] for e in ev] == ["rain", "rain"]
    assert "HEAVY" in ev[0]["msg"] and ev[0]["severity"] == 2 and "stopped" in ev[1]["msg"]
    assert len(col.pushed) == 2


def test_freezing_rain_is_severity_3(col):
    c = col.store.connect()
    pts = [(0, (0, 0))]
    col.rain_check(c, "i80", pts, [hourly(0)], NOW)
    col.rain_check(c, "i80", pts, [hourly(0.05, temp=32)], NOW)
    assert c.execute("SELECT severity FROM cond_events").fetchone()["severity"] == 3


def test_camera_surface_change_pushes_only_when_subscribed_or_worse(col):
    c = col.store.connect()
    cam = {"id": "CA-x", "name": "Donner Summit", "mi": 554, "route": "i80"}
    col.camera_change(c, cam, True, "wet")
    col.camera_change(c, cam, True, "dry")            # better, not subscribed -> event, no push
    col.camera_change(c, cam, True, "snow_covered")   # worse to snow -> push
    assert len(col.pushed) == 1 and "dry -> snow_covered" in col.pushed[0]
    c.execute("INSERT INTO subscriptions VALUES ('CA-x', 5, '', 0)")
    c.commit()
    col.camera_change(c, cam, True, "slush")          # subscribed -> push even when improving
    col.camera_change(c, cam, False, None)            # subscribed feed goes unusable -> push
    assert len(col.pushed) == 3 and "unusable" in col.pushed[-1]
    kinds = [r["kind"] for r in c.execute("SELECT kind FROM cond_events ORDER BY id")]
    assert kinds == ["camera_surface", "camera_surface", "camera_surface", "camera_feed"]


def test_subscribed_camera_polled_beyond_cap(col):
    c = col.store.connect()
    c.execute("INSERT INTO cameras (id, state, name, lon, lat, url, active) VALUES ('UT-1','UT','Parleys',-111.7,40.7,'http://x/1.jpg',1)")
    c.execute("INSERT INTO subscriptions VALUES ('UT-1', 3, 'home', 0)")
    c.commit()
    col.CFG["MAX_WATCHED_CAMS"] = 0
    cams = col.watched_cameras(c)
    assert cams["UT-1"]["interval_min"] == 3 and cams["UT-1"]["sticky"] == 1


def test_events_poll_cursor_semantics(col):
    import mcp_events
    c = col.store.connect()
    first = mcp_events.poll({"name": "route.conditions_changed", "cursor": None})
    assert first["events"] == [] and first["nextPollMs"] > 0          # null cursor = from now
    col.cond_event(c, "rain", "rain now: mi 40-80", route="i80", severity=1)
    col.cond_event(c, "chain_control", "R-2 at Donner", route="i80", severity=3)
    col.cond_event(c, "rain", "rain now: x", route="ca70", severity=1)
    r = mcp_events.poll({"name": "route.conditions_changed", "cursor": first["cursor"], "arguments": {"route": "i80"}})
    assert [e["data"]["kind"] for e in r["events"]] == ["rain", "chain_control"]
    assert r["events"][0]["eventId"].startswith("ce-") and r["events"][0]["timestamp"].endswith("Z")
    again = mcp_events.poll({"name": "route.conditions_changed", "cursor": r["cursor"], "arguments": {"route": "i80"}})
    assert again["events"] == []                                       # cursor advanced past the ca70 event too
    sev = mcp_events.poll({"name": "route.conditions_changed", "cursor": "0", "arguments": {"min_severity": 3}})
    assert [e["data"]["message"] for e in sev["events"]] == ["R-2 at Donner"]
    page = mcp_events.poll({"name": "route.conditions_changed", "cursor": "0", "maxEvents": 2})
    assert page["hasMore"] and len(page["events"]) == 2
    with pytest.raises(mcp_events.RpcError) as e:
        mcp_events.poll({"name": "nope"})
    assert e.value.code == -32023


def test_events_extension_over_http(col, monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    import server
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        _http_checks(cl)


def _http_checks(cl):
    H = {"Authorization": "Bearer t0k", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    assert cl.post("/admin/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "events/list"}).status_code == 401
    lst = cl.post("/mcp", headers={k: v for k, v in H.items() if k != "Authorization"},  # public: no auth needed
                  json={"jsonrpc": "2.0", "id": 1, "method": "events/list"}).json()
    assert {e["name"] for e in lst["result"]["events"]} == {"route.conditions_changed", "camera.changed", "service.alert"}
    init = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).json()
    assert "io.modelcontextprotocol/events" in init["result"]["capabilities"]["extensions"]
    st = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 3, "method": "events/stream", "params": {"name": "camera.changed"}}).json()
    assert st["error"]["code"] == -32026
    tools = cl.post("/admin/mcp", headers=H, json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"}).json()
    names = {t["name"] for t in tools["result"]["tools"]}
    assert {"condition_events", "subscribe_camera", "unsubscribe_camera", "list_subscriptions", "mcp_activity"} <= names


def test_skills_extension(col, monkeypatch):
    import mcp_skills
    ls = mcp_skills.handle("skills/list", {})
    names = {s["frontmatter"]["name"] for s in ls["skills"]}
    assert {"route-safety-briefing", "winter-chain-controls", "condition-alerts"} <= names
    rb = next(s for s in ls["skills"] if s["frontmatter"]["name"] == "route-safety-briefing")
    assert rb["uri"] == "skill://route-safety-briefing/SKILL.md"
    assert any(r["uri"].endswith("references/decision-rules.md") for r in rb["resources"])
    assert all(r["digest"].startswith("sha256:") and len(r["digest"]) == 71 for r in rb["resources"])
    assert mcp_skills.handle("skills/get", {"uri": rb["uri"]})["skill"]["uri"] == rb["uri"]
    with pytest.raises(mcp_skills.RpcError):
        mcp_skills.handle("skills/get", {"uri": "skill://nope/SKILL.md"})
    d = mcp_skills.handle("resources/directory/read", {"uri": "skill://route-safety-briefing"})
    assert {"uri": "skill://route-safety-briefing/references", "name": "references", "mimeType": "inode/directory"} in d["resources"]
    with pytest.raises(mcp_skills.RpcError):
        mcp_skills.handle("resources/directory/read", {"uri": "skill://../../etc"})
    monkeypatch.setenv("RW_TOKEN", "t0k")
    import server
    from starlette.testclient import TestClient
    H = {"Authorization": "Bearer t0k", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        init = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).json()
        assert init["result"]["capabilities"]["extensions"]["io.modelcontextprotocol/skills"] == {"directoryRead": True}
        assert "resources" in init["result"]["capabilities"]
        rd = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                                              "params": {"uri": "skill://route-safety-briefing/SKILL.md"}}).json()
        txt = rd["result"]["contents"][0]["text"]
        assert txt.startswith("---") and "Images may only make the report worse" in txt
        lst = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 3, "method": "skills/list"}).json()
        assert len(lst["result"]["skills"]) >= 3


def test_requests_tools_and_endpoint(col, monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    import server
    pushed = []
    monkeypatch.setattr(server, "_push", pushed.append)
    assert "filed feature request #1" in server.request_feature("Add Idaho I-84 cameras", "Need cameras on I-84 for the Boise route alternative.", priority="high")
    assert "already open as feature request #1" in server.request_feature("add idaho i-84 cameras", "duplicate of the above request text")
    assert "required" in server.request_data_source("x", "y")
    assert "data-source request #2" in server.request_data_source("Nevada NDOT RWIS", "Road weather sensors on I-80 Nevada", url="https://nvroads.com")
    assert len(pushed) == 2 and "#1 [high]" in pushed[0]
    assert "#2 [data_source, normal, open]" in server.list_requests()
    server.update_request(1, "planned", "next week")
    assert "planned" in server.list_requests(status="all") and "-> next week" in server.list_requests(status="all")
    from starlette.testclient import TestClient
    H = {"Authorization": "Bearer t0k"}
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        assert cl.post("/api/requests", json={"kind": "feature", "title": "abcde", "details": "0123456789"}).status_code == 401
        r = cl.post("/api/requests", headers=H, json={"kind": "data_source", "title": "Caltrans D2 RWIS", "details": "Sensors for CA-70 / CA-36"})
        assert r.status_code == 201 and r.json()["id"] == 3
        assert cl.post("/api/requests", headers=H, json={"kind": "bogus"}).status_code == 400
        assert len(cl.get("/api/requests", headers=H).json()) == 3


def test_alert_queue_per_client(col, monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    import server
    c = col.store.connect()
    col.cond_event(c, "rain", "rain now: mi 40-80", route="i80", severity=1)
    col.cond_event(c, "chain_control", "R-2 at Donner", route="i80", severity=3)
    server.CLIENT.set("grok")
    out = server.get_alerts()
    assert out.startswith("2 new alert(s)") and out.splitlines()[1].startswith("!!! ")   # most severe first
    assert server.get_alerts() == "no new alerts"                                         # drained
    server.CLIENT.set("chatgpt@example")
    assert "2 new alert(s)" in server.get_alerts(peek=True)                               # separate queue
    assert "2 new alert(s)" in server.get_alerts()
    col.cond_event(c, "service", "official feed DOWN for i80", route="i80", severity=2)
    server.CLIENT.set("grok")
    assert "service sev 2" in server.get_alerts()
    import mcp_events
    r = mcp_events.poll({"name": "service.alert", "cursor": "0"})
    assert [e["data"]["kind"] for e in r["events"]] == ["service"]


def test_job_failure_raises_service_alert_once(col):
    def bad(c):
        raise RuntimeError("feed exploded")
    col.JOBS[:] = [("bad", bad, 0, 5)]
    col.CFG["LOOP_S"] = 0.2
    col.loop(max_ticks=8)
    c = col.store.connect()
    rows = c.execute("SELECT msg FROM cond_events WHERE kind='service'").fetchall()
    assert len(rows) == 1 and "feed exploded" in rows[0]["msg"] and "in a row" in rows[0]["msg"]


def test_single_job_failure_does_not_alert(col):
    n = {"i": 0}

    def flaky(c):
        n["i"] += 1
        if n["i"] == 1:
            raise TimeoutError("timed out")
        return {"ok": 1}
    col.JOBS[:] = [("flaky", flaky, 0, 5)]
    col.CFG["LOOP_S"] = 0.2
    col.loop(max_ticks=6)
    c = col.store.connect()
    assert c.execute("SELECT COUNT(*) n FROM cond_events WHERE kind='service'").fetchone()["n"] == 0

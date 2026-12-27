"""Scout public tier: anonymous /mcp exposes only read-only tools, /admin/mcp needs the bearer token, rate limits,
and pass_status leads with one speakable sentence."""
import json
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
ADMIN_ONLY = {"query_database", "mcp_activity", "list_requests", "list_trips", "machine_health",
              "add_camera", "add_provider", "watch_route", "upsert_route", "delete_route", "plan_route", "camera_snapshot",
              "refresh_now", "get_alerts", "save_trip", "usage_report", "list_feedback", "update_feedback"}
FEEDBACK_TOOLS = {"report_issue", "request_route", "request_data", "request_cameras", "report_station"}


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.setenv("RW_ADMIN_TOKEN", "adm1n")
    monkeypatch.setenv("RW_TOKEN", "legacy")
    for k in ("RW_PUSH_URL", "RW_NTFY_URL", "RW_POSTHOG_KEY", "RW_ACCESS_TEAM", "RW_ACCESS_AUD", "RW_FRAME_SECRET"):
        monkeypatch.delenv(k, raising=False)
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import server
    server.store.connect().close()  # create the schema (read-only connections need the file)
    return server


def _rpc(cl, path, method, params=None, headers=None, i=1):
    return cl.post(path, headers={**H, **(headers or {})}, json={"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}})


def test_public_tools_list_excludes_admin_tools(server):
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        r = _rpc(cl, "/mcp", "tools/list")
        assert r.status_code == 200
        tools = {t["name"]: t for t in r.json()["result"]["tools"]}
        assert not (set(tools) & ADMIN_ONLY)
        assert {"pass_status", "route_status", "road_conditions", "camera_frames", "ev_charge_plan"} <= set(tools)
        # every public tool is read-only except the three feedback tools, which are non-destructive writes
        writes = {n for n, t in tools.items() if not t["annotations"]["readOnlyHint"]}
        assert writes == FEEDBACK_TOOLS
        for n in FEEDBACK_TOOLS:
            a = tools[n]["annotations"]
            assert a["destructiveHint"] is False and a["idempotentHint"] is False and a["openWorldHint"] is False
        assert "vehicle" in tools["ev_charge_plan"]["inputSchema"]["properties"]
        # admin endpoint: everything, but only with the token (RW_TOKEN still works as an alias)
        assert _rpc(cl, "/admin/mcp", "tools/list").status_code == 401
        assert _rpc(cl, "/admin/mcp", "tools/list", headers={"Authorization": "Bearer wrong"}).status_code == 401
        for tok in ("adm1n", "legacy"):
            adm = _rpc(cl, "/admin/mcp", "tools/list", headers={"Authorization": f"Bearer {tok}"})
            assert adm.status_code == 200 and ADMIN_ONLY <= {t["name"] for t in adm.json()["result"]["tools"]}
        # calling an admin tool through the public endpoint fails
        bad = _rpc(cl, "/mcp", "tools/call", {"name": "query_database", "arguments": {"sql": "select 1"}}).json()
        assert bad.get("error") or bad["result"].get("isError")
        # public pages + API; mutating/admin API needs the token
        assert cl.get("/").status_code == 200 and cl.get("/map").status_code == 200 and cl.get("/health").status_code == 200
        st = cl.get("/api/state").json()
        assert st["watches"] == [] and set(st["health"]) <= {"status", "collector_alive", "collector_heartbeat"}
        assert cl.get("/api/requests").status_code == 401
        assert cl.post("/api/requests", json={"kind": "feature"}).status_code == 401
        assert cl.get("/api/requests", headers={"Authorization": "Bearer adm1n"}).status_code == 200


def test_public_restrictions(server, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_run_locked", lambda script, *a, **k: calls.append((script, a)) or "ran")
    tok = server.ENDPOINT.set("public")
    try:
        assert "No collected conditions" in server.road_conditions("i80", live=True)  # live is forced off
        with pytest.raises(ValueError, match="configured routes"):
            server.drive_timeline("2026-12-30 08:00", route="Reno, NV")
        server.ev_charge_plan(route="i80", vehicle="modely_lr")
        assert calls[-1][0] == "ev.py" and "--vehicle" in calls[-1][1] and "modely_lr" in calls[-1][1]
        assert server.ev_charge_plan(route="i80", vehicle="roadster").startswith("unknown vehicle")
    finally:
        server.ENDPOINT.reset(tok)


def test_subprocess_semaphore_busy(server, monkeypatch):
    monkeypatch.setattr(server, "SUBPROC_WAIT_PUBLIC_S", 0.05)
    for _ in range(server.MAX_SUBPROC):
        server._SUBPROC.acquire()
    tok = server.ENDPOINT.set("public")
    try:
        assert server._run("ev.py", "--route", "i80") == server.BUSY_MSG
    finally:
        server.ENDPOINT.reset(tok)
        for _ in range(server.MAX_SUBPROC):
            server._SUBPROC.release()


def test_rate_limit_429(server, monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setitem(server._buckets, "public", server.TokenBucket(3))
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        hdr = {"CF-Connecting-IP": "203.0.113.7"}
        codes = [_rpc(cl, "/mcp", "tools/list", headers=hdr, i=i).status_code for i in range(4)]
        assert codes == [200, 200, 200, 429]
        r = _rpc(cl, "/mcp", "tools/list", headers=hdr)
        assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1 and "rate limit" in r.json()["error"]["message"]
        # another client is unaffected, a new User-Agent does not reset the bucket, admin has its own budget
        assert _rpc(cl, "/mcp", "tools/list", headers={"CF-Connecting-IP": "203.0.113.8"}).status_code == 200
        assert _rpc(cl, "/mcp", "tools/list", headers={**hdr, "User-Agent": "other"}).status_code == 429
        assert _rpc(cl, "/admin/mcp", "tools/list", headers={**hdr, "Authorization": "Bearer adm1n"}).status_code == 200
        assert cl.get("/health", headers=hdr).status_code == 200  # probes are never limited


def _conditions(server, route, data):
    with server.contextlib.closing(server.db()) as c:
        c.execute("INSERT INTO conditions (route, ts, worst, n_r1, n_r2, n_r3, n_held, n_alerts, data) VALUES (?,?,?,?,?,?,?,?,?)",
                  (route, time.time() - 240, "R-2", 0, 1, 0, 0, 0, json.dumps(data)))
        now_h = time.strftime("%Y-%m-%dT%H:00", time.gmtime())
        c.execute("INSERT INTO weather (route, ts, mi, lat, lon, elev_ft, data) VALUES (?,?,?,?,?,?,?)",
                  (route, time.time() - 600, 548, 39.34, -120.34, 7100,
                   json.dumps({"time": [now_h], "temperature_2m": [27.2], "snowfall": [0.4], "precipitation": [0.05],
                               "wind_gusts_10m": [35], "weather_code": [73]})))
        c.commit()


def test_pass_status_speakable_first_line(server, monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setattr(server, "_pass_geo", lambda ll, max_off=2.0: [("i80", 550.0, 0.4)] if abs(ll[0] - 39.34) < 0.01 else [])
    _conditions(server, "i80", {"chain_controls": [
        {"mi": 548, "route": "80", "where": "Kingvale", "dir": "Westbound", "status": "R-2", "since": "2026-12-26T10:00"},
        {"mi": 548, "route": "80", "where": "Kingvale", "dir": "Eastbound", "status": "R-1", "since": "2026-12-26T10:00"},
        {"mi": 300, "route": "80", "where": "far away", "dir": "Westbound", "status": "R-3", "since": "x"}],
        "closures": [{"mi": 552, "type": "Lane", "active_now": True, "dir": "Eastbound", "where": "Soda Springs", "start": 0, "end": None},
                     {"mi": 556, "type": "Lane", "active_now": True, "dir": "Westbound", "where": "Donner Lake", "start": 0, "end": None}],
        "incidents": [], "nws_alerts": [{"from_mi": 500, "to_mi": 600, "event": "Winter Storm Warning", "ends": "Sat 10:00"}]})
    tok = server.ENDPOINT.set("public")
    try:
        res = server.pass_status("Donner Pass")
    finally:
        server.ENDPOINT.reset(tok)
    first = res.content[0].text.splitlines()[0]
    assert first.startswith("Donner Pass (I-80): chains required (4WD with snow tires exempt) westbound; snowing, 27°F; 2 lane closures")
    assert "Winter Storm Warning" in first and len(first) < 200
    assert res.structuredContent["route"] == "i80" and res.structuredContent["speakable"] == first
    # aliases, uncovered and unknown passes
    assert server.resolve_pass("mt. rose")[0] == "mt_rose" and server.resolve_pass("US-50")[0] == "echo"
    assert server.resolve_pass("I-80 summit")[0] == "sherman" and server.resolve_pass("eisenhower tunnel")[0] == "eisenhower"
    assert "not covered by Scout yet" in server.pass_status("snoqualmie").content[0].text.splitlines()[0]
    assert server.pass_status("narnia pass").content[0].text.startswith("I don't know a pass called")
    # over the public MCP endpoint: structured content + speakable first line
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        out = _rpc(cl, "/mcp", "tools/call", {"name": "pass_status", "arguments": {"pass_name": "donner"}}).json()["result"]
        assert out["content"][0]["text"].startswith("Donner Pass (I-80): chains required")
        assert out["structuredContent"]["covered"] is True


def test_pass_status_stale_data_is_unknown_not_clear(server, monkeypatch):
    """Regression: 20-day-old conditions once produced 'Donner Pass (I-80): no chain controls' while it was closed."""
    monkeypatch.setattr(server, "_pass_geo", lambda ll, max_off=2.0: [("i80", 550.0, 0.4)] if abs(ll[0] - 39.34) < 0.01 else [])
    _conditions(server, "i80", {"chain_controls": [], "closures": [], "incidents": [], "nws_alerts": []})
    with server.contextlib.closing(server.db()) as c:
        c.execute("UPDATE conditions SET ts=? WHERE route='i80'", (time.time() - 20 * 86400,))
        c.commit()
    tok = server.ENDPOINT.set("public")
    try:
        res = server.pass_status("donner")
    finally:
        server.ENDPOINT.reset(tok)
    first = res.content[0].text.splitlines()[0]
    assert "no chain controls" not in first and "no closures" not in first
    assert "unknown" in first and "hours old" in first and res.structuredContent.get("stale") is True

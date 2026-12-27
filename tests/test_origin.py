"""Origin API for the Cloudflare Worker (/internal/*), demand wiring and the region-page fallback on the droplet."""
import gzip
import json
import os
import sys
import tempfile
import time
import types

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
KEY = {"X-Scout-Origin-Key": "s3cret-origin"}
H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
FRAME = "20261226/cam1_101500.jpg"


@pytest.fixture
def server(monkeypatch):
    data = tempfile.mkdtemp()
    monkeypatch.setenv("RW_DATA", data)
    monkeypatch.setenv("RW_ADMIN_TOKEN", "adm1n")
    monkeypatch.setenv("RW_ORIGIN_KEY", "s3cret-origin")
    for k in ("RW_TOKEN", "RW_PUSH_URL", "RW_NTFY_URL", "RW_POSTHOG_KEY", "RW_FRAME_SECRET"):
        monkeypatch.delenv(k, raising=False)
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry", "demand"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import server
    c = server.store.connect()
    now = time.time()
    cc = [{"mi": 170, "route": "80", "where": "Kingvale", "dir": "E", "status": "R-2", "since": "2026-12-26 10:00"},
          {"mi": 150, "route": "80", "where": "Colfax", "dir": "W", "status": "R-0", "since": "2026-12-26 08:00"}]
    data_ = {"chain_controls": cc, "closures": [{"mi": 180, "route": "80", "where": "Donner Lake", "dir": "E", "type": "Full",
                                                "lanes": "2", "of_lanes": "2", "start": now - 600, "end": None, "active_now": True}],
             "nws_alerts": [{"from_mi": 160, "to_mi": 200, "event": "Winter Storm Warning", "severity": "Severe",
                             "headline": "WSW until Sat", "ends": "2026-12-27T10:00:00-08:00", "what": ""}],
             "incidents": [], "worst_reason": "R-2 at Kingvale"}
    c.execute("INSERT INTO conditions (route, ts, worst, n_alerts, data) VALUES ('i80', ?, 'R-2', 1, ?)", (now - 60, json.dumps(data_)))
    c.execute("INSERT INTO cameras (id, state, name, road, lat, lon, active) VALUES ('cam1', 'CA', 'Kingvale EB', 'I-80', 39.3, -120.4, 1)")
    c.execute("INSERT INTO route_cameras (route, geom, cam_id, mi, off_mi) VALUES ('i80', '', 'cam1', 170.2, 0.1)")
    c.execute("INSERT INTO frames (cam_id, ts, usable, confidence, flags, path, bytes) VALUES ('cam1', ?, 1, 'normal', '', ?, 4)",
              (now - 30, FRAME))
    hours = [time.strftime("%Y-%m-%dT%H:00", time.gmtime(now + 3600 * i)) for i in range(24)]
    wx = {"time": hours, "snowfall": [0.4] * 24, "temperature_2m": [25] * 24, "wind_gusts_10m": [45] * 24,
          "visibility": [800] * 24, "weather_code": [73] * 24, "precipitation": [0.1] * 24}
    c.execute("INSERT INTO weather VALUES ('i80', ?, 170, -120.4, 39.3, 7000, ?)", (now - 300, json.dumps(wx)))
    c.commit()
    c.close()
    os.makedirs(os.path.join(server.store.FRAMES, "20261226"))
    with open(os.path.join(server.store.FRAMES, FRAME), "wb") as f:
        f.write(b"\xff\xd8\xff\xd9")
    with open(os.path.join(data, "secret.jpg"), "wb") as f:  # outside the frames dir
        f.write(b"nope")
    return server


@pytest.fixture
def client(server):
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        yield cl


@pytest.fixture
def touched(server, monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "demand", types.SimpleNamespace(touch=lambda kind, key: calls.append((kind, key))))
    server._demand_mod.update(mod=None, checked=0.0)
    return calls


def test_origin_key_required(client, server, monkeypatch):
    for p in ("/internal/snapshot.json", "/internal/usage", f"/internal/frame/{FRAME}"):
        assert client.get(p).status_code == 404
        assert client.get(p, headers={"X-Scout-Origin-Key": "wrong"}).status_code == 404
        assert client.get(p, headers={"Authorization": "Bearer adm1n"}).status_code == 404  # admin token is not the origin key
        assert client.get(p, headers=KEY).status_code == 200
    assert client.post("/internal/demand", json={"kind": "route", "key": "i80"}).status_code == 404
    monkeypatch.delenv("RW_ORIGIN_KEY")  # unset key: everything 404, even an empty header
    assert client.get("/internal/snapshot.json", headers={"X-Scout-Origin-Key": ""}).status_code == 404


def test_snapshot_shape(client):
    r = client.get("/internal/snapshot.json", headers={**KEY, "Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert r.headers.get("content-encoding") == "gzip" and "max-age" in r.headers["cache-control"]
    s = r.json()  # httpx decodes gzip
    assert {"schema_version", "generated_at", "generated_ts", "routes", "regions", "data_sources", "attribution", "cold"} <= set(s)
    assert s["schema_version"] == 1 and s["generated_at"].endswith("Z")
    keys = [x["key"] for x in s["routes"]]
    assert keys == ["i80"]  # only warm/storm routes in full
    assert "us50" in {x["key"] for x in s["cold"]} and "i80" not in {x["key"] for x in s["cold"]}
    rt = s["routes"][0]
    assert {"key", "label", "states", "official", "checked_ts", "worst", "chain_controls", "closures", "alerts", "cameras",
            "weather", "sources"} <= set(rt)
    assert rt["worst"] == "R-2" and rt["official"] is True and "i80" in s["storm"]
    assert {"status", "mi", "road", "location", "dir"} <= set(rt["chain_controls"][0])
    assert rt["closures"][0]["full"] is True and rt["closures"][0]["active_now"] is True
    assert rt["alerts"][0]["event"] == "Winter Storm Warning" and rt["alerts"][0]["ends"]
    cam = rt["cameras"][0]
    assert {"id", "name", "road", "route_mile", "lat", "lon", "latest_frame"} <= set(cam)
    assert cam["latest_frame"]["path"] == FRAME and cam["latest_frame"]["usable"] is True and cam["latest_frame"]["flags"] == []
    pt = rt["weather"]["points"][0]
    assert {"mi", "now", "temp_f", "snow_next_12h_in", "max_gust_next_12h_mph", "min_visibility_mi"} <= set(pt)
    assert pt["now"] == "snowing" and pt["min_visibility_mi"] == 0.5
    assert s["regions"] and {"key", "name"} <= set(s["regions"][0])
    # schema file from the Worker agent, when present: every required top-level / route key is there
    sp = os.path.join(ROOT, "worker", "snapshot.schema.json")
    if os.path.exists(sp):
        schema = json.load(open(sp))
        assert set(schema.get("required", [])) <= set(s)
        rs = schema.get("properties", {}).get("routes", {}).get("items", {})
        if "$ref" in rs:
            rs = schema.get("$defs", schema.get("definitions", {})).get(rs["$ref"].rsplit("/", 1)[-1], {})
        assert set(rs.get("required", [])) <= set(rt)
    # plain JSON without gzip, served from the 30 s memory cache
    raw = client.get("/internal/snapshot.json", headers={**KEY, "Accept-Encoding": "identity"})
    assert raw.headers.get("content-encoding") is None and json.loads(raw.content)["generated_ts"] == s["generated_ts"]


def test_snapshot_is_gzip_bytes(server):
    body, gz = server.snapshot_bytes()
    assert gzip.decompress(gz) == body


def test_frame_traversal_blocked_and_immutable(client):
    r = client.get(f"/internal/frame/{FRAME}", headers=KEY)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
    for bad in ("../secret.jpg", "%2e%2e/secret.jpg", "20261226/..%2f..%2fsecret.jpg", "20261226/../../secret.jpg",
                "/etc/passwd", "20261226/missing_000000.jpg", "20261226/cam1.txt"):
        assert client.get(f"/internal/frame/{bad}", headers=KEY).status_code == 404, bad


def test_demand_endpoint_calls_touch(client, touched):
    r = client.post("/internal/demand", headers=KEY, json={"kind": "route", "key": "us50"})
    assert r.status_code == 202 and r.json()["recorded"] is True
    assert client.post("/internal/demand", headers=KEY, json={"kind": "region", "key": "sierra_tahoe"}).status_code == 202
    assert client.post("/internal/demand", headers=KEY, json={"kind": "route", "key": "nowhere"}).status_code == 404
    assert client.post("/internal/demand", headers=KEY, json={"kind": "crawl", "key": "i80"}).status_code == 400
    assert touched == [("route", "us50"), ("region", "sierra_tahoe")]


def test_demand_absent_is_noop(client, server):
    server._demand_mod.update(mod=None, checked=0.0)
    r = client.post("/internal/demand", headers=KEY, json={"kind": "route", "key": "i80"})
    assert r.status_code == 202 and r.json()["recorded"] in (True, False)  # real demand.py may exist by now


def test_public_tool_call_touches_demand(client, touched):
    r = client.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": "route_status", "arguments": {"route": "i80"}}})
    assert r.status_code == 200
    assert ("route", "i80") in touched
    client.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                         "params": {"name": "pass_status", "arguments": {"pass_name": "donner"}}})
    assert ("pass", "donner") in touched


def test_usage_endpoint_and_admin_tool(client, server, monkeypatch):
    monkeypatch.setattr(server.lib, "usage_report", lambda: {"hosts": {"example.org": {"net": 3, "backoff_s": 0}}}, raising=False)
    assert client.get("/internal/usage", headers=KEY).json()["hosts"]["example.org"]["net"] == 3
    assert json.loads(server.usage_report())["hosts"]["example.org"]["net"] == 3
    assert json.loads(server.machine_health())["upstream_usage"]["hosts"]


def test_region_pages(client):
    old = client.get("/r/sierra_tahoe", follow_redirects=False)
    assert old.status_code == 301 and old.headers["location"] == "/r/sierra-tahoe"
    r = client.get("/r/sierra-tahoe")
    assert r.status_code == 200 and "Sierra" in r.text and r.headers["cache-control"] == "public, max-age=120"
    assert client.get("/r/atlantis").status_code == 404
    idx = client.get("/regions", follow_redirects=False)
    assert idx.status_code == 301 and idx.headers["location"] == "/routes"


def test_public_links(client):
    for old, new in [
        ("/og/sierra_tahoe.jpg", "/og/sierra-tahoe.jpg"),
        ("/api/chain_controls", "/api/chain-controls"),
        ("/map?region=sierra_tahoe&car=1", "/map?region=sierra-tahoe&car=1"),
        ("/map?route=i81pa_ny", "/map?route=i81pa-ny"),
        ("/cam/CA_ab/latest.jpg", "/cam/CA--ab/latest.jpg"),
        ("/static/demo/00_cover.webp", "/static/demo/00-cover.webp"),
    ]:
        redirect = client.get(old, follow_redirects=False)
        assert redirect.status_code == 301 and redirect.headers["location"] == new
    assert client.get("/static/demo/00-cover.webp").status_code == 200
    assert client.get("/og/sierra-tahoe.jpg").headers["content-type"] == "image/jpeg"
    page = client.get("/map").text
    assert 'sierra-tahoe' in page and 'alaska-haines' in page and '/*REGIONS*/' not in page
    assert not any(s in page.lower() for s in ("route-watch", "collector", "degraded", "machine"))
    assert "color-scheme: dark" in client.get("/r/unknown").text


def test_map_search(client, monkeypatch):
    import superchargers
    calls = []
    monkeypatch.setattr(superchargers, "geocode", lambda q: calls.append(q) or (-121, 39, "Test Town"))
    assert client.get("/api/search?q=I-80").json()[0]["route"] == "i80"
    donner = client.get("/api/search?q=Donner%20Pass").json()[0]
    assert "Donner" in donner["name"] and "lat" in donner
    assert not calls
    for _ in range(2):
        assert client.get("/api/search?q=test-town-123").json()[0]["lon"] == -121
    assert calls == ["test-town-123"]


def test_map_official_closures(server):
    from types import SimpleNamespace
    import mapdata
    import sqlite3
    route = SimpleNamespace(cum=list(range(8)), pts=[[-120, 39 + i/100] for i in range(8)], meta={"states": ["CA"]})
    with sqlite3.connect(":memory:") as c:
        c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE conditions (route, ts, data)")
        cps = [{"status": status, "where": name, "route": "I-80", "mi": mi, "since": since}
               for status, name, mi, since in [("RC", "Old", 1, "01"), ("R-0", "Old", 1, "02"), ("RC", "West", 3, "02"),
                                                ("R-2", "Truckee", 5, "02")]]
        text = {"80": [{"kind": "CLOSED", "text": "Is closed to westbound traffic in Truckee (Nevada Co) - Due to spinouts"}]}
        c.execute("INSERT INTO conditions VALUES ('test',100,?)", (json.dumps({"caltrans_items": text, "chain_controls": cps}),))
        reports = mapdata.route_reports(c, "test", route, 110, 60, server._hwy_closures)
        assert sorted(r["point"] for r in reports if r["status"] == "CLOSED") == [route.pts[3], route.pts[5]]

"""REST API v1, /docs, Markdown pages and llms.txt on the droplet (service/rest_api.py): parity with the public MCP
tools, error shape, OpenAPI, content negotiation. The Worker side is tested in worker/test/rest.test.ts."""
import json
import os
import re
import sys
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
TABLE = json.load(open(os.path.join(ROOT, "config", "rest_api.json")))


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.setenv("RW_ADMIN_TOKEN", "adm1n")
    monkeypatch.setenv("RW_RATE_PUBLIC_PER_MIN", "120")  # the parity test calls every public tool from one client
    for k in ("RW_PUSH_URL", "RW_NTFY_URL", "RW_POSTHOG_KEY", "RW_FRAME_SECRET"):
        monkeypatch.delenv(k, raising=False)
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry", "rest_api", "mdhtml"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import server
    server.store.connect().close()
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        yield cl


def _tools(cl):
    r = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    return r.json()["result"]["tools"]


def _call(cl, name, args):
    r = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}})
    return r.json()["result"]


def test_shared_table_has_hyphen_paths_only():
    for e in TABLE["endpoints"]:
        assert e["path"].startswith("/api/v1/")
        assert "_" not in re.sub(r"\{[^}]+\}", "", e["path"]), e["path"]
        assert e["method"] in ("GET", "POST")


def test_every_public_tool_reachable_and_parity(client):
    tools = {t["name"]: t for t in _tools(client)}
    idx = client.get("/api/v1").json()
    friendly = {e["tool"] for e in idx["endpoints"]}
    assert {"pass_status", "route_status", "list_routes", "report_issue"} <= friendly
    for name, t in tools.items():
        path = f"/api/v1/tools/{name.replace('_', '-')}"
        r = client.post(path, json={}) if not t["annotations"]["readOnlyHint"] else client.get(path)
        if r.status_code == 404:
            assert not r.json()["error"]["message"].startswith("No public tool"), name
    for name, args, path in [("list_routes", {}, "/api/v1/routes"), ("pass_status", {"pass_name": "donner"}, "/api/v1/passes/donner"),
                             ("route_status", {"route": "i80"}, "/api/v1/routes/i80")]:
        mcp_text = [c["text"] for c in _call(client, name, args)["content"] if c["type"] == "text"]
        r = client.get(path)
        b = r.json()
        assert b["tool"] == name
        # provenance footers can carry a clock; compare the first line (the speakable answer) and the shape
        assert b["text"].split("\n")[0] == "\n\n".join(mcp_text).split("\n")[0]
        assert {"generated_at", "age_s", "stale", "source"} <= set(b)
        assert r.headers["access-control-allow-origin"] == "*"
        if r.status_code == 200:
            assert r.headers["etag"].startswith('W/"')


def test_stale_without_collector_heartbeat(client):
    b = client.get("/api/v1/routes").json()
    assert b["stale"] is True and "never as clear" in b["warning"]
    assert client.get("/api/v1/routes").headers["cache-control"] == "public, max-age=15"


def test_errors_are_json(client):
    r = client.get("/api/v1/routes?bogus=1")
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    r = client.get("/api/v1/nope")
    assert r.status_code == 404 and set(r.json()["error"]) == {"code", "message"}
    r = client.get("/api/v1/feedback")
    assert r.status_code == 405 and r.json()["error"]["code"] == "method_not_allowed"
    r = client.post("/api/v1/feedback", content=b"[]")
    assert r.status_code == 400


def test_feedback_post_files_a_report(client):
    r = client.post("/api/v1/feedback", json={"kind": "wrong_data", "message": "Signs show R-2 at Mt Rose but Scout said none"})
    assert r.status_code == 201, r.text
    assert "eference" in r.json()["text"]
    assert r.headers["cache-control"] == "no-store"


def test_openapi_matches_tool_schemas(client):
    tools = {t["name"]: t for t in _tools(client)}
    spec = client.get("/api/v1/openapi.json").json()
    assert spec["openapi"] == "3.1.0"
    ops = {}
    for path, item in spec["paths"].items():
        assert "_" not in re.sub(r"\{[^}]+\}", "", path), path
        for op in item.values():
            ops[op["operationId"]] = op
    for name, t in tools.items():
        op = ops.get(name) or ops[f"tool_{name}"]
        names = (sorted(op["requestBody"]["content"]["application/json"]["schema"]["properties"]) if "requestBody" in op
                 else sorted(p["name"] for p in op["parameters"]))
        assert names == sorted(t["inputSchema"].get("properties", {})), name


def test_docs_cover_every_public_tool(client):
    tools = _tools(client)
    md = client.get("/docs.md")
    assert md.headers["content-type"].startswith("text/markdown")
    html = client.get("/docs").text
    for t in tools:
        assert f"### {t['name']}" in md.text, f"undocumented tool {t['name']}"
        assert f'id="{t["name"].replace("_", "-")}"' in html
    assert "--accent:#8ad2c3" in html and "html.car" in html


def test_markdown_pages_and_negotiation(client):
    for p in ("/index.md", "/map.md", "/regions.md", "/docs.md"):
        r = client.get(p)
        assert r.status_code == 200, p
        assert r.text.startswith("# ")
    r = client.get("/", headers={"Accept": "text/markdown"})
    assert r.headers["content-type"].startswith("text/markdown") and r.text.startswith("# Scout")
    h = client.get("/", headers={"Accept": "text/html,*/*;q=0.8"})
    assert h.headers["content-type"].startswith("text/html")
    assert 'rel="alternate"; type="text/markdown"' in h.headers["link"]
    assert client.get("/r/nowhere.md").status_code == 404


def test_llms_txt_format(client):
    t = client.get("/llms.txt").text
    lines = t.split("\n")
    assert lines[0] == "# Scout"
    assert t.index("\n> ") < t.index("\n## ")
    for ln in lines:
        if ln.startswith("- "):
            assert re.fullmatch(r"- \[[^\]]+\]\([^)]+\)(: .+)?", ln), ln
    assert "/docs.md" in t and "/api/v1/openapi.json" in t and "## Optional" in t
    assert client.get("/llms-full.txt").text.startswith("# Scout docs")
    assert "Allow: /llms.txt" in client.get("/robots.txt").text
    card = client.get("/mcp/server-card").json()
    assert card["remotes"][0]["type"] == "streamable-http" and card["remotes"][0]["url"].endswith("/mcp")


def test_home_agents_and_sitemap(client):
    pages = [client.get(p).text for p in ("/", "/.md", "/index.md")]
    for page in pages:
        assert "For agents and developers" in page and "/mcp/server-card" in page
        assert "openapi.json" in page and "/api/v1/routes/i80" in page
        assert "/skill.md" in page
    sitemap = client.get("/sitemap.xml").text
    assert "/routes</loc>" in sitemap and "/regions</loc>" not in sitemap


def test_routes_and_live_region(client, monkeypatch):
    import time
    from types import SimpleNamespace
    import server
    now = time.time()
    c = server.store.connect()
    server.store.kv_set(c, "heartbeat", now)
    for key, road, where, status in [("i80", "I-80", "Colfax to Truckee", "RC"),
                                     ("us50tahoe", "US-50", "Echo Summit", "R-2")]:
        controls = [dict(route=road, where=where, mi=2, status=status, dir=d) for d in ("East", "West")]
        if key == "i80":
            controls += [dict(route="I-40", where="Old road", mi=2, status="RC", dir="West")]
        body = dict(chain_controls=controls, sources=[dict(label="Caltrans", layers={"chain_controls": {}})],
                    nws_alerts=[dict(event="Winter Storm Warning", ends=now+1200, from_mi=2),
                                dict(event="Blizzard Warning", ends=now-10)])
        c.execute("INSERT INTO conditions(route,ts,worst,data) VALUES(?,?,?,?)",
                  (key, now-60, "CLOSED" if status == "RC" else status, json.dumps(body)))
    server.store.kv_set(c, "road_impacts:i80", dict(ts=now, avy={"Sierra": [3, "mi 0-20"]},
                        wssi=[[now, now+86400, [[2, 6, "MODERATE"]]], [now+90000, now+150000, [[1, 3, "EXTREME"]]]]))
    c.execute("INSERT INTO cameras(id,road,name,lon,lat) VALUES('cam_1','I-80','I-80 : AT KINGVALE',-120.3,39.3)")
    c.execute("INSERT INTO route_cameras(route,cam_id,mi,off_mi) VALUES('i80','cam_1',2,0)")
    c.execute("INSERT INTO frames(cam_id,ts,usable,flags,path) VALUES('cam_1',?,1,'placeholder','bad.jpg')", (now,))
    c.commit()
    monkeypatch.setattr(server, "_geom_fresh", lambda key, meta: key == "i80")
    monkeypatch.setattr(server, "_route_obj", lambda key: SimpleNamespace(cum=[0,1,2,3,4],pts=[[-120.3+i*.01,39.3] for i in range(5)]))
    for path in ("/routes", "/routes.md"):
        r = client.get(path)
        assert r.status_code == 200
        assert r.text.index("I-80 closed both ways, Colfax to Truckee") < r.text.index("R-2 chains on US-50")
        assert "Winter Storm Warning" in r.text and "Blizzard" not in r.text
        assert "Avalanche danger 3" in r.text and "Moderate winter" in r.text and "Extreme winter" not in r.text
        assert "Old road" not in r.text and "/cams?route=i80" in r.text and "/r/sierra-tahoe" in r.text
        assert client.get(path, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    assert client.get("/api/v1/routes").json()["data"]["problems"][0]["status"] == "CLOSED"
    path = "/api/v1/regions/sierra-tahoe/live"
    r = client.get(path)
    assert r.headers["cache-control"] == "public, max-age=60"
    assert client.get(path, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    live = r.json()
    assert live["lead"]["status"] == "CLOSED"
    assert [s[0] for s in live["routes"][0]["segments"]] == ["unknown", "CLOSED", "unknown"]
    assert live["cameras"][0]["offline"] and not live["cameras"][0]["image"]
    assert live["cameras"][0]["id"] == "cam--1"
    server.store.kv_set(c, "heartbeat", now-3600)
    c.commit()
    c.close()
    assert client.get(path).json()["lead"] is None
    assert not client.get("/routes.json").json()["problems"]
    assert client.get("/api/v1/regions/not-real/live").status_code == 404


def test_live_segments_ignore_superseded_controls_and_expired_closures(client):
    import time
    import server
    now = time.time()
    with server.store.connect() as db:
        server.store.kv_set(db, "heartbeat", now)
        cp = dict(route="I-80", where="Truckee", mi=10)
        data = dict(chain_controls=[dict(cp, status="RC", dir="E", since="2026-01-01"),
                                    dict(cp, status="R-0", dir="eastbound", since="2026-01-02")],
                    closures=[dict(cp, type="Full", active_now=True, end=now-100)])
        db.execute("INSERT INTO conditions(route,ts,worst,data) VALUES ('i80',?,'none',?)", (now, json.dumps(data)))
    board = client.get("/routes.json").json()
    assert not board["problems"]
    assert next(r for r in board["routes"] if r["key"] == "i80")["status"] == "clear"



def test_skill_md_is_served(client):
    r = client.get("/skill.md")
    assert r.status_code == 200 and r.text.startswith("---\nname: scout")
    assert "{BASE}" not in r.text and "/api/v1/openapi.json" in r.text

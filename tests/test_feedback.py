"""Feedback tools: report_issue / request_route / request_data (public MCP + Worker origin endpoint), storage, abuse
limits, validation, matching configured routes, the throttled Slack digest and the admin triage tools."""
import json
import os
import sys
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
KEY = {"X-Scout-Origin-Key": "s3cret-origin"}
H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.setenv("RW_ADMIN_TOKEN", "adm1n")
    monkeypatch.setenv("RW_ORIGIN_KEY", "s3cret-origin")
    for k in ("RW_TOKEN", "RW_PUSH_URL", "RW_NTFY_URL", "RW_POSTHOG_KEY", "RW_FRAME_SECRET", "RW_SLACK_WEBHOOK"):
        monkeypatch.delenv(k, raising=False)
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry", "demand", "feedback"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import server
    server.store.connect().close()
    return server


@pytest.fixture
def public(server):
    """Run tool functions as an anonymous public caller with a fixed anon id."""
    toks = [(server.ENDPOINT, server.ENDPOINT.set("public")), (server.ANON, server.ANON.set("abc123")),
            (server.CLIENT, server.CLIENT.set("anon:abc123"))]
    yield server
    for var, tok in reversed(toks):
        var.reset(tok)


def rows(server, sql="SELECT * FROM feedback ORDER BY id"):
    with server.contextlib.closing(server.db()) as c:
        return [dict(r) for r in c.execute(sql)]


def test_report_issue_stores_and_confirms(public, monkeypatch):
    server = public
    events = []
    monkeypatch.setattr(server.telemetry, "capture", lambda ev, props=None, distinct_id=None: events.append((ev, props, distinct_id)))
    monkeypatch.setattr(server.telemetry, "enabled", lambda: True)
    out = server.report_issue("wrong_data", "Scout said Donner was clear\x07 but there were\u202e R2 chain controls at 6pm",
                              route="i80", pass_name="donner", camera_id="cam1", contact="me@example.com")
    assert out.startswith("Thanks, I've logged that") and "Reference number 1." in out
    (r,) = rows(server)
    assert r["tool"] == "report_issue" and r["kind"] == "wrong_data" and r["source"] == "mcp" and r["status"] == "open"
    assert r["anon_id"] == "abc123" and r["route"] == "i80" and r["pass_name"] == "donner" and r["camera_id"] == "cam1"
    assert "\x07" not in r["message"] and "\u202e" not in r["message"] and "R2 chain controls" in r["message"]
    assert r["contact"] == "me@example.com"
    fb = [e for e in events if e[0] == "feedback_submitted"]
    assert fb and fb[0][2] == "abc123" and "message" not in fb[0][1] and "contact" not in fb[0][1]
    assert fb[0][1]["kind"] == "wrong_data" and fb[0][1]["via"] == "mcp" and fb[0][1]["weight"] == 1
    # contact never lands in the client log or the events table
    with server.contextlib.closing(server.db()) as c:
        logged = [r[0] for r in c.execute("SELECT args FROM client_log WHERE name='report_issue'")]
        evs = [r[0] for r in c.execute("SELECT msg FROM events WHERE msg LIKE 'report_issue%'")]
    assert logged and all("me@example.com" not in a for a in logged) and json.loads(logged[0])["contact"] == "[redacted]"
    assert evs and all("me@example.com" not in m for m in evs)


def test_validation_and_truncation(public):
    server = public
    assert server.report_issue("angry", "something is off").startswith("kind must be one of")
    assert "few words" in server.report_issue("broken", "x")
    server.report_issue("broken", "y" * 5000)
    assert len(rows(server)[-1]["message"]) == 1000
    assert "origin" in server.request_route("", "Bend, OR")
    assert "same place" in server.request_route("Reno, NV", "reno nv")
    assert "region_or_state" in server.request_data("", "cameras on US-395")
    assert "what" in server.request_data("NV", "x")
    out = server.request_data("NV", "chain controls for Mt Rose NV-431", why="ski trips")
    assert "data request" in out
    r = rows(server)[-1]
    assert r["tool"] == "request_data" and r["kind"] == "missing_data" and json.loads(r["details"])["region_or_state"] == "NV"


def test_rate_limits_per_anon_and_global(public, monkeypatch):
    server = public
    for i in range(server.feedback.PER_ANON_PER_HOUR):
        assert "Reference number" in server.report_issue("broken", f"camera {i} shows a frozen image")
    assert "a lot of reports this hour" in server.report_issue("broken", "one more different report")
    server.ANON.set("other-client")  # someone else is unaffected
    assert "Reference number" in server.report_issue("broken", "another client report")
    monkeypatch.setattr(server.feedback, "GLOBAL_PER_HOUR", len(rows(server)))
    server.ANON.set("third-client")
    assert "a lot of reports right now" in server.report_issue("broken", "global cap reached report")


def test_duplicate_is_merged(public):
    server = public
    a = server.report_issue("broken", "the Echo Summit camera is down")
    b = server.report_issue("broken", "the Echo Summit camera is down")
    assert "Reference number 1." in a and "already have that report, reference number 1" in b
    assert len(rows(server)) == 1


def test_request_route_matches_configured_route(public, monkeypatch):
    server = public
    touched = []
    monkeypatch.setattr(server, "touch_demand", lambda kind, key: touched.append((kind, key)) or True)
    out = server.request_route("Salt Lake City, UT", "Oakland, CA")
    assert out.startswith("Scout already covers that drive") and "route_status" in out
    r = rows(server)[-1]
    assert r["route"] and r["status"] == "resolved" and "matches configured route" in r["note"]
    assert ("route", r["route"]) in touched
    # a name equal to a route key matches outright
    assert server.feedback.match_routes("x", "y", name="i80", routes={"i80": {"name": "I-80"}}) == ["i80"]
    # a drive Scout doesn't cover is recorded as an open request, never added automatically
    touched.clear()
    out = server.request_route("Bend, OR", "Boise, ID", name="Bend to Boise", why="weekly ski trip")
    assert "asked the Scout team to add that route" in out and "isn't added automatically" in out
    r = rows(server)[-1]
    assert r["status"] == "open" and r["route"] is None and r["location"] == "Bend, OR to Boise, ID"
    assert json.loads(r["details"]) == {"origin": "Bend, OR", "destination": "Boise, ID", "name": "Bend to Boise", "why": "weekly ski trip"}
    assert not touched


def test_slack_digest_throttled_and_escaped(server, monkeypatch):
    fb = server.feedback
    monkeypatch.setenv("RW_SLACK_WEBHOOK", "https://hooks.example/x")
    sent = []
    send = lambda url, text: sent.append((url, text))  # noqa: E731
    with server.contextlib.closing(server.db()) as c:
        fb.submit(c, "report_issue", {"kind": "broken", "message": "<!channel> & <http://evil|click> broke",
                                      "contact": "555-0100", "route": "<i80>"}, "a1", now=1000.0, notify=False)
        assert fb.notify_slack(c, now=1000.0, send=send, schedule=False)
        assert len(sent) == 1
        text = sent[0][1]
        assert "&lt;!channel&gt; &amp; &lt;http://evil|click&gt;" in text and "<!channel>" not in text
        assert "route=&lt;i80&gt;" in text and "555-0100" not in text and "#1" in text
        # within 5 minutes: nothing goes out, the new item waits
        fb.submit(c, "report_issue", {"kind": "wrong_data", "message": "second report here"}, "a2", now=1100.0, notify=False)
        fb.submit(c, "report_issue", {"kind": "missing_data", "message": "third report here"}, "a3", now=1150.0, notify=False)
        assert not fb.notify_slack(c, now=1200.0, send=send, schedule=False)
        assert len(sent) == 1
        # after the window: ONE digest with both pending items
        assert fb.notify_slack(c, now=1301.0, send=send, schedule=False)
        assert len(sent) == 2 and "2 new feedback items" in sent[1][1] and "#2" in sent[1][1] and "#3" in sent[1][1]
        assert not fb.notify_slack(c, now=2000.0, send=send, schedule=False)  # nothing pending
    monkeypatch.delenv("RW_SLACK_WEBHOOK")
    with server.contextlib.closing(server.db()) as c:
        assert not fb.notify_slack(c, now=9999.0, send=send, schedule=False)  # no webhook: never sends


def test_admin_list_and_update(public):
    server = public
    server.report_issue("broken", "the map page is blank", contact="ping me")
    server.request_data("OR", "cameras on US-97")
    server.ENDPOINT.set("admin")
    d = json.loads(server.list_feedback())
    assert d["counts"]["open"] == 2 and len(d["items"]) == 2 and d["items"][0]["tool"] == "request_data"
    assert d["items"][1]["contact"] == "ping me"
    assert len(json.loads(server.list_feedback(kind="broken"))["items"]) == 1
    assert server.list_feedback(status="bogus").startswith("status must be")
    u = json.loads(server.update_feedback(1, "investigating", "looking at the tile server"))
    assert u == {"id": 1, "status": "investigating", "note": "looking at the tile server"}
    assert json.loads(server.update_feedback(1, "resolved"))["note"] == "looking at the tile server"  # empty note keeps it
    assert server.update_feedback(1, "done").startswith("status must be")
    assert server.update_feedback(99, "resolved").startswith("no feedback item")
    assert json.loads(server.list_feedback())["counts"] == {"open": 1, "investigating": 0, "resolved": 1, "wont_fix": 0}


def test_internal_feedback_endpoint(server):
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        body = {"tool": "report_issue", "kind": "missing_data", "message": "No cameras on Mt Rose", "anon_id": "w0rker1d",
                "contact": "secret@example.com", "bogus": {"x": 1}}
        assert cl.post("/internal/feedback", json=body).status_code == 404  # no origin key: not advertised
        r = cl.post("/internal/feedback", json=body, headers=KEY)
        assert r.status_code == 201 and r.json()["ok"] and r.json()["id"] == 1 and "Reference number 1" in r.json()["text"]
        (row,) = rows(server)
        assert row["source"] == "worker" and row["anon_id"] == "w:w0rker1d"
        bad = cl.post("/internal/feedback", json={"tool": "report_issue", "kind": "nope", "message": "hello there"}, headers=KEY)
        assert bad.status_code == 400 and "kind" in bad.json()["error"]
        assert cl.post("/internal/feedback", content=b"[1]", headers={**KEY, "Content-Type": "application/json"}).status_code == 400
        for i in range(server.feedback.PER_ANON_PER_HOUR - 1):
            assert cl.post("/internal/feedback", json={**body, "message": f"report number {i}"}, headers=KEY).status_code == 201
        lim = cl.post("/internal/feedback", json={**body, "message": "over the limit"}, headers=KEY)
        assert lim.status_code == 429
        rr = cl.post("/internal/feedback", json={"tool": "request_route", "origin": "Salt Lake City", "destination": "Oakland",
                                                 "anon_id": "other"}, headers=KEY).json()
        assert rr["matched_routes"] and "already covers" in rr["text"]
        assert cl.get("/internal/feedback-summary").status_code == 404
        s = cl.get("/internal/feedback-summary", headers=KEY).json()
        assert s["counts"]["open"] == server.feedback.PER_ANON_PER_HOUR and s["items"]
        assert all("contact" not in i and "anon_id" not in i for i in s["items"])
        assert "secret@example.com" not in json.dumps(s)


def test_public_mcp_call_over_http(server):
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        r = cl.post("/mcp", headers={**H, "CF-Connecting-IP": "203.0.113.5"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "report_issue", "arguments": {"kind": "broken", "message": "pass_status timed out"}}})
        assert r.status_code == 200
        assert "Reference number 1" in r.json()["result"]["content"][0]["text"]
    (row,) = rows(server)
    assert row["source"] == "mcp" and row["anon_id"] not in ("", "admin", "anon")


# Keep in sync with worker/test/worker.test.ts ("feedback tools" schema test): same names, properties and required.
SCHEMAS = {
    "report_issue": ({"kind", "message", "route", "pass_name", "location", "camera_id", "contact"}, {"kind", "message"}),
    "request_route": ({"origin", "destination", "name", "why"}, {"origin", "destination"}),
    "request_data": ({"region_or_state", "what", "why"}, {"region_or_state", "what"}),
}


def test_feedback_tool_schemas(server):
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        r = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    for name, (props, req) in SCHEMAS.items():
        sch = tools[name]["inputSchema"]
        assert set(sch["properties"]) == props and set(sch.get("required", [])) == req, name
        assert all(p.get("description") for p in sch["properties"].values()), name
        assert tools[name]["annotations"]["readOnlyHint"] is False
    assert tools["report_issue"]["inputSchema"]["properties"]["kind"]["enum"] == list(server.feedback.KINDS)

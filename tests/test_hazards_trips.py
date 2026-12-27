"""Road hazards (WSSI, avalanche, road sensors), WSSI in plan scoring, saved trips re-planned with alerts."""
import datetime as dt
import json
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
import hazards  # noqa: E402
import timeline  # noqa: E402
from test_planner import ctx  # noqa: E402


class R:
    key, miles, meta = "stub", 100.0, {"name": "stub", "states": ["NV"]}
    pts = [[-120.0 + i * 0.01, 39.0] for i in range(101)]

    def sample(self, every):
        return [(float(m), (-120.0 + m * 0.01, 39.0)) for m in range(0, 101, int(every))]

    def locate(self, p):
        return abs(p[1] - 39.0) * 69, (p[0] + 120.0) / 0.01


def sq(x0, x1, y0=38.9, y1=39.1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]


def test_point_in_polygon_with_hole():
    outer, hole = sq(0, 10, 0, 10), sq(4, 6, 4, 6)
    assert hazards.in_rings(1, 1, [outer]) and hazards.in_rings(1, 1, [outer, hole])
    assert not hazards.in_rings(5, 5, [outer, hole]) and not hazards.in_rings(11, 5, [outer])


def test_wssi_spans_by_route_mile(monkeypatch):
    feats = {1: [{"attributes": {"impact": "Minor", "start_time": "2026-12-04 00:00:00", "end_time": "2026-12-05 00:00:00"},
                  "geometry": {"rings": [sq(-119.85, -119.55)]}},
                 {"attributes": {"impact": "Major"}, "geometry": {"rings": [sq(-119.75, -119.65)]}}], 2: [], 3: []}
    monkeypatch.setattr(hazards.lib, "get", lambda u, **k: {"features": feats[int(u.split("/MapServer/")[1].split("/")[0])]})
    w = hazards.wssi(R(), every_mi=10)
    assert w[1]["max"] == "Major" and w[1]["spans"] == [(20, 20, "Minor"), (30, 30, "Major"), (40, 40, "Minor")]
    assert w[2]["spans"] == [] and w[2]["max"] is None
    rng = hazards.wssi_ranges_utc(w)
    assert rng[0][0] == dt.datetime(2026, 12, 4, tzinfo=dt.timezone.utc)


def test_wssi_feeds_plan_score():
    c = ctx()
    t = dt.datetime(2026, 12, 10, 16, tzinfo=dt.timezone.utc)
    base = timeline.evaluate(c, t, 0, 600)["score"]
    c["wssi"] = [(t - dt.timedelta(hours=1), t + dt.timedelta(hours=30), [(200, 250, "Major")])]
    e = timeline.evaluate(c, t, 0, 600)
    assert e["score"] - base == 3 * timeline.WEIGHTS["wssi_major"]  # mi 200, 225, 250
    assert any("wssi_major" in p["tags"] for p in e["worst"])


def test_avalanche_zone_crossing(monkeypatch):
    fc = {"features": [{"properties": {"center_id": "SAC", "name": "Central Sierra", "danger_level": 4},
                        "geometry": {"type": "Polygon", "coordinates": [sq(-119.65, -119.45)]}},
                       {"properties": {"center_id": "FAR", "name": "Elsewhere", "danger_level": 5},
                        "geometry": {"type": "Polygon", "coordinates": [sq(-100, -99, 30, 31)]}}]}
    monkeypatch.setattr(hazards.lib, "get", lambda u, **k: fc)
    av = hazards.avalanche(R(), every_mi=10)
    assert [(a, b, p["center_id"]) for a, b, p in av] == [(40, 50, "SAC")]


def test_station_tooltip_parse_and_flags(monkeypatch):
    now = dt.datetime.now(dt.timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("America/Denver"))
    stamp = now.strftime("%b %-d %Y, %-I:%M %p")
    tip = (f"<div>Weather Station</div><div>I-80 @ Parleys</div><div>Air Temperature</div><div>29.5 &degF</div>"
           f"<div>Surface Temperature</div><div>30.1 &degF</div><div>Surface Status</div><div>Ice Warning</div>"
           f"<div>Wind Speed (gust)</div><div>22 mph</div><div>Last Updated</div><div>{stamp}</div>").encode()
    old = tip.replace(stamp.encode(), b"Aug 4 2026, 3:30 PM")
    icons = {"item2": [{"itemId": "1", "location": [39.0, -119.9]}, {"itemId": "2", "location": [39.0, -119.8]},
                       {"itemId": "3", "location": [40.0, -119.8]}]}

    def get(u, **k):
        if "mapIcons" in u:
            return icons
        return tip if u.split("/")[-1].startswith("1") else old
    monkeypatch.setattr(hazards.lib, "get", get)
    st = hazards.ibi_stations(R(), "https://x", "UDOT", "America/Denver")
    assert len(st) == 1  # stale (Aug) and far-off (69 mi) dropped
    s = st[0]
    assert (s["name"], s["air_f"], s["surface_f"], s["surface"], s["gust_mph"]) == ("I-80 @ Parleys", 29.5, 30.1, "Ice Warning", 22)
    assert hazards.sensor_flag(s) == "ICY/SNOWY SURFACE"
    assert hazards.sensor_flag({"precip": "SnowSlight", "air_f": 33}) == "SNOW FALLING"
    assert hazards.sensor_flag({"precip": "RainSlight", "air_f": 32.5}).startswith("PRECIP NEAR FREEZING")
    assert hazards.sensor_flag({"precip": "RainSlight", "air_f": 45, "surface": "Wet"}) == ""


@pytest.fixture
def col(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.delenv("RW_PUSH_URL", raising=False)
    monkeypatch.delenv("RW_POSTHOG_KEY", raising=False)
    for m in ("store", "collector", "catalog", "classify", "telemetry", "places"):
        sys.modules.pop(m, None)
    import collector
    return collector


def test_hazard_changes(col):
    # A disappearing impact only clears while the forecast day is still current.
    day = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    prev = {"wssi": {day: ("Minor", "mi 135-145")}, "avy": {"SAC Central": (2, "mi 550")}, "sensor": {"Pequop": ("", 153)}}
    cur = {"wssi": {day: ("Major", "mi 150-160")}, "avy": {"SAC Central": (4, "mi 550")}, "sensor": {"Pequop": ("SNOW FALLING", 153)}}
    ch = col.hazard_changes(prev, cur)
    k = {x[0]: x for x in ch}
    assert k["storm_impact"][1] == 3 and "Minor -> Major" in k["storm_impact"][2]
    assert k["avalanche"][1] == 2 and "High" in k["avalanche"][2]
    assert k["road_sensor"][1] == 2 and k["road_sensor"][3] == 153
    assert col.hazard_changes(cur, cur) == []
    back = col.hazard_changes(cur, {"wssi": {}, "avy": {"SAC Central": (2, "mi 550")}, "sensor": {"Pequop": ("", 153)}})
    assert {x[0] for x in back} == {"storm_impact", "avalanche", "road_sensor"} and all(x[1] == 0 for x in back)  # all-clear = sev 0
    past = col.hazard_changes({"wssi": {"2020-01-01": ("Major", "")}}, {"wssi": {}})
    assert past == []  # a date that rolled off the WSSI window is not an all-clear
    assert col.hazard_changes({"avy": {"Z": (1, "")}}, {"avy": {"Z": (2, "")}}) == []  # Low->Moderate is noise


def test_job_trips_alerts_on_change_and_expires(col, monkeypatch):
    import planner
    c = col.store.connect()
    tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    c.execute("INSERT INTO trips (name, params, created, last_run, last_sig, last_summary, last_text) VALUES (?,?,?,?,?,?,?)",
              ("home", json.dumps({"route": "i80", "start_date": tomorrow}), 0, 0, "A", "2-day ... score 0", "old"))
    c.commit()
    state = {"sig": "A", "plan": {"score": 0}}
    monkeypatch.setattr(planner, "run", lambda **k: {"route": type("X", (), {"key": "i80"})()})
    monkeypatch.setattr(planner, "signature", lambda out: state["sig"])
    monkeypatch.setattr(planner, "summary", lambda out: f"plan {state['sig']}, score {state['plan']['score'] if state['plan'] else 'x'}")
    monkeypatch.setattr(planner, "render", lambda out: "text")
    monkeypatch.setattr(planner, "best_plan", lambda out: state["plan"])
    assert col.job_trips(c)["trip"] == "home"
    assert c.execute("SELECT COUNT(*) n FROM cond_events").fetchone()["n"] == 0  # unchanged
    assert col.job_trips(c) is None                                              # not due
    c.execute("UPDATE trips SET last_run=0")
    state.update(sig="B", plan={"score": 9})
    col.job_trips(c)
    e = c.execute("SELECT kind, severity, msg FROM cond_events").fetchall()
    assert len(e) == 1 and e[0]["kind"] == "plan" and e[0]["severity"] == 2 and "best plan changed" in e[0]["msg"]
    c.execute("UPDATE trips SET last_run=0")
    state.update(sig="NONE", plan=None)
    col.job_trips(c)
    assert c.execute("SELECT MAX(severity) s FROM cond_events").fetchone()["s"] == 3
    c.execute("UPDATE trips SET last_run=0, params=?", (json.dumps({"route": "i80", "start_date": "2020-01-01"}),))
    col.job_trips(c)
    assert c.execute("SELECT active FROM trips").fetchone()["active"] == 0


def test_save_and_list_trip_tools(monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import planner
    import server
    seen = {}
    fake_route = type("X", (), {"key": "i80", "meta": {"name": "I-80"}})()
    monkeypatch.setattr(planner, "run", lambda **k: seen.update(k) or {"route": fake_route})
    monkeypatch.setattr(planner, "signature", lambda out: "S")
    monkeypatch.setattr(planner, "summary", lambda out: "2-day, nights Winnemucca, score 0")
    monkeypatch.setattr(planner, "render", lambda out: "ranked plans")
    out = server.save_trip("home", route="i80", overnight_stops="Winnemucca, NV", midway_stops="Elko, NV:40", start_date="2026-12-10")
    assert "saved trip 'home'" in out and seen["overnight"] == "Winnemucca, NV" and seen["stops"] == "Elko, NV:40"
    assert "home: 2-day, nights Winnemucca" in server.list_trips()
    assert "ranked plans" in server.trip_status("home")
    assert server.save_trip("bad/name").startswith("name:")
    assert server.delete_trip("home") == "deleted home" and server.list_trips().startswith("no saved trips")


SAMPLE = """This highway information is the latest reported as of Thursday, December 3rd, 2026 at 09:52 PM.
I 80
[IN THE SAN FRANCISCO BAY AREA - SOLANO CO]
There is a dense fog advisory in effect at the San Francisco-Oakland Bay
Bridge /in San Francisco/ (San Francisco,Alameda Co) - Motorists are advised tO
drive with caution
[IN THE NORTHERN CALIFORNIA AREA & SIERRA NEVADA]
**For Eastbound Traffic:
Chains are required on all vehicles except 4-wheel-drive vehicles with snow
tires on all 4 wheels from 2.1 mi east of Baxter (Placer Co) to Hirschdale Rd
/in Truckee/ (Nevada Co)
Eastbound trucks are being screened at Applegate (Placer Co) - Drivers must
have maximum chains in their possession in order to proceed - Permit loads are
prohibited
**For Westbound Traffic:
Westbound traffic is closed from the Nevada stateline to Truckee
(Nevada Co) - Due to spinouts"""


def test_caltrans_text_items():
    import conditions
    it = conditions.text_items(SAMPLE)
    kinds = [(i["kind"], i["dir"], i["mountain"]) for i in it]
    assert kinds == [("fog", "", False), ("R-2", "East", True), ("screening", "East", True), ("CLOSED", "West", True)]
    assert "Hirschdale" in it[1]["text"] and "spinouts" in it[3]["text"]
    assert conditions.text_worst(it) == "CLOSED"
    assert conditions.text_worst(conditions.text_items("I 80\nNo traffic restrictions are reported for this area.")) == "none"
    assert conditions.text_items("I 80\nTraffic is being held at Kingvale (Nevada Co) - due to snow")[0]["kind"] == "HT"


def test_text_alerts_new_and_cleared(col):
    import conditions
    c = col.store.connect()
    items = [dict(i, hw="80") for i in conditions.text_items(SAMPLE)]
    col.text_alerts(c, "i80", items)                       # first look: baseline, no alerts
    assert c.execute("SELECT COUNT(*) n FROM cond_events").fetchone()["n"] == 0
    col.text_alerts(c, "i80", [i for i in items if i["kind"] != "CLOSED"])
    col.text_alerts(c, "i80", items)
    ev = c.execute("SELECT kind, severity, msg FROM cond_events ORDER BY id").fetchall()
    assert ev[0]["severity"] == 0 and "no longer reported - CLOSED" in ev[0]["msg"]
    assert ev[1]["severity"] == 3 and "CLOSED Westbound" in ev[1]["msg"]


def test_text_closure_tags_matching_direction_only():
    c = ctx()
    c["fc"] = [dict(f, elevation=2000) for f in c["fc"]]   # 6,562 ft
    c["route"].pts = [[-121.0 + i * 0.001, 39.0] for i in range(601)]
    c["pts"] = [(m, (-121.0 - m * 0.001, 39.0)) for m, _ in c["pts"]]   # travelling West, in CA
    now = dt.datetime.now(dt.timezone.utc)
    c["text_now"] = [("CLOSED", "West")]
    assert any("closed_now" in p["tags"] for p in timeline.evaluate(c, now, 0, 600)["points"])
    c["text_now"] = [("CLOSED", "East")]
    assert not any("closed_now" in p["tags"] for p in timeline.evaluate(c, now, 0, 600)["points"])
    c["text_now"] = [("CLOSED", "West")]
    assert not any("closed_now" in p["tags"] for p in timeline.evaluate(c, now + dt.timedelta(days=2), 0, 600)["points"])


def test_text_item_location_filter_and_wording(monkeypatch):
    import conditions
    import superchargers
    t = ("I 395\n[IN THE CENTRAL CALIFORNIA AREA]\nChains or snow tires are required from 20 mi north of Bishop to 15 mi south of\n"
         "the Jct of SR 203 (Mono Co)\n[IN THE SOUTHERN CALIFORNIA AREA]\nThe northbound connector to northbound SR 133 /in Irvine/ (Orange Co)\n"
         "is closed from 2100 hrs each night to 0500 hrs each morning")
    it = conditions.text_items(t)
    assert [i["kind"] for i in it] == ["R-1", "other"]                       # snow tires ok = R-1; a connector isn't the freeway
    assert ("Bishop", "Mono") in conditions.item_places(it[0]["text"])
    assert conditions.item_places("Westbound traffic is closed from the Nevada stateline to Truckee (Nevada Co)")[-1][0] == "Truckee"
    geo = {"Bishop": (-118.4, 37.36), "Truckee": (-120.18, 39.33), "Bridgeport": (-119.23, 38.26), "Nevada City": (-121.02, 39.26)}

    def g(q):
        n = q.split(",")[0]
        if n not in geo:
            raise SystemExit("no")
        return geo[n][0], geo[n][1], n
    monkeypatch.setattr(superchargers, "geocode", g)

    class Rt:
        def locate(self, p):
            return abs(p[0] - -120.2) * 53 + abs(p[1] - 39.3) * 69, 0
    assert not conditions.on_route(Rt(), it[0])                              # Mono County 395: far from a Donner route
    assert conditions.on_route(Rt(), {"text": "Westbound traffic is closed from the Nevada stateline to Truckee (Nevada Co)"})
    assert conditions.on_route(Rt(), {"text": "Chains are required at Nowhereville (Unknownia Co)"})   # can't place it: keep
    assert not conditions.on_route(Rt(), {"text": "Chains or snow tires are required from 1 mi south of the Jct of SR 203 (Mono Co)"})
    assert conditions.on_route(Rt(), {"text": "Chains are required from the Jct of SR 20 to the Jct of SR 89 (Nevada Co)"})


def test_warm_snow_camera_is_unverified(col):
    c = col.store.connect()
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:00")
    c.execute("INSERT INTO weather (route, ts, mi, lon, lat, elev_ft, data) VALUES (?,?,?,?,?,?,?)",
              ("i80", 1, 770, -121.9, 38.36, 100, json.dumps({"time": [now], "temperature_2m": [51]})))
    cam = {"id": "tv175", "name": "Leisure Town", "route": "i80", "mi": 770}
    col.camera_change(c, cam, True, "dry")
    col.camera_change(c, cam, True, "snow_covered")
    e = c.execute("SELECT severity, msg FROM cond_events").fetchone()
    assert e["severity"] == 1 and "UNVERIFIED" in e["msg"]


def test_tools_run_off_event_loop_and_conditions_cache(monkeypatch):
    import asyncio
    import time as _t
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import server
    tools = server.mcp._tool_manager._tools
    assert asyncio.iscoroutinefunction(tools["road_conditions"].fn) and "route" in tools["road_conditions"].parameters["properties"]
    with server.contextlib.closing(server.db()) as c:
        c.execute("INSERT INTO conditions (route, ts, worst, n_r1, n_r2, n_r3, n_held, n_alerts, data) VALUES (?,?,?,?,?,?,?,?,?)",
                  ("i80", _t.time() - 120, "CLOSED", 0, 0, 0, 0, 0, json.dumps({"name": "I-80", "miles": 729, "checked": "x", "chain_controls": [],
                   "caltrans_text": {"80": "closed"}, "caltrans_items": {"80": [{"kind": "CLOSED", "dir": "West", "text": "WB closed at Truckee"}]},
                   "incidents": [], "nws_alerts": [], "closures": []})))
        c.commit()
    monkeypatch.setattr(server, "_run", lambda *a, **k: "LIVE")
    out = server.road_conditions("i80")
    assert out.startswith("(collector check 2 min ago") and "WB closed at Truckee" in out
    assert server.road_conditions("i80", live=True) == "LIVE"
    assert asyncio.run(tools["read_skill"].fn(name="")).startswith("skills:")   # async path works end to end


def test_fast_locate_matches_full_scan():
    import math
    import random
    import lib
    r = object.__new__(lib.Route)
    # a winding 20k-point route (~700 mi) with a switchback that passes near itself
    pts, lon, lat = [], -112.0, 40.7
    for i in range(20000):
        lon -= 0.0006
        lat += 0.0004 * math.sin(i / 900)
        pts.append([lon, lat])
    r.pts = pts
    r.cum = [0.0]
    for i in range(1, len(pts)):
        r.cum.append(r.cum[-1] + lib.hav(pts[i - 1], pts[i]))
    rnd = random.Random(7)

    def brute(p, stride=2):
        best = min(range(0, len(pts), stride), key=lambda i: lib.hav(p, pts[i]))
        return lib.hav(p, pts[best]), r.cum[best]
    for _ in range(150):
        p = (rnd.uniform(-124.5, -111.0), rnd.uniform(36.0, 42.5))
        d1, m1 = r.locate(p)
        d0, m0 = brute(p)
        assert abs(d1 - d0) < 0.05 and (d0 > 20 or abs(m1 - m0) < 0.5)   # same distance; same mile when near the route


def test_client_log_records_calls_changes_and_protocol(monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import mcp_events
    import server
    tok = server.CLIENT.set("grok")
    try:
        server.read_skill("")                                        # a read
        server.track_zips("96161", note="x" * 3000) if False else None
        server.delete_trip("nope")                                   # a change (mutating tool)
        mcp_events.on_request("initialize", {"clientInfo": {"name": "Grok"}, "protocolVersion": "2025-06-18"})
        mcp_events.on_request("events/poll", {"cursor": "1"})
        mcp_events.on_request("events/poll", {"cursor": "2"})          # deduped within the hour
        mcp_events.on_request("tools/call", {"name": "x"})              # logged by the tool wrapper instead
    finally:
        server.CLIENT.reset(tok)
    with server.contextlib.closing(server.db()) as c:
        rows = [dict(r) for r in c.execute("SELECT client, kind, name, mutating, ok, result FROM client_log ORDER BY id")]
    assert [(r["kind"], r["name"], r["mutating"]) for r in rows] == [("tool", "read_skill", 0), ("tool", "delete_trip", 1),
                                                                      ("rpc", "initialize", 0), ("rpc", "events/poll", 0)]
    assert all(r["client"] == "grok" for r in rows) and rows[1]["result"] == "no trip 'nope'"
    act = server.mcp_activity(changes_only=True)
    assert "CHANGE delete_trip(name=nope)" in act and "-> no trip" in act and "read_skill" not in act
    assert "initialize" in server.mcp_activity(include_protocol=True) and "initialize" not in server.mcp_activity()


def test_trip_routes_get_no_standing_watches(col, monkeypatch):
    """Trip routes are polled on demand / in a storm set like every route: the old 'trip:*' standing watches are
    removed (idempotently) and never recreated; corridor and person-made watches stay."""
    c = col.store.connect()
    for t, note in (("i80", "manual"), ("south", "trip:south (standing trip-route watch)"), ("ca70", "trip:ca70")):
        c.execute("INSERT INTO watches (kind, target, note, created) VALUES ('route', ?, ?, 0)", (t, note))
    c.commit()
    assert col.store.drop_trip_watches(c) == 2
    assert col.store.drop_trip_watches(c) == 0                 # idempotent
    monkeypatch.setattr(col.lib, "load_routes", lambda: {"i80": {}, "south": {}, "i5": {"kind": "corridor"}})
    col.ensure_corridor_watches(c)                             # startup / periodic job: no trip watches come back
    w = {(r["target"], (r["note"] or "")[:9]) for r in c.execute("SELECT target, note FROM watches")}
    assert ("i80", "manual") in w and ("i5", "corridor:") in w and not any(n.startswith("trip:") for _, n in w)


def test_forced_refresh_flags(col):
    c = col.store.connect()
    assert not col.forced(c, "weather", "i80")
    col.store.kv_set(c, "force:weather:i80", time.time())
    assert col.forced(c, "weather", "i80")
    col.served(c, "weather", "i80")
    assert not col.forced(c, "weather", "i80")


def test_refresh_now_sets_flags_and_reports(monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import server
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    touched = []
    monkeypatch.setattr(server, "touch_demand", lambda kind, key: touched.append((kind, key)) or True)
    out = server.refresh_now("i80", what="conditions,weather", wait_s=5)
    assert "still running" in out and "conditions:i80" in out
    assert touched == [("route", "i80")]  # a forced refresh is demand: the collector polls warm routes only
    with server.contextlib.closing(server.db()) as c:
        assert server.store.kv_get(c, "kick:conditions") and server.store.kv_get(c, "force:weather:i80")
        server.store.kv_set(c, "forced_done:conditions:i80", time.time() + 1)
        server.store.kv_set(c, "forced_done:weather:i80", time.time() + 1)
    again = server.refresh_now("i80", what="conditions,weather", wait_s=5)
    assert "DONE" in again and "rate limit" in again
    assert "unknown route" in server.refresh_now("nope")


def test_provenance_records_and_attaches(monkeypatch, tmp_path):
    import lib
    lst = lib.prov_start()
    lib._prov_fetch("https://api.weather.gov/points/1,2", "network", time.time() - 120)
    lib._prov_fetch("https://api.weather.gov/gridpoints/x", "cache", time.time() - 600)
    lib._prov_fetch("https://cwwp2.dot.ca.gov/data/d4/cc/ccStatusD04.json", "error", time.time(), RuntimeError("HTTP Error 500"))
    lib.prov_stored("conditions snapshot i80", time.time() - 300, upstream=[{"source": "Caltrans CWWP2", "via": "network", "fetched_at": "2026-12-04T06:00:00Z"}])
    summ = lib.prov_summary(lst)
    nws = next(d for d in summ if d["source"].startswith("NWS"))
    assert nws["requests"] == 2 and nws["via"] == "cache/network" and "oldest_fetched_at" in nws
    ct = next(d for d in summ if d["source"].startswith("Caltrans"))
    assert "HTTP Error 500" in ct["errors"][0]
    foot = lib.prov_footer(summ)
    assert "Data provenance" in foot and "route-watch store: conditions snapshot i80" in foot and "upstream Caltrans CWWP2" in foot
    # subprocess file sink
    f = tmp_path / "p.jsonl"
    monkeypatch.setenv("RW_PROV_FILE", str(f))
    lib._prov_fetch("https://api.open-meteo.com/v1/forecast", "network", time.time())
    assert "Open-Meteo" in f.read_text()


def test_tool_outputs_carry_provenance(monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import server
    import lib

    @server.mcp.tool()
    def _prov_text_tool() -> str:
        lib._prov_fetch("https://api.weather.gov/x", "network", time.time())
        return "hello"

    @server.mcp.tool()
    def _prov_json_tool() -> str:
        lib.prov_stored("thing", time.time())
        return '{"a": 1}'

    @server.mcp.tool()
    def _no_data_tool() -> str:
        return "plain"

    assert "Data provenance" in _prov_text_tool() and "NWS api.weather.gov" in _prov_text_tool()
    import json as _j
    d = _j.loads(_prov_json_tool())
    assert d["a"] == 1 and d["provenance"][0]["source"] == "route-watch store: thing"
    assert _no_data_tool() == "plain"


def test_conditions_job_isolates_bad_route(col, monkeypatch):
    c = col.store.connect()
    monkeypatch.setattr(col, "watched_routes", lambda c: ["bad", "good"])

    def rep(key, as_json=True):
        if key == "bad":
            raise ValueError("could not convert string to float: 'Not Reported'")
        return {"chain_controls": [], "closures": [], "nws_alerts": [], "incidents": [], "caltrans_items": {}}
    monkeypatch.setattr(col.conditions, "report", rep)
    out = col.job_conditions(c)
    assert out["bad"].startswith("error") and out["good"] == "none"


def test_feed_down_only_unknown_where_checkpoints_exist(monkeypatch):
    import conditions
    import lib

    def boom(kind, d):
        raise RuntimeError("HTTP Error 500")
    monkeypatch.setattr(lib, "caltrans", boom)
    valley = lib.Route("x", {"name": "x", "states": ["CA"], "caltrans_districts": [4], "chain_control_districts": [],
                             "start": {"lonlat": [-122.2, 37.8]}, "end": {"lonlat": [-121.9, 37.7]}, "via": [], "highways": {}})
    assert [c["status"] for c in conditions.chain_controls(valley)] == ["FEED_DOWN_NONCRITICAL"]
    legacy = lib.Route("y", {"name": "y", "states": ["CA"], "caltrans_districts": [4],
                             "start": {"lonlat": [-122.2, 37.8]}, "end": {"lonlat": [-121.9, 37.7]}, "via": [], "highways": {}})
    assert [c["status"] for c in conditions.chain_controls(legacy)] == ["FEED_DOWN"]


def test_data_sources_tool(monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import server
    import json as _j
    with server.contextlib.closing(server.db()) as c:
        server.store.kv_set(c, "http_last_hour", {"cwwp2.dot.ca.gov net": 10, "cwwp2.dot.ca.gov err": 3, "api.weather.gov net": 4})
        server.store.kv_set(c, "prov:conditions:i80", [{"source": "Caltrans CWWP2 (chain controls, closures, CCTV, RWIS)", "via": "network",
                                                         "requests": 3, "fetched_at": "2026-12-04T06:00:00Z", "errors": ["HTTPError: HTTP Error 500"]}])
    txt = server.data_sources()
    assert "Caltrans CWWP2" in txt and "NOAA WPC Winter Storm Severity Index" in txt and "degraded" in txt and "HTTP Error 500" in txt
    d = _j.loads(server.data_sources(format="json"))
    ct = next(x for x in d["sources"] if x["id"] == "caltrans_cwwp2")
    assert ct["status"]["last_fetched_at"] == "2026-12-04T06:00:00Z" and ct["status"]["collector_last_hour"]["err"] == 3
    assert len(d["sources"]) >= 15


def test_changelog_resolves_requests(monkeypatch, tmp_path):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import server
    import json as _j
    rid, _ = server._file_request("data_source", "HRRR short-range model", "please add HRRR 3 km", "storm timing", client="chatgpt")
    rid2, _ = server._file_request("feature", "Something else", "not done yet at all", "", client="grok")
    cl = tmp_path / "CHANGELOG.json"
    cl.write_text(_j.dumps({"entries": [
        {"id": "c899", "ts": "2020-01-01T00:00:00Z", "kind": "fix", "title": "old entry", "resolves": [rid2]},  # filed after: untouched
        {"id": "c900", "ts": "2999-12-04T08:00:00Z", "kind": "data_source", "title": "HRRR via Open-Meteo", "details": "3 km", "resolves": [rid]},
        {"id": "c901", "ts": "2999-12-04T09:00:00Z", "kind": "fix", "title": "a fix"}]}))
    monkeypatch.setattr(server, "CHANGELOG_PATH", str(cl))
    server._changelog_mtime[0] = 0
    active = server.list_requests()
    assert "Something else" in active and "HRRR short-range" not in active
    res = server.list_requests(status="resolved")
    assert "RESOLVED 2999-12-04T08:00:00Z by changelog c900" in res and "Something else" not in res
    out = server.changelog()
    assert out.index("a fix") < out.index("HRRR via Open-Meteo") and f"#{rid}" in out
    assert "c900" in server.changelog(request_id=rid, format="json") and "c901" not in server.changelog(request_id=rid, format="json")
    assert "a fix" not in server.changelog(kind="data_source")
    # non-admin cannot change status; local (tests) can
    tok = server.CLIENT.set("grok")
    assert "only the owner" in server.update_request(rid2, "resolved")
    server.CLIENT.reset(tok)
    assert "updated 1" in server.update_request(rid2, "in_progress", "building it")
    # re-filing a resolved title opens a new request
    rid3, dup = server._file_request("data_source", "HRRR short-range model", "still missing X", "", client="chatgpt")
    assert not dup and rid3 != rid


def test_open_meteo_daily_budget(monkeypatch, tmp_path):
    import lib
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    monkeypatch.setattr(lib, "OM_DAILY_BUDGET", 100)
    assert lib.om_budget(60) == 60
    import pytest
    with pytest.raises(RuntimeError, match="budget"):
        lib.om_budget(50)
    assert lib.om_budget() == 60


def test_open_meteo_weights_windows_and_background_share(monkeypatch, tmp_path):
    import pytest
    import lib
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    # Open-Meteo counts locations x (vars/10 if > 10) x (days/14 if > 14)
    assert lib.om_weight("https://api.open-meteo.com/v1/forecast?latitude=1,2,3&longitude=1,2,3&hourly=a,b&forecast_days=7") == 3
    assert lib.om_weight("https://x/v1/forecast?latitude=1&longitude=1&hourly=a,b,c,d,e,f,g,h,i,j,k,l&daily=m,n,o,p,q,r,s,t&forecast_days=16") \
        == pytest.approx(2 * 16 / 14)
    t0 = 1_800_000_000.0
    monkeypatch.setattr(lib, "OM_MINUTE_BUDGET", 100)
    assert lib.om_budget(80, now=t0) == 80
    with pytest.raises(RuntimeError, match="minute"):
        lib.om_budget(30, now=t0 + 10)
    assert lib.om_budget(30, now=t0 + 61) == 110  # next minute is fine
    monkeypatch.setattr(lib, "OM_DAILY_BUDGET", 200)
    monkeypatch.setattr(lib, "OM_INTERACTIVE_BUDGET", 120)
    with pytest.raises(RuntimeError, match="interactive"):
        lib.om_budget(20, now=t0 + 130)  # interactive share: 110 + 20 > 120
    monkeypatch.setenv("RW_OM_ROLE", "background")
    assert lib.om_budget(40, now=t0 + 130) == 150  # public traffic never eats the collector's share
    with pytest.raises(RuntimeError, match="background"):
        lib.om_budget(110, now=t0 + 190)  # background share: 40 + 110 > 70% of 200
    monkeypatch.setenv("RW_OM_ROLE", "interactive")
    assert lib.om_budget(10, now=t0 + 250) == 160  # agents keep their own share


def test_udot_window_and_rank():
    import roadwx
    import datetime as _dt
    issued = _dt.datetime(2026, 12, 4, 6, 0, tzinfo=_dt.timezone.utc)          # 11 PM MST Dec 3
    s, e = roadwx._window("12 AM to 3 AM", issued, 3)
    assert s.isoformat() == "2026-12-04T07:00:00+00:00" and (e - s).total_seconds() == 10800
    s, _ = roadwx._window("9 PM to 12 AM", issued, 0)
    assert s.isoformat() == "2026-12-04T04:00:00+00:00"
    assert roadwx.cond_rank("Slushy roads") == 2 and roadwx.cond_rank("Areas of road snow/ice") == 2
    assert roadwx.cond_rank("Snow covered") == 3 and roadwx.cond_rank("Wet") == 1 and roadwx.cond_rank("Unknown") is None
    assert roadwx.cond_rank("", "#808080") is None and roadwx.cond_rank("", "#FFFF00") == 2
    assert roadwx.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@") == [(-120.2, 38.5), (-120.95, 40.7), (-126.453, 43.252)]


def test_chp_flags():
    import roadwx
    ramp = {"type": "CLOSURE of a Road", "location": "I80 W / Hilltop Dr Ofr", "loc_desc": "WB 80 AT HILTOP DR OFR", "log": ["9:26 PM [3] CLOSED FOR GUARDRAIL WORK"]}
    assert roadwx.chp_flags(ramp) == ["ramp/connector closure (not the mainline)"]
    main = {"type": "Traffic Hazard", "location": "I80 W", "loc_desc": "WB 80 AT PICKETTS", "log": ["8:23 PM [4] 80 WB HARD CLOSURE FOR MULT SPINOUTS"]}
    assert "closure/hold mentioned" in roadwx.chp_flags(main) and "spinouts" in roadwx.chp_flags(main)
    cc = {"type": "Chain Control", "location": "x", "loc_desc": "** CHAINS **", "log": ["7:53 PM [40] ^80 EB R2 DRUM TO STATELINE"]}
    assert "chain control" in roadwx.chp_flags(cc)


def test_shortrange_tags_never_zero_fill():
    import shortrange
    import datetime as _dt
    eta = _dt.datetime(2026, 12, 4, 10, tzinfo=_dt.timezone.utc)
    h = {"time": ["2026-12-04T09:00", "2026-12-04T10:00"], "snowfall": [0.2, 0.4], "rain": [0, 0], "temperature_2m": [25, 24],
         "weather_code": [73, 75], "visibility": [5000, 900]}
    n = {"time": ["2026-12-04T10:00"], "precipitation_probability": [80], "snowfall_probability": [70], "freezing_rain_probability": [0],
         "ice_pellets_probability": [12]}
    tags, vals = shortrange.point_tags({"hrrr": [h], "nbm": [n]}, 0, eta)
    assert {"hrrr_heavy_snow", "hrrr_low_visibility", "nbm_snow_p60", "nbm_ice_p10"} <= set(tags)
    tags, vals = shortrange.point_tags({"hrrr": [h], "nbm": None}, 0, eta + _dt.timedelta(days=3))
    assert tags == [] and "no data" in vals["hrrr"]


def test_job_roadwx_stores_history_and_alerts(col, monkeypatch):
    import roadwx
    import lib as _lib
    c = col.store.connect()
    monkeypatch.setattr(col, "hazard_routes", lambda c: ["south"])
    monkeypatch.setattr(_lib, "Route", lambda k: type("R", (), {"key": k, "meta": {"states": ["UT", "CA"]}})())
    now = time.time()
    monkeypatch.setattr(roadwx, "plows", lambda r: [{"src": "UDOT", "vehicle": "UDOT:1", "mi": 160.2, "ts": now - 300, "speed": 30,
                                                     "bearing": 180, "lat": 39.0, "lon": -112.0}])
    fc = [{"layer": "L", "item": 1, "from_mi": 150, "to_mi": 170, "roadway": "I-15 Cove Fort", "forecast": "Snow covered", "rank": 3,
           "issued": "2026-12-04T07:02Z", "start": "2026-12-04T10:00Z", "end": "2026-12-04T13:00Z", "color": "#FF0000"}]
    monkeypatch.setattr(roadwx, "udot_forecast", lambda r: fc)
    inc = [{"center": "TKCC", "no": "0123", "time": "8:23 PM", "type": "Traffic Hazard", "location": "I80 W", "loc_desc": "WB 80 AT PICKETTS",
            "area": "Truckee", "lat": 39.27, "lon": -120.71, "mi": 540.0, "log": ["8:23 PM [4] 80 WB HARD CLOSURE FOR MULT SPINOUTS"]}]
    monkeypatch.setattr(roadwx, "chp", lambda r: inc)
    assert col.job_roadwx(c)["south"] == {"plow_pts": 1, "udot_rows": 1, "chp": 1}
    assert c.execute("SELECT COUNT(*) FROM plow_passes").fetchone()[0] == 1
    assert c.execute("SELECT forecast FROM road_forecasts").fetchone()[0] == "Snow covered"
    ev = {r["kind"]: r for r in c.execute("SELECT * FROM cond_events")}
    assert ev["udot_forecast"]["severity"] == 3 and "Cove Fort" in ev["udot_forecast"]["msg"]
    assert ev["chp"]["severity"] == 3 and "spinouts" in ev["chp"]["msg"]
    col.store.kv_set(c, "rwxts:south", 0)
    col.job_roadwx(c)  # same issuance + same incident flags: no duplicate alerts, no duplicate history rows
    assert c.execute("SELECT COUNT(*) FROM cond_events").fetchone()[0] == 2
    assert c.execute("SELECT COUNT(*) FROM plow_passes").fetchone()[0] == 1


def test_verdict_classes():
    import timeline
    r = type("R", (), {"meta": {"states": ["NV"]}, "key": "x"})()
    ctx = {"route": r, "missing": {}, "hr": {}}
    pt = lambda tags, el=6000, **k: {"mi": 10, "elev_ft": el, "tags": tags, "lat": 40, "lon": -115, "eta_utc": "2026-12-05T10:00+00:00", **k}  # noqa: E731
    leg = lambda *pts: [{"depart_utc": "2026-12-05T08:00+00:00", "points": list(pts)}]  # noqa: E731
    assert timeline.verdict(ctx, leg(pt([])))["verdict"] == "VERIFIED OPENING"
    assert timeline.verdict(ctx, leg(pt(["snow"])))["verdict"] == "CAUTION"
    assert timeline.verdict(ctx, leg(pt(["snow"]), pt(["chains_now"])))["verdict"] == "NO-GO"
    assert timeline.verdict(ctx, leg(pt(["beyond_forecast"])))["verdict"] == "UNKNOWN"
    assert timeline.verdict(ctx, leg(pt([], layer="hires", hrrr="no data at ETA (beyond ~48 h)")))["verdict"] == "TENTATIVE"
    ctx["missing"] = {"nbm": "HTTPError 429"}
    v = timeline.verdict(ctx, leg(pt([])))
    assert v["verdict"] == "UNKNOWN" and "NBM" in v["unknown"][0]


def test_udot_unknown_far_out_is_tentative_not_unknown(monkeypatch):
    import timeline
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    r = type("R", (), {"meta": {"states": ["UT"]}, "key": "south", "miles": 100.0})()
    fmt = lambda t: t.strftime("%Y-%m-%dT%H:%MZ")  # noqa: E731
    udot = [{"from_mi": 0, "to_mi": 100, "start": fmt(now - _dt.timedelta(hours=1)), "end": fmt(now + _dt.timedelta(hours=30)),
             "rank": None, "forecast": "Unknown", "roadway": "I-15", "issued": "x"}]
    ctx = {"route": r, "pts": [(50.0, (-112.0, 39.0))], "udot": udot, "missing": {}, "slow": 1.0, "stop_every_mi": 150, "stop_min": 25}
    monkeypatch.setattr(timeline, "_leg_seconds", lambda ctx, a, b: 0)
    rows = []
    timeline._hires_rows(ctx, now + _dt.timedelta(hours=1), 0, 100, rows)
    assert rows[0]["tags"] == ["udot_unknown"]
    rows = []
    timeline._hires_rows(ctx, now + _dt.timedelta(hours=20), 0, 100, rows)
    assert rows[0]["tags"] == [] and rows[0]["udot_beyond"]


def test_wssip_at_picks_window_nearest_eta():
    import hazards
    import datetime as _dt
    t = _dt.datetime(2026, 12, 5, 0, tzinfo=_dt.timezone.utc)
    rows = [{"start": t - _dt.timedelta(hours=18), "end": t + _dt.timedelta(hours=6), "level": "moderate", "spans": [(100, 140, 20)]},
            {"start": t - _dt.timedelta(hours=12), "end": t + _dt.timedelta(hours=12), "level": "moderate", "spans": [(100, 140, 40)]},
            {"start": t - _dt.timedelta(hours=12), "end": t + _dt.timedelta(hours=12), "level": "major", "spans": [(300, 320, 30)]}]
    assert hazards.wssip_at(rows, 120, t) == {"moderate": 40}
    assert hazards.wssip_at(rows, 310, t) == {"major": 30}
    assert hazards.wssip_at(rows, 200, t) == {}


def test_caltrans_cc_csv_fallback(monkeypatch):
    import lib
    csv = (b'index,recordDate,recordTime,district,locationName,nearbyPlace,longitude,latitude,elevation,direction,county,route,routeSuffix,'
           b'postmilePrefix,postmile,alignment,milepost,inService,statusDate,statusTime,status,statusDescription\n'
           b'3-ALP-89,2026-12-03,23:10:02,3,"Luther Pass",Markleeville,-119.93,38.78,7732,North,Alpine,SR-89,,,23.60,,31.03,true,'
           b'2026-12-03,16:42:27,R-2,"Chains required"\n')

    def fake_get(url, **k):
        if url.endswith(".json"):
            raise OSError("HTTP Error 500")
        return csv
    monkeypatch.setattr(lib, "get", fake_get)
    rec = lib.caltrans("cc", 3)[0]
    assert rec["statusData"]["status"] == "R-2" and rec["location"]["locationName"] == "Luther Pass"
    assert rec["location"]["elevation"] == "7732" and rec["statusData"]["statusTimestamp"]["statusTime"] == "16:42:27"
    monkeypatch.setattr(lib, "get", lambda url, **k: (_ for _ in ()).throw(OSError("HTTP Error 500")))
    import pytest
    with pytest.raises(OSError):  # both formats down -> still raises (feed-down is UNKNOWN, never 'no chains')
        lib.caltrans("cc", 3)
    assert lib.caltrans("cc", 4) == []  # D4 publishes no chain-control feed at all: no request, nothing to report


def test_parse_udot_rwa_fixture():
    import roadwx
    a = roadwx.parse_rwa(open(os.path.join(os.path.dirname(__file__), "fixtures", "udot_rwa.html"), "rb").read())
    assert a["period"].startswith("10 PM Thursday") and "December" in a["updated"]
    assert any(x.startswith("I-15, Scipio") for x in a["routes"]) and any(x.startswith("SR-210") for x in a["routes"])
    assert "Scipio" in a["text"] and "TravelWise" in a["text"]
    assert roadwx.parse_rwa(b"<html><body>No alert</body></html>") == {}


def test_synoptic_parse_and_no_token(monkeypatch):
    import synoptic
    monkeypatch.delenv("SYNOPTIC_TOKEN", raising=False)
    r = type("R", (), {"meta": {"name": "x"}, "locate": lambda self, p: (0.5 if p[0] > -113 else 9.0, 42.0)})()
    assert "no token" in synoptic.stations(r)["error"]
    d = {"SUMMARY": {"RESPONSE_CODE": 1}, "STATION": [
        {"STID": "UTSCI", "NAME": "I-15 Scipio Summit", "MNET_ID": "4", "ELEVATION": "6000", "LONGITUDE": "-112.1", "LATITUDE": "39.2",
         "OBSERVATIONS": {"date_time": ["2026-12-04T06:00:00Z", "2026-12-04T07:00:00Z"], "road_temp_set_1": [34.0, 31.0],
                          "road_surface_condition_set_1d": ["Wet", "Ice Watch"], "air_temp_set_1": [30, 28]}},
        {"STID": "FAR", "NAME": "far away", "LONGITUDE": "-114", "LATITUDE": "39", "OBSERVATIONS": {"date_time": ["x"], "road_temp_set_1": [1]}},
        {"STID": "NOPAVE", "NAME": "airport", "LONGITUDE": "-112", "LATITUDE": "39", "OBSERVATIONS": {"date_time": ["x"], "air_temp_set_1": [1]}}]}
    st = synoptic.parse(d, r)
    assert [s["station"] for s in st] == ["UTSCI"] and st[0]["obs"][1]["surface"] == "Ice Watch"
    t = synoptic.trend(st[0])
    assert "Ice Watch, pavement 31F" in t and "Wet->Ice Watch" in t and "pavement below 32F" in t


def test_failed_feed_shared_across_processes_and_named_right(monkeypatch, tmp_path):
    import lib
    import urllib.error
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    monkeypatch.setattr(lib, "_url_fail", {})
    monkeypatch.setattr(lib.time, "sleep", lambda s: None)
    calls = []

    def boom(req, timeout=0):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, None)
    monkeypatch.setattr(lib.urllib.request, "urlopen", boom)
    url = "https://cwwp2.dot.ca.gov/data/d4/cc/ccStatusD04.json"
    import pytest
    with pytest.raises(urllib.error.HTTPError):
        lib.get(url)
    assert len(calls) == 3
    lib._url_fail.clear()  # a different process: no in-memory state
    with pytest.raises(RuntimeError, match="shared across processes"):
        lib.get(url)
    assert len(calls) == 3  # served from the shared negative cache
    lib.prov_start()
    lib._prov_fetch("https://cwwp2.dot.ca.gov/data/d3/cms/cmsStatusD03.json", "network", 0)
    lib._prov_fetch("https://cwwp2.dot.ca.gov/data/d4/cc/ccStatusD04.json", "error", 0)
    names = [r["source"] for r in lib.PROV.get()]
    assert names[0].startswith("Caltrans changeable message signs") and names[1].startswith("Caltrans CWWP2")


def test_vehicle_profiles_relax_only_what_they_handle():
    import timeline
    r = type("R", (), {"meta": {"states": ["CA"]}, "key": "x"})()
    pts = [{"mi": 540, "elev_ft": 7000, "tags": ["chains_now"], "lat": 39.3, "lon": -120.3, "eta_utc": "2026-12-05T10:00+00:00"},
           {"mi": 545, "elev_ft": 7000, "tags": ["udot_snow_ice"], "lat": 39.3, "lon": -120.3, "eta_utc": "2026-12-05T10:00+00:00"}]
    leg = [{"depart_utc": "2026-12-05T08:00+00:00", "points": pts}]
    v = lambda veh: timeline.verdict({"route": r, "missing": {}, "hr": {}, "vehicle": veh}, leg)  # noqa: E731
    assert v("rwd_no_chains")["verdict"] == "NO-GO"
    assert v("carries_chains")["verdict"] == "NO-GO" and v("carries_chains")["veto"] == ["mi 545 udot_snow_ice"]
    assert v("awd_snow_tires")["verdict"] == "CAUTION"
    pts.append({"mi": 550, "elev_ft": 7000, "tags": ["closed_now"], "lat": 39.3, "lon": -120.3, "eta_utc": "2026-12-05T10:00+00:00"})
    assert v("awd_snow_tires_chains")["verdict"] == "NO-GO"  # a closure is a closure for everyone
    assert timeline.verdict({"route": r, "missing": {}}, [{"depart_utc": "2026-12-05T08:00+00:00", "points": []}])["verdict"] == "TENTATIVE"


def test_plan_route_alternatives_ranked(monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import server
    import planner
    R = lambda name, mi: type("R", (), {"meta": {"name": name}, "miles": mi})()  # noqa: E731
    plans = {"i80": ("NO-GO", 300), "us50": ("CAUTION", 120), "Ely, NV": ("TENTATIVE", 90)}
    seen = []

    def fake_run(route="", origin="", destination="", via="", **k):
        seen.append(k["vehicle"])
        key = route or via
        if key == "bad":
            raise ValueError("unknown route 'bad'")
        v, sc = plans[key]
        return {"route": R(key, 700), "best": {"score": sc, "legs": [1, 2], "nights": ["Ely"], "verdict": {"verdict": v, "veto": []}}}
    monkeypatch.setattr(planner, "run", fake_run)
    monkeypatch.setattr(planner, "best_plan", lambda out: out["best"])
    monkeypatch.setattr(planner, "render", lambda out: f'FULL {out["route"].meta["name"]}')
    out = server.plan_route(origin="SLC", destination="Alameda", alternatives="route:i80 | route:us50 | Ely, NV | route:bad", vehicle="awd_snow_tires")
    lines = [x for x in out.splitlines() if x.startswith("- ")]
    assert "TENTATIVE" in lines[0] and "CAUTION" in lines[1] and "NO-GO" in lines[2] and "cannot plan" in lines[3]
    assert "FULL Ely, NV" in out and set(seen) == {"awd_snow_tires"}
    assert "vehicle must be one of" in server.plan_route(route="i80", vehicle="tank")


def test_host_spacing_and_backoff_shared_across_processes(monkeypatch, tmp_path):
    import lib
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    monkeypatch.setattr(lib, "_host_cool", {})
    slept = []
    monkeypatch.setattr(lib.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setitem(lib.HOST_SPACING, "example.test", 5.0)
    lib._throttle("example.test").release()
    lib._throttle("example.test").release()   # same host again: must wait ~5 s even though it's a "new" call
    assert slept and 4.0 < slept[-1] <= 5.0
    lib._host_file("example.test", lambda st: {**st, "cool": lib.time.time() + 300})  # another process got a 429
    import pytest
    with pytest.raises(RuntimeError, match="back off"):
        lib._throttle("example.test")


def test_roadwx_job_does_not_hold_write_lock_across_network(col, monkeypatch):
    import roadwx
    import lib as _lib
    c = col.store.connect()
    monkeypatch.setattr(col, "hazard_routes", lambda c: ["south"])
    monkeypatch.setattr(_lib, "Route", lambda k: type("R", (), {"key": k, "meta": {"states": ["UT"]}})())
    monkeypatch.setattr(roadwx, "plows", lambda r: [{"src": "UDOT", "vehicle": "UDOT:1", "mi": 1.0, "ts": time.time(), "speed": 1,
                                                     "bearing": 0, "lat": 39.0, "lon": -112.0}])
    seen = {}

    def slow_network(r):  # while the 'network' runs, another connection must be able to write
        other = col.store.connect()
        other.execute("PRAGMA busy_timeout=100")
        other.execute("INSERT INTO kv VALUES ('probe', '1') ON CONFLICT(k) DO UPDATE SET v='1'")
        other.commit()
        seen["ok"] = True
        return []
    monkeypatch.setattr(roadwx, "udot_forecast", slow_network)
    monkeypatch.setattr(roadwx, "chp", lambda r: [])
    col.job_roadwx(c)
    assert seen.get("ok")


def test_rwa_period_and_caution_when_rows_unknown(monkeypatch):
    import roadwx
    import timeline
    import datetime as _dt
    a = {"period": "10 PM Thursday Through 10 PM Friday", "updated": "12:30 PM Thursday, December 3rd, 2026"}
    s, e = roadwx.rwa_period(a)
    assert s.isoformat() == "2026-12-04T05:00:00+00:00" and e.isoformat() == "2026-12-05T05:00:00+00:00"
    assert roadwx.rwa_period({"period": "garbage", "updated": ""}) is None
    r = type("R", (), {"meta": {"states": ["UT"]}, "key": "south", "miles": 300.0})()
    ctx = {"route": r, "pts": [(160.0, (-112.17, 39.2))], "missing": {}, "rwa": {"on_route": ["I-15, Scipio summit"], "window": (s, e)},
           "hr": {"pts": [(160.0, (-112.17, 39.2), 5900), (20.0, (-111.9, 40.5), 4400)]}}
    monkeypatch.setattr(timeline, "_leg_seconds", lambda ctx, a, b: 0)
    monkeypatch.setattr("shortrange.point_tags", lambda hr, j, eta: ([], {}))
    rows = []
    timeline._hires_rows(ctx, _dt.datetime(2026, 12, 4, 22, tzinfo=_dt.timezone.utc), 0, 300, rows)
    by = {x["mi"]: x for x in rows}
    assert by[160.0]["tags"] == ["udot_rwa"] and "Scipio" in by[160.0]["udot_rwa"]
    assert by[20.0]["tags"] == []  # below 5000 ft and not 'Entire Route'
    rows = []
    timeline._hires_rows(ctx, _dt.datetime(2026, 12, 6, 22, tzinfo=_dt.timezone.utc), 0, 300, rows)
    assert all(x["tags"] == [] for x in rows)  # outside the alert period


def test_model_fetch_falls_back_to_recent_cache_labelled_stale(monkeypatch, tmp_path):
    import shortrange
    import lib
    import json as _j
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    pts = [(0.0, (-112.0, 39.0), 5000)]
    good = {"hourly": {"time": ["2026-12-04T10:00"], "snowfall": [0.1]}}
    monkeypatch.setattr(lib, "get", lambda url, **k: good)
    assert shortrange._fetch("m", pts, "snowfall", 2, {}) == [good["hourly"]]
    url = [None]

    def remember(url_, **k):
        url[0] = url_
        raise RuntimeError("HTTP Error 429: Too Many Requests")
    monkeypatch.setattr(lib, "get", remember)
    import pytest
    with pytest.raises(RuntimeError):
        shortrange._fetch("m", pts, "snowfall", 2, {})  # nothing cached yet -> the error surfaces (layer UNKNOWN)
    import os as _os
    cp = lib._cache_path(url[0])
    _os.makedirs(_os.path.dirname(cp), exist_ok=True)
    open(cp, "w").write(_j.dumps(good))
    st = {}
    assert shortrange._fetch("m", pts, "snowfall", 2, st) == [good["hourly"]] and "429" in st["m"]
    old = time.time() - 4 * 3600
    _os.utime(cp, (old, old))
    with pytest.raises(RuntimeError):
        shortrange._fetch("m", pts, "snowfall", 2, {})  # > 3 h old: not evidence any more


def test_dead_endpoint_backs_off_exponentially(monkeypatch, tmp_path):
    import lib
    import urllib.error
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    monkeypatch.setattr(lib, "_url_fail", {})
    monkeypatch.setattr(lib.time, "sleep", lambda s: None)
    url = "https://cwwp2.dot.ca.gov/data/d4/rwis/rwisStatusD04.json"
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, None)
    monkeypatch.setattr(lib.urllib.request, "urlopen", boom)
    assert [lib.fail_window(n) for n in (1, 2, 3, 6, 9)] == [120, 240, 480, 3600, 3600]
    import pytest
    import os
    fp = lib._cache_path(url) + ".fail"
    for n in (1, 2, 3):
        with pytest.raises(Exception):
            lib.get(url)
        assert lib._fail_read(fp)[0] == n
        lib._url_fail.clear()
        before = len(calls)
        with pytest.raises(Exception):
            lib.get(url)  # inside the window: served from the negative cache, no request
        assert len(calls) == before
        lib._url_fail.clear()
        old = time.time() - lib.fail_window(n) - 1
        os.utime(fp, (old, old))


def test_run_budget_reports_slow_layer_unknown(monkeypatch, tmp_path):
    import server
    import sys as _s
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "fast.py").write_text("print('fast ok')")
    (tmp_path / "tools" / "slow.py").write_text("import time; time.sleep(5); print('slow')")
    monkeypatch.setattr(server, "ROOT", str(tmp_path))
    real = server.subprocess.Popen
    monkeypatch.setattr(server.subprocess, "Popen", lambda cmd, **k: real([_s.executable, cmd[3], *cmd[4:]], **k))
    t = time.time()
    out = server._run_budget([("fast.py", []), ("slow.py", ["x"])], budget=1.5)
    assert time.time() - t < 4
    assert out[0] == "fast ok" and "UNKNOWN" in out[1] and "slow.py x" in out[1]


def test_road_weather_serves_fresh_stored_chp(monkeypatch, tmp_path):
    import server
    import json as _j
    c = server.db()
    store_ = server.store
    t = time.time()
    store_.kv_set(c, "chpts:i80", {"ts": t - 60, "errors": ["GVCC: HTTPError 503"]})
    c.execute("INSERT INTO chp_incidents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              ("i80", "GVCC", "0420", t - 3000, t - 30, "4:20 AM", "1125-Traffic Hazard", "I80 W / Donner Pass Rd", "spinouts", "Truckee",
               39.3, -120.3, 540.0, "[]", _j.dumps(["chains required"])))
    c.execute("INSERT INTO chp_incidents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              ("i80", "GVCC", "0100", t - 9000, t - 4000, "1:00 AM", "Old", "gone", "", "", 39.3, -120.3, 500.0, "[]", "[]"))
    c.commit()
    out = server._stored_chp("i80")
    assert "collector poll" in out and "Donner Pass Rd" in out and "chains required" in out and "Old" not in out and "HTTPError 503" in out
    store_.kv_set(c, "chpts:i80", {"ts": t - 3600})
    assert server._stored_chp("i80") is None  # stale poll -> caller fetches live


def test_roadwx_job_defers_routes_past_budget(col, monkeypatch):
    import roadwx
    import lib as _lib
    c = col.store.connect()
    monkeypatch.setattr(col, "hazard_routes", lambda c: ["a", "b", "c"])
    col.store.kv_set(c, "rwxts:c", 1)   # most overdue -> first
    col.store.kv_set(c, "rwxts:a", 2)
    col.store.kv_set(c, "rwxts:b", 3)
    monkeypatch.setitem(col.CFG, "ROADWX_BUDGET_S", 0.05)
    order = []
    monkeypatch.setattr(_lib, "Route", lambda k: type("R", (), {"key": k, "meta": {"states": ["UT"]}})())

    def slow(r):
        order.append(r.key)
        time.sleep(0.1)
        return []
    monkeypatch.setattr(roadwx, "plows", slow)
    monkeypatch.setattr(roadwx, "udot_forecast", lambda r: [])
    monkeypatch.setattr(roadwx, "chp", lambda r: [])
    col.job_roadwx(c)
    assert order == ["c"]  # budget spent on the most overdue route; a and b deferred to the next run


def test_worst_reason_prefers_travel_direction_and_all_vehicles(col):
    items = [{"kind": "CLOSED", "dir": "East", "text": "IS CLOSED TO VEHICLES TOWING DOUBLE TRAILERS"},
             {"kind": "CLOSED", "dir": "West", "text": "IS CLOSED FROM THE NEVADA STATE LINE TO TRUCKEE"},
             {"kind": "CLOSED", "dir": "West", "text": "IS CLOSED TO TRUCKS"}]
    assert "NEVADA STATE LINE" in col.pick_reason_item(items, "west")["text"]
    assert col.pick_reason_item(items[:1], "west")["dir"] == "East"   # only item -> still quoted
    assert col.pick_reason_item([], "west") == {}
    assert col.travel_dir("i80") == "west"

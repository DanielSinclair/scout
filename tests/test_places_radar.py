"""ZIP forecasts + advisories, interstate corridors, live radar colour decoding."""
import json
import os
import sys
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]


def test_advisory_changes():
    import places
    watch = {"event": "Winter Storm Watch", "from_mi": 500, "to_mi": 560, "ends": "2026-12-06T10:00", "what": "snow 1-2 ft"}
    warn = {"event": "Winter Storm Warning", "from_mi": 500, "to_mi": 560, "ends": "2026-12-06T18:00", "what": "2-3 ft snow"}
    ch = places.advisory_changes([watch], [warn])
    assert (3, ch[0][1]) == ch[0] and ch[0][1].startswith("NEW Winter Storm Warning")
    assert any(s == 0 and "Watch" in m and "ended" in m for s, m in ch)
    ext = dict(warn, ends="2026-12-07T06:00")
    assert places.advisory_changes([warn], [ext]) == [(3, "Winter Storm Warning (mi 500-560) EXTENDED until 2026-12-07T06:00")]
    assert places.advisory_changes([warn], [warn]) == []
    assert places.adv_severity("Wind Advisory") == 2 and places.adv_severity("Special Weather Statement") == 1


def test_daily_changes():
    import places
    d = lambda snow, lo=25, rain=0, gust=20: [{"date": "2026-12-07", "snow": snow, "lo": lo, "rain": rain, "gust": gust}]  # noqa: E731
    assert places.daily_changes(d(0), d(5))[0][0] == 3
    assert places.daily_changes(d(2), d(1.9)) == []                       # noise ignored
    assert places.daily_changes(d(6), d(1))[0][0] == 0                     # improving
    assert any("ICE" in m for _, m in places.daily_changes(d(0, 34, 0), d(0, 30, 0.2)))
    assert any("gusts" in m for _, m in places.daily_changes(d(0), d(0, gust=60)))


@pytest.fixture
def col(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.delenv("RW_PUSH_URL", raising=False)
    monkeypatch.delenv("RW_POSTHOG_KEY", raising=False)
    for m in ("store", "collector", "catalog", "classify", "telemetry", "places"):
        sys.modules.pop(m, None)
    import collector
    return collector


def _fc(snow):
    return {"hourly": {"time": ["2026-12-06T10:00"], "temperature_2m": [30]},
            "daily": {"time": ["2026-12-07"], "weather_code": [73], "temperature_2m_max": [35], "temperature_2m_min": [20],
                      "snowfall_sum": [snow], "rain_sum": [0], "precipitation_probability_max": [90], "wind_gusts_10m_max": [30]},
            "tz": "America/Los_Angeles", "elev_ft": 5900}


def test_job_places_alerts_on_change_and_falls_back(col, monkeypatch):
    c = col.store.connect()
    c.execute("INSERT INTO places VALUES ('96161','Truckee, CA',39.34,-120.17,'',0)")
    c.commit()
    snow = {"v": 1.0}
    al = {"v": []}
    monkeypatch.setattr(col.places, "fetch", lambda ps, days: [{**p, **_fc(snow["v"])} for p in ps])
    monkeypatch.setattr(col.places, "alerts", lambda la, lo: al["v"])
    monkeypatch.setattr(col.places, "nws_text", lambda la, lo: [{"name": "Tonight", "text": "Snow."}])
    assert col.job_places(c)["zips"] == 1
    assert col.job_places(c) is None                                   # not due yet
    c.execute("UPDATE place_forecasts SET ts=0")
    snow["v"] = 8.0
    al["v"] = [{"event": "Winter Storm Warning", "from_mi": None, "to_mi": None, "ends": "x", "what": "heavy snow"}]
    col.job_places(c)
    ev = c.execute("SELECT kind, severity, msg FROM cond_events ORDER BY id").fetchall()
    kinds = {e["kind"] for e in ev}
    assert kinds == {"forecast", "advisory"} and all(e["severity"] == 3 for e in ev)
    assert any("96161 Truckee, CA" in e["msg"] for e in ev)

    def down(ps, days):
        raise TimeoutError("open-meteo down")
    c.execute("UPDATE place_forecasts SET ts=0")
    monkeypatch.setattr(col.places, "fetch", down)
    monkeypatch.setattr(col.places, "nws_hourly", lambda la, lo, hours=48: [{"time": "2026-12-06T10:00", "temp": 30}])
    assert col.job_places(c)["source"] == "nws-only"
    row = c.execute("SELECT daily, source FROM place_forecasts").fetchone()
    assert row["source"] == "nws-only" and json.loads(row["daily"])[0]["snow"] == 8.0   # keeps last good daily


def test_corridor_watches_idempotent(col):
    c = col.store.connect()
    n = col.ensure_corridor_watches(c)
    assert n >= 15
    col.ensure_corridor_watches(c)
    rows = c.execute("SELECT target, every_mi, interval_min, sticky FROM watches WHERE note LIKE 'corridor:%'").fetchall()
    assert len(rows) == n and {r["target"] for r in rows} >= {"i5", "i15", "i70", "i84", "i80e", "i10", "i8", "i40", "i11"}
    assert all(r["every_mi"] == 15 and r["interval_min"] == 30 and r["sticky"] == 0 for r in rows)


def test_classifier_low_priority_gets_leftovers(monkeypatch):
    sys.modules.pop("classify", None)
    import classify
    monkeypatch.setenv("RW_CLASSIFIER", "workers-ai")
    monkeypatch.setenv("RW_CLASSIFIER_MAX_PER_H", "4")
    monkeypatch.setattr(classify, "_post", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    monkeypatch.setenv("RW_WORKERS_AI_TOKEN", "t")
    classify._calls.clear()
    assert classify.classify(b"x", {}, low_priority=True) is not None
    assert classify.classify(b"x", {}, low_priority=True) is not None
    assert classify.classify(b"x", {}, low_priority=True) is None      # half the cap reached
    assert classify.classify(b"x", {}) is not None                     # trip-route frames still go through


def test_radar_colour_decoding():
    from PIL import Image
    import liveradar
    leg = Image.new("RGBA", (500, 30))
    for x in range(500):
        for y in range(30):
            leg.putpixel((x, y), (x % 256, (x * 3) % 256, 255 - x % 256, 255))
    table = liveradar.refl_table(leg)
    im = Image.new("RGBA", (20, 20), (0, 0, 0, 0))
    im.putpixel((10, 10), leg.getpixel((237, 4)))                       # 20 dBZ
    assert liveradar.dbz_at(im, 10, 10, table) == 20.0
    assert liveradar.dbz_at(im, 2, 2, table, r=1) is None
    pt = liveradar.PTYPE
    im2 = Image.new("RGBA", (5, 5), pt[1][1] + (255,))
    assert liveradar.ptype_at(im2, 2, 2, pt) == "snow"
    assert liveradar.intensity("snow", 22) == "heavy" and liveradar.intensity("warm rain", 22) == "moderate"


def test_frame_bbox_aspect():
    import liveradar
    bbox, w, h = liveradar.frame_bbox([(-120.5, 39.2), (-120.0, 39.3)], 1000)
    assert w == 1000 and 450 <= h <= 1400
    x, y = liveradar.to_px(-120.25, 39.25, bbox, w, h)
    assert abs(x - 500) < 5 and abs(y - h / 2) < 30


def test_tracking_management_via_mcp_tools(monkeypatch):
    import shutil
    d = tempfile.mkdtemp()
    monkeypatch.setenv("RW_DATA", d)
    monkeypatch.setenv("RW_TOKEN", "t0k")
    for m in ("store", "server", "lib", "places"):
        sys.modules.pop(m, None)
    import lib
    cfgdir = os.path.join(d, "config")
    shutil.copytree(lib.CONFIG, cfgdir)                     # never touch the real config
    monkeypatch.setattr(lib, "CONFIG", cfgdir)
    import server
    monkeypatch.setattr(server.lib, "CONFIG", cfgdir)
    assert "tracked" in server.set_route_tracking("ca70", True)
    with server.contextlib.closing(server.db()) as c:
        assert c.execute("SELECT COUNT(*) n FROM watches WHERE target='ca70' AND note LIKE 'corridor:%'").fetchone()["n"] == 1
    assert "[tracked" in [l for l in server.list_routes().splitlines() if l.startswith("ca70")][0]
    assert "no longer tracked" in server.set_route_tracking("ca70", False)
    with server.contextlib.closing(server.db()) as c:
        assert c.execute("SELECT COUNT(*) n FROM watches WHERE target='ca70' AND note LIKE 'corridor:%'").fetchone()["n"] == 0
    assert "unknown route" in server.set_route_tracking("nope")
    import places
    monkeypatch.setattr(places, "zip_info", lambda z: {"zip": z, "label": "Truckee, CA", "lat": 39.3, "lon": -120.2})
    assert "tracking 1" in server.track_zips("96161")
    assert "96161 Truckee, CA: first forecast pending" in server.list_tracked_zips()
    assert "removed 1" in server.untrack_zips("96161")
    n0 = len(lib._cfg("overnight.json")["towns"])
    server.add_overnight_town("Test Town", -118.0, 40.0)
    assert f"{n0} towns left" in server.remove_overnight_town("test town")


def test_ep_handles_not_reported():
    import conditions
    assert conditions._ep("Not Reported") is None and conditions._ep("") is None and conditions._ep("-120.5") == -120.5


def test_read_skill_tool(monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t0k")
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server"):
        sys.modules.pop(m, None)
    import server
    assert "Hard rules" in server.read_skill() and "references/decision-rules.md" in server.read_skill()
    assert "No-go" in server.read_skill("route-safety-briefing", "references/decision-rules.md")
    assert server.read_skill("").startswith("skills:")
    assert "files:" in server.read_skill("route-safety-briefing", "../../etc/passwd")

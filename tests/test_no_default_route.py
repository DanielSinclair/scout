"""Scout has no default route: every tool resolves what the caller asked for, and a call that names nothing gets a
short how-to-ask message instead of an answer about some other road (it used to answer for I-80 silently)."""
import json
import os
import sqlite3
import sys
import tempfile
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.setenv("RW_TOKEN", "t0k")
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry"):
        sys.modules.pop(m, None)
    import server
    return server


def test_config_has_no_default_route_and_every_route_declares_its_ends():
    cfg = json.load(open(os.path.join(ROOT, "config", "routes.json")))
    assert "default_route" not in cfg
    for k, m in cfg["routes"].items():
        assert m.get("start", {}).get("lonlat") and m.get("end", {}).get("lonlat") and "via" in m, k


def test_lib_has_no_default_endpoints():
    import lib
    assert not hasattr(lib, "START") and not hasattr(lib, "END")


@pytest.mark.parametrize("meta", [
    {"via": [], "end": {"lonlat": [-119.8, 39.5]}},
    {"via": [], "start": {"lonlat": [-121.5, 38.6]}},
    {"start": {"lonlat": [-121.5, 38.6]}, "end": {"lonlat": [-119.8, 39.5]}},
])
def test_route_without_start_end_or_via_errors(monkeypatch, meta):
    import lib
    monkeypatch.setattr(lib, "cached", lambda *a, **k: pytest.fail("must fail before any OSRM call"))
    with pytest.raises(ValueError, match="missing"):
        lib.Route("adhoc", meta)


def test_route_waypoints_in_order():
    import lib
    m = {"start": {"lonlat": [-121.5, 38.6]}, "via": [[-120.3, 39.3]], "end": {"lonlat": [-119.8, 39.5]}}
    assert lib.route_waypoints(m) == [(-121.5, 38.6), (-120.3, 39.3), (-119.8, 39.5)]


@pytest.mark.parametrize("tool,kwargs", [
    ("route_status", {}), ("road_conditions", {}), ("conditions_history", {}), ("find_superchargers", {}),
    ("drive_timeline", {"depart_local": "2026-12-28 07:00"}), ("camera_frames", {}), ("road_weather", {}),
    ("road_hazards", {}), ("pavement_history", {}), ("refresh_now", {}),
])
def test_no_route_raises_guidance(server, monkeypatch, tool, kwargs):
    monkeypatch.setattr(server, "_run", lambda *a, **k: pytest.fail("must not run a script for an unnamed route"))
    with pytest.raises(ValueError, match="Tell me the road or the trip"):
        getattr(server, tool)(**kwargs)


def test_no_route_returns_guidance(server):
    assert server.weather_advisories().startswith("Tell me the road or the trip")
    assert server.live_radar()[0].startswith("Tell me the road or the trip")


def test_planner_needs_route_or_trip():
    import planner
    with pytest.raises(ValueError, match="Tell me the road or the trip"):
        planner.run()


def test_list_routes_shows_no_default(server):
    assert "default_route" not in json.loads(server.list_routes(detail=True))
    assert not server.list_routes().startswith("default")


def test_drop_default_route_watches_migration(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    sys.modules.pop("store", None)
    import store
    c = store.connect()
    ins = "INSERT INTO watches (kind, target, interval_min, sticky, note, created) VALUES (?,?,?,?,?,?)"
    c.execute(ins, ("route", "i80", 15, 1, "primary route", time.time()))
    c.execute(ins, ("route", "i80", 20, 0, "trip:i80 (standing trip-route watch)", time.time()))
    c.execute(ins, ("route", "i70co", 10, 1, "ski weekend", time.time()))
    c.commit()
    assert store.drop_default_route_watches(c) == 1
    assert store.drop_default_route_watches(c) == 0  # idempotent
    left = {(r["target"], r["note"]) for r in c.execute("SELECT target, note FROM watches")}
    assert left == {("i80", "trip:i80 (standing trip-route watch)"), ("i70co", "ski weekend")}
    c.close()


def test_pass_status_without_a_pass_asks(server):
    r = server.pass_status()
    assert r.isError and r.content[0].text.startswith("Tell me the road or the trip")


def test_camera_selection_without_anything_asks_not_donner():
    import campage
    s = campage.select_cameras({"routes": [], "regions": []}, {}, time.time(), {})
    assert s["error"].startswith("Tell me the road or the trip") and not s["picks"]


@pytest.mark.parametrize("lonlat,tz", [
    ((-122.33, 47.61), "America/Los_Angeles"),   # Seattle
    ((-121.41, 47.42), "America/Los_Angeles"),   # Snoqualmie Pass
    ((-116.78, 47.69), "America/Los_Angeles"),   # Coeur d'Alene (Idaho panhandle)
    ((-116.20, 43.62), "America/Denver"),        # Boise
    ((-117.30, 43.98), "America/Denver"),        # Ontario, OR (Malheur County)
    ((-114.04, 40.73), "America/Denver"),        # West Wendover, NV
    ((-114.74, 36.01), "America/Los_Angeles"),   # Hoover Dam, NV side
    ((-112.07, 33.45), "America/Phoenix"),       # Phoenix (no DST)
    ((-111.65, 35.20), "America/Phoenix"),       # Flagstaff
    ((-111.24, 36.13), "America/Denver"),        # Tuba City (Navajo Nation keeps DST)
    ((-105.94, 39.68), "America/Denver"),        # Eisenhower Tunnel
    ((-106.44, 31.76), "America/Denver"),        # El Paso
    ((-101.85, 33.58), "America/Chicago"),       # Lubbock
    ((-103.23, 44.08), "America/Denver"),        # Rapid City
    ((-100.35, 44.37), "America/Chicago"),       # Pierre
    ((-87.63, 41.88), "America/Chicago"),        # Chicago
    ((-86.16, 39.77), "America/New_York"),       # Indianapolis
    ((-86.78, 36.16), "America/Chicago"),        # Nashville
    ((-84.39, 33.75), "America/New_York"),       # Atlanta
    ((-71.06, 42.36), "America/New_York"),       # Boston
    ((-73.21, 44.48), "America/New_York"),       # Burlington, VT
    ((-149.90, 61.22), "America/Anchorage"),     # Anchorage
    ((-135.44, 59.24), "America/Anchorage"),     # Haines
    ((-157.86, 21.31), "Pacific/Honolulu"),
])
def test_tz_name_anywhere_in_the_us(lonlat, tz):
    import lib
    import planner
    assert lib.tz_name(*lonlat) == tz
    assert planner.tz_of(*lonlat).key == tz


def test_route_timezones_from_their_own_coordinates():
    import lib
    routes = lib.load_routes()
    assert lib.route_tz(routes["i90wa"]) == ("America/Los_Angeles", "America/Los_Angeles")   # Washington
    assert lib.route_tz(routes["i89"]) == ("America/New_York", "America/New_York")           # New Hampshire - Vermont
    assert lib.route_tz(routes["i90mt"]) == ("America/Los_Angeles", "America/Denver")         # Coeur d'Alene - Bozeman
    az = {"start": {"lonlat": [-112.07, 33.45]}, "via": [], "end": {"lonlat": [-111.65, 35.20]}}  # Phoenix - Flagstaff
    assert lib.route_tz(az) == ("America/Phoenix", "America/Phoenix")


def test_timeline_tools_pass_no_timezone_unless_asked(server, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_run", lambda script, *a, **k: calls.append([str(x) for x in a]) or "ok")
    server.drive_timeline(depart_local="2026-12-28 07:00", route="i90wa")
    server.best_departure(window_start_local="2026-12-28 05:00", window_end_local="2026-12-28 10:00", route="i70co", tz="America/Phoenix")
    assert "--tz" not in calls[0] and "--end-tz" not in calls[0]
    assert calls[1][calls[1].index("--tz") + 1] == "America/Phoenix" and "--end-tz" not in calls[1]

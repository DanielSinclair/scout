"""Offline point-to-state lookup (tools/geo/us_states.json, Census cartographic boundaries) and route state lists
derived from the driven geometry, for any route in the US (the planner used to know only UT / NV / CA)."""
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
import lib  # noqa: E402


@pytest.mark.parametrize("lonlat,st", [
    ((-120.1446, 39.1677), "CA"), ((-119.944, 39.251), "NV"),      # Lake Tahoe: Tahoe City / Incline Village
    ((-119.984, 38.933), "CA"), ((-119.940, 38.962), "NV"),       # South Lake Tahoe / Stateline
    ((-114.035, 40.737), "UT"), ((-114.065, 40.739), "NV"),       # Wendover / West Wendover
    ((-94.070, 33.430), "TX"), ((-94.020, 33.440), "AR"),         # Texarkana
    ((-94.578, 39.100), "MO"), ((-94.630, 39.110), "KS"),         # Kansas City
    ((-109.06, 36.99), "AZ"), ((-109.04, 36.99), "NM"), ((-109.06, 37.01), "UT"), ((-109.04, 37.01), "CO"),  # Four Corners
    ((-121.41, 47.42), "WA"),                                     # Snoqualmie Pass
    ((-72.56, 42.85), "VT"), ((-72.29, 43.70), "NH"), ((-72.32, 43.65), "VT"),  # Brattleboro / Hanover / White River Jct
    ((-70.76, 43.07), "NH"), ((-70.74, 43.09), "ME"),             # Portsmouth / Kittery
    ((-122.33, 47.61), "WA"), ((-77.03, 38.90), "DC"), ((-157.86, 21.31), "HI"), ((-149.90, 61.22), "AK"),
])
def test_state_at_near_borders(lonlat, st):
    assert lib.state_at(*lonlat) == st


def test_state_at_outside_the_us_is_none():
    assert lib.state_at(-130.0, 40.0) is None       # Pacific Ocean
    assert lib.state_at(-123.1, 49.28) is None      # Vancouver, BC


def test_boundary_file_records_source_and_covers_all_states():
    d = json.load(open(os.path.join(ROOT, "tools", "geo", "us_states.json")))
    assert "census.gov" in d["_source"] and "Public domain" in d["_license"]
    assert set(d["states"]) == set(lib.STATE_NAMES) and len(d["states"]) == 51
    assert os.path.getsize(os.path.join(ROOT, "tools", "geo", "us_states.json")) < 450_000


def _line(*pts, step_mi=1.0):
    """Hand-drawn polyline along the real highway, densified to ~1 mi."""
    out = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        n = max(1, int(lib.hav(a, b) / step_mi))
        out += [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(1, n + 1)]
    return out


DRIVES = {
    "denver_vail": (_line((-104.99, 39.74), (-105.22, 39.72), (-105.51, 39.74), (-105.94, 39.68), (-106.15, 39.63), (-106.37, 39.64)), ["CO"]),
    "seattle_spokane": (_line((-122.33, 47.61), (-121.41, 47.42), (-120.55, 46.99), (-119.28, 47.13), (-117.43, 47.66)), ["WA"]),
    "boston_burlington": (_line((-71.06, 42.36), (-71.30, 42.70), (-71.54, 43.21), (-72.32, 43.65), (-72.58, 44.26), (-73.21, 44.48)), ["MA", "NH", "VT"]),
    "flagstaff_vegas": (_line((-111.65, 35.20), (-112.19, 35.25), (-113.05, 35.19), (-114.05, 35.19), (-114.40, 35.60), (-114.74, 36.01), (-115.14, 36.17)), ["AZ", "NV"]),
}


@pytest.mark.parametrize("name", DRIVES)
def test_states_along_a_drive_in_travel_order(name):
    pts, want = DRIVES[name]
    assert lib.states_along(pts) == want


def test_adhoc_plan_gets_states_from_its_geometry(monkeypatch):
    import planner
    pts, _ = DRIVES["seattle_spokane"]
    places = {"Seattle, WA": (-122.33, 47.61, "Seattle, WA"), "Spokane, WA": (-117.43, 47.66, "Spokane, WA")}
    monkeypatch.setattr(planner, "geocode", lambda q: places[q])
    monkeypatch.setattr(lib, "cached", lambda *a, **k: {"routes": [{"geometry": {"coordinates": pts}, "distance": 450000, "duration": 16000}]})
    r = planner.adhoc_route("Seattle, WA", "Spokane, WA")
    assert r.meta["states"] == ["WA"] and r.meta["caltrans_districts"] == []
    assert planner.state_of(-121.41, 47.42) == "WA"


def test_drive_match_reports_crossed_states(monkeypatch):
    import resolve
    pts, _ = DRIVES["boston_burlington"]
    places = {"Boston": (-71.06, 42.36, "Boston, MA"), "Burlington": (-73.21, 44.48, "Burlington, VT")}
    monkeypatch.setattr(resolve.superchargers, "geocode", lambda q: places[q])
    monkeypatch.setattr(lib, "cached", lambda *a, **k: {"routes": [{"geometry": {"coordinates": pts}, "distance": 350000, "duration": 13000}]})
    monkeypatch.setattr(resolve.feedback, "match_routes", lambda a, b: [])
    assert resolve.resolve("Boston", "Burlington")["states"] == ["MA", "NH", "VT"]


def test_configured_routes_and_region_passes_declare_their_states():
    bad = {k: lib.undeclared_states(m) for k, m in lib.load_routes().items() if lib.undeclared_states(m)}
    assert not bad, f"routes.json states miss the states their own waypoints are in: {bad}"
    for reg in json.load(open(os.path.join(ROOT, "config", "regions.json")))["regions"]:
        for p in reg.get("passes", []):
            assert lib.state_at(p["lon"], p["lat"]) in reg.get("states", []), (reg["key"], p["name"])
    assert lib.undeclared_states({"start": {"lonlat": [-104.99, 39.74]}, "via": [], "end": {"lonlat": [-112.07, 33.45]},
                                  "states": ["CO"]}) == ["AZ"]

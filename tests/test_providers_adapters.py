"""Provider adapters (tools/providers) parse their real feeds. Fixtures are trimmed captures from 2026-12-26.
Run: uv run --with pytest pytest -q tests/test_providers_adapters.py"""
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
FIX = os.path.join(os.path.dirname(__file__), "fixtures")
sys.path.insert(0, os.path.join(ROOT, "tools"))
import lib  # noqa: E402
import providers  # noqa: E402
from providers import _util as u, atis, cars511x, nmroads, tripcheck, wsdot, wydot  # noqa: E402


def fx(name):
    return json.load(open(os.path.join(FIX, name)))


class BoxRoute:
    """Everything inside a lon/lat box is on the route; route mile = longitude offset * 50."""
    meta = {"states": [], "name": "t"}

    def __init__(self, box=(-180, -90, 180, 90)):
        self.box = box

    def locate(self, p):
        lo, la = p
        x0, y0, x1, y1 = self.box
        return (0.1 if x0 <= lo <= x1 and y0 <= la <= y1 else 80.0), (lo - x0) * 50

    def roads(self):
        return ["I 80"]


def check_camera(c, state):
    assert c["id"].startswith(f"{state}-") and c["state"] == state
    assert c["url"].startswith("http") and -180 <= c["lon"] <= -100 and 30 <= c["lat"] <= 50


def check_chain(r):
    assert set(r) >= {"mi", "route", "where", "dir", "elev_ft", "status", "desc", "since", "src"}
    assert r["status"] in ("R-0", "R-1", "R-2", "R-3", "HT", "MIN", "FEED_DOWN", "FEED_DOWN_NONCRITICAL")


def check_condition(r):
    assert set(r) >= {"road", "segment", "condition", "weather", "restriction", "also", "updated"}


# ---------------- chain wording -> Caltrans codes ----------------

@pytest.mark.parametrize("text,code", [
    ("No restrictions", "R-0"),
    ("Traction Tires Advised, Oversize Vehicles Prohibited.", "R-0"),
    ("Carry Chains or Traction Tires", "R-0"),
    ("Traction Tires Required", "R-1"),
    ("Traction Tires Required, Chains required on Vehicles over 10,000 gross vehicle weight. Oversize Vehicles Prohibited.", "R-1"),
    ("Chains Required. Traction tires allowed in place of chains on vehicles under 10,000 GVW and not towing", "R-1"),
    ("US 6 in both directions: Passenger vehicle traction law.", "R-1"),
    ("Chains required on all vehicles except all wheel drive", "R-2"),
    ("Chains Required, Traction Tires Allowed on Vehicles Under 10,000 GVW", "R-1"),
    ("Chains required on all vehicles", "R-3"),
    ("I-70 westbound: Passenger vehicle chain law.", "R-3"),
    ("Chains Required on vehicles towing or over 10,000 GVW", "MIN"),
    ("Chains Required For Towing Units westbound until further notice.", "MIN"),
    ("Commercial vehicle chain law", "MIN"),
    ("Pass Closed", "HT"),
    ("Closed for the season", "HT"),
    ("Right lane closed for maintenance", "R-0"),
])
def test_chain_status(text, code):
    assert u.chain_status(text) == code


def test_merc2ll_round_trip():
    lon, lat = u.merc2ll(-13787305.211460776, 5810503.585109143)  # TripCheck's own x/y for its Astoria camera
    assert abs(lon - -123.85347) < 1e-3 and abs(lat - 46.18785) < 1e-3


# ---------------- WA ----------------

def test_wsdot_site_passes_and_pass_cameras():
    ps = wsdot.parse_passes(fx("wsdot_passes_20261226.json"))
    snoq = next(p for p in ps if "Snoqualmie" in p["name"])
    assert snoq["road"] == "I-90" and wsdot._road("Tiger Mountain SR18", "018") == "SR18"
    assert snoq["lat"] and snoq["lon"] and len(snoq["restrictions"]) == 2
    cams = wsdot.parse_pass_cameras("WA", ps, fx("wsdot_site_cameras_20261226.json"))
    assert cams and all(check_camera(c, "WA") is None for c in cams)
    assert {c["url"].split("/")[2] for c in cams} == {"images.wsdot.wa.gov"}


def test_wsdot_chain_rows_per_direction_and_closed_pass_is_held(monkeypatch):
    ps = fx("wsdot_passes_20261226.json")
    route = BoxRoute()
    monkeypatch.delenv("WSDOT_ACCESS_CODE", raising=False)
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: ps)
    rows = wsdot.chain_controls("WA", {"type": "wsdot"}, route)
    conds = wsdot.conditions("WA", {"type": "wsdot"}, route, [])
    for r in rows:
        check_chain(r)
    chinook = [r for r in rows if "Chinook" in r["where"]]
    assert chinook and all(r["status"] == "HT" for r in chinook)  # closed for the season = nothing gets through
    assert {r["dir"] for r in rows if "Snoqualmie" in r["where"]} >= {"East", "West"}
    assert conds and all(check_condition(r) is None for r in conds)


def test_wsdot_documented_api_shape():
    recs = [{"MountainPassId": 11, "MountainPassName": "Snoqualmie Pass I-90", "Latitude": 47.4, "Longitude": -121.4,
             "ElevationInFeet": 3022, "RoadCondition": "Snow and ice", "WeatherCondition": "Snowing", "TemperatureInFahrenheit": 28,
             "DateUpdated": "/Date(1798341000000-0800)/", "RestrictionOne": {"TravelDirection": "Eastbound",
             "RestrictionText": "Chains required on all vehicles except all wheel drive."}, "RestrictionTwo": None}]
    p = wsdot.parse_passes(recs)[0]
    assert p["restrictions"] == [("Eastbound", "Chains required on all vehicles except all wheel drive.")]
    cams = wsdot.parse_api_cameras("WA", [{"CameraID": 1, "Title": "I-90 at Summit", "ImageURL": "https://images.wsdot.wa.gov/x.jpg",
                                            "IsActive": True, "CameraLocation": {"Latitude": 47.4, "Longitude": -121.4, "RoadName": "I-90"}}])
    assert cams[0]["id"] == "WA-1" and cams[0]["road"] == "I-90"


def test_wsdot_key_switches_to_documented_api(monkeypatch):
    seen = []
    monkeypatch.setenv("WSDOT_ACCESS_CODE", "abc")
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: seen.append(url) or [])
    wsdot.cameras("WA", {"type": "wsdot", "key_env": "WSDOT_ACCESS_CODE"})
    assert seen and "HighwayCamerasREST" in seen[0] and "AccessCode=abc" in seen[0]


# ---------------- OR ----------------

def test_tripcheck_cameras():
    cams = tripcheck.parse_cameras("OR", fx("tripcheck_cctv_20261226.json")["features"])
    assert len(cams) == 3 and all(check_camera(c, "OR") is None for c in cams)
    assert cams[0]["url"].startswith(tripcheck.IMG)


def test_tripcheck_road_weather_and_chains():
    feats = fx("tripcheck_rw_20261226.json")["features"]
    conds = tripcheck.parse_conditions(feats, BoxRoute(), now=0)
    rows = tripcheck.parse_chain_controls("OR", feats, BoxRoute(), now=0)
    assert conds and all(check_condition(r) is None for r in conds)
    assert rows and all(check_chain(r) is None for r in rows)
    assert {r["status"] for r in rows} <= {"R-0", "MIN"}  # that night: 'carry chains' advisories and a towing/truck rule only
    assert not tripcheck.parse_chain_controls("OR", feats, BoxRoute(box=(0, 0, 1, 1)), now=0)  # nothing near an off-state route


def test_tripcheck_expired_reports_are_dropped():
    feats = fx("tripcheck_rw_20261226.json")["features"]
    assert tripcheck.parse_conditions(feats, BoxRoute(), now=4e9) == []


def test_tripcheck_incidents():
    out = tripcheck.parse_incidents(fx("tripcheck_incd_20261226.json")["features"], BoxRoute())
    assert out and all(set(i) == {"mi", "type", "road", "desc"} for i in out)


def test_tripcheck_js_wrapper(monkeypatch):
    body = ("\ufeff" + json.dumps(fx("tripcheck_cctv_20261226.json"))).encode()
    monkeypatch.setattr(lib, "get", lambda url, ttl=None, raw=False, **k: body)
    assert len(tripcheck.cameras("OR", {"type": "tripcheck"})) == 3


# ---------------- CO ----------------

def test_cotrip_cameras_skip_streams_without_stills():
    cams = cars511x.parse_cameras("CO", fx("cotrip_cameras_20261226.json")["features"])
    assert cams and all(check_camera(c, "CO") is None for c in cams)
    assert all(c["url"].endswith((".png", ".jpg")) for c in cams)


def test_cotrip_chain_laws_conditions_closures():
    r = BoxRoute()
    rows = cars511x.parse_chain_controls("CO", fx("cotrip_chainLaws_20261226.json")["features"], r)
    assert rows and all(check_chain(x) is None for x in rows)
    assert rows[0]["status"] == "R-1" and "traction law" in rows[0]["where"].lower()
    conds = cars511x.parse_conditions(fx("cotrip_winterDriving_20261226.json")["features"], r)
    assert conds and all(check_condition(x) is None for x in conds) and all(c["condition"] for c in conds)
    inc = cars511x.parse_incidents(fx("cotrip_roadClosures_20261226.json")["features"], r)
    assert inc and inc[0]["type"] == "closure"


# ---------------- MT ----------------

def test_montana_cameras_and_events():
    cams = atis.parse_cameras("MT", fx("mt_rwis_20261226.json")["features"], fx("mt_cameras_20261226.json")["features"])
    assert cams and all(check_camera(c, "MT") is None for c in cams)
    assert any(c["elevation_ft"] for c in cams)
    ev = fx("mt_events_20261226.json")["features"]
    rows = atis.parse_chain_controls("MT", ev, BoxRoute())
    assert rows and rows[0]["status"] == "MIN"  # 'Chains Required For Towing Units' is not a passenger-car rule
    inc = atis.parse_incidents(ev, BoxRoute())
    assert inc and all(i["type"] != "Chains Required" for i in inc)


# ---------------- WY ----------------

def test_wyoming_route_report():
    html = open(os.path.join(FIX, "wydot_i80_20261226.html")).read()
    rows = wydot.parse_report(html, "I80")
    assert len(rows) >= 5 and all(check_condition(r) is None for r in rows)
    assert all(r["surface"] == "Dry" and r["condition"] == "" for r in rows)  # a dry night: nothing for the report to flag
    eb = [r for r in rows if r.get("dir") == "East"]
    assert eb and "Width restriction" in eb[0]["restriction"]


def test_wyoming_closed_segment_is_flagged():
    html = ('<tr><td class="closurelocation">Between Laramie and Walcott Jct</td><td class="closed" colspan="3">Closed</td>'
            '<td class="rpttime">Dec 26, 2026, 07:18 PM</td></tr>')
    r = wydot.parse_report(html, "I80")[0]
    assert "closed" in r["condition"].lower()


def test_wyoming_route_codes():
    assert [wydot.wy_code(x) for x in ("I 80", "I-25", "US 287", "WY-130", "SR 28", "CR 12")] == ["I80", "I25", "US287", "WY130", "WY28", None]
    assert wydot._roads(BoxRoute(), []) == ["I80"]


# ---------------- NM ----------------

def test_nmroads_cameras_and_wzdx():
    cams = nmroads.parse_cameras("NM", fx("nmroads_cameras_20261226.json")["cameraInfo"])
    assert len(cams) == 3 and all(check_camera(c, "NM") is None for c in cams)
    assert all(c["url"].startswith("https://nmroads.com/RealMapWAR/GetCameraImage") for c in cams)
    feats = fx("nmroads_wzdx_20261226.json")["features"]
    conds = nmroads.parse_conditions(feats, BoxRoute())
    assert {c["condition"] for c in conds} == {"Difficult Driving Conditions", "Severe Driving Conditions"}
    inc = nmroads.parse_incidents(feats, BoxRoute())
    assert {i["type"] for i in inc} >= {"Closure"} and all(i["type"] not in nmroads.CONDITION_TYPES for i in inc)


# ---------------- registry ----------------

def test_registry_skips_disabled_and_keyless():
    assert providers.cameras("XX", {"type": "nmroads", "enabled": False}) == []
    assert providers.cameras("XX", {"type": "nope"}) == []
    pv = {"type": "wsdot", "needs_key": True, "key_env": "SCOUT_TEST_MISSING_KEY"}
    assert providers.missing_key(pv) == "SCOUT_TEST_MISSING_KEY" and providers.cameras("WA", pv) == []
    assert providers.missing_key({"type": "wsdot", "needs_key": "optional", "key_env": "SCOUT_TEST_MISSING_KEY"}) is None


def test_every_configured_provider_has_an_adapter():
    provs = lib.providers()
    for st, pv in provs.items():
        assert providers.adapter(pv["type"]) is not None, st
    western = {"WA", "OR", "CA", "NV", "ID", "UT", "AZ", "CO", "MT", "WY", "NM"}
    assert western <= set(provs)
    st = {s["state"]: s for s in providers.status(provs)}
    assert "cameras" in st["OR"]["supplies"] and "chain_controls" in st["CO"]["supplies"]


def test_report_merges_adapter_states(monkeypatch):
    import conditions
    route = type("R", (BoxRoute,), {"miles": 100, "meta": {"name": "t", "states": ["OR"], "highways": {}}})()
    monkeypatch.setattr(lib, "Route", lambda key: route)
    monkeypatch.setattr(conditions, "nws_alerts", lambda r: [])
    feats = {"rw": fx("tripcheck_rw_20261226.json")["features"], "INCD": fx("tripcheck_incd_20261226.json")["features"]}
    monkeypatch.setattr(tripcheck, "_data", lambda pv, name, ttl: feats[name])
    monkeypatch.setattr(tripcheck, "_active_rw", lambda f, now=None: f)
    d = conditions.report("x", as_json=True)
    assert d["or_conditions"] and d["incidents"] and any(c.get("src") == "OR" for c in d["chain_controls"])
    md = conditions.render(d)
    assert "OR 511 road conditions" in md and "Chain controls and traction laws" in md


def test_dead_adapter_chain_feed_is_unknown(monkeypatch):
    import conditions
    route = type("R", (BoxRoute,), {"miles": 100, "meta": {"name": "t", "states": ["CO"], "highways": {}}})()
    monkeypatch.setattr(lib, "Route", lambda key: route)
    monkeypatch.setattr(conditions, "nws_alerts", lambda r: [])

    def boom(*a, **k):
        raise TimeoutError("down")
    monkeypatch.setattr(u, "fetch", boom)
    d = conditions.report("x", as_json=True)
    assert any(c["status"] == "FEED_DOWN" for c in d["chain_controls"])
    assert "FEED UNAVAILABLE" in d["co_conditions"][0]["condition"]
    assert "UNKNOWN" in conditions.render(d)

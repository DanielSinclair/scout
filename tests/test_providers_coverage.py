"""Coverage expansion (2026-12-26): new adapters (keyed Iteris API, MD CHART, DelDOT), multi-state New England 511,
per-provider limits, blocked/keyless-impossible providers skipped quietly, and per-state isolation of a route's
conditions snapshot. Fixtures are tiny inline records in the shapes the live feeds returned on 2026-12-26.
Run: uv run --with pytest pytest -q tests/test_providers_coverage.py"""
import json
import os
import sys
import tempfile
import urllib.error

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "tools"))
import lib  # noqa: E402
import providers  # noqa: E402
from providers import _util as u, cars511x, chart, deldot, ibi, ibi_api  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


class BoxRoute:
    """Everything inside a lon/lat box is on the route; route mile = longitude offset * 50."""
    miles = 100

    def __init__(self, box=(-180, -90, 180, 90), states=(), highways=None):
        self.box = box
        self.meta = {"name": "t", "states": list(states), "highways": highways or {}}

    def locate(self, p):
        lo, la = p
        x0, y0, x1, y1 = self.box
        return (0.1 if x0 <= lo <= x1 and y0 <= la <= y1 else 80.0), (lo - x0) * 50

    def roads(self):
        return None


@pytest.fixture(autouse=True)
def tmp_cache(monkeypatch):
    """Rate-limit counters and the HTTP cache go to a throwaway dir."""
    d = tempfile.mkdtemp()
    monkeypatch.setattr(lib, "CACHE", d)
    yield d


# ---------------- New England 511: one site, three states ----------------

def ne_cam(cid, area, lon, lat):
    return {"id": cid, "areaId": area, "roadway": "I-89", "location": f"cam {cid}",
            "latLng": {"geography": {"wellKnownText": f"POINT ({lon} {lat})"}},
            "images": [{"id": 900 + cid, "imageUrl": f"/map/Cctv/{900 + cid}", "disabled": False, "blocked": False}]}


def test_new_england_camera_state_comes_from_area_id():
    pv = {"type": "ibi", "base": "https://newengland511.org", "states": ["VT", "NH", "ME"]}
    recs = [ne_cam(1, "VT", -72.78, 44.35), ne_cam(2, "NH", -71.68, 44.17), ne_cam(3, "ME", -70.3, 43.7), ne_cam(4, "QC", -72.5, 45.0)]
    cams = ibi.parse_cameras("VT", pv, recs)
    assert [(c["state"], c["id"]) for c in cams] == [("VT", "VT-901"), ("NH", "NH-902"), ("ME", "ME-903"), ("VT", "VT-904")]
    assert all(c["src"] == "VT" and c["url"].startswith("https://newengland511.org/map/Cctv/") for c in cams)


def test_for_state_resolves_multi_state_entry():
    provs = {"VT": {"type": "ibi", "states": ["VT", "NH", "ME"]}, "UT": {"type": "ibi"}}
    assert providers.for_state("NH", provs)[0] == "VT"
    assert providers.for_state("UT", provs)[0] == "UT"
    assert providers.for_state("MA", provs) == (None, None)


# ---------------- keyed Iteris developer API (AZ, ID) ----------------

AZ_CAMS = [{"Id": 2056, "Source": "AZDOT", "Roadway": "SR-95", "Direction": "Unknown", "Latitude": 35.172449,
            "Longitude": -114.566108, "Location": "SR-95 @SR68 Laughlin Rd",
            "Views": [{"Id": 960, "Url": "https://az511.com/map/Cctv/960", "Status": "Enabled", "Description": "SR-95 NB"},
                      {"Id": 961, "Url": "https://az511.com/map/Cctv/961", "Status": "Disabled", "Description": "off"}]}]
AZ_EVENTS = [{"ID": 2, "RoadwayName": "I-40", "Description": "I-40 EB closed at Flagstaff due to snow", "EventType": "closures",
              "IsFullClosure": True, "Latitude": 35.2, "Longitude": -111.6, "LatitudeSecondary": 35.21, "LongitudeSecondary": -111.5},
             {"ID": 3, "RoadwayName": "AJO WASH", "Description": "far away", "EventType": "roadwork", "IsFullClosure": False,
              "Latitude": 32.37, "Longitude": -112.86, "LatitudeSecondary": None, "LongitudeSecondary": None}]


def az_pv(**kw):
    return {"type": "ibi_api", "base": "https://www.az511.com", "label": "AZ 511", "needs_key": True, "key_env": "SCOUT_TEST_AZ_KEY",
            "supplies": ["cameras", "incidents"], "limits": {"calls_per_min": 8, "daily_cap": 1500}, **kw}


def test_ibi_api_parses_documented_shapes():
    cams = ibi_api.parse_cameras("AZ", AZ_CAMS)
    assert [c["id"] for c in cams] == ["AZ-960"] and cams[0]["url"] == "https://az511.com/map/Cctv/960"
    inc = ibi_api.parse_incidents(AZ_EVENTS, BoxRoute(box=(-112, 35, -111, 36)))
    assert len(inc) == 1 and inc[0]["type"] == "closure" and inc[0]["road"] == "I-40"


def test_ibi_api_without_key_is_skipped_not_keyless(monkeypatch):
    monkeypatch.delenv("SCOUT_TEST_AZ_KEY", raising=False)
    called = []
    monkeypatch.setattr(u, "fetch", lambda *a, **k: called.append(a) or [])
    assert providers.skip_reason(az_pv()) == "needs_key:SCOUT_TEST_AZ_KEY"
    assert providers.cameras("AZ", az_pv()) == [] and not called


def test_ibi_api_with_key_builds_url_and_spends_budget(monkeypatch):
    monkeypatch.setenv("SCOUT_TEST_AZ_KEY", "k3y")
    urls = []
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: urls.append(url) or AZ_CAMS)
    assert [c["id"] for c in providers.cameras("AZ", az_pv())] == ["AZ-960"]
    assert urls == ["https://www.az511.com/api/v2/get/cameras?key=k3y&format=json"]
    used = json.load(open(os.path.join(lib.CACHE, "limits", "AZ_511.json")))
    assert used["n"] == 1


# ---------------- own rate limits ----------------

def test_reserve_enforces_minute_window_and_daily_cap():
    t = 1_800_000_000.0
    u.reserve("x", {"calls_per_min": 2}, now=t)
    u.reserve("x", {"calls_per_min": 2}, now=t + 1)
    with pytest.raises(u.RateLimited):
        u.reserve("x", {"calls_per_min": 2}, now=t + 2)
    u.reserve("x", {"calls_per_min": 2}, now=t + 61)  # window moved on
    u.reserve("y", {"daily_cap": 1}, now=t)
    with pytest.raises(u.RateLimited):
        u.reserve("y", {"daily_cap": 1}, now=t + 3600)


def test_fresh_cache_hit_spends_nothing(monkeypatch):
    url = "https://example.invalid/feed"
    p = lib._cache_path(url)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "w").write("[]")
    monkeypatch.setattr(u, "reserve", lambda *a, **k: pytest.fail("cache hit must not count"))
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: [])
    assert u.fetch_limited({"limits": {"calls_per_min": 1}}, "x", url, 300) == []


# ---------------- Maryland CHART, Delaware DelDOT ----------------

def test_chart_incidents_skip_operator_actions():
    recs = [{"name": "Action Event @ MD 235 [Opticom Fire Pre-Emption Signal]", "lat": 38.27, "lon": -76.46, "closed": False},
            {"name": "Collision", "description": "I-95 NB at MD 32: collision, 2 lanes closed", "incidentType": "Collision",
             "closed": False, "lat": 39.15, "lon": -76.8},
            {"name": "Closure", "description": "MD 2 closed for flooding", "closed": True, "lat": 39.0, "lon": -76.5}]
    inc = chart.parse_incidents(recs, BoxRoute())
    assert [i["type"] for i in sorted(inc, key=lambda i: i["desc"])] == ["Collision", "closure"]


def test_deldot_full_closure_vs_lane_closure():
    def adv(loc, lon=-75.1, lat=38.7):
        return {"type": {"name": "Incident"}, "where": {"location": loc, "lon": lon, "lat": lat}, "impact": "SEEK ALTERNATE ROUTE."}
    inc = deldot.parse_incidents([adv("COASTAL HWY (DE-1) SOUTHBOUND ROAD CLOSED AT CHURCH ST"),
                                  adv("OLD BALTIMORE PIKE EASTBOUND RIGHT LANE CLOSED", lon=-75.0),
                                  adv("far away", lon=-80.0)], BoxRoute(box=(-76, 38, -74, 40)))
    assert [i["type"] for i in inc] == ["closure", "Incident"]


# ---------------- 511NY (cars511x): slim memo keeps parser results ----------------

def test_cars511x_slim_events_parse_the_same():
    feats = json.load(open(os.path.join(FIX, "cotrip_winterDriving_20261226.json")))["features"]
    route = BoxRoute(box=(-106.2, 39.4, -105.7, 39.8))
    full = cars511x.parse_conditions(feats, route)
    slim = cars511x.parse_conditions([cars511x._slim(f) for f in feats], route)
    assert full == slim


def test_cars511x_events_use_configured_ttl_and_memo(monkeypatch):
    seen = []

    def fake(url, ttl, raw=False):
        seen.append(ttl)
        p = lib._cache_path(url)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write("{}")
        return {"features": []}
    monkeypatch.setattr(u, "fetch", fake)
    pv = {"base": "https://api-511x-nysdot.carsprogram.org", "label": "511NY", "limits": {"events_ttl_s": 900}}
    cars511x._events(pv, "winterDriving")
    cars511x._events(pv, "winterDriving")
    assert seen == [900]  # second call served from the in-memory slim copy


# ---------------- per-state isolation of a route snapshot ----------------

def iso_providers():
    return {"UT": {"type": "ibi_api", "base": "https://ut.example", "label": "UDOT", "needs_key": True,
                   "key_env": "SCOUT_TEST_UT_KEY", "supplies": ["cameras", "incidents"]},
            "NV": {"type": "ibi_api", "base": "https://nv.example", "label": "NDOT", "needs_key": True,
                   "key_env": "SCOUT_TEST_NV_KEY", "blocked_from_server": True},
            "CO": {"type": "cars511x", "base": "https://co.example", "label": "COtrip"},
            "PA": {"type": "ibi", "base": "https://pa.example", "label": "511PA", "supplies": ["cameras", "incidents"]},
            "VT": {"type": "ibi_api", "base": "https://ne.example", "label": "NE511", "states": ["VT", "NH", "ME"],
                   "needs_key": True, "key_env": "SCOUT_TEST_NE_KEY", "supplies": ["cameras", "incidents"]}}


def run_report(monkeypatch, states, highways):
    import conditions
    route = BoxRoute(states=states, highways=highways)
    monkeypatch.setattr(conditions.lib, "Route", lambda key: route)
    monkeypatch.setattr(conditions.lib, "providers", iso_providers)
    monkeypatch.setattr(conditions, "nws_alerts", lambda r: [])
    monkeypatch.setenv("SCOUT_TEST_UT_KEY", "k")
    monkeypatch.setenv("SCOUT_TEST_NE_KEY", "k")
    monkeypatch.delenv("SCOUT_TEST_NV_KEY", raising=False)
    calls = []

    def fetch(url, ttl, raw=False):
        calls.append(url)
        if "co.example" in url and "winterDriving" in url:
            raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, None)
        if "/api/v2/get/event" in url:
            return [{"ID": 1, "RoadwayName": "I-80", "EventType": "x", "Description": url.split("?")[0],
                     "Longitude": -111.0, "Latitude": 40.7}]
        return {"features": []}
    monkeypatch.setattr(conditions.providers._util, "fetch", fetch)
    monkeypatch.setattr(conditions.lib, "ibi_list", lambda *a, **k: pytest.fail("keyless List/GetData requested"))
    monkeypatch.setattr(conditions.lib, "CACHE", lib.CACHE)
    monkeypatch.delenv("RW_IGNORE_BLOCKED", raising=False)
    return conditions, conditions.report("x", as_json=True), calls


def test_one_state_failing_or_blocked_never_fails_the_route(monkeypatch):
    conditions, d, calls = run_report(monkeypatch, ["UT", "NV", "CO", "WY9"], {"UT": ["I-80"], "NV": ["I-80"], "CO": ["I-70"]})
    src = {s["states"][0]: s for s in d["sources"]}
    assert src["NV"]["status"] == "blocked_from_server" and not any("nv.example" in u for u in calls)
    assert src["CO"]["status"] == "partial" and src["CO"]["layers"]["conditions"]["status"] == "error"
    assert src["CO"]["layers"]["incidents"]["status"] == "ok"
    assert "FEED UNAVAILABLE" in d["co_conditions"][0]["condition"]
    assert src["UT"]["status"] == "ok" and src["UT"]["layers"]["incidents"]["status"] == "ok"
    assert src["WY9"]["status"] == "no_provider"
    assert all("/api/v2/get/" in u for u in calls if "ut.example" in u)
    assert "nv_conditions" not in d and d["incidents"]
    md = conditions.render(d)
    assert "Data sources with gaps" in md and "not available from this server" in md and "UNKNOWN, not clear" in md


def test_multi_state_provider_is_asked_once_and_keyless_ibi_is_never_asked(monkeypatch):
    _, d, calls = run_report(monkeypatch, ["PA", "VT", "NH"], {"PA": ["I-80"], "VT": ["I-89"], "NH": ["I-89"]})
    assert not any("pa.example" in u for u in calls)  # keyless ibi entry: retired, skipped as disabled
    assert next(s for s in d["sources"] if s["provider"] == "PA")["status"] == "disabled"
    assert sum("ne.example/api/v2/get/event" in u for u in calls) == 1
    ne = next(s for s in d["sources"] if s["provider"] == "VT")
    assert ne["states"] == ["VT", "NH"] and ne["status"] == "ok"


def test_old_snapshots_without_sources_still_render(monkeypatch):
    import conditions
    _, d, _ = run_report(monkeypatch, ["CO"], {})
    d.pop("sources")
    assert "Data sources with gaps" not in conditions.render(d)


# ---------------- camera catalog: blocked providers keep their cameras; slow refresh for big catalogs ----------------

@pytest.fixture
def cat(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("RW_DATA", d)
    for m in ("store", "catalog"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service")]
    import catalog
    import store
    monkeypatch.setattr(catalog.lib, "extra_cameras", lambda: [])
    yield catalog, store, store.connect()


def test_catalog_skips_blocked_and_keeps_its_cameras(cat, monkeypatch):
    catalog, store, c = cat
    c.execute("INSERT INTO cameras (id,state,src,name,road,lon,lat,url,elevation_ft,active,first_seen,last_seen) "
              "VALUES ('NV-1','NV','NV','old','I-80',-119.8,39.5,'https://nv.example/1.jpg',NULL,1,0,0)")
    c.commit()
    provs = {"NV": {"type": "ibi_api", "base": "https://nv.example", "needs_key": True, "key_env": "SCOUT_TEST_NV_KEY",
                    "blocked_from_server": True},
             "UT": {"type": "ibi_api", "base": "https://ut.example", "needs_key": True, "key_env": "SCOUT_TEST_UT_KEY",
                    "limits": {"catalog_every_h": 24}},
             "PA": {"type": "ibi", "base": "https://pa.example"}}
    monkeypatch.setattr(catalog.lib, "providers", lambda: provs)
    monkeypatch.setenv("SCOUT_TEST_NV_KEY", "k")
    monkeypatch.setenv("SCOUT_TEST_UT_KEY", "k")
    pulls = []

    def fetch(url, ttl, raw=False):
        pulls.append(url.split("?")[0])
        return AZ_CAMS
    monkeypatch.setattr(u, "fetch", fetch)
    monkeypatch.setattr(catalog.lib, "ibi_list", lambda *a, **k: pytest.fail("keyless List/GetData requested"))
    counts = catalog.refresh(c)
    assert pulls == ["https://ut.example/api/v2/get/cameras"] and counts["UT"] > 0
    assert c.execute("SELECT active FROM cameras WHERE id='NV-1'").fetchone()["active"] == 1
    catalog.refresh(c)
    assert len(pulls) == 1  # catalog_every_h not elapsed: not pulled again
    catalog.refresh(c, force=True)
    assert len(pulls) == 2


# ---------------- config sanity ----------------

def test_provider_entries_are_complete_and_safe():
    provs = lib.providers()
    for k, pv in provs.items():
        for f in ("type", "label", "states", "needs_key", "key_env", "enabled", "limits"):
            assert f in pv, (k, f)
        assert providers.adapter(pv["type"]) is not None, k
        if pv["needs_key"] is True:
            assert pv["key_env"], k
    assert provs["NV"]["type"] == "ibi_api" and provs["NV"]["needs_key"] is True and provs["NV"]["key_env"] == "NV511_KEY"
    assert not provs["NV"].get("blocked_from_server")
    assert provs["AZ"]["type"] == provs["ID"]["type"] == "ibi_api"
    assert provs["AZ"]["key_env"] == "AZ511_KEY" and provs["ID"]["key_env"] == "ID511_KEY"
    assert provs["NY"]["type"] == "cars511x" and provs["NY"]["limits"]["events_ttl_s"] >= 900
    assert provs["VA"]["key_env"] == "VDOT_SMARTERROADS_KEY" and providers.skip_reason(provs["VA"]) in (
        "needs_key:VDOT_SMARTERROADS_KEY", "adapter_stub")
    assert "NY" not in lib._cfg("providers.json")["known_ibi_providers"]
    assert "conditions" not in provs["PA"]["supplies"]


def test_new_corridors_are_not_auto_tracked_and_regions_resolve():
    routes = lib._cfg("routes.json")["routes"]
    prop = lib._cfg("coverage_proposal.json")["routes"]
    for k in list(prop) + ["i90mt"]:
        assert routes[k]["kind"] == "corridor" and routes[k]["track"] is False, k
    regions = lib._cfg("regions.json")["regions"]
    keys = {r["key"] for r in regions}
    assert {"norcal_shasta_lassen", "cascades", "northeast_noreaster_i95", "adirondacks_catskills", "green_mountains",
            "virginia_appalachians", "idaho_salmon", "alaska_haines"} <= keys
    for r in regions:
        assert r["routes"] and all(x in routes for x in r["routes"]), r["key"]
        assert r["covered"] in (True, False, "partial")

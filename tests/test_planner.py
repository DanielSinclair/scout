"""General multi-day planner on a synthetic route (no network)."""
import datetime as dt
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
import planner  # noqa: E402
import timeline  # noqa: E402


class StubRoute:
    key = "stub"
    miles = 600.0
    hours = 10.0
    meta = {"name": "stub", "states": ["NV"]}
    pts = [[-118.0 + i * 0.01, 40.0] for i in range(601)]


def ctx(snow_at=None):
    times = [(dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc) + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(96)]
    pts = [(float(m), (-118.0, 40.0)) for m in range(0, 601, 25)]
    fc = []
    for m, _ in pts:
        snow = [0.5 if (snow_at and m == snow_at[0] and t.startswith(snow_at[1])) else 0 for t in times]
        fc.append({"hourly": {"time": times, "snowfall": snow, "wind_gusts_10m": [10] * 96, "temperature_2m": [40] * 96,
                              "precipitation": [0] * 96, "rain": [0] * 96, "visibility": [20000] * 96}, "elevation": 1500})
    return {"route": StubRoute(), "pts": pts, "fc": fc, "slow": 1.0, "stop_every_mi": 0, "stop_min": 0, "chains": [], "closures": []}


W = [("2026-12-10", "08:00", "12:00"), ("2026-12-11", "08:00", "12:00"), ("2026-12-12", "08:00", "12:00")]


def test_auto_nights_avoid_snowy_leg_and_respect_hours():
    c = ctx(snow_at=(300, "2026-12-10T"))           # snow at mi 300 all of day 1
    cands = [("A", 200.0), ("B", 300.0), ("C", 400.0)]
    plans = planner.plan(c, W[:2], None, cands, daylight_only=False, max_day_hours=7)
    assert plans and all(len(p["legs"]) == 2 for p in plans)
    best = plans[0]
    assert best["score"] == 0 and best["nights"] == ["A"]   # stop before the snow on day 1; pass it on day 2
    assert all(timeline._leg_seconds(c, l["from_mi"], l["to_mi"]) / 3600 <= 7 + 1e-6 for p in plans for l in p["legs"])


def test_fixed_nights_three_days_and_rest():
    c = ctx()
    plans = planner.plan(c, W, [("A", 200.0), ("C", 400.0)], None, daylight_only=False, min_rest_h=8)
    assert plans and plans[0]["nights"] == ["A", "C"] and len(plans[0]["legs"]) == 3
    for p in plans:
        for a, b in zip(p["legs"], p["legs"][1:]):
            assert dt.datetime.fromisoformat(b["depart_utc"]) >= dt.datetime.fromisoformat(a["arrive_utc"]) + dt.timedelta(hours=8)


def test_midway_stop_dwell_delays_eta():
    c = ctx()
    t = dt.datetime(2026, 12, 10, 16, tzinfo=dt.timezone.utc)
    base = timeline.evaluate(c, t, 0, 600)["arrive_utc"]
    c["dwell"] = [(300.0, 45)]
    later = timeline.evaluate(c, t, 0, 600)["arrive_utc"]
    assert dt.datetime.fromisoformat(later) - dt.datetime.fromisoformat(base) == dt.timedelta(minutes=45)
    assert timeline.evaluate(c, t, 0, 300)["arrive_utc"] == timeline.evaluate(ctx(), t, 0, 300)["arrive_utc"]  # stop at leg end: no dwell


def test_arrive_by_filters_last_day():
    c = ctx()
    late = dt.datetime(2026, 12, 12, 2, tzinfo=dt.timezone.utc)  # day-2 legs leave 16-20 UTC, take 5 h
    plans = planner.plan(c, W[:2], [("B", 300.0)], None, arrive_by_utc=late, daylight_only=False)
    assert plans and all(dt.datetime.fromisoformat(p["legs"][-1]["arrive_utc"]) <= late for p in plans)


def test_windows_and_parsing():
    assert planner.parse_windows("2026-12-10", "07:00-09:00", 2, "") == [("2026-12-10", "07:00", "09:00"), ("2026-12-11", "07:00", "09:00")]
    assert planner.parse_windows("", "", 0, "2026-12-10 08:00-11:00; 2026-12-12 07:00-10:00")[1] == ("2026-12-12", "07:00", "10:00")
    with pytest.raises(ValueError):
        planner.parse_windows("", "", 0, "Dec 10 morning")
    assert planner.parse_stops("Elko, NV:40; Reno, NV") == [("Elko, NV", 40), ("Reno, NV", 30)]
    assert planner.state_of(-111.9, 40.7) == "UT" and planner.state_of(-119.8, 39.5) == "NV" and planner.state_of(-120.2, 39.3) == "CA"
    assert planner.state_of(-115.1, 36.2) == "NV" and planner.state_of(-117.0, 34.9) == "CA"
    assert planner.tz_of(-114.04, 40.73).key == "America/Denver" and planner.tz_of(-119.8, 39.5).key == "America/Los_Angeles"


def test_arrive_by_excludes_too_late():
    c = ctx()
    early = dt.datetime(2026, 12, 11, 22, tzinfo=dt.timezone.utc)   # only the 16:00/17:00 UTC departures make it
    plans = planner.plan(c, W[:2], [("B", 300.0)], None, arrive_by_utc=early, daylight_only=False)
    assert plans and {p["legs"][1]["depart_utc"][11:16] for p in plans} <= {"16:00", "17:00"}


def test_missing_forecast_is_penalised_not_clear():
    c = ctx()
    c["fc"] = [{"hourly": {}, "elevation": 0} for _ in c["pts"]]
    e = timeline.evaluate(c, dt.datetime(2026, 12, 10, 16, tzinfo=dt.timezone.utc), 0, 600)
    assert e["score"] > 0 and all("beyond_forecast" in p["tags"] for p in e["points"])


def test_nws_grid_conversion(monkeypatch):
    import lib
    grid = {"properties": {"elevation": {"value": 2100},
            "temperature": {"values": [{"validTime": "2026-12-10T16:00:00+00:00/PT2H", "value": 0}]},
            "snowfallAmount": {"values": [{"validTime": "2026-12-10T16:00:00+00:00/PT2H", "value": 50.8}]},
            "quantitativePrecipitation": {"values": [{"validTime": "2026-12-10T16:00:00+00:00/PT2H", "value": 5.08}]},
            "windGust": {"values": [{"validTime": "2026-12-10T16:00:00+00:00/PT1H", "value": 80.4672}]},
            "visibility": {"values": []}}}
    monkeypatch.setattr(lib, "nws", lambda u: {"properties": {"forecastGridData": "https://x/grid"}})
    monkeypatch.setattr(lib, "get", lambda u, **k: grid)
    d = lib.nws_grid_hourly(39.3, -120.3)
    h = d["hourly"]
    assert h["time"] == ["2026-12-10T16:00", "2026-12-10T17:00"]
    assert h["temperature_2m"] == [32.0, 32.0] and abs(h["snowfall"][0] - 1.0) < 1e-6 and abs(h["precipitation"][1] - 0.1) < 1e-6
    assert h["rain"] == [0, 0] and abs(h["wind_gusts_10m"][0] - 50) < 0.01 and h["wind_gusts_10m"][1] == 0
    c = ctx()
    c["fc"] = [d for _ in c["pts"]]
    e = timeline.evaluate(c, dt.datetime(2026, 12, 10, 16, tzinfo=dt.timezone.utc), 0, 0)
    assert "heavy_snow" in e["points"][0]["tags"]


def test_forecast_falls_back_to_nws(monkeypatch):
    import lib
    monkeypatch.setattr(timeline, "_open_meteo", lambda pts: (_ for _ in ()).throw(TimeoutError("om down")))
    monkeypatch.setattr(lib, "nws_grid_hourly", lambda la, lo: {"hourly": {"time": ["x"]}, "elevation": 1, "source": "nws"})
    assert [f["source"] for f in timeline.forecast([(-120, 39), (-119, 39)])] == ["nws", "nws"]


def test_geocode_respects_state_and_spelling(monkeypatch):
    import superchargers
    db = {
        "St George": [{"name": "St George", "admin1": "Wales", "country_code": "GB", "country": "United Kingdom", "latitude": 53.27, "longitude": -3.54}],
        "St. George": [{"name": "St. George Municipal Airport", "admin1": "Utah", "country_code": "US", "feature_code": "AIRP", "latitude": 37.03, "longitude": -113.51},
                       {"name": "St. George", "admin1": "Utah", "country_code": "US", "feature_code": "PPL", "population": 95000, "latitude": 37.10, "longitude": -113.58}],
        "Kayenta": [{"name": "Kayenta", "admin1": "Arizona", "country_code": "US", "latitude": 36.73, "longitude": -110.25}],
        "Springfield": [{"name": "Springfield", "admin1": "Illinois", "country_code": "US", "latitude": 39.8, "longitude": -89.6}],
    }
    monkeypatch.setattr(superchargers.lib, "get", lambda url, **k: {"results": db.get(superchargers.urllib.parse.unquote(url.split("name=")[1]), [])})
    assert superchargers.geocode("St George, UT")[:2] == (-113.58, 37.10)
    assert superchargers.geocode("Kayenta, AZ")[1] == 36.73
    assert superchargers.geocode("St George, Wales")[1] == 53.27
    import pytest
    with pytest.raises(ValueError, match="Utah"):
        superchargers.geocode("Springfield, UT")


def test_geocode_city_found_only_under_another_spelling(monkeypatch):
    import superchargers
    db = {"St George": [{"id": 1, "name": "St George Municipal Airport", "admin1": "Utah", "country_code": "US", "feature_code": "AIRP",
                         "latitude": 37.03, "longitude": -113.51}],
          "St. George": [{"id": 2, "name": "St. George", "admin1": "Utah", "country_code": "US", "feature_code": "PPLA2", "population": 95000,
                          "latitude": 37.10, "longitude": -113.58}]}
    monkeypatch.setattr(superchargers.lib, "get", lambda url, **k: {"results": db.get(superchargers.urllib.parse.unquote(url.split("name=")[1]), [])})
    assert superchargers.geocode("St George, UT") == (-113.58, 37.10, "St. George, Utah")


def test_overnight_towns_auto_from_superchargers(monkeypatch):
    import timeline
    import superchargers
    monkeypatch.setattr(timeline.lib, "_cfg", lambda name: {"towns": []})
    sites = [{"address": {"city": "Moab", "state": "UT"}, "gps": {"longitude": -109.55, "latitude": 38.57}},
             {"address": {"city": "Moab", "state": "UT"}, "gps": {"longitude": -109.55, "latitude": 38.58}},   # same town twice
             {"address": {"city": "Far", "state": "UT"}, "gps": {"longitude": -109.0, "latitude": 38.9}},     # 20 mi off route
             {"address": {"city": "Origin", "state": "UT"}, "gps": {"longitude": -110.0, "latitude": 38.0}}]  # within 60 mi of start
    monkeypatch.setattr(superchargers, "sites", lambda: iter(sites))
    loc = {-109.55: (0.5, 235.0), -109.0: (20.0, 240.0), -110.0: (0.2, 10.0)}
    r = type("R", (), {"pts": [(-110.0, 38.0), (-109.0, 39.0)], "miles": 670.0, "locate": lambda self, p, stride=2: loc[p[0]]})()
    assert timeline.overnight_towns(r) == [("Moab, UT", 235.0)]


def test_closure_road_and_direction_matching():
    import conditions
    import lib
    r = lib.Route.__new__(lib.Route)
    r.meta = {"highways": {"CA": ["15"]}}
    r._roads = ["I 15", "I 210", "I 5"]        # what the router actually drives (configured list is incomplete)
    r.pts = [(-118.0, 34.2), (-118.2, 34.2)]   # heading west
    r.cum = [0.0, 11.5]
    assert conditions.on_route_highway(r, "I-210") and conditions.on_route_highway(r, "I-5")
    assert not conditions.on_route_highway(r, "SR-2") and not conditions.on_route_highway(r, "SR-18")
    assert not conditions.on_route_highway(r, "I-52")   # digit match must be the whole number
    assert conditions.opposite_direction(r, 5, "East") and not conditions.opposite_direction(r, 5, "West")
    assert not conditions.opposite_direction(r, 5, "Both") and not conditions.opposite_direction(r, 5, "North")
    r._roads = None
    assert conditions.on_route_highway(r, "SR-2")   # road list unavailable -> keep (never drop evidence on a guess)


def test_plan_route_and_drive_timeline_share_timing_defaults():
    import inspect
    import timeline
    assert inspect.signature(timeline.build).parameters["slow"].default == timeline.SLOW_DEFAULT == 1.1
    ctx = {"slow": 1.1, "stop_min": 25, "stop_every_mi": 150}
    assert "x 1.1" in timeline.assumptions(ctx) and "ev_charge_plan" in timeline.assumptions(ctx)


def test_request21_missing_visibility_is_unknown_not_unlimited():
    import importlib
    import os
    import sys
    sys.path[:0] = [os.path.join(os.path.dirname(__file__), "..", "service")]
    os.environ.setdefault("RW_TOKEN", "t")
    server = importlib.import_module("server")
    h = {"visibility": [None, 1e9, 800.0]}
    assert server._vis_m(h, 0) is None and server._vis_m(h, 1) is None and server._vis_m(h, 2) == 800.0
    assert server._vis_m({}, 3) is None

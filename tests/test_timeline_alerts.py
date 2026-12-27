"""ETA-aligned hazard scoring and alert diffing (no network)."""
import datetime as dt
import os
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "tools"), os.path.join(ROOT, "service")]
os.environ.setdefault("RW_DATA", tempfile.mkdtemp())
import timeline  # noqa: E402


class R:
    key, miles, hours = "t", 100.0, 2.0
    meta = {"states": ["NV"]}


def ctx(hourly, elev_m=2000, chains=()):
    base = dt.datetime(2026, 12, 6, 0, tzinfo=dt.timezone.utc)
    times = [(base + dt.timedelta(hours=i)).strftime("%Y-%m-%dT%H:00") for i in range(48)]
    h = {"time": times, **{k: [v] * 48 for k, v in hourly.items()}}
    return {"route": R(), "pts": [(0, (-117.0, 40.0)), (50, (-117.5, 40.0)), (100, (-118.0, 40.0))],
            "fc": [{"elevation": elev_m, "hourly": h}] * 3, "slow": 1.0, "stop_every_mi": 0, "stop_min": 0, "chains": list(chains)}


CALM = {"snowfall": 0, "wind_gusts_10m": 5, "temperature_2m": 40, "precipitation": 0, "rain": 0, "visibility": 30000}
NOON = dt.datetime(2026, 12, 6, 20, tzinfo=dt.timezone.utc)   # ~12:00 PST, daylight in Nevada
NIGHT = dt.datetime(2026, 12, 6, 9, tzinfo=dt.timezone.utc)   # ~01:00 PST


def test_calm_daylight_scores_zero():
    e = timeline.evaluate(ctx(CALM), NOON)
    assert e["score"] == 0 and all(p["tags"] == [] for p in e["points"])


def test_heavy_snow_and_wind_flagged():
    e = timeline.evaluate(ctx({**CALM, "snowfall": 0.6, "wind_gusts_10m": 60, "temperature_2m": 20}), NOON)
    tags = set(e["points"][1]["tags"])
    assert {"heavy_snow", "high_wind", "ice_risk"} <= tags


def test_freezing_rain():
    e = timeline.evaluate(ctx({**CALM, "rain": 0.05, "precipitation": 0.05, "temperature_2m": 31}), NOON)
    assert "freezing_rain_risk" in e["points"][0]["tags"]


def test_darkness_in_mountains_weighs_more():
    hi = timeline.evaluate(ctx(CALM, elev_m=2000), NIGHT)
    lo = timeline.evaluate(ctx(CALM, elev_m=300), NIGHT)
    assert "dark_mountain" in hi["points"][0]["tags"] and "dark" in lo["points"][0]["tags"]
    assert hi["score"] > lo["score"]


def test_eta_progresses_and_best_prefers_daylight():
    c = ctx(CALM, elev_m=2000)
    e = timeline.evaluate(c, NOON)
    etas = [p["eta_utc"] for p in e["points"]]
    assert etas == sorted(etas) and e["arrive_utc"] > e["depart_utc"]
    ranked = timeline.best(c, NIGHT, NOON, step_min=60)
    assert ranked[0]["score"] <= ranked[-1]["score"] and ranked[0]["dark_miles"] == 0


def test_live_chain_controls_only_count_for_near_term_etas():
    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    c = ctx(CALM, chains=[(50, "R-2", "I-80 Test")])
    c["fc"][0]["hourly"]["time"] = [(now + dt.timedelta(hours=i)).strftime("%Y-%m-%dT%H:00") for i in range(48)]
    near = timeline.evaluate(c, now)
    far = timeline.evaluate(c, now + dt.timedelta(days=3))
    assert any("chains_now" in p["tags"] for p in near["points"])
    assert not any("chains_now" in p["tags"] for p in far["points"])


def test_beyond_forecast_is_marked_not_silently_ok():
    e = timeline.evaluate(ctx(CALM), dt.datetime(2027, 1, 30, tzinfo=dt.timezone.utc))
    assert all("beyond_forecast" in p["tags"] for p in e["points"])


def test_alert_diff():
    import collector
    prev = {"nws_alerts": [{"event": "Winter Weather Advisory", "headline": "a", "from_mi": 1, "to_mi": 2, "ends": "x"}]}
    cur = {"nws_alerts": prev["nws_alerts"] + [{"event": "Winter Storm Warning", "headline": "b", "from_mi": 500, "to_mi": 560, "ends": "y"}]}
    msgs = collector.diff_conditions(prev, cur, "R-1", "R-2")
    assert any("WORSE" in m for m in msgs) and any("Winter Storm Warning" in m for m in msgs)
    assert collector.diff_conditions(cur, cur, "R-2", "R-2") == []
    assert any("better" in m for m in collector.diff_conditions(cur, cur, "HT", "R-2"))


def test_scheduled_full_closure_flags_only_matching_eta():
    c = ctx(CALM)
    start = NOON.timestamp() - 600
    c["closures"] = [{"mi": 50, "type": "Full", "start": start, "end": start + 3600, "indefinite": False}]
    hit = timeline.evaluate(c, NOON - dt.timedelta(hours=1))  # reach mi 50 one hour after departing -> at NOON
    miss = timeline.evaluate(c, NOON + dt.timedelta(hours=5))
    assert "road_closed_at_eta" in hit["points"][1]["tags"]
    assert not any("road_closed_at_eta" in p["tags"] for p in miss["points"])


def test_two_day_splits_legs_and_enforces_rest_and_daylight():
    c = ctx(CALM)
    towns = [("Midway", 50)]
    d1 = NOON - dt.timedelta(hours=3)
    d2 = NOON + dt.timedelta(hours=21)
    plans = timeline.best_two_day(c, d1, d1, d2, d2, towns=towns, daylight_only=False)
    assert plans and plans[0]["overnight"] == "Midway"
    p = plans[0]
    assert p["day1"]["to_mi"] == 50 and p["day2"]["from_mi"] == 50
    assert {x["mi"] for x in p["day1"]["points"]} <= set(range(0, 51))
    # day 2 starting 1 h after day-1 arrival violates the 8 h rest rule
    too_soon = dt.datetime.fromisoformat(p["day1"]["arrive_utc"]) + dt.timedelta(hours=1)
    assert not timeline.best_two_day(c, d1, d1, too_soon, too_soon, towns=towns, daylight_only=False)
    # a night leg is dropped when daylight_only
    night = timeline.best_two_day(c, NIGHT, NIGHT, NIGHT + dt.timedelta(hours=24), NIGHT + dt.timedelta(hours=24), towns=towns)
    assert all(pl["dark_miles"] == 0 for pl in night)

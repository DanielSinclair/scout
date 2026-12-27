"""ev.py: numeric args from JSON (request #19), stop choice, charge time, infeasible gaps."""
import importlib
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "tools")]
ev = importlib.import_module("ev")


class R:
    hours = 10.0


def flat(miles=400, sites=((100, 250), (200, 150), (300, 250)), temp=40):
    samples = [(float(m), (0, 0)) for m in range(0, miles + 1, 2)]
    return {"route": R(), "samples": samples, "elev": [4000.0] * len(samples), "temp_points": [(0, temp), (miles, temp)],
            "sites": [{"mi": m, "name": f"SC{m}", "kw": kw} for m, kw in sites]}


def test_speed_changes_consumption():
    assert ev.base_wh(65) < ev.base_wh(70) < ev.base_wh(75) == 255


def test_plan_65_and_70_mph_stops_and_charging():
    for speed in (65, 70, 75):
        p = ev.plan("x", "2026-12-06", speed, 90, 20, data=flat())
        assert p["feasible"], p["problems"]
        assert p["stops"][-1]["stop"]["name"] == "destination"
        assert p["stops"][-1]["arrive_pct"] >= 20 - 0.5
        mid = [s for s in p["stops"] if s.get("depart_pct") is not None]
        assert mid and all(s["charge_min"] > 0 for s in mid)
        assert p["charge_min_total"] == round(sum(s["charge_min"] for s in mid))
    slow, fast = (ev.plan("x", "d", v, 90, 20, data=flat())["kwh_total"] for v in (65, 75))
    assert slow < fast


def test_infeasible_gap_is_reported_not_hidden():
    p = ev.plan("x", "d", 80, 90, 20, data=flat(miles=600, sites=((300, 250),), temp=10))
    assert not p["feasible"] and any("NOT FEASIBLE" in x or "reserve" in x for x in p["problems"])
    assert "NOT FEASIBLE" in ev.render(p)


def test_cold_slows_charging_and_render_lists_assumptions():
    assert ev.charge_minutes(10, 80, 250, 20) > ev.charge_minutes(10, 80, 250, 50) > ev.charge_minutes(10, 80, 250, 50) * 0.99
    assert ev.charge_minutes(10, 80, 72, 50) > ev.charge_minutes(10, 80, 250, 50)
    assert ev.charge_minutes(50, 50, 250, 50) == 0
    out = ev.render(ev.plan("x", "d", 65, 90, 20, data=flat()))
    assert "65 mph" in out and "reserve" in out and "Charging" in out and "door to door" in out


def test_unknown_route_rejected(monkeypatch, capsys):
    import pytest
    monkeypatch.setattr(sys, "argv", ["ev.py", "--route", "nope"])
    with pytest.raises(SystemExit):
        ev.main()
    assert "unknown route" in capsys.readouterr().err


def test_climb_costs_energy():
    a = flat()
    b = flat()
    b["elev"] = [4000.0 + 20 * i for i in range(len(b["samples"]))]
    assert ev.plan("x", "d", 70, 90, 20, data=b)["kwh_total"] > ev.plan("x", "d", 70, 90, 20, data=a)["kwh_total"]


def test_unreachable_gap_says_cannot_reach():
    p = ev.plan("x", "d", 75, 90, 20, data=flat(miles=700, sites=((50, 250), (650, 250)), temp=20))
    out = ev.render(p)
    assert not p["feasible"] and "cannot reach" in out and "CANNOT REACH" in out


def test_daytime_mean_from_hourly():
    h = {"time": [f"2026-12-06T{x:02d}:00" for x in range(24)] + ["2026-12-07T00:00"], "temperature_2m": [10.0] * 15 + [30.0] * 9 + [30.0]}
    assert ev.daytime_mean(h, "2026-12-06") == 30.0
    assert ev.daytime_mean(h, "2026-12-20") is None


def test_vehicle_profiles_complete_and_default_unchanged():
    for k, v in ev.VEHICLES.items():
        assert {"name", "kwh", "mass_kg", "wh_mi_75", "peak_kw", "chem", "curve"} <= set(v), k
        assert v["chem"] in ev.COLD_RATE_BY_CHEM and v["curve"][-1][0] == 100
    assert ev.DEFAULT_VEHICLE == "model3_rwd" and ev.USABLE_KWH == 57.0 and ev.MASS_KG == 1950
    assert ev.base_wh(75) == ev.base_wh(75, "model3_rwd") == 255
    a = ev.plan("x", "d", 75, 90, 20, data=flat())
    b = ev.plan("x", "d", 75, 90, 20, data=flat(), veh="model3_rwd")
    assert a["charge_min_total"] == b["charge_min_total"] and a["kwh_total"] == b["kwh_total"]


def test_vehicle_changes_plan_and_speakable_summary_leads():
    small = ev.plan("x", "d", 75, 90, 20, data=flat(miles=600, sites=((100, 250), (200, 250), (300, 250), (400, 250), (500, 250))))
    big = ev.plan("x", "d", 75, 90, 20, data=flat(miles=600, sites=((100, 250), (200, 250), (300, 250), (400, 250), (500, 250))),
                  veh="models_lr")
    assert len(big["stops"]) <= len(small["stops"])
    out = ev.render(big).splitlines()
    first = out[0]
    assert first.startswith("Model S Long Range, ") and "Supercharger stop" in first and "arrive with" in first
    assert len(first) < 160 and "|" not in first and "#" not in first
    assert "ESTIMATE" in ev.render(big) and "supercharge.info (community-maintained)" in ev.render(big)
    assert "Model 3 RWD" in ev.render(small) and "2023" not in ev.render(small)


def test_cold_charging_lfp_penalised_more_than_nca():
    lfp = ev.charge_minutes(10, 80, 250, 20, "model3_rwd") / ev.charge_minutes(10, 80, 250, 50, "model3_rwd")
    nca = ev.charge_minutes(10, 80, 250, 20, "model3_lr") / ev.charge_minutes(10, 80, 250, 50, "model3_lr")
    assert lfp > nca > 1


def test_unknown_vehicle_rejected(monkeypatch, capsys):
    import pytest
    with pytest.raises(KeyError):
        ev.vehicle("roadster")
    monkeypatch.setattr(sys, "argv", ["ev.py", "--vehicle", "roadster"])
    with pytest.raises(SystemExit):
        ev.main()
    assert "roadster" in capsys.readouterr().err


def test_superchargers_along_uses_route_bbox(monkeypatch):
    sc = importlib.import_module("superchargers")

    class FakeRoute:
        pts = [(-80.0, 30.0), (-79.0, 31.0)]
        miles = 90.0

        def __init__(self, key):
            pass

        def locate(self, p, stride=3):
            return 0.5, (p[1] - 30.0) * 90

    site = lambda la, lo: {"name": f"S{la}", "status": "OPEN", "gps": {"latitude": la, "longitude": lo}}  # noqa: E731
    monkeypatch.setattr(sc.lib, "Route", FakeRoute)
    monkeypatch.setattr(sc.lib, "superchargers", lambda: [site(30.5, -79.5), site(40.0, -111.0)])
    _, hits = sc.along("east", 1.5)
    assert [h["site"]["name"] for h in hits] == ["S30.5"]
    assert "supercharge.info" in sc.ATTRIBUTION

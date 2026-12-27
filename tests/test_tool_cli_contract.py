"""Every MCP tool that shells out to tools/*.py must pass arguments that script's argparse accepts.
Regression: compare_routes sent a bare `--md` (which needs a filename) and failed on every call."""
import argparse
import importlib
import os
import sys
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")


class Parsed(Exception):
    pass


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.setenv("RW_TOKEN", "t0k")
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import server
    calls = []
    monkeypatch.setattr(server, "_run", lambda script, *a, **k: calls.append((script, [str(x) for x in a])) or "ok")
    server.calls = calls
    return server


CASES = [
    ("compare_routes", dict(date="2026-12-11")),
    ("compare_routes", dict(date="2026-12-11", routes="i80 ca70")),
    ("compare_routes", dict(date="2026-12-11", routes="i80,ca70")),
    ("road_conditions", dict(route="i80", live=True)),
    ("model_agreement", dict(start="2026-12-10", end="2026-12-12")),
    ("model_agreement", dict(start="2026-12-10", end="2026-12-12", include_forecaster_discussion=False)),
    ("ev_charge_plan", dict(route="i70co")),
    ("ev_charge_plan", dict(straight_date="2026-12-11", route="i90wa")),
    ("ev_charge_plan", dict(straight_date="2026-12-06", via="i80", speed_mph=65.0)),  # request 19: JSON 65 -> 65.0
    ("ev_charge_plan", dict(date="2026-12-06", route="south", speed_mph=70.5, charge_target_pct=85.0, reserve_pct=25.0, start_pct=100.0)),
    ("find_superchargers", dict(route="i80")),
    ("find_superchargers", dict(near="Reno, NV")),
    ("drive_timeline", dict(depart_local="2026-12-11 07:00", route="i80")),
    ("best_departure", dict(window_start_local="2026-12-11 05:00", window_end_local="2026-12-11 10:00", route="i80",
                            arrive_by_local="2026-12-11 20:00")),
    ("plan_two_day", dict(day1_start_local="2026-12-10 08:00", day1_end_local="2026-12-10 12:00",
                          day2_start_local="2026-12-11 07:00", day2_end_local="2026-12-11 10:00", route="ca70",
                          arrive_by_local="2026-12-11 17:00", daylight_only=False)),
    ("weather_radar", dict(routes="i80 ca70")),
]


@pytest.mark.parametrize("tool,kwargs", CASES, ids=[f"{t}-{i}" for i, (t, _) in enumerate(CASES)])
def test_tool_args_parse(server, monkeypatch, tool, kwargs):
    try:
        getattr(server, tool)(**kwargs)
    except Exception:  # noqa: BLE001  (post-processing of the fake "ok" output may fail; only the args matter)
        pass
    assert server.calls, f"{tool} did not call a script"
    for script, args in server.calls:
        mod = importlib.import_module(script[:-3])
        orig = argparse.ArgumentParser.parse_args

        def parse_only(self, a=None, ns=None):
            orig(self, a, ns)  # SystemExit(2) on a bad argument list
            raise Parsed

        monkeypatch.setattr(argparse.ArgumentParser, "parse_args", parse_only)
        monkeypatch.setattr(sys, "argv", [script, *args])
        with pytest.raises(Parsed):
            mod.main()
        monkeypatch.setattr(argparse.ArgumentParser, "parse_args", orig)


def test_compare_routes_survives_forecast_outage(monkeypatch, capsys):
    sys.path[:0] = [os.path.join(ROOT, "tools")]
    import routes

    def boom(*a, **k):
        raise RuntimeError("HTTP Error 429: Too Many Requests")
    monkeypatch.setattr(routes, "forecast", boom)
    monkeypatch.setattr(routes, "elevations", lambda s, k: [5000.0 + 100 * i for i in range(len(s))])
    monkeypatch.setattr(routes, "sc_gap", lambda r: (5, (120.0, "Winnemucca", "Lovelock")))
    monkeypatch.setattr(sys, "argv", ["routes.py", "--date", "2026-12-11", "--routes", "i80"])
    routes.main()
    out = capsys.readouterr().out
    assert "forecast unavailable" in out and "UNAVAILABLE (not clear!)" in out and "120 mi (Winnemucca -> Lovelock)" in out

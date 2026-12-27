"""pass_status / route_status closures and directions, from the real Dec 26 2026 storm records.

Regression: production said "Donner Pass (I-80): CLOSED both directions; chains required (4WD with snow tires exempt)
eastbound and northbound and southbound and westbound". Caltrans (8:33 PM) had I-80 closed eastbound at Colfax and
westbound in Truckee and at the Nevada State Line; the N/S directions came from SR-89 / SR-267 checkpoints at Truckee.
"""
import copy
import json
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
FIX = json.load(open(os.path.join(ROOT, "tests", "fixtures", "caltrans_i80_us50_20261226_closure.json")))
DONNER_MI, ECHO_MI = 554.1, 645.7  # summit route miles on i80 / us50 (from the real geometry)


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for k in ("RW_PUSH_URL", "RW_NTFY_URL", "RW_POSTHOG_KEY"):
        monkeypatch.delenv(k, raising=False)
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import server
    server.store.connect().close()

    def geo(ll, max_off=2.0):
        if abs(ll[0] - 39.3403) < 0.01:
            return [("i80", DONNER_MI, 0.03)]
        if abs(ll[0] - 38.8126) < 0.01:
            return [("us50", ECHO_MI, 0.03)]
        return []
    monkeypatch.setattr(server, "_pass_geo", geo)
    return server


def _load(server, route, data, worst="R-2"):
    with server.contextlib.closing(server.db()) as c:
        c.execute("INSERT INTO conditions (route, ts, worst, n_r1, n_r2, n_r3, n_held, n_alerts, data) VALUES (?,?,?,?,?,?,?,?,?)",
                  (route, time.time() - 240, worst, 0, 1, 0, 0, 0, json.dumps(data)))
        c.commit()


def _first(server, name):
    res = server.pass_status(name)
    return res.content[0].text.splitlines()[0], res.structuredContent


def test_donner_real_storm_both_directions_with_places(server):
    _load(server, "i80", FIX["i80"], "CLOSED")
    first, st = _first(server, "donner")
    assert first.startswith("Donner Pass (I-80): CLOSED in both directions: eastbound at Colfax (42 mi from the summit, spinouts)")
    assert "westbound in Truckee (7 mi from the summit, spinouts)" in first
    assert "chains required (4WD with snow tires exempt) both directions" in first
    assert "northbound" not in first and "southbound" not in first  # SR-89 / SR-267 at Truckee are not I-80
    assert "Donner Summit Canyon" not in first  # 'I-40' checkpoint = old US-40, not I-80
    dirs = {(x["dir"], x["place"]) for x in st["closed"]}
    assert ("eastbound", "at Colfax") in dirs and ("westbound", "in Truckee") in dirs and ("westbound", "at the Nevada State Line") in dirs


def test_donner_one_direction_closed_says_other_has_no_closure(server):
    d = copy.deepcopy(FIX["i80"])
    d["caltrans_items"]["80"] = [i for i in d["caltrans_items"]["80"] if not (i["kind"] == "CLOSED" and i["dir"] == "West")]
    d["chain_controls"] = [x for x in d["chain_controls"] if not (x["status"] == "RC" and x["dir"] == "West")]
    _load(server, "i80", d, "CLOSED")
    first, _ = _first(server, "donner")
    assert "CLOSED eastbound at Colfax (42 mi from the summit, spinouts)" in first
    assert "no westbound closure reported" in first and "CLOSED in both" not in first
    assert "westbound is open" not in first.lower()  # never claimed: only "no closure reported"


def test_closure_without_direction_is_unclear_not_open(server):
    d = copy.deepcopy(FIX["i80"])
    d["chain_controls"] = [x for x in d["chain_controls"] if x["status"] != "RC"]
    d["caltrans_items"]["80"] = [i for i in d["caltrans_items"]["80"] if i["kind"] != "CLOSED"] + [
        {"dir": "", "region": "IN THE NORTHERN CALIFORNIA AREA & SIERRA NEVADA", "kind": "CLOSED", "fresh_min": 1, "mountain": True,
         "text": "Is closed from Kingvale (Placer Co) to Truckee (Nevada Co) - Due to snow removal - Motorists are advised to use an alternate route"}]
    _load(server, "i80", d, "CLOSED")
    first, _ = _first(server, "donner")
    assert "CLOSED (direction unclear) from Kingvale to Truckee" in first and "QuickMap" in first


def test_echo_real_chains_only_axis_directions(server):
    _load(server, "us50", FIX["us50"])
    first, st = _first(server, "echo summit")
    assert first.startswith("Echo Summit (US-50): chains required (4WD with snow tires exempt) both directions")
    assert "CLOSED" not in first and "southbound" not in first  # SR-89 Christmas Valley is not US-50
    assert st["closed"] == []


@pytest.mark.parametrize("item,expect", [
    ({"dir": "", "region": "IN THE SACRAMENTO VALLEY & THE LAKE TAHOE BASIN", "mountain": False,
      "text": "Is closed from 3 mi east of Kyburz to Meyers (El Dorado Co) - Due to heavy snow - Motorists are advised to use an alternate route"},
     "CLOSED (direction unclear) from 3 mi east of Kyburz to Meyers (heavy snow)"),
    ({"dir": "East", "region": "IN THE SACRAMENTO VALLEY & THE LAKE TAHOE BASIN", "mountain": False,
      "text": "Is closed to eastbound traffic at Pollock Pines (El Dorado Co) - Due to spinouts"},
     "CLOSED eastbound at Pollock Pines (35 mi from the summit, spinouts); no westbound closure reported"),
])
def test_us50_closure_would_be_detected(server, item, expect):
    d = copy.deepcopy(FIX["us50"])
    d["caltrans_items"]["50"].append({**item, "kind": "CLOSED", "fresh_min": 2})
    _load(server, "us50", d, "CLOSED")
    first, _ = _first(server, "us50")
    assert expect in first


def test_route_status_closed_now(server):
    _load(server, "i80", FIX["i80"], "CLOSED")
    _load(server, "us50", FIX["us50"])
    with server.contextlib.closing(server.db()) as c:
        i80 = server._route_status(c, "i80")["conditions"]["closed_now"]
        us50 = server._route_status(c, "us50")["conditions"]["closed_now"]
    assert i80[0].startswith("I-80: CLOSED in both directions: eastbound at Colfax (route mile 596, spinouts)")
    assert "westbound in Truckee (route mile 547, spinouts)" in i80[0]
    assert us50 == []


def test_direction_helpers(server):
    s = server
    assert s._dir1("East / West") == "both" and s._dir1("WB") == "westbound" and s._dir1("") is None
    recs = [{"route": "I-80", "dir": "East"}, {"route": "I-80", "dir": "West"}, {"route": "SR-89", "dir": "North"}]
    assert s._axis_dirs([r for r in recs if s._on_hwy(r, "I-80")], "I-80") == "both directions"
    assert s._axis_dirs([{"dir": "East"}, {"dir": "North"}], "I-80") == "eastbound"
    assert s._closure_place("Is closed to westbound traffic in Truckee (Nevada Co) at 1430 hrs on 12/26/26 - Due to spinouts") == \
        ("in Truckee", "spinouts")
    assert s._closure_place("Is closed to eastbound traffic at Colfax (Placer Co) - Due to spin spinouts - Motorists") == ("at Colfax", "spinouts")

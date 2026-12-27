"""Condition parsing must not drop or invent hazards. Uses feeds captured during the 2026-12-03 storm.  Run: uv run --with pytest --with pillow pytest -q"""
import json
import os
import sys
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
FIX = os.path.join(os.path.dirname(__file__), "fixtures")
sys.path.insert(0, os.path.join(ROOT, "tools"))
import conditions  # noqa: E402
import lib  # noqa: E402


class FakeRoute:
    """Everything within a lat/lon box is 'on route'; route mile = longitude offset (deterministic)."""
    meta = {"caltrans_districts": [3], "name": "test", "states": ["CA"]}

    def __init__(self, box=(-121.5, 38.5, -119.9, 39.6)):
        self.box = box

    def locate(self, p):
        lo, la = p
        x0, y0, x1, y1 = self.box
        on = x0 <= lo <= x1 and y0 <= la <= y1
        return (0.1 if on else 50.0), (lo - x0) * 50


@pytest.fixture
def storm_cc(monkeypatch):
    data = json.load(open(os.path.join(FIX, "caltrans_cc_d3_20261203_storm.json")))
    monkeypatch.setattr(lib, "caltrans", lambda kind, d: data if kind == "cc" else [])
    return data


def test_chain_controls_keeps_every_on_route_checkpoint(storm_cc):
    out = conditions.chain_controls(FakeRoute())
    assert out, "storm night must produce checkpoints"
    assert all(set(c) >= {"mi", "route", "where", "status", "since"} for c in out)
    assert out == sorted(out, key=lambda c: c["mi"])


def test_off_route_checkpoints_dropped(storm_cc):
    assert conditions.chain_controls(FakeRoute(box=(0, 0, 1, 1))) == []


def test_storm_fixture_contains_r2_and_held_traffic(storm_cc):
    st = {c["status"] for c in conditions.chain_controls(FakeRoute(box=(-180, -90, 180, 90)))}
    assert {"R-2", "HT"} <= st, st


def test_truck_only_codes_are_not_car_relevant():
    for code in ("TS", "MAX", "MIN", "R-0", None):
        assert code not in conditions.CAR_RELEVANT
    for code in ("R-1", "R-2", "R-3", "HT"):
        assert code in conditions.CAR_RELEVANT


def test_every_status_in_feed_has_a_label(storm_cc):
    """A new Caltrans code would silently show as raw text; fail so we map it explicitly."""
    codes = {c.get("statusData", {}).get("status") for c in storm_cc} - {None}
    assert codes <= set(conditions.CC), codes - set(conditions.CC)


def test_report_markdown_flags_r2_not_trucks(storm_cc, monkeypatch):
    monkeypatch.setattr(lib, "Route", lambda key: type("R", (FakeRoute,), {"miles": 10, "meta": {"caltrans_districts": [3], "name": "test", "states": ["CA"], "highways": {"CA": ["80"]}}})(box=(-180, -90, 180, 90)))
    monkeypatch.setattr(conditions, "caltrans_text", lambda rt: "stub")
    monkeypatch.setattr(conditions, "ibi_conditions", lambda base, roads: [])
    monkeypatch.setattr(conditions, "ibi_incidents", lambda base, route: [])
    monkeypatch.setattr(conditions, "nws_alerts", lambda route: [])
    md = conditions.report("i80")
    assert "R2 chains" in md and "TRAFFIC HELD" in md
    assert "trucks: max chains" not in md  # truck-only controls must not appear as car hazards


def test_ibi_road_matching_is_exact(monkeypatch):
    rows = [{"roadway": "I-80", "roadCondition": "Snow"}, {"roadway": "I-80 EB", "roadCondition": "Ice"},
            {"roadway": "I-805", "roadCondition": "Wrong road"}, {"roadway": "US-395", "roadCondition": "Dry"}]
    monkeypatch.setattr(lib, "ibi_list", lambda base, layer: rows)
    got = [r["condition"] for r in conditions.ibi_conditions("x", ["I-80"])]
    assert got == ["Snow", "Ice"]  # I-805 must not match I-80


def test_ndot_fixture_parses(monkeypatch):
    rows = json.load(open(os.path.join(FIX, "ndot_roadconditions_20261203.json")))
    monkeypatch.setattr(lib, "ibi_list", lambda base, layer: rows)
    out = conditions.ibi_conditions("x", ["I-80"])
    assert out and all("condition" in r for r in out)


def test_rwis_drops_stale_records(monkeypatch):
    import routecams
    now = time.time()
    fresh = {"inService": "true", "location": {"longitude": "-120.3", "latitude": "39.3", "route": "I-80", "locationName": "Fresh", "elevation": "7000"},
             "rwisData": {}}
    old = json.loads(json.dumps(fresh))
    old["location"]["locationName"] = "Old"
    stamps = {"Fresh": now - 600, "Old": now - 200 * 86400}  # the feed really does mix in months-old records
    monkeypatch.setattr(lib, "caltrans", lambda kind, d: [fresh, old])
    monkeypatch.setattr(lib, "ct_epoch", lambda r: stamps[r["location"]["locationName"]])
    names = [r["name"] for r in routecams.ct_rwis(FakeRoute(), [3])]
    assert len(names) == 1 and "Fresh" in names[0]


def test_dead_feed_is_unknown_not_clear(monkeypatch):
    def boom(kind, d):
        raise TimeoutError("cwwp2 down")
    monkeypatch.setattr(lib, "caltrans", boom)
    out = conditions.chain_controls(FakeRoute())
    assert out and out[0]["status"] == "FEED_DOWN"
    monkeypatch.setattr(lib, "Route", lambda key: type("R", (FakeRoute,), {"miles": 10, "meta": {"caltrans_districts": [3], "name": "t", "states": ["CA"], "highways": {}}})())
    for f in ("ibi_conditions", "ibi_incidents"):
        monkeypatch.setattr(conditions, f, lambda *a: [])
    monkeypatch.setattr(conditions, "nws_alerts", lambda route: [])
    md = conditions.report("x")
    assert "UNKNOWN" in md and "No car-relevant controls" not in md


def test_closures_parse_mainline_only(monkeypatch):
    def rec(fac, typ, active):
        return {"location": {"travelFlowDirection": "East",
                             "begin": {"beginLongitude": "-120.3", "beginLatitude": "39.3", "beginRoute": "I-80", "beginLocationName": "A"},
                             "end": {"endLocationName": "B"}},
                "closure": {"facility": fac, "typeOfClosure": typ, "lanesClosed": "1", "totalExistingLanes": "2", "typeOfWork": "Pavement Work",
                            "closureTimestamp": {"closureStartEpoch": "100", "closureEndEpoch": "200"},
                            "code1097": {"isCode1097": "true" if active else "false"}, "code1098": {"isCode1098": "false"}, "code1022": {"isCode1022": "false"}}}
    monkeypatch.setattr(lib, "caltrans", lambda kind, d: [rec("Mainline", "Full", True), rec("On Ramp", "Full", True), rec("Mainline", "Lane", False)])
    out = conditions.closures(FakeRoute())
    assert [(x["type"], x["active_now"]) for x in out] == [("Full", True), ("Lane", False)]


def test_noncritical_district_outage_is_informational(monkeypatch):
    data = json.load(open(os.path.join(FIX, "caltrans_cc_d3_20261203_storm.json")))

    def feed(kind, d):
        if d == 4:
            raise OSError("HTTP Error 500")
        return data
    monkeypatch.setattr(lib, "caltrans", feed)
    r = FakeRoute()
    r.meta = {"caltrans_districts": [3, 4], "chain_control_districts": [3], "states": ["CA"], "name": "t"}
    st = {c["status"] for c in conditions.chain_controls(r)}
    assert "FEED_DOWN_NONCRITICAL" in st and "FEED_DOWN" not in st
    r.meta["chain_control_districts"] = [3, 4]
    assert "FEED_DOWN" in {c["status"] for c in conditions.chain_controls(r)}


APPLEGATE = """This highway information is the latest reported as of Friday, December 4th, 2026 at 07:02 AM.
I 80
[IN THE NORTHERN CALIFORNIA AREA & SIERRA NEVADA]
**For Eastbound Traffic:
Is closed to eastbound traffic single drive axle tractor-semitrailers towing
double trailers at Applegate (Placer Co) - Due to spinouts - Single drive axle
tractor-semitrailers towing double trailers are advised to use an
alternate route
Chains are required on all vehicles except 4-wheel-drive vehicles with snow
tires on all 4 wheels from 2.1 mi east of Baxter (Placer Co) to Hirschdale Rd
/in Truckee/ (Nevada Co)
**For Westbound Traffic:
Chains are required on all vehicles except 4-wheel-drive vehicles with snow
tires on all 4 wheels from Truckee (Nevada Co) to 2.1 mi east of Baxter
(Placer Co)
"""


def test_request20_truck_class_closure_is_not_a_car_closure():
    import conditions
    it = conditions.text_items(APPLEGATE)
    kinds = [i["kind"] for i in it]
    assert "CLOSED" not in kinds and "CLOSED_VEHICLE_CLASS" in kinds
    assert kinds.count("R-2") == 2  # R-2 both directions is preserved
    assert conditions.text_worst(it, "west") == "R-2" and conditions.text_worst(it) == "R-2"
    # a real full closure, even one caused by a truck, stays CLOSED
    full = conditions.text_items("I 80\n[IN THE SIERRA NEVADA]\nIs closed from Colfax to Truckee due to a jackknifed truck")
    assert full[0]["kind"] == "CLOSED"
    # an eastbound full closure does not close a westbound trip, but does with no direction given
    eb = conditions.text_items("I 80\n[IN THE SIERRA NEVADA]\n**For Eastbound Traffic:\nIs closed at Applegate (Placer Co) - due to spinouts")
    assert eb[0]["kind"] == "CLOSED" and conditions.text_worst(eb, "west") == "none" and conditions.text_worst(eb) == "CLOSED"

"""Gas stations (tools/fuel.py), drivers' station reports (service/stations.py), the find_gas_stations /
report_station / request_cameras tools, and the shareable report page and feed."""
import datetime as dt
import json
import os
import sys
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]


def at(day: int, hh: int, mm: int = 0) -> dt.datetime:  # day 0 = Monday 2027-01-04
    return dt.datetime(2027, 1, 4 + day, hh, mm)


@pytest.mark.parametrize("hours,when,state,detail", [
    ("", at(0, 9), "unknown", "hours unknown"),
    ("24/7", at(0, 3), "open", "open 24 hours"),
    ("Mo-Fr 06:00-22:00; Sa,Su 07:00-21:00", at(0, 9), "open", "open until 22:00"),
    ("Mo-Fr 06:00-22:00; Sa,Su 07:00-21:00", at(5, 6, 30), "closed", "closed, opens 07:00"),
    ("Mo-Fr 06:00-22:00; Sa,Su 07:00-21:00", at(0, 23), "closed", "closed now"),
    ("Mo-Su 05:00-01:00", at(1, 0, 30), "open", "open until 01:00"),  # Monday's span past midnight
    ("Mo-Sa 06:00-20:00; Su off", at(6, 12), "closed", "closed now"),
    ("Mo-Su 00:00-24:00", at(2, 4), "open", "open 24 hours"),
    ("sunrise-sunset", at(0, 12), "unknown", "hours: sunrise-sunset"),
])
def test_opening_hours(hours, when, state, detail):
    import fuel
    assert fuel.open_state(hours, when) == (state, detail)


def test_station_from_osm_skips_disused_and_reads_tags():
    import fuel
    s = fuel.station({"type": "way", "id": 7, "center": {"lat": 38.9, "lon": -120.0},
                      "tags": {"amenity": "fuel", "name": "Meyers Shell", "brand": "Shell", "fuel:diesel": "yes",
                               "opening_hours": "24/7", "addr:city": "Meyers"}})
    assert s["id"] == "osm:w7" and s["diesel"] and s["brand"] == "Shell" and s["address"] == "Meyers"
    assert fuel.station({"type": "node", "id": 1, "lat": 1, "lon": 2, "tags": {"disused:amenity": "fuel"}}) is None
    assert fuel.station({"type": "node", "id": 2, "lat": 1, "lon": 2, "tags": {"name": "True Zero", "fuel:h70": "yes"}}) is None


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.setenv("RW_ADMIN_TOKEN", "adm1n")
    for k in ("RW_TOKEN", "RW_POSTHOG_KEY", "RW_FRAME_SECRET", "RW_SLACK_WEBHOOK"):
        monkeypatch.delenv(k, raising=False)
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry", "demand", "feedback", "stations"):
        sys.modules.pop(m, None)
    import server
    server.store.connect().close()
    toks = [(server.ENDPOINT, server.ENDPOINT.set("public")), (server.ANON, server.ANON.set("abc123")),
            (server.CLIENT, server.CLIENT.set("anon:abc123"))]
    yield server
    for var, tok in reversed(toks):
        var.reset(tok)


GAS = {"id": "osm:w406505098", "name": "76", "lat": 38.9, "lon": -120.0, "address": "Meyers"}


def test_reports_expire_clear_dedupe_and_limit(server):
    st = server.stations
    with server.db() as c:
        r = st.submit(c, GAS, "no_fuel", "pumps bagged, call me at 555-123-4567", "a1", now=1000)
        assert r["note"] == "pumps bagged, call me at" and r["expires"] == 1000 + 6 * 3600
        assert st.submit(c, GAS, "no_fuel", "", "a1", now=1100).get("duplicate")
        st.submit(c, GAS, "no_fuel", "", "a2", now=1200)
        a = st.active(c, [GAS["id"]], now=1300)[GAS["id"]]
        assert a["status"] == "no_fuel" and a["reports"] == 2 and "by 2 drivers" in st.phrase(a, 1300)
        st.submit(c, GAS, "open", "", "a3", now=1400)
        assert st.active(c, [GAS["id"]], now=1500)[GAS["id"]]["cleared"]
        assert st.active(c, [GAS["id"]], now=1400 + 7 * 3600) == {}
        with pytest.raises(st.ReportError):
            st.submit(c, GAS, "offline", "", "a1", now=2000)  # an EV status on a gas station
        for i in range(st.PER_ANON_PER_HOUR):
            st.submit(c, {**GAS, "id": f"osm:n{i}"}, "closed", "", "spam", now=3000 + i)
        with pytest.raises(st.ReportError) as e:
            st.submit(c, {**GAS, "id": "osm:n999"}, "closed", "", "spam", now=3100)
        assert e.value.status == 429


def test_find_gas_stations_merges_reports_and_filters(server, monkeypatch):
    data = {"attribution": "Gas stations: © OpenStreetMap contributors (ODbL), via Overpass.", "route": "us50tahoe",
            "name": "US-50", "miles": 100, "max_off_mi": 1.0, "stations": [
                {**GAS, "brand": "", "hours": "24/7", "diesel": True, "fuels": ["diesel"], "open": "open",
                 "open_detail": "open 24 hours", "mi": 90.0, "off_mi": 0.2, "gap_to_next": 10.0},
                {"id": "osm:n5", "name": "Arco", "brand": "", "lat": 38.6, "lon": -121.0, "address": "", "hours": "",
                 "diesel": None, "fuels": [], "open": "unknown", "open_detail": "hours unknown", "mi": 2.0,
                 "off_mi": 0.1, "gap_to_next": 88.0}]}
    monkeypatch.setattr(server, "_run", lambda *a, **k: json.dumps(data))
    monkeypatch.setattr(server, "_route_key", lambda r: r)
    with server.db() as c:
        server.stations.submit(c, GAS, "no_fuel", "", "x", now=None)
    out = server.find_gas_stations(route="us50tahoe")
    assert "2 gas stations" in out and "1 posted as open now" in out and "Longest gap: 88 mi" in out
    assert "REPORTED OUT OF FUEL BY A DRIVER" in out and "[osm:n5]" in out and "OpenStreetMap" in out
    assert "osm:w406505098" not in server.find_gas_stations(route="us50tahoe", open_now=True)


def test_report_station_and_share_page(server, monkeypatch):
    monkeypatch.setattr(server, "_station_for", lambda sid: GAS if sid == GAS["id"] else None)
    msg = server.report_station(GAS["id"], "closed", "dark, chain across the lot")
    assert "marked closed for the next 8 hours" in msg and "/s/1" in msg
    assert "Couldn't find station" in server.report_station("osm:n404", "closed")
    from starlette.testclient import TestClient
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        page = cl.get("/s/1")
        assert page.status_code == 200 and "Reported <b>closed</b> by a driver" in page.text
        assert page.headers["x-robots-tag"] == "noindex"
        j = cl.get("/s/1.json").json()
        assert j["state"] == "current" and j["verified"] is False and j["station"] == "76"
        feed = cl.get("/api/v1/station-reports?bbox=-121,38,-119,40").json()["reports"]
        assert feed[0]["status"] == "closed" and feed[0]["url"].endswith("/s/1")
        assert cl.get("/s/99").status_code == 404


def test_superchargers_show_ids_and_reports(server, monkeypatch):
    monkeypatch.setattr(server, "_run", lambda *a, **k: "1 Superchargers\n- 3 mi: Truckee: 12 stalls [sc:42]")
    sc = {"id": "sc:42", "name": "Truckee Supercharger", "lat": 39.3, "lon": -120.2, "address": "Truckee, CA"}
    with server.db() as c:
        server.stations.submit(c, sc, "full", "line of 6 cars", "x")
    out = server.find_superchargers(near="Truckee, CA")
    assert "Drivers' reports" in out and "reported full, with a wait by a driver" in out and "/s/1" in out


def test_request_cameras_goes_to_review_queue(server):
    out = server.request_cameras("US-395 between Bridgeport and Lee Vining, CA", "no views of Conway Summit")
    assert "#" in out or "Thanks" in out
    with server.db() as c:
        row = c.execute("SELECT * FROM feedback ORDER BY id DESC").fetchone()
    assert row["tool"] == "request_data" and "traffic cameras: US-395" in row["message"]

"""Route/camera matching (service/routematch.py) with real catalog records: the I-80 route must not list Bay Area
I-580 / Posey Tube cameras, Salt Lake City street cameras are kept but as 'nearby', Donner/Kingvale/Truckee stay on-route."""
import json
import os
import sys
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
import routematch as rm  # noqa: E402

ROUTES = json.load(open(os.path.join(ROOT, "config", "routes.json")))["routes"]
I80 = rm.route_highways(ROUTES["i80"])

# real catalog rows (data/route_watch.db, 2026-12-26); off_mi = distance to the real OSRM i80 geometry
DONNER = {"id": "CA-e9657c1b48", "state": "CA", "src": "CT", "road": "I-80", "name": "I-80 Hwy 80 at Donner Summit"}
KINGVALE = {"id": "CA-bc387e5942", "state": "CA", "src": "CT", "road": "I-80", "name": "I-80 Hwy 80 at Kingvale EB 1"}
TRUCKEE = {"id": "CA-282d8d349a", "state": "CA", "src": "CT", "road": "I-80", "name": "I-80 Hwy 80 at Truckee Scales WB"}
GRAND_LAKESHORE = {"id": "CA-d7cf26d33e", "state": "CA", "src": "CT", "road": "I-580", "name": "I-580 TVA43 -- I-580 : Grand Lakeshore"}
POSEY = {"id": "CA-c02f444f8e", "state": "CA", "src": "CT", "road": "SR-260", "name": "SR-260 TVA02 -- SR-260 : Posey Tube Tunnel Entrance"}
SLC_400S = {"id": "UT-179707", "state": "UT", "src": "UT", "road": "400 S", "name": "400 S 400 S / US-89 @ Main St, SLC"}
SLC_200S = {"id": "UT-180288", "state": "UT", "src": "UT", "road": "Unknown", "name": "200 S @ Main St, SLC"}
SLC_SR186 = {"id": "UT-180106", "state": "UT", "src": "UT", "road": "SR 186", "name": "SR 186 State St / SR-186 @ 200 S, SLC"}
SLC_I80 = {"id": "UT-180233", "state": "UT", "src": "UT", "road": "Unknown", "name": "I-80 EB @ 1000 W / MP 118.85, SLC"}


@pytest.mark.parametrize("text,want", [
    ("I-80", {("I", 80)}), ("I 80", {("I", 80)}), ("Interstate 80", {("I", 80)}), ("IH-80", {("I", 80)}),
    ("EB I-80", {("I", 80)}), ("W80", {("*", 80)}), ("80", {("*", 80)}), ("US-395", {("US", 395)}), ("US 89", {("US", 89)}),
    ("US 22/322", {("US", 22), ("US", 322)}), ("SR-88", {("SR", 88)}), ("CA-88", {("SR", 88)}), ("SR 186", {("SR", 186)}),
    ("Unknown", set()), ("", set()), ("400 S", set()),
])
def test_refs_normalize(text, want):
    assert rm.refs(text, road_field=True) == want


def test_i80_keeps_donner_kingvale_truckee_on_route():
    for cam, off in ((DONNER, 0.08), (KINGVALE, 0.04), (TRUCKEE, 0.01)):
        assert rm.classify(cam, off, I80) == "route", cam["name"]


def test_i80_drops_bay_area_i580_and_posey_tube():
    for cam in (GRAND_LAKESHORE, POSEY):
        assert rm.classify(cam, 0.1, I80) is None, cam["name"]


def test_slc_street_cams_are_nearby_not_on_route():
    assert rm.classify(SLC_400S, 0.02, I80) == "nearby"  # road "400 S": a street, not I-80
    assert rm.classify(SLC_SR186, 0.15, I80) == "nearby"  # SR-186 is State St through downtown
    assert rm.classify(SLC_200S, 0.16, I80) == "nearby"  # unknown road beyond the tight 0.15 mi
    assert rm.classify(SLC_200S, 1.4, I80) is None  # too far even for a nearby street camera


def test_unknown_road_uses_name_then_tight_buffer():
    assert rm.classify(SLC_I80, 0.05, I80) == "route"  # road Unknown, name says I-80
    street = {**SLC_200S, "name": "Gordon Ave @ Emerald Ln, LTN"}
    assert rm.classify(street, 0.1, I80) == "route"  # nothing says otherwise and it's within 0.15 mi
    assert rm.classify(street, 0.2, I80) == "nearby"


def test_route_highway_beyond_tight_buffer_is_nearby():
    assert rm.classify(DONNER, 0.29, I80) == "route"
    assert rm.classify(DONNER, 0.5, I80) == "nearby"


def test_multi_highway_route_uses_label_and_config():
    hw = rm.route_highways(ROUTES["ca88"])  # "I-80 to Reno, US-395 + CA-88 Carson Pass"
    carson = {"state": "CA", "src": "CT", "road": "SR-88", "name": "SR-88 Carson Pass"}
    reno = {"state": "NV", "src": "NV", "road": "I-80", "name": "I-80 at Keystone"}
    minden = {"state": "NV", "src": "NV", "road": "US-395", "name": "US-395 at Minden"}
    donner_on_ca88 = DONNER  # ca88 leaves I-80 at Reno: I-80 in CA isn't on it, but the label lists I-80 at all
    assert rm.classify(carson, 0.1, hw) == "route"
    assert rm.classify(reno, 0.1, hw) == "route"
    assert rm.classify(minden, 0.1, hw) == "route"
    assert rm.classify(donner_on_ca88, 0.1, hw) == "route"
    assert rm.classify(GRAND_LAKESHORE, 0.1, hw) == "route"  # ca88 really drives I-580 into Oakland
    assert rm.classify(GRAND_LAKESHORE, 0.1, I80) is None


class LineRoute:
    """Due-east straight route, 10 mi long, at lat 39."""
    def __init__(self):
        import math
        self.pts = [[-120 + i * 0.01, 39.0] for i in range(19)]
        self.cum = [0.0]
        for a, b in zip(self.pts, self.pts[1:]):
            self.cum.append(self.cum[-1] + abs(b[0] - a[0]) * 69.17 * math.cos(math.radians(39)))
        self.miles = self.cum[-1]
        self.meta = {"name": "test", "highways": {"CA": ["80"]}}
        self.key = "test"

    def locate(self, p, stride=2):
        import lib
        best = min(range(len(self.pts)), key=lambda i: lib.hav(p, self.pts[i]))
        return lib.hav(p, self.pts[best]), self.cum[best]


def test_past_ends_drops_cameras_beyond_start_or_end():
    r = LineRoute()
    end = r.pts[-1]
    assert not rm.past_ends(r, (end[0] + 0.002, 39.0), r.cum[-1])  # ~0.1 mi past the end: margin
    assert rm.past_ends(r, (end[0] + 0.02, 39.0), r.cum[-1])  # ~1 mi past the end
    assert rm.past_ends(r, (r.pts[0][0] - 0.02, 39.0), 0.0)  # ~1 mi before the start
    assert not rm.past_ends(r, (end[0] - 0.05, 39.003), r.cum[-1] - 2.7)  # alongside


def test_route_cameras_stores_kind(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "catalog"):
        sys.modules.pop(m, None)
    import catalog
    import store
    r = LineRoute()
    monkeypatch.setattr(catalog.lib, "Route", lambda key: r)
    c = store.connect()
    rows = [("on", "CA", "CT", "I-80", "I-80 at Test", -119.95, 39.001),
            ("street", "CA", "X", "Unknown", "Main St @ 1st St", -119.93, 39.008),
            ("i580", "CA", "CT", "I-580", "I-580 at Test", -119.94, 39.001),
            ("pastend", "CA", "CT", "I-80", "I-80 beyond", -119.81, 39.0)]
    for cid, st, src, road, name, lon, lat in rows:
        c.execute("INSERT INTO cameras (id,state,src,name,road,lon,lat,active) VALUES (?,?,?,?,?,?,?,1)", (cid, st, src, name, road, lon, lat))
    got = {x["id"]: (x["kind"], x["on_route"]) for x in catalog.route_cameras(c, "test", 1.0)}
    assert got == {"on": ("route", True), "street": ("nearby", False)}
    assert [x["id"] for x in catalog.route_cameras(c, "test", 1.0, kinds=("route",))] == ["on"]


def test_nearby_caption():
    assert rm.nearby_caption(SLC_SR186["name"], road=SLC_SR186["road"]) == "Salt Lake City · 200 S at State St"
    assert rm.nearby_caption("State St / US-89 @ 400 S / University Blvd / SR-186, SLC") == "Salt Lake City · 400 S at State St"

"""POST /internal/resolve: ad-hoc drives for the Worker's watch_route (service/resolve.py)."""
import os
import sys

import pytest

from test_origin import KEY, client, server  # noqa: F401  (fixtures)

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]


class FakeRoute:
    def __init__(self, key, meta):
        (x0, y0), (x1, y1) = meta["start"]["lonlat"], meta["end"]["lonlat"]
        self.pts = [[x0 + (x1 - x0) * i / 999, y0 + (y1 - y0) * i / 999] for i in range(1000)]
        self.cum = [i * 0.13 for i in range(1000)]
        self.miles, self.hours = self.cum[-1], 2.5


def fake_geocode(q):
    if "narnia" in q.lower():
        raise ValueError(f"Couldn't find {q!r}. Try another spelling, a nearby town, or 'lat,lon'.")
    return {"reno, nv": (-119.81, 39.53, "Reno, Nevada"), "sacramento": (-121.49, 38.58, "Sacramento, California")}[q.lower()]


@pytest.fixture
def fakes(monkeypatch):
    import lib
    import superchargers
    monkeypatch.setattr(superchargers, "geocode", fake_geocode)
    monkeypatch.setattr(lib, "Route", FakeRoute)


def test_resolve_simplifies_and_keeps_ends(fakes):
    import resolve
    r = resolve.resolve("Reno, NV", "Sacramento")
    assert r["origin"] == {"label": "Reno, Nevada", "lat": 39.53, "lon": -119.81}
    assert r["points"][0] == [39.53, -119.81] and r["points"][-1] == [38.58, -121.49]
    assert 2 < len(r["points"]) <= resolve.MAX_POINTS + 1
    assert isinstance(r["matched_routes"], list)


def test_endpoint_auth_errors_and_success(client, fakes):  # noqa: F811
    assert client.post("/internal/resolve", json={"origin": "Reno, NV", "destination": "Sacramento"}).status_code == 404
    ok = client.post("/internal/resolve", headers=KEY, json={"origin": "Reno, NV", "destination": "Sacramento"})
    assert ok.status_code == 200 and ok.json()["miles"] > 100
    bad = client.post("/internal/resolve", headers=KEY, json={"origin": "Narnia", "destination": "Sacramento"})
    assert bad.status_code == 404 and "Narnia" in bad.json()["error"]
    assert client.post("/internal/resolve", headers=KEY, content=b"nope").status_code == 400

"""Camera sources added 2026-12-26 (docs/CAMERA_SOURCES.md): Castle Rock CARS next-gen camera lists (KS, IN, NE),
official ArcGIS open-data layers (IA), 511MN on the existing cars511x adapter, keyed Iteris APIs for WI/LA, and the
weekly discovery checker. Fixtures are trimmed records in the shapes the live feeds returned on 2026-12-26.
Run: uv run --with pytest pytest -q tests/test_camera_sources.py"""
import json
import os
import sys
import tempfile
import urllib.parse

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "ops"))
import lib  # noqa: E402
import providers  # noqa: E402
from providers import _util as u, arcgis, carsapi, ohgo  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture(autouse=True)
def tmp_cache(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setattr(lib, "CACHE", d)
    yield d


def fixture(name):
    return json.load(open(os.path.join(FIX, name)))


# ---------------- carsapi (KanDrive, Indiana 511, Nebraska 511) ----------------

def test_carsapi_still_preview_and_skips():
    cams = carsapi.parse_cameras("NE", fixture("carsapi_cameras_20261226.json"))
    by = {c["id"]: c for c in cams}
    # NE site with direction-named views: names get the site prefix
    assert by["NE-512-0"]["name"] == "South Cortland - South" and by["NE-512-0"]["road"] == "US 77"
    assert by["NE-512-0"]["url"] == "https://dot511.nebraska.gov/images/vid-001077037-04.jpg"
    # video view with a snapshot preview is kept, with the still; a video view without one is not
    assert by["NE-28672-0"]["url"].endswith(".flv.png") and "NE-28672-1" not in by
    # broken view, non-public and inactive cameras are skipped
    assert "NE-512-1" not in by and not any(c["id"].startswith(("NE-900-", "NE-901-")) for c in cams)
    assert all(-180 <= c["lon"] <= 180 and c["state"] == "NE" for c in cams)


def test_carsapi_view_names():
    assert carsapi.view_name("K-39 at Neosho River", "K-39 at Neosho River") == "K-39 at Neosho River"
    assert carsapi.view_name("South Winnebago", "Roundabout") == "South Winnebago - Roundabout"
    assert carsapi.view_name("", "I-94 E of SR 49") == "I-94 E of SR 49"


def test_carsapi_builds_url_and_spends_budget(monkeypatch):
    urls = []
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: urls.append((url, ttl)) or fixture("carsapi_cameras_20261226.json"))
    pv = {"type": "carsapi", "base": "https://kstg.carsprogram.org/", "label": "KanDrive",
          "limits": {"calls_per_min": 4, "daily_cap": 50, "catalog_every_h": 24}}
    assert providers.cameras("KS", pv)
    assert urls == [("https://kstg.carsprogram.org/cameras_v1/api/cameras", u.CAMERAS_TTL)]
    assert json.load(open(os.path.join(lib.CACHE, "limits", "KanDrive.json")))["n"] == 1


# ---------------- arcgis (Iowa DOT open data) ----------------

IA = {"type": "arcgis", "label": "Iowa DOT open data", "order": "FID", "page": 2,
      "base": "https://services.arcgis.com/x/arcgis/rest/services/Traffic_Cameras_View/FeatureServer/0",
      "fields": {"id": "@url", "name": "Desc_", "road": "Route", "url": "ImageURL"},
      "limits": {"calls_per_min": 4, "daily_cap": 50, "catalog_every_h": 24}}


def test_arcgis_parse_stable_ids_and_skips():
    feats = fixture("arcgis_iowa_cameras_20261226.json")["features"]
    cams = arcgis.parse_cameras("IA", IA, feats)
    assert [c["name"] for c in cams] == ["AM - I-35 @ MM 104.3 (E 1st St - Huxley)", "Rest Area: I-80 WB MM 270 near Wilton"]
    assert cams[0]["road"] == "I-35" and cams[0]["url"].endswith("amtv02hd.jpeg")
    # id comes from the image URL, so it survives the layer's object-id renumbering
    again = arcgis.parse_cameras("IA", IA, [{**f, "id": 1} for f in feats])
    assert [c["id"] for c in cams] == [c["id"] for c in again] and len({c["id"] for c in cams}) == 2
    pv = {**IA, "fields": {**IA["fields"], "id": "device_id"}}
    assert arcgis.parse_cameras("IA", pv, feats)[0]["id"] == "IA-59679665"


def test_arcgis_pages_until_transfer_limit_clears(monkeypatch):
    feats = fixture("arcgis_iowa_cameras_20261226.json")["features"]
    pages = [{"features": feats[:2], "properties": {"exceededTransferLimit": True}}, {"features": feats[2:]}]
    urls = []
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: urls.append(url) or pages[len(urls) - 1])
    cams = providers.cameras("IA", IA)
    assert len(urls) == 2 and len(cams) == 2
    q = [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(x).query)) for x in urls]
    assert [x["resultOffset"] for x in q] == ["0", "2"] and q[0]["outSR"] == "4326" and q[0]["f"] == "geojson"
    assert q[0]["outFields"] == "Desc_,ImageURL,Route" and q[0]["orderByFields"] == "FID"


# ---------------- config: every new source declares limits, terms and a working adapter ----------------

NEW = ("MN", "KS", "IN", "NE", "IA", "WI", "LA", "SD", "IL", "TX", "OH")


def test_new_providers_declare_limits_terms_and_adapter():
    provs = json.load(open(os.path.join(ROOT, "config", "providers.json")))["providers"]
    for k in NEW:
        pv = provs[k]
        lim = pv.get("limits") or {}
        assert lim.get("calls_per_min") and lim.get("daily_cap") and lim.get("catalog_every_h"), k
        assert pv.get("terms", "").startswith("https://"), k
        assert providers.adapter(pv["type"]) is not None and "cameras" in providers.capabilities(pv), k
        assert pv["states"] == [k]


def test_keyed_iteris_states_are_skipped_without_key(monkeypatch):
    provs = json.load(open(os.path.join(ROOT, "config", "providers.json")))["providers"]
    for k in ("WI", "LA", "OH"):
        monkeypatch.delenv(provs[k]["key_env"], raising=False)
        assert providers.skip_reason(provs[k]) == f"needs_key:{provs[k]['key_env']}"
        assert provs[k]["signup"].startswith("https://")
    assert providers.skip_reason(provs["SD"]) == "disabled"


def test_minnesota_uses_cars511x_camera_shape():
    feats = [{"geometry": {"type": "Point", "coordinates": [-93.14, 45.17]},
              "properties": {"id": 528392, "name": "I-35W NB @ Sunset Rd", "route": "I-35W", "public": True,
                             "views": [{"name": "I-35W NB @ Sunset Rd", "type": "STILL_IMAGE", "url": "https://public.carsprogram.org/cameras/MN/C645"}]}}]
    cams = providers.adapter("cars511x").parse_cameras("MN", feats)
    assert cams[0]["id"] == "MN-528392-0" and cams[0]["url"].endswith("/MN/C645")


# ---------------- ops/camera_discovery.py ----------------

LOG = """| Date | Source | State | Cameras | Terms | Status | Notes |
|---|---|---|---|---|---|---|
| 2026-12-26 | KanDrive | KS | 610 | disclaimer | added | |
| 2026-12-26 | 511WI developer API | WI | - | key | needs key (https://511wi.gov/developers/doc) | |
| 2026-12-26 | 511WI List/GetData | WI | - | robots | rejected | robots.txt disallows |
| 2026-12-26 | Ghost 511 | ZZ | 5 | x | added | |
"""


@pytest.fixture
def disc(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("RW_DATA", d)
    for m in ("store", "catalog"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service")]
    import store
    import camera_discovery
    c = store.connect()
    for cid, st, active in (("KS-1-0", "KS", 1), ("KS-2-0", "KS", 1), ("IA-x", "IA", 1), ("IA-y", "IA", 0)):
        c.execute("INSERT INTO cameras (id,state,src,name,road,lon,lat,url,elevation_ft,active,first_seen,last_seen) "
                  "VALUES (?,?,?,?,?,?,?,?,NULL,?,0,0)", (cid, st, st, cid, "", -97.0, 38.0, "https://x.example/a.jpg", active))
    c.commit()
    yield camera_discovery, store, c


def disc_provs():
    lim = {"calls_per_min": 4, "daily_cap": 50, "catalog_every_h": 24}
    return {"KS": {"type": "carsapi", "base": "https://ks.example", "label": "KanDrive", "limits": lim},
            "IA": {"type": "arcgis", "base": "https://ia.example/0", "label": "IA", "fields": {"url": "u"}, "limits": lim},
            "WI": {"type": "ibi_api", "base": "https://wi.example", "label": "511WI", "needs_key": True,
                   "key_env": "SCOUT_TEST_WI_KEY", "signup": "https://511wi.gov/developers/doc", "limits": lim},
            "SD": {"type": "atis", "base": "https://sd.example", "label": "SD511", "enabled": False, "recheck": True, "limits": lim}}


def test_parse_sources_log():
    import camera_discovery
    rows = camera_discovery.parse_sources(LOG)
    assert [(r["state"], r["status"]) for r in rows] == [("KS", "added"), ("WI", "needs key"), ("WI", "rejected"), ("ZZ", "added")]


def test_discovery_diff_dead_keys_and_drift(disc, monkeypatch):
    cd, store, c = disc
    now = 1_800_000_000.0
    store.kv_set(c, "catalog_refreshed:KS", now - 3600)          # fresh
    store.kv_set(c, "catalog_refreshed:IA", now - 5 * 86400)     # stale: > 72 h
    monkeypatch.delenv("SCOUT_TEST_WI_KEY", raising=False)
    calls = []
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: calls.append(url) or {"features": []})
    prev = {"snapshot": {"KS": ["KS-1-0", "KS-9-0"], "IA": ["IA-x"]}}
    r, state = cd.run(c, disc_provs(), prev, LOG, now, do_probe=False)
    assert r["diff"]["KS"] == {"active": 2, "new": 1, "removed": 1} and r["diff"]["IA"]["active"] == 1
    assert [x["provider"] for x in r["dead"]] == ["IA"]
    assert r["waiting"] == [{"provider": "WI", "env": "SCOUT_TEST_WI_KEY", "signup": "https://511wi.gov/developers/doc"}]
    assert r["drift"] == ["ZZ"] and r["log_counts"] == {"added": 2, "needs key": 1, "rejected": 1}
    assert not calls and not r["rechecks"]  # --no-probe: no upstream requests at all
    assert "KS +1" in r["text"] and "KS -1" in r["text"] and "Waiting for keys: WI" in r["text"]
    assert state["snapshot"]["KS"] == ["KS-1-0", "KS-2-0"] and state["keys"] == {"WI": False}


def test_discovery_probes_new_key_and_recheck_once(disc, monkeypatch):
    cd, store, c = disc
    monkeypatch.setenv("SCOUT_TEST_WI_KEY", "k")
    wi_cams = [{"Id": 1, "Roadway": "I-94", "Latitude": 43.0, "Longitude": -89.4, "Location": "x",
                "Views": [{"Id": 5, "Url": "https://511wi.gov/map/Cctv/5", "Status": "Enabled"}]}]
    urls = []

    def fake(url, ttl, raw=False):
        urls.append(url)
        if "wi.example" in url:
            return wi_cams
        raise ValueError("Unterminated string")  # SD's truncated file
    monkeypatch.setattr(u, "fetch", fake)
    r, state = cd.run(c, disc_provs(), {"keys": {"WI": False}}, LOG, 1_800_000_000.0)
    assert r["new_keys"] == [{"provider": "WI", "ok": True, "cameras": 1}]
    assert r["rechecks"][0]["provider"] == "SD" and r["rechecks"][0]["ok"] is False
    assert sum("wi.example" in x for x in urls) == 1 and state["keys"] == {"WI": True}
    # the next week the key is known: no second probe
    urls.clear()
    r2, _ = cd.run(c, disc_provs(), state, LOG, 1_800_600_000.0)
    assert r2["new_keys"] == [] and not any("wi.example" in x for x in urls)


# ---------------- OHGO (Ohio, free key), Lake County IL and Austin TX layers ----------------

def test_ohgo_parses_large_still_case_insensitively(monkeypatch):
    recs = [{"Id": "00000000001", "Location": "I-71 at SR 4", "Latitude": 39.9, "Longitude": -83.0,
             "CameraViews": [{"Direction": "N", "SmallUrl": "https://itscameras.dot.state.oh.us/images/s.jpg",
                              "LargeUrl": "https://itscameras.dot.state.oh.us/images/l.jpg", "MainRoute": "I-71"}]},
            {"id": "2", "location": "no coords", "cameraViews": [{"largeUrl": "https://x.example/a.jpg"}]}]
    cams = ohgo.parse_cameras("OH", recs)
    assert [(c["id"], c["name"], c["road"]) for c in cams] == [("OH-00000000001-0", "I-71 at SR 4 - N", "I-71")]
    assert cams[0]["url"].endswith("/l.jpg")  # full-size still, never the small one
    monkeypatch.setenv("SCOUT_TEST_OHGO", "k")
    urls = []
    monkeypatch.setattr(u, "fetch", lambda url, ttl, raw=False: urls.append(url) or {"results": recs, "totalPageCount": 1})
    pv = {"type": "ohgo", "base": "https://publicapi.ohgo.com", "label": "OHGO", "needs_key": True, "key_env": "SCOUT_TEST_OHGO",
          "limits": {"calls_per_min": 4, "daily_cap": 100, "catalog_every_h": 24}}
    assert len(providers.cameras("OH", pv)) == 1 and len(urls) == 1 and "api-key=k" in urls[0]


def test_lake_county_and_austin_filters():
    provs = json.load(open(os.path.join(ROOT, "config", "providers.json")))["providers"]
    assert "lakecountypassage" in provs["IL"]["where"] and "travelmidwest" not in provs["IL"]["where"]
    feats = [{"type": "Feature", "id": 1, "geometry": {"type": "Point", "coordinates": [-97.7, 30.36]},
              "properties": {"CAMERA_ID": "229", "LOCATION_NAME": " AIRPORT BLVD / OAK SPRINGS DR", "PRIMARY_ST": " AIRPORT BLVD",
                             "SCREENSHOT_ADDRESS": "https://cctv.austinmobility.io/image/229.jpg"}}]
    c = arcgis.parse_cameras("TX", provs["TX"], feats)[0]
    assert (c["id"], c["name"], c["road"]) == ("TX-229", "AIRPORT BLVD / OAK SPRINGS DR", "AIRPORT BLVD")

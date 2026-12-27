"""Camera pages: URL-safe ids and frame paths, frame variants (width + format), the camera_page payload (identical to
the Worker's: both compare against worker/test/fixtures/camera_page.golden.json), and the droplet routes
/cam/<id>/latest.jpg, /cams, /cams.json and /f/ variants."""
import copy
import datetime as dt
import io
import json
import os
import re
import sys
import tempfile
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
import campage  # noqa: E402

SAMPLE = os.path.join(ROOT, "worker", "test", "fixtures", "snapshot.sample.json")
GOLDEN = os.path.join(ROOT, "worker", "test", "fixtures", "camera_page.golden.json")
BASE = "https://scout.test"
VOLATILE = {"age_s", "frame_ts", "data_as_of"}


def fresh_snapshot(age_s: float = 0) -> dict:
    """Port of worker/test/helpers.ts freshSnapshot: every timestamp moved so the sample was generated age_s ago."""
    s = json.load(open(SAMPLE))
    delta = time.time() - age_s - s["generated_ts"]

    def walk(o):
        if isinstance(o, list):
            for x in o:
                walk(x)
        elif isinstance(o, dict):
            for k, v in list(o.items()):
                if isinstance(v, (int, float)) and not isinstance(v, bool) and (k == "ts" or k.endswith("_ts")):
                    o[k] = v + delta
                elif isinstance(v, str) and k in ("ends", "since", "start", "generated_at") and re.match(r"^\d{4}-", v):
                    t = dt.datetime.fromisoformat(v.replace("Z", "+00:00")) + dt.timedelta(seconds=delta)
                    o[k] = t.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                else:
                    walk(v)
    walk(s)
    return s


def strip(p):
    if isinstance(p, dict):
        return {k: strip(v) for k, v in p.items() if k not in VOLATILE}
    if isinstance(p, list):
        return [strip(x) for x in p]
    return p


def payload_for(case, table):
    snap = fresh_snapshot()
    now = time.time()
    sel = campage.select_cameras(snap, dict(case["q"]), now, table, case.get("drive"))
    return campage.build_payload(snap, sel, dict(case["q"]), BASE, lambda orig: f"{BASE}/f/{campage.pub_path(orig)}", now, case.get("tool_max"))


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.setenv("RW_ADMIN_TOKEN", "adm1n")
    monkeypatch.setenv("RW_PUBLIC_URL", BASE)
    for k in ("RW_PUSH_URL", "RW_NTFY_URL", "RW_POSTHOG_KEY", "RW_FRAME_SECRET"):
        monkeypatch.delenv(k, raising=False)
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry"):
        sys.modules.pop(m, None)
    import server
    server.store.connect().close()
    return server


# ------------------------------------------------------------------ pure helpers

def test_ids_and_paths_have_no_underscores_and_round_trip():
    assert campage.pub_id("NV_I80_12") == "NV--I80--12"
    assert "NV_I80_12" in campage.internal_ids("NV--I80--12")
    p = "20261227/CA-3f1a9c2e7b_022400.jpg"
    pub = campage.pub_path(p)
    assert pub == "20261227/CA-3f1a9c2e7b-022400.jpg" and "_" not in pub
    assert campage.parse_frame_path(pub) == (p, None, None)
    assert campage.parse_frame_path(p) == (p, None, None)
    assert campage.parse_frame_path(campage.pub_path("20261227/NV_7_010203.jpg"))[0] == "20261227/NV_7_010203.jpg"
    # a legacy width suffix still parses, but the width is ignored: images are always native resolution
    assert campage.parse_frame_path("20261227/NY-20930-0-041304.w320.webp") == ("20261227/NY-20930-0_041304.jpg", None, "webp")
    for bad in ("../x.jpg", "20261227/a.exe", "foo.jpg", "20261227/..%2Fx.jpg"):
        assert campage.parse_frame_path(bad) is None


def test_widths_are_ignored_and_format_negotiation():
    assert [campage.snap_width(x) for x in (1, 160, 200, 640, 1280, 4000, "x", None)] == [None] * 8
    chrome = "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
    assert campage.pick_format(None, chrome) == "original"  # Accept is ignored: browsers get the agency's bytes
    assert campage.pick_format(None, "image/webp,*/*") == "original"
    assert campage.pick_format(None, "*/*") == "original"
    assert campage.pick_format("jpg", chrome) == "jpeg"
    assert campage.variant_path("20261227/a_010203.jpg", None, "original") == "20261227/a_010203.jpg"
    assert campage.variant_path("20261227/a_010203.jpg", campage.snap_width(320), "webp") == "20261227/a_010203.webp"
    assert campage.variant_path("20261227/a_010203.jpg", None, "avif") == "20261227/a_010203.avif"


def _noise(w, h, seed=1):
    import random
    from PIL import Image
    rnd = random.Random(seed)
    im = Image.new("RGB", (w, h))
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(w * h)])
    return im


def test_make_variant_never_resizes_and_reencodes_once(tmp_path):
    from PIL import Image
    frames, variants = tmp_path / "frames", tmp_path / "variants"
    (frames / "20261227").mkdir(parents=True)
    Image.new("RGB", (1280, 720), (90, 120, 160)).save(frames / "20261227/CA-x_010203.jpg", quality=95)
    for vp, fmt in (("20261227/CA-x_010203.w320.webp", "WEBP"), ("20261227/CA-x_010203.avif", "AVIF"),
                    ("20261227/CA-x_010203.w640.webp", "WEBP")):
        out = campage.make_variant(str(frames), str(variants), vp)
        with Image.open(out) as im:
            assert (im.format, im.size) == (fmt, (1280, 720))  # native resolution, whatever width was asked for
        assert campage.make_variant(str(frames), str(variants), vp) == out  # cached
    assert campage.make_variant(str(frames), str(variants), "20261227/CA-x_010203.jpg").endswith("CA-x_010203.jpg")
    assert campage.make_variant(str(frames), str(variants), "20261227/missing_010203.jpg") is None


@pytest.mark.parametrize("size", [(320, 240), (704, 480), (1280, 720)])
def test_variants_never_smaller_in_pixels_or_bigger_in_bytes_than_the_source(tmp_path, size):
    """Owner rule: no output ever has smaller pixel dimensions than its source, and a re-encode is used only when it is
    smaller than the original (a tiny, already heavily compressed Caltrans JPEG is served as its original bytes)."""
    from PIL import Image
    frames, variants = tmp_path / "frames", tmp_path / "variants"
    (frames / "20261227").mkdir(parents=True)
    orig = frames / "20261227/CA-y_010203.jpg"
    _noise(*size).save(orig, quality=30)  # noisy + low quality: re-encodes at visually lossless quality come out bigger
    smooth = frames / "20261227/CA-z_010203.jpg"
    Image.new("RGB", size, (120, 130, 140)).save(smooth, quality=95)  # flat + high quality: re-encodes are smaller
    for src in (orig, smooth):
        stem = src.name[:-4]
        for suffix in (".avif", ".webp", ".w160.webp", ".w320.avif", ".w640.jpg", ".jpg"):
            for negotiated in (False, True):
                out = campage.make_variant(str(frames), str(variants), f"20261227/{stem}{suffix}", negotiated)
                with Image.open(out) as im:
                    assert im.size == size, (src.name, suffix)
                assert os.path.getsize(out) <= os.path.getsize(src), (src.name, suffix)
    # the noisy low-quality source is returned as its original bytes for every lossy format
    assert campage.make_variant(str(frames), str(variants), "20261227/CA-y_010203.webp") == os.path.realpath(orig)
    assert campage.QUALITY["avif"] >= 75 and campage.QUALITY["webp"] >= 90


# ------------------------------------------------------------------ payload: identical to the Worker's

def test_payload_matches_golden_shared_with_worker(server):
    golden = json.load(open(GOLDEN))
    table = server._passes()
    for case in golden["cases"]:
        got = strip(payload_for(case, table))
        assert got == case["payload"], case["name"]


def test_payload_shape_and_speakable(server):
    p = payload_for({"q": {"pass": "donner"}, "tool_max": 12}, server._passes())
    assert p["speakable"].startswith("I found ") and "on I-80 near Donner Pass; here's a live page: https://scout.test/cams?pass=donner" in p["speakable"]
    assert p["page_url"] == f"{BASE}/cams?pass=donner" and p["json_url"] == f"{BASE}/cams.json?pass=donner"
    assert "open page_url in the browser" in p["note"] and "latest_image_url in <img> tags" in p["note"]
    c = p["cameras"][0]
    assert set(c) == {"id", "name", "road", "on_route", "kind", "route", "route_label", "mile", "lat", "lon", "latest_image_url", "latest_frame_url", "thumb_url",
                      "frame_ts", "age_s", "usable", "offline", "status", "nearest_official_status", "weather"}
    miles = [x["mile"] for x in p["cameras"]]
    assert miles == sorted(miles) or miles == sorted(miles, reverse=True)  # route order
    for x in p["cameras"]:
        assert re.fullmatch(rf"{BASE}/cam/[A-Za-z0-9-]+/latest\.jpg", x["latest_image_url"])
        assert "_" not in x["latest_frame_url"] and "_" not in x["latest_image_url"] and x["nearest_official_status"].startswith("OFFICIAL")
    east = payload_for({"q": {"route": "i80", "dir": "east"}}, server._passes())
    west = payload_for({"q": {"route": "i80", "dir": "west"}}, server._passes())
    assert east["direction"] == "eastbound" and west["direction"] == "westbound"
    assert [c["id"] for c in east["cameras"]] == [c["id"] for c in west["cameras"]][::-1]
    reg = payload_for({"q": {"region": "sierra-tahoe"}}, server._passes())
    assert reg["page_url"] == f"{BASE}/cams?region=sierra-tahoe" and reg["count"] >= 2
    unk = payload_for({"q": {"route": "nowhere road"}}, server._passes())
    assert unk["speakable"].startswith("I don't know") and unk["cameras"] == []


def test_match_drive_picks_nearest_route():
    class R:
        def __init__(self, k):
            self.k = k

        def locate(self, p):  # i80 runs along lat 39.3; us50 along 38.8
            lat = 39.3 if self.k == "i80" else 38.8
            return abs(p[1] - lat) * 69, (-p[0] - 111) * 50
    routes = {"i80": {"name": "I-80", "start": {"label": "Salt Lake City, UT"}, "end": {"label": "Oakland, CA"}},
              "us50": {"name": "US-50", "start": {"label": "Sacramento, CA"}, "end": {"label": "Carson City, NV"}}}
    geo = {"Truckee, CA": (-120.18, 39.33, "Truckee"), "Reno, NV": (-119.8, 39.5, "Reno")}
    m = campage.match_drive("Reno, NV", "Truckee, CA", routes=routes, geocode=lambda q: geo[q], route_cls=R)
    assert m["route"] == "i80" and m["from_mi"] < m["to_mi"]


# ------------------------------------------------------------------ droplet routes

def _seed(server):
    from PIL import Image
    c = server.store.connect()
    now = time.time()
    day = time.strftime("%Y%m%d", time.gmtime(now))
    path = f"{day}/CA-ab_c_010203.jpg"
    os.makedirs(os.path.join(server.store.FRAMES, day), exist_ok=True)
    Image.new("RGB", (1280, 720), (200, 200, 210)).save(os.path.join(server.store.FRAMES, path), quality=92)
    c.execute("INSERT INTO cameras (id, state, src, name, road, lon, lat) VALUES ('CA-ab_c','CA','CA','Test cam','I-80',-120.3,39.3)")
    c.execute("INSERT INTO frames (cam_id, ts, usable, confidence, flags, path, bytes) VALUES ('CA-ab_c',?,1,'normal','',?,1000)", (now, path))
    c.commit()
    c.close()
    return path


def test_latest_redirects_cors_and_variants(server):
    from starlette.testclient import TestClient
    path = _seed(server)
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        r = cl.get("/cam/CA-ab--c/latest.jpg", follow_redirects=False)
        assert r.status_code == 302 and r.headers["access-control-allow-origin"] == "*" and "max-age=60" in r.headers["cache-control"]
        loc = r.headers["location"]
        assert "_" not in loc.split("/f/", 1)[1] and loc.endswith(campage.pub_path(path))
        rel = loc.replace(BASE, "")
        legacy = cl.get(f"/f/{server.sign(path)}/{path}?w=320", follow_redirects=False)
        assert legacy.status_code == 301 and legacy.headers["location"] == rel + "?w=320"
        assert server.frame_url(path) == loc
        orig = cl.get(rel, headers={"Accept": "*/*"})
        assert orig.headers["content-type"] == "image/jpeg" and orig.headers["access-control-allow-origin"] == "*"
        assert "vary" not in orig.headers and "immutable" in orig.headers["cache-control"]
        chrome = cl.get(rel, headers={"Accept": "image/avif,image/webp,*/*"})
        assert chrome.headers["content-type"] == "image/jpeg" and chrome.content == orig.content  # no re-encode
        thumb = cl.get(rel + "?w=320&format=webp")  # ?w= is accepted and ignored: native resolution
        assert thumb.headers["content-type"] == "image/webp" and len(thumb.content) < len(orig.content)
        from PIL import Image
        assert Image.open(io.BytesIO(thumb.content)).size == (1280, 720)
        r2 = cl.get("/cam/CA-ab--c/latest.webp?w=320", follow_redirects=False)
        assert "format=webp" in r2.headers["location"] and "w=" not in r2.headers["location"]
        assert cl.get("/cam/nope/latest.jpg", follow_redirects=False).status_code == 404
        assert cl.get("/f/" + loc.split("/f/", 1)[1].replace(loc.split("/f/", 1)[1].split("/")[0], "0" * 24)).status_code == 404  # bad sig


def test_cams_page_and_json_etag(server, monkeypatch):
    from starlette.testclient import TestClient
    snap = fresh_snapshot()
    monkeypatch.setattr(server, "_snapshot_dict", lambda: copy.deepcopy(snap))
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        page = cl.get("/cams?pass=donner")
        assert page.status_code == 200 and "<html" in page.text.lower() and "/cams.json" in page.text and "/map" in page.text
        j = cl.get("/cams.json?pass=donner")
        assert j.status_code == 200 and j.headers["access-control-allow-origin"] == "*"
        body = j.json()
        assert body["count"] >= 3 and body["cameras"][body["selected"]]["mile"] == 560.3
        r304 = cl.get("/cams.json?pass=donner", headers={"If-None-Match": j.headers["etag"]})
        assert r304.status_code == 304 and not r304.content


def test_camera_page_tool_on_public_mcp(server, monkeypatch):
    from starlette.testclient import TestClient
    snap = fresh_snapshot()
    monkeypatch.setattr(server, "_snapshot_dict", lambda: copy.deepcopy(snap))
    H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        tools = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]
        t = next(x for x in tools if x["name"] == "camera_page")
        assert t["annotations"]["readOnlyHint"] is True
        assert set(t["inputSchema"]["properties"]) == {"route", "pass_name", "region", "camera_ids", "from_place", "to_place", "direction",
                                                       "max_cameras", "include_images"}
        r = cl.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                             "params": {"name": "camera_page", "arguments": {"pass_name": "donner"}}}).json()["result"]
        first = r["content"][0]["text"].split("\n")[0]
        assert first.startswith("I found") and "/cams?pass=donner" in first
        assert r["structuredContent"]["cameras"] and not any(c["type"] == "image" for c in r["content"])


def test_internal_drive_match_is_cached_and_rate_limited(server, monkeypatch):
    from starlette.testclient import TestClient
    calls = []

    def fake(o, d):
        calls.append((o, d))
        return {"error": "nope"} if "nowhere" in o else {"route": "i80", "from_mi": 530.0, "to_mi": 552.0, "from_label": "Reno", "to_label": "Truckee", "off_mi": 1.0}
    monkeypatch.setattr(server.campage, "match_drive", fake)
    monkeypatch.setattr(server, "_drive_bucket", server.TokenBucket(2))
    monkeypatch.setattr(server, "origin_ok", lambda r: True)
    server._DRIVES.clear()
    with TestClient(server.build_app(), base_url="http://127.0.0.1:8787") as cl:
        assert cl.get("/internal/drive-match?from=reno, nv&to=truckee, ca").json()["route"] == "i80"
        assert cl.get("/internal/drive-match?from=Reno,  NV&to=Truckee, CA").status_code == 200  # same normalized key: cached
        assert len(calls) == 1
        assert cl.get("/internal/drive-match?from=nowhere&to=x").status_code == 404
        r = cl.get("/internal/drive-match?from=elsewhere&to=y")
        assert r.status_code == 429 and r.headers["retry-after"] == "60"  # global bucket of 2 spent
        assert len(cl.get("/internal/drive-match?from=" + "a" * 500 + "&to=b").request.url.query) > 0
        assert all(len(o) <= 80 for o, _ in calls)


def test_negotiated_variant_never_bigger_than_original(tmp_path):
    from PIL import Image
    import random
    frames, variants = tmp_path / "frames", tmp_path / "variants"
    (frames / "20261227").mkdir(parents=True)
    random.seed(1)
    im = Image.new("RGB", (640, 360))
    im.putdata([(random.randrange(256), random.randrange(256), random.randrange(256)) for _ in range(640 * 360)])
    im.save(frames / "20261227/CA-n_010203.jpg", quality=20)  # noisy, heavily compressed: a q60 AVIF re-encode is bigger
    src = str(frames / "20261227/CA-n_010203.jpg")
    vp = "20261227/CA-n_010203.avif"
    assert campage.make_variant(str(frames), str(variants), vp, negotiated=True) == os.path.realpath(src)
    assert campage.make_variant(str(frames), str(variants), vp, negotiated=True) == os.path.realpath(src)  # remembered
    # an explicit format follows the same rule: never more bytes than the original (owner rule)
    assert campage.make_variant(str(frames), str(variants), vp) == os.path.realpath(src)

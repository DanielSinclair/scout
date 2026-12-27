import os
import sqlite3
import sys
import time

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "service"))
import og  # noqa: E402
import regions  # noqa: E402

SCHEMA = """
CREATE TABLE cameras (id TEXT PRIMARY KEY, state TEXT, src TEXT, name TEXT, road TEXT, lon REAL, lat REAL, url TEXT);
CREATE TABLE route_cameras (route TEXT, geom TEXT, cam_id TEXT, mi REAL, off_mi REAL);
CREATE TABLE frames (id INTEGER PRIMARY KEY AUTOINCREMENT, cam_id TEXT, ts REAL, usable INTEGER, confidence TEXT,
  flags TEXT, path TEXT, bytes INTEGER, sig BLOB, frozen_runs INTEGER DEFAULT 0, surface TEXT, surface_conf REAL,
  classifier TEXT, reason TEXT);
CREATE TABLE conditions (id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT, ts REAL, worst TEXT, n_r1 INTEGER,
  n_r2 INTEGER, n_r3 INTEGER, n_held INTEGER, n_alerts INTEGER, data TEXT);
CREATE TABLE chain_controls (cond_id INTEGER, route TEXT, ts REAL, mi REAL, road TEXT, location TEXT, dir TEXT,
  status TEXT, since TEXT);
"""


def make_db(tmp_path):
    frames = tmp_path / "frames"
    frames.mkdir()
    db = tmp_path / "rw.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    now = time.time()
    colors = [(200, 40, 40), (40, 200, 40), (40, 40, 200), (200, 200, 40), (90, 90, 90)]
    for i, (route, color) in enumerate(zip(["i80", "i80", "us50tahoe", "ca88", "i80"], colors)):
        cid = f"cam{i}"
        c.execute("INSERT INTO cameras VALUES (?,?,?,?,?,?,?,?)", (cid, "CA", "test", f"Camera {i}", "I-80", -120, 39, ""))
        c.execute("INSERT INTO route_cameras (route, geom, cam_id, mi, off_mi) VALUES (?,?,?,?,?)", (route, "", cid, i * 10.0, 0.1))
        rel = f"2026/{cid}.jpg"
        (frames / "2026").mkdir(exist_ok=True)
        Image.new("RGB", (640, 360), color).save(frames / rel, "JPEG")
        flags = "frozen_feed" if i == 4 else ""
        c.execute("INSERT INTO frames (cam_id, ts, usable, confidence, flags, path) VALUES (?,?,?,?,?,?)",
                  (cid, now - 60 * i, 1, "normal", flags, rel))
    cur = c.execute("INSERT INTO conditions (route, ts, worst) VALUES ('i80', ?, 'R-2')", (now - 120,))
    c.execute("INSERT INTO chain_controls (cond_id, route, ts, location, status) VALUES (?, 'i80', ?, 'Kingvale', 'R-2')",
              (cur.lastrowid, now))
    c.commit()
    c.close()
    return str(db), str(frames)


def sierra():
    return next(r for r in regions.load_regions() if r["key"] == "sierra_tahoe")


def test_og_renders_1200x630(tmp_path):
    db, frames = make_db(tmp_path)
    out = tmp_path / "og" / "og-sierra_tahoe.jpg"
    res = og.generate_og(db, frames, str(out), sierra())
    assert len(res["frames"]) == 4 and "Camera 4" not in res["frames"]  # frozen feed skipped
    assert res["status"] == "R-2"
    with Image.open(out) as im:
        assert im.size == (1200, 630) and im.format == "JPEG"
    assert not [p for p in os.listdir(out.parent) if ".tmp" in p]


def test_og_all_and_empty_card(tmp_path):
    db, frames = make_db(tmp_path)
    res = og.generate_all(db, frames, str(tmp_path / "og"))
    assert os.path.exists(tmp_path / "og" / "og.jpg")
    nec = [r for r in res if r["path"].endswith("og-northeast.jpg")][0]
    assert nec["frames"] == [] and nec["status"] is None  # no NY/VT/PA cameras or feeds: plain text card
    with Image.open(nec["path"]) as im:
        assert im.size == (1200, 630)


def test_region_html(tmp_path):
    db, _ = make_db(tmp_path)
    page = regions.render_region(db, sierra(), "https://scout.example", sign=lambda p: f"https://scout.example/f/sig/{p}")
    assert 'property="og:image" content="https://scout.example/og/sierra-tahoe.jpg"' in page
    assert 'name="twitter:card" content="summary_large_image"' in page
    assert page.count("<img ") == 4 and "/f/sig/2026/cam0.jpg" in page
    assert "R-2" in page and "Kingvale" in page and "https://scout.danielsinclair.me/mcp" in page
    assert "$" not in page.split("<style>")[0]
    va = next(r for r in regions.load_regions() if r["key"] == "virginia_appalachians")  # VA key pending, WV stream-only
    assert va["covered"] is False and "Coming soon" in regions.render_region(db, va, "https://scout.example")
    ne = next(r for r in regions.load_regions() if r["key"] == "northeast")
    page = regions.render_region(db, ne, "https://scout.example")
    assert "Partial coverage" in page and "Not checked yet" in page  # corridors are checked on demand
    idx = regions.render_index(regions.load_regions(), "https://scout.example")
    assert "/r/sierra-tahoe" in idx and "/og/sierra-tahoe.jpg" not in idx  # status strip, not a shrunken OG thumbnail
    idx = regions.render_index(regions.load_regions(), "https://scout.example", db=db)
    assert 'class="status-strip"' in idx and "camera" in idx and "alert" in idx
    for r in regions.load_regions():
        assert (f'/r/{r["key"].replace("_", "-")}"' in idx) == r["active"], r["key"]  # inactive regions stay off the index


def test_map_reports_follow_road_miles(tmp_path):
    import json
    from types import SimpleNamespace
    import mapdata
    db, _ = make_db(tmp_path)
    route = SimpleNamespace(cum=list(range(10)), pts=[[-120, 39 + i/100] for i in range(10)], meta={"states": ["CA"]})
    with sqlite3.connect(db) as c:
        c.row_factory = sqlite3.Row
        data = {"chain_controls": [{"mi": 5, "where": "Summit", "status": "R-2"}],
                "closures": [{"mi": 7, "type": "Full", "active_now": True}, {"mi": 1, "type": "Lane", "active_now": True}]}
        c.execute("INSERT INTO conditions(route,ts,data) VALUES ('test',100,?)", (json.dumps(data),))
        reports = mapdata.route_reports(c, "test", route, 110, 60, None)
        assert [r["status"] for r in reports] == ["R-2", "CLOSED"]
        assert reports[0]["line"] == route.pts[4:7] and reports[0]["source"] == "Caltrans"
        assert all(not r["line"] and r["stale"] for r in mapdata.route_reports(c, "test", route, 200, 60, None))

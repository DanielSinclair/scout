"""A route whose conditions collection froze must read as UNKNOWN on region pages and OG badges, never as
'No chain controls' (i80 sat three weeks on a Dec 6 snapshot while Donner was closed)."""
import os
import sqlite3
import sys
import time

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]


def _db(age_s):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE conditions (id INTEGER PRIMARY KEY, route TEXT, ts REAL, worst TEXT, data TEXT)")
    c.execute("INSERT INTO conditions (route, ts, worst, data) VALUES ('i80', ?, 'none', '{}')", (time.time() - age_s,))
    return c


def test_region_status_unknown_when_stale():
    import regions
    now = time.time()
    assert regions.route_status(_db(60), ["i80"], now)[0]["status"] == "none"
    st = regions.route_status(_db(regions.STALE_S + 3600), ["i80"], now)[0]["status"]
    assert st == "unknown" and "unknown" in regions._badge(st).lower()


def test_og_badge_unknown_when_stale():
    import og
    assert og.worst_status(_db(60), ["i80"]) == ("none", "i80")
    st, route = og.worst_status(_db(og.STALE_S + 3600), ["i80"])
    assert st == "unknown" and route and og.STATUS_TEXT[st].startswith("Status unknown")


def test_map_freshness_threshold_is_30_minutes():
    """The map's freshness line warns only when the newest official road snapshot is over 30 min old."""
    import mapdata as srv
    now = 1_800_000_000
    assert srv.MAP_STALE_S == 1800
    assert srv.official_freshness(now - 29 * 60, now)["stale"] is False
    assert srv.official_freshness(now - 30 * 60, now)["stale"] is False
    f = srv.official_freshness(now - 45 * 60, now)
    assert f["stale"] is True and f["age_s"] == 45 * 60 and f["ts"] == now - 45 * 60
    assert srv.official_freshness(None, now) == {"ts": None, "age_s": None, "stale": True, "stale_after_s": 1800}

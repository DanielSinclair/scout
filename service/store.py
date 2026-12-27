"""SQLite store for route-watch: camera catalog, watches, frames, conditions, weather, machine health.

One file (RW_DATA/route_watch.db, WAL mode) shared by the collector and the MCP server.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

DATA = os.environ.get("RW_DATA", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"))
DB = os.path.join(DATA, "route_watch.db")
FRAMES = os.path.join(DATA, "frames")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cameras (          -- every camera in every configured state (refreshed daily)
  id TEXT PRIMARY KEY, state TEXT, src TEXT, name TEXT, road TEXT, lon REAL, lat REAL, url TEXT,
  elevation_ft INTEGER, active INTEGER DEFAULT 1, first_seen REAL, last_seen REAL);
CREATE INDEX IF NOT EXISTS cam_geo ON cameras(lat, lon);
CREATE TABLE IF NOT EXISTS route_cameras (    -- cameras near each route, with route mile (cached per route geometry)
  route TEXT, geom TEXT, cam_id TEXT, mi REAL, off_mi REAL, PRIMARY KEY (route, cam_id));
CREATE TABLE IF NOT EXISTS watches (           -- what the collector polls
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT CHECK (kind IN ('route','camera')), target TEXT,
  from_mi REAL, to_mi REAL, max_off_mi REAL DEFAULT 0.5, every_mi REAL DEFAULT 0,
  interval_min REAL DEFAULT 10, sticky INTEGER DEFAULT 0, expires_at REAL, note TEXT, created REAL);
CREATE TABLE IF NOT EXISTS frames (            -- one row per poll of a camera
  id INTEGER PRIMARY KEY AUTOINCREMENT, cam_id TEXT, ts REAL, usable INTEGER, confidence TEXT, flags TEXT,
  path TEXT, bytes INTEGER, sig BLOB, frozen_runs INTEGER DEFAULT 0, surface TEXT, surface_conf REAL,
  classifier TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS frames_cam_ts ON frames(cam_id, ts);
CREATE TABLE IF NOT EXISTS conditions (        -- snapshot of official conditions for a watched route
  id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT, ts REAL, worst TEXT, n_r1 INTEGER, n_r2 INTEGER, n_r3 INTEGER,
  n_held INTEGER, n_alerts INTEGER, data TEXT);
CREATE INDEX IF NOT EXISTS cond_route_ts ON conditions(route, ts);
CREATE TABLE IF NOT EXISTS chain_controls (    -- flattened history, one row per checkpoint per snapshot
  cond_id INTEGER, route TEXT, ts REAL, mi REAL, road TEXT, location TEXT, dir TEXT, status TEXT, since TEXT);
CREATE INDEX IF NOT EXISTS cc_route_ts ON chain_controls(route, ts);
CREATE TABLE IF NOT EXISTS weather (           -- hourly forecast at sample points along watched routes
  route TEXT, ts REAL, mi REAL, lon REAL, lat REAL, elev_ft REAL, data TEXT, PRIMARY KEY (route, ts, mi));
CREATE TABLE IF NOT EXISTS machine (           -- health of the box this runs on
  ts REAL PRIMARY KEY, disk_used_pct REAL, disk_free_gb REAL, mem_used_pct REAL, swap_used_pct REAL, load1 REAL,
  db_mb REAL, frames_mb REAL, n_frames INTEGER, collector_lag_s REAL, errors_1h INTEGER);
CREATE TABLE IF NOT EXISTS events (            -- errors, pruning, warnings (for machine_health / debugging)
  ts REAL, level TEXT, source TEXT, msg TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS subscriptions (     -- cameras the user wants pushes for (always polled)
  cam_id TEXT PRIMARY KEY, interval_min REAL DEFAULT 10, note TEXT, created REAL);
CREATE TABLE IF NOT EXISTS cond_events (       -- condition changes: chain controls, camera surface, rain (MCP feed + pushes)
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, route TEXT, cam_id TEXT, mi REAL, old TEXT, new TEXT,
  severity INTEGER, msg TEXT);
CREATE INDEX IF NOT EXISTS cond_events_ts ON cond_events(ts);
CREATE TABLE IF NOT EXISTS places (            -- ZIP codes the user may drive through: forecasts + advisories kept fresh
  zip TEXT PRIMARY KEY, label TEXT, lat REAL, lon REAL, note TEXT, created REAL);
CREATE TABLE IF NOT EXISTS place_forecasts (   -- latest forecast per ZIP (overwritten hourly)
  zip TEXT PRIMARY KEY, ts REAL, tz TEXT, elev_ft REAL, hourly TEXT, daily TEXT, nws TEXT, alerts TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS client_log (        -- every client request and change (tool calls with full args/result preview, protocol requests)
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, client TEXT, kind TEXT, name TEXT, mutating INTEGER DEFAULT 0,
  args TEXT, ok INTEGER, duration_s REAL, error TEXT, result TEXT, result_chars INTEGER);
CREATE INDEX IF NOT EXISTS client_log_ts ON client_log(ts);
CREATE TABLE IF NOT EXISTS trips (             -- saved trip plans the collector re-runs; changes to the best plan are alerts
  name TEXT PRIMARY KEY, params TEXT, created REAL, last_run REAL, last_sig TEXT, last_summary TEXT, last_text TEXT,
  active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS requests (          -- feature / data-source requests filed by agents (or people) for the owner
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT CHECK (kind IN ('feature','data_source')), title TEXT,
  details TEXT, why TEXT, url TEXT, route TEXT, priority TEXT, client TEXT, status TEXT DEFAULT 'open', response TEXT);
CREATE TABLE IF NOT EXISTS changelog (         -- what changed and when (loaded from docs/CHANGELOG.json; resolves requests)
  id TEXT PRIMARY KEY, ts REAL, kind TEXT, title TEXT, details TEXT, resolves TEXT, ref TEXT);
CREATE INDEX IF NOT EXISTS changelog_ts ON changelog(ts);
CREATE TABLE IF NOT EXISTS plow_passes (       -- snowplow GPS breadcrumbs that were ON a watched route (UDOT/NDOT 511)
  route TEXT, vehicle TEXT, ts REAL, mi REAL, speed REAL, bearing REAL, lat REAL, lon REAL, src TEXT,
  PRIMARY KEY (route, vehicle, ts));
CREATE INDEX IF NOT EXISTS plow_route_ts ON plow_passes(route, ts);
CREATE TABLE IF NOT EXISTS sensor_history (    -- roadside weather-station readings near watched routes (pavement trends)
  route TEXT, station TEXT, ts REAL, mi REAL, air_f REAL, surface_f REAL, status TEXT, precip TEXT, gust_mph REAL, src TEXT,
  PRIMARY KEY (route, station, ts));
CREATE INDEX IF NOT EXISTS sensor_route_ts ON sensor_history(route, ts);
CREATE TABLE IF NOT EXISTS road_forecasts (    -- UDOT 3-h road-surface forecast segments, every issuance kept
  route TEXT, issued TEXT, start TEXT, end_ TEXT, from_mi REAL, to_mi REAL, roadway TEXT, forecast TEXT, rank INTEGER,
  fetched REAL, PRIMARY KEY (route, issued, start, from_mi));
CREATE TABLE IF NOT EXISTS chp_incidents (     -- CHP CAD incidents near watched CA routes (latest state per incident)
  route TEXT, center TEXT, no TEXT, first_seen REAL, last_seen REAL, time TEXT, type TEXT, location TEXT, loc_desc TEXT,
  area TEXT, lat REAL, lon REAL, mi REAL, flags TEXT, log TEXT, PRIMARY KEY (route, center, no));
"""

MIGRATIONS = [  # (table, column, type): added in place on existing databases
    ("requests", "resolved_ts", "REAL"),
    ("requests", "resolved_by", "TEXT"),
    ("requests", "updated_ts", "REAL"),
    ("route_cameras", "kind", "TEXT"),  # 'route' (on the route's highway) | 'nearby' (town street camera); NULL = route
]


def checkpoint(c) -> None:
    """Fold the WAL back into the database and truncate it. The collector's forecast writes grew it to 545 MB on the
    droplet, which made every server read seconds slow (region live: 8.7 s before, 0.4 s after). Never fatal."""
    try:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass


def connect() -> sqlite3.Connection:
    os.makedirs(FRAMES, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA journal_size_limit=67108864")  # truncate the WAL to 64 MB whenever a checkpoint resets it
    c.executescript(SCHEMA)
    for table, col, typ in MIGRATIONS:
        if col not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
            try:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:  # another process added it first
                pass
    return c


def event(c, level, source, msg):
    c.execute("INSERT INTO events VALUES (?,?,?,?)", (time.time(), level, source, str(msg)[:2000]))
    c.commit()


def kv_get(c, k, default=None):
    r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r["v"]) if r else default


def kv_set(c, k, v):
    c.execute("INSERT INTO kv VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))
    c.commit()


def rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def ensure_corridor_watches(c, routes: dict) -> int:
    """Every route with kind=corridor gets one standing, low-priority watch (conditions, advisories, weather/rain, a
    camera every 15 mi every 30 min). Idempotent; corridors removed or untracked lose their watch."""
    import time as _t
    corr = {k for k, m in routes.items() if m.get("kind") == "corridor" and m.get("track") is not False}  # track:false = configured, polled only on demand
    have = {r["target"]: r["id"] for r in c.execute("SELECT id, target FROM watches WHERE note LIKE 'corridor:%'")}
    for k in corr - set(have):
        c.execute("""INSERT INTO watches (kind, target, max_off_mi, every_mi, interval_min, sticky, expires_at, note, created)
                     VALUES ('route', ?, 0.5, 15, 30, 0, NULL, ?, ?)""", (k, f"corridor:{k} (tracked route)", _t.time()))
    for k in set(have) - corr:
        c.execute("DELETE FROM watches WHERE id=?", (have[k],))
    c.commit()
    return len(corr)


def drop_default_route_watches(c) -> int:
    """Migration (idempotent): Scout once had a default route with a hand-made sticky 'primary route' watch (i80 every
    15 min on production). There is no default route any more; polling is demand-driven or storm-set like every
    other route. Removes those sticky rows; returns how many went."""
    n = c.execute("DELETE FROM watches WHERE sticky=1 AND kind='route' AND lower(trim(note)) LIKE 'primary route%'").rowcount
    c.commit()
    return n


def drop_trip_watches(c) -> int:
    """Migration (idempotent): trip routes used to get a standing 'trip:<key>' watch (a camera every 10 mi every
    20 min). Polling is demand-driven now (service/demand.py: someone asked or viewed it, an explicit watch, or the
    route is in an active storm set), the same for every route, so those rows go. Returns how many were removed."""
    n = c.execute("DELETE FROM watches WHERE kind='route' AND note LIKE 'trip:%'").rowcount
    c.commit()
    return n

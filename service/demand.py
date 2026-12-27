"""Demand-driven polling: which routes the collector may poll, and how often.

Scout must never crawl an upstream just because a route, region or state is configured. A route is polled only if
  (a) it is in the STORM SET: listed in `routes` of a region with active=true in config/regions.json, or
  (b) it is DEMANDED: someone asked about it recently. Every public/admin tool call or page view for a route, region
      or pass calls demand.touch(kind, key) (server.py), which upserts a row in the shared sqlite table `demand`
      (route_watch.db, so server and collector share it). An explicit, unexpired watch made through MCP (watch_route,
      watch_camera, subscriptions) also counts as demand.
Demand keeps a route WARM for RW_DEMAND_TTL_H hours (default 3) at a slower interval (RW_DEMAND_SLOW_X, default 3x the
storm-set interval); then it goes COLD: no camera and no conditions polling. The first request for a cold route makes it
warm with no data younger than its interval, so the collector's demand watcher dispatches a one-off high-priority
fetch within seconds; the tool answers meanwhile from whatever is stored, with its age.

RW_POLL_ALL=1 restores the old behaviour (every standing corridor watch from config/routes.json is polled; trip
routes no longer have standing watches).

  touch(kind, key)        record demand; kind in route | region | pass | camera | zip; never raises
  storm_set()             set of route keys in active regions
  warm_routes(c)          {route: "storm" | "watch" | "demand" | "all"}
  interval_factor(why)    1 for storm/watch/all, RW_DEMAND_SLOW_X for demand
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGIONS_PATH = os.path.join(ROOT, "config", "regions.json")
ROUTES_PATH = os.path.join(ROOT, "config", "routes.json")
KINDS = ("route", "region", "pass", "camera", "zip")
SCHEMA = """CREATE TABLE IF NOT EXISTS demand (   -- who asked for what, for demand-driven polling (service/demand.py)
  kind TEXT NOT NULL, key TEXT NOT NULL, first_ts REAL, last_ts REAL, hits INTEGER DEFAULT 0,
  PRIMARY KEY (kind, key));
CREATE INDEX IF NOT EXISTS demand_last ON demand (last_ts);"""
AUTO_WATCH_NOTES = ("corridor:", "trip:")  # standing watches created from config/routes.json, not by a person


def ttl_s() -> float:
    return float(os.environ.get("RW_DEMAND_TTL_H", "3")) * 3600


def slow_x() -> float:
    return max(1.0, float(os.environ.get("RW_DEMAND_SLOW_X", "3")))


def poll_all() -> bool:
    return os.environ.get("RW_POLL_ALL", "") not in ("", "0", "false", "no")


def _json(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return {}


def load_regions() -> list[dict]:
    return _json(REGIONS_PATH).get("regions", [])


def route_keys() -> set[str]:
    return set((_json(ROUTES_PATH).get("routes") or {}).keys())


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


def ensure(c):
    c.executescript(SCHEMA)


def _connect():
    import store  # service/store.py (same directory)
    c = store.connect()
    ensure(c)
    return c


def touch(kind: str, key: str, c=None, now: float | None = None) -> dict | None:
    """Record one request for kind/key. Returns {"kind", "key", "was_cold": bool, "warm_until": ts} or None on error.
    Cheap (one upsert); safe to call on every tool call / page view. When the target was cold, also bumps
    kv 'demand:kick' so the collector dispatches a fetch within seconds."""
    if kind not in KINDS or not key:
        return None
    now = now if now is not None else time.time()
    key = str(key).strip()[:120]
    own = c is None
    try:
        c = c or _connect()
        ensure(c)
        r = c.execute("SELECT last_ts FROM demand WHERE kind=? AND key=?", (kind, key)).fetchone()
        last = (r[0] if r else None) or 0
        was_cold = now - last > ttl_s()
        c.execute("""INSERT INTO demand (kind, key, first_ts, last_ts, hits) VALUES (?,?,?,?,1)
                     ON CONFLICT(kind, key) DO UPDATE SET last_ts=excluded.last_ts, hits=hits+1""", (kind, key, now, now))
        if was_cold:
            c.execute("INSERT INTO kv VALUES ('demand:kick', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (json.dumps(now),))
        c.commit()
        return {"kind": kind, "key": key, "was_cold": was_cold, "warm_until": now + ttl_s()}
    except sqlite3.Error:
        return None
    finally:
        if own and c is not None:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass


def resolve(kind: str, key: str, regions: list[dict] | None = None, routes: set[str] | None = None) -> set[str]:
    """Route keys a demand row stands for: a route itself, every route of a region, or the route over a pass."""
    regions = load_regions() if regions is None else regions
    routes = route_keys() if routes is None else routes
    if kind == "route":
        return {key} & routes
    if kind == "region":
        for rg in regions:
            if rg.get("key") == key:
                return set(rg.get("routes") or []) & routes
        return set()
    if kind == "pass":
        if key in routes:
            return {key}
        s = _slug(key)
        for rg in regions:
            for p in rg.get("passes") or []:
                if _slug(p.get("name", "")) == s or _slug(p.get("name", "")).startswith(s) or p.get("slug") == key:
                    return {p["route"]} & routes if p.get("route") else set()
        return set()
    return set()


def storm_set(regions: list[dict] | None = None, routes: set[str] | None = None) -> set[str]:
    """Routes listed in regions with active=true (route keys not in config/routes.json are skipped)."""
    regions = load_regions() if regions is None else regions
    routes = route_keys() if routes is None else routes
    out = set()
    for rg in regions:
        if rg.get("active") is True:
            out |= set(rg.get("routes") or []) & routes
    return out


def demanded(c, now: float | None = None, regions=None, routes=None) -> dict[str, float]:
    """{route: last demand ts} for demand rows younger than the TTL."""
    now = now if now is not None else time.time()
    ensure(c)
    regions = load_regions() if regions is None else regions
    routes = route_keys() if routes is None else routes
    out: dict[str, float] = {}
    for kind, key, last in c.execute("SELECT kind, key, last_ts FROM demand WHERE last_ts > ?", (now - ttl_s(),)):
        for r in resolve(kind, key, regions, routes):
            out[r] = max(out.get(r, 0), last)
    return out


def explicit_watches(c, now: float | None = None, routes=None) -> set[str]:
    """Routes with an unexpired watch made through MCP (watch_route), not a standing one from config/routes.json."""
    now = now if now is not None else time.time()
    routes = route_keys() if routes is None else routes
    try:
        return {t for t, note in c.execute("SELECT target, note FROM watches WHERE kind='route' AND (expires_at IS NULL OR expires_at > ?)",
                                            (now,)) if not str(note or "").startswith(AUTO_WATCH_NOTES) and t in routes}
    except sqlite3.OperationalError:  # no watches table (tests with a bare DB)
        return set()


def warm_routes(c, now: float | None = None) -> dict[str, str]:
    """{route: why} for every route the collector may poll now: "storm" (active region), "watch" (explicit MCP
    watch), "demand" (asked for recently) or "all" (RW_POLL_ALL=1: every route with a standing watch, the pre-demand
    behaviour)."""
    regions, routes = load_regions(), route_keys()
    out = {r: "demand" for r in demanded(c, now, regions, routes)}
    out.update({r: "pinned" for r in pinned_routes(now, routes)})
    out.update({r: "watch" for r in explicit_watches(c, now, routes)})
    out.update({r: "storm" for r in storm_set(regions, routes)})
    if poll_all():
        try:
            for (t,) in c.execute("SELECT DISTINCT target FROM watches WHERE kind='route'"):
                out.setdefault(t, "all")
        except sqlite3.OperationalError:
            pass
    return out


def interval_factor(why: str | None) -> float:
    """Multiplier on the normal polling interval: demand-only routes poll slower; cold routes are never polled."""
    return slow_x() if why == "demand" else 1.0


def demanded_cameras(c, now: float | None = None) -> set[str]:
    now = now if now is not None else time.time()
    ensure(c)
    return {k for (k,) in c.execute("SELECT key FROM demand WHERE kind='camera' AND last_ts > ?", (now - ttl_s(),))}


def states_of(routes_cfg: dict, keys) -> set[str]:
    """States crossed by these routes (config/routes.json 'states')."""
    out = set()
    for k in keys:
        out |= set((routes_cfg.get(k) or {}).get("states") or [])
    return out


def summary(c, now: float | None = None) -> dict:
    """For machine_health / admin: storm set, warm-by-demand, recent demand rows."""
    now = now if now is not None else time.time()
    w = warm_routes(c, now)
    ensure(c)
    recent = [{"kind": k, "key": key, "hits": h, "age_min": round((now - last) / 60)}
              for k, key, h, last in c.execute("SELECT kind, key, hits, last_ts FROM demand ORDER BY last_ts DESC LIMIT 20")]
    return {"storm": sorted(r for r, y in w.items() if y == "storm"), "demand": sorted(r for r, y in w.items() if y == "demand"),
            "poll_all": poll_all(), "ttl_h": ttl_s() / 3600, "slow_x": slow_x(), "recent": recent}


def prune(c, now: float | None = None, keep_days: float = 30) -> int:
    now = now if now is not None else time.time()
    ensure(c)
    n = c.execute("DELETE FROM demand WHERE last_ts < ?", (now - keep_days * 86400,)).rowcount
    c.commit()
    return n


# ---------------------------------------------------------------- pinned demand (config/pinned_demand.json)

PINNED_PATH = os.path.join(ROOT, "config", "pinned_demand.json")
_PIN_CACHE: dict = {"t": 0.0, "path": None, "pins": []}


def pinned_path() -> str:
    """$RW_DATA/pinned_demand.json overrides the repo copy (edit on the droplet without a deploy)."""
    d = os.environ.get("RW_DATA")
    if d and os.path.exists(os.path.join(d, "pinned_demand.json")):
        return os.path.join(d, "pinned_demand.json")
    return PINNED_PATH


def _expiry(v) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0  # unparseable expiry = expired (never pin forever by accident)


def pins(now: float | None = None) -> list[dict]:
    """Unexpired pins. The file is re-read at most once a minute."""
    now = now if now is not None else time.time()
    path = pinned_path()
    if path != _PIN_CACHE["path"] or time.time() - _PIN_CACHE["t"] > 60:
        _PIN_CACHE.update(t=time.time(), path=path, pins=list(_json(path).get("pins") or []))
    return [p for p in _PIN_CACHE["pins"] if isinstance(p, dict) and _expiry(p.get("expires")) > now]


def pinned_routes(now: float | None = None, routes: set[str] | None = None) -> set[str]:
    routes = route_keys() if routes is None else routes
    return {r for p in pins(now) for r in (p.get("routes") or [])} & routes


def pinned_cameras(c, now: float | None = None) -> dict[str, float]:
    """{cam_id: every_min} for active cameras inside a pin's bbox or in its 'cameras' list."""
    out: dict[str, float] = {}
    for p in pins(now):
        every = float(p.get("every_min") or 10)
        ids = set(p.get("cameras") or [])
        bb = p.get("bbox")
        if isinstance(bb, list) and len(bb) == 4:
            ids |= {r[0] for r in c.execute("SELECT id FROM cameras WHERE active=1 AND lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?",
                                            (bb[0], bb[2], bb[1], bb[3]))}
        for cid in ids:
            out[cid] = min(every, out.get(cid, every))
    return out


def camera_routes(c, now: float | None = None) -> dict[str, str]:
    """{route: why} whose cameras may be fetched: only routes someone asked about ("demand") or explicitly watches
    ("watch"). Active storm regions and pins do NOT pull whole routes' cameras (pins name cameras by area instead);
    RW_CAM_STORM=1 restores storm-set camera polling, RW_POLL_ALL=1 the old poll-everything behaviour."""
    regions, routes = load_regions(), route_keys()
    out = {r: "demand" for r in demanded(c, now, regions, routes)}
    out.update({r: "watch" for r in explicit_watches(c, now, routes)})
    if os.environ.get("RW_CAM_STORM", "") not in ("", "0", "false", "no"):
        for r in storm_set(regions, routes):
            out.setdefault(r, "storm")
    if poll_all():
        try:
            for (t,) in c.execute("SELECT DISTINCT target FROM watches WHERE kind='route'"):
                out.setdefault(t, "all")
        except sqlite3.OperationalError:
            pass
    return out

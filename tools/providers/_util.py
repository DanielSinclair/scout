"""Small helpers shared by the provider adapters (HTTP goes through lib.get: shared cache, per-host throttle, back-off)."""
from __future__ import annotations

import datetime as _dt
import html
import json
import math
import os
import re
import time

import lib

CAMERAS_TTL = 3600     # camera lists change rarely
EVENTS_TTL = 300       # conditions, chain laws, incidents: a few minutes, like the Iteris/Caltrans feeds


def fetch(url: str, ttl: int, raw: bool = False):
    """lib.get with an explicit TTL (new hosts have no rule in lib.TTL_RULES, which would mean 'never cache')."""
    return lib.get(url, ttl=ttl, raw=raw)


class RateLimited(RuntimeError):
    """A provider's own call budget (config 'limits') is spent: callers report it like a feed outage, never as 'clear'."""


def _fresh(url: str, ttl: int) -> bool:
    p = lib._cache_path(url)
    return bool(ttl) and os.path.exists(p) and time.time() - os.path.getmtime(p) < ttl


def reserve(name: str, limits: dict | None, now: float | None = None) -> dict:
    """Count one upstream request for provider `name` against its config limits {calls_per_min, daily_cap}. Shared by
    every process through a locked file (.cache/limits/<name>.json). Raises RateLimited, without counting, when the
    minute window or the UTC day is spent. Returns the updated counters."""
    import fcntl
    limits = limits or {}
    t = now or time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(t))
    d = os.path.join(lib.CACHE, "limits")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".json"), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            st = json.loads(f.read() or "{}")
        except ValueError:
            st = {}
        if st.get("day") != day:
            st = {"day": day, "n": 0, "refused": 0, "recent": []}
        st["recent"] = [x for x in st.get("recent", []) if t - x < 60]
        per_min, cap = limits.get("calls_per_min"), limits.get("daily_cap")
        why = (f"{name}: {len(st['recent'])}/{per_min} calls in the last minute" if per_min and len(st["recent"]) >= per_min else
               f"{name}: daily cap {cap} reached" if cap and st["n"] >= cap else None)
        if why:
            st["refused"] = st.get("refused", 0) + 1
        else:
            st["recent"].append(round(t, 2))
            st["n"] += 1
        f.seek(0)
        f.truncate()
        f.write(json.dumps(st))
    if why:
        raise RateLimited(why + " (own limit; serving nothing new until the window frees)")
    return st


def fetch_limited(pv: dict, name: str, url: str, ttl: int, raw: bool = False):
    """fetch() that spends one unit of the provider's 'limits' budget only when the request will really go upstream
    (a fresh cache hit is free)."""
    if pv.get("limits") and not _fresh(url, ttl):
        reserve(name, pv["limits"])
    return fetch(url, ttl, raw=raw)


def fetch_text(url: str, ttl: int) -> str:
    return fetch(url, ttl, raw=True).decode("utf-8-sig", "replace")


def fetch_json_js(url: str, ttl: int):
    """JSON served as a .js file (TripCheck map data): may carry a BOM or a leading 'var x =' assignment."""
    t = fetch_text(url, ttl)
    i = min([k for k in (t.find("{"), t.find("[")) if k >= 0] or [0])
    return json.loads(t[i:].rstrip().rstrip(";"))


def key(pv: dict) -> str | None:
    """The provider's API key from its env var (pv['key_env']), or None."""
    env = pv.get("key_env")
    return (os.environ.get(env) or None) if env else None


def merc2ll(x: float, y: float) -> tuple[float, float]:
    """Web Mercator (EPSG:3857) metres to (lon, lat)."""
    lon = x / 6378137.0 * 180 / math.pi
    lat = (2 * math.atan(math.exp(y / 6378137.0)) - math.pi / 2) * 180 / math.pi
    return round(lon, 6), round(lat, 6)


def strip_html(s) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>", " ", str(s or ""))
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def points(geom: dict) -> list[tuple[float, float]]:
    """Every (lon, lat) vertex of a GeoJSON geometry (Point, LineString, Multi*, Polygon)."""
    if not geom:
        return []
    c = geom.get("coordinates")

    def walk(x):
        if isinstance(x, (list, tuple)) and len(x) >= 2 and not isinstance(x[0], (list, tuple)):
            try:
                return [(float(x[0]), float(x[1]))]
            except (TypeError, ValueError):
                return []
        return [p for y in (x or []) for p in walk(y)]
    return walk(c)


def locate_any(route, pts, max_off: float, max_pts: int = 25):
    """(off_mi, route_mi) of the nearest of up to max_pts evenly spaced vertices, or None when none is within max_off."""
    if not pts:
        return None
    step = max(1, len(pts) // max_pts)
    best = None
    for p in list(pts[::step]) + [pts[-1]]:
        off, mi = route.locate(p)
        if best is None or off < best[0]:
            best = (off, mi)
    return best if best and best[0] <= max_off else None


def since(ts) -> str:
    """'YYYY-MM-DD HH:MM' (local time, like the Caltrans rows) from epoch seconds/ms or an ISO string; '' if unknown."""
    try:
        if isinstance(ts, (int, float)):
            t = _dt.datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts)
        else:
            m = re.search(r"/Date\((\d+)", str(ts))
            t = _dt.datetime.fromtimestamp(int(m.group(1)) / 1000) if m else \
                _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
        return t.strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def camera(state: str, cid, name: str, road: str, lon, lat, url: str, elevation_ft=None, active: bool = True) -> dict | None:
    """A catalog camera record (same shape service/catalog.py stores), or None when it can't be placed or shown."""
    try:
        lon, lat = float(lon), float(lat)
    except (TypeError, ValueError):
        return None
    if not url or not (-180 <= lon <= 180 and -90 <= lat <= 90) or (lon == 0 and lat == 0):
        return None
    return {"id": f"{state}-{cid}", "state": state, "src": state, "name": name or f"camera {cid}", "road": road or "",
            "lon": lon, "lat": lat, "url": url, "elevation_ft": int(elevation_ft) if elevation_ft else None, "_active": active}


def condition_row(road, segment, condition, weather="", restriction="", also="", updated="", stale=None) -> dict:
    """A road-condition row in the shape conditions.ibi_conditions returns. Normal surfaces ('Dry', 'Bare') are kept in
    'surface' and blanked in 'condition', so the report (non-normal rows only) does not list every dry segment."""
    surf = strip_html(condition)
    normal = surf.lower().rstrip(".") in NORMAL_SURFACES
    rest = strip_html(restriction)
    return {"road": road or "", "segment": strip_html(segment), "condition": "" if normal else surf, "surface": surf,
            "weather": strip_html(weather), "restriction": "" if rest.lower() in ("none", "no restrictions", "<no restriction>") else rest,
            "also": strip_html(also), "updated": updated or "", "stale": stale}


NORMAL_SURFACES = {"", "dry", "bare and dry", "bare dry", "bare pavement", "normal", "no report", "none", "good", "clear",
                   "seasonal", "dry pavement"}


def _chain_status(text: str) -> str:
    """Map a DOT's chain / traction / closure wording to the Caltrans codes the rest of route-watch understands
    (R-0 none, R-1 chains or snow tires, R-2 chains unless AWD/4WD + snow tires, R-3 chains on all, HT held or closed,
    MIN truck-only). Conservative: an unrecognised 'chains required' is R-3."""
    t = re.sub(r"\s+", " ", strip_html(text).lower())
    if not t or t in ("none", "no restrictions", "<no restriction>"):
        return "R-0"
    if re.search(r"\b(pass|road|highway|roadway|both directions|all lanes)? ?(is |are )?closed\b|\bclosure\b|\bheld\b|\bholding\b", t) \
            and not re.search(r"\b(ramp|rest area|lane closed|lanes? closed|shoulder)\b", t) and "advised" not in t:
        return "HT"
    truck_only = re.search(r"(over 10,?000|gvw|commercial|trucks?\b|single drive axle|towing|oversize)", t) and \
        not re.search(r"(passenger|all vehicles|under 10,?000)", t)
    if "chain law" in t:
        return "MIN" if truck_only else "R-3"
    if "traction law" in t or re.search(r"traction (tires|devices) required", t):
        return "MIN" if truck_only else "R-1"
    if "chain" in t and "required" in t:
        if truck_only:
            return "MIN"
        if "except" in t and re.search(r"(all[- ]wheel|4[- ]?wd|four[- ]wheel|awd|4x4)", t):
            return "R-2"
        if re.search(r"traction tires (are )?allowed|or traction tires|snow tires", t):
            return "R-1"
        return "R-3"
    return "R-0"


_RANK = {"R-0": 0, "MIN": 1, "R-1": 2, "R-2": 3, "R-3": 4, "HT": 5}


def chain_status(text: str) -> str:
    """Worst of the whole text and each sentence/comma clause that names its own traction rule, so 'Traction Tires
    Required, Chains required on Vehicles over 10,000 GVW' is R-1 for cars, not truck-only."""
    whole = _chain_status(text)
    clauses = [c for c in re.split(r"[.,;]\s+", strip_html(text)) if re.search(r"(?i)traction (tires|devices) required|traction law", c)]
    return max([whole] + [_chain_status(c) for c in clauses], key=_RANK.get)


def chain_row(route_mi, road, where, direction, status, desc, ts, src, elev_ft=None) -> dict:
    """A chain-control row in the shape conditions.chain_controls returns, tagged with its source state."""
    return {"mi": round(route_mi) if route_mi is not None else None, "route": road or "", "where": where or "",
            "dir": direction or "", "elev_ft": elev_ft, "status": status, "desc": strip_html(desc)[:300], "since": since(ts), "src": src}


def feed_down(src: str, label: str, what: str, err: Exception, critical: bool = True) -> dict:
    return {"mi": None, "route": label, "where": f"{what}: {type(err).__name__}: {str(err)[:80]}", "dir": "", "elev_ft": None,
            "status": "FEED_DOWN" if critical else "FEED_DOWN_NONCRITICAL", "desc": "", "since": "", "src": src}

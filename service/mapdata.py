"""Public map presentation data. Positions follow the same route mileage as the official reports."""
import bisect
import json
import math
import re
from functools import lru_cache

from campage import pub_key
from camnames import clean_name


def map_regions(regions):
    return [{**{k: r.get(k) for k in ("name", "bbox", "active", "alert")}, "key": pub_key(r["key"])}
            for r in regions if r.get("bbox")]


def route_reports(c, key, route, now, stale_seconds, highway_closures):
    row = c.execute("SELECT ts,data FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
    if not row:
        return []
    data = json.loads(row["data"])
    out = []
    checkpoints = data.get("chain_controls", [])
    items = checkpoints + data.get("closures", [])
    # Match highway bulletins to known checkpoints, and let the same newest-record
    # rule as pass_status decide whether an RC is still in force.
    highways = sorted({str(x["route"]) for x in checkpoints if x.get("route")})
    for highway in highways:
        for closure in highway_closures({"chain_controls": checkpoints, "caltrans_items": data.get("caltrans_items")}, highway):
            items.append({**closure, "status": "CLOSED", "route": highway, "where": closure["place"]})
    for item in items:
        mi = item.get("mi")
        if not isinstance(mi, (float, int)) or not math.isfinite(mi):
            continue
        state = item.get("status")
        if item.get("active_now") and (not item.get("end") or item["end"] > now):
            if str(item.get("type", "")).lower().startswith("full") or (
                    item.get("lanes") and str(item["lanes"]) == str(item.get("of_lanes"))):
                state = "CLOSED"
        if state not in ("CLOSED", "HT", "R-3", "R-2", "R-1", "R-0"):
            continue
        # A checkpoint is a point, not authority for the whole highway. Highlight a short
        # piece of the actual road around it unless the source supplied an end mile.
        end = item.get("to_mi")
        lo, hi = sorted((mi, end)) if isinstance(end, (int, float)) and end != mi else (mi - 1, mi + 1)
        i = min(len(route.pts) - 1, bisect.bisect_left(route.cum, mi))
        a = max(0, bisect.bisect_right(route.cum, lo) - 1)
        b = min(len(route.pts), bisect.bisect_left(route.cum, hi) + 1)
        stale = now - row["ts"] > stale_seconds
        line = route.pts[a:b] if state != "R-0" and not stale else []
        source = item.get("source") or ("Caltrans" if "CA" in route.meta.get("states", []) else "State DOT")
        if source == "chain-control checkpoint" and "CA" in route.meta.get("states", []):
            source = "Caltrans checkpoint"
        out.append(dict(status=state, ts=row["ts"], expires=row["ts"] + stale_seconds, stale=stale, source=source, point=route.pts[i], line=line,
                        where=" ".join(str(item.get(k) or "") for k in ("route", "where", "dir")).strip()))
    return out


@lru_cache(maxsize=512)
def geocode(q):
    from superchargers import geocode as lookup  # Open-Meteo via lib.get, shared budget and disk cache
    try:
        lon, lat, name = lookup(q)
    except ValueError:
        return []
    return [dict(name=name, lat=lat, lon=lon, source="Open-Meteo")]


def search(c, q, routes, passes, regions):
    def norm(s):
        return re.sub("[^a-z0-9]", "", s.casefold())

    needle = norm(q)
    if len(needle) < 2:
        return []
    hits = []
    for k, route in routes.items():
        if needle == norm(k) or needle in norm(route["name"]):
            hits.append(dict(name=route["name"], route=pub_key(k)))
    places = [dict(name=p["name"], lat=p["ll"][0], lon=p["ll"][1], aliases=p.get("aliases", []))
              for p in passes.values() if p.get("ll")]
    places.extend(p for r in regions for p in r.get("passes", []))
    found = set()
    for p in places:
        if any(needle in norm(n) for n in [p["name"], *p.get("aliases", [])]):
            ll = (p["lat"], p["lon"])
            if ll not in found:
                found.add(ll)
                hits.append(dict(name=p["name"], lat=ll[0], lon=ll[1]))
    cams = c.execute("""SELECT name,lat,lon FROM cameras WHERE active=1 AND name LIKE ?
                        AND lat IS NOT NULL AND lon IS NOT NULL ORDER BY length(name),name LIMIT 5""", (f"%{q}%",))
    hits.extend({**dict(row), "name": clean_name(row["name"])} for row in cams)
    # A named pass should open at the pass, even when an entire route mentions it.
    hits.sort(key=lambda hit: (needle not in (norm(hit.get("route", "")), norm(hit["name"])),
                               not norm(hit["name"]).startswith(needle)))
    return hits[:8] or (geocode(q) if len(needle) >= 3 else [])


MAP_STALE_S = 30 * 60  # the map warns only when the newest official road snapshot is older than this


def official_freshness(newest_ts: float | None, now: float) -> dict:
    """Freshness of the official road data behind the map (/api/state "official"): {ts, age_s, stale, stale_after_s}.
    Missing data counts as stale. The map shows "Live · updated 9:04 PM", or "Road data is 45 min old" when stale."""
    if not newest_ts:
        return {"ts": None, "age_s": None, "stale": True, "stale_after_s": MAP_STALE_S}
    age = max(0, round(now - newest_ts))
    return {"ts": round(newest_ts), "age_s": age, "stale": age > MAP_STALE_S, "stale_after_s": MAP_STALE_S}

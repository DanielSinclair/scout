# /// script
# requires-python = ">=3.11"
# ///
"""Gas stations along a route or near a place, with whether each is open now.

  uv run tools/fuel.py --route i80                  # every station within 1 mi of the route, by route mile, with gaps
  uv run tools/fuel.py --near "Truckee, CA" --radius 10
  uv run tools/fuel.py --route i80 --json

Data: OpenStreetMap (amenity=fuel) through the Overpass API, © OpenStreetMap contributors, ODbL. Fetched once per
route a week and cached, never per request. "Open now" comes from each station's opening_hours tag, in the
station's own timezone. Stations without hours are "hours unknown", never assumed open. Live fuel availability is
not published anywhere: drivers' reports (report_station) cover that, and the server adds them.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.parse
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
from superchargers import geocode  # noqa: E402

ATTRIBUTION = "Gas stations: © OpenStreetMap contributors (ODbL), via Overpass."
OVERPASS = "https://overpass-api.de/api/interpreter"
ROUTE_TTL = 7 * 86400
NEAR_TTL = 86400
CHUNK = 60  # route points per Overpass request (keeps the URL short and each query light)
GAS_FUELS = ("octane", "diesel", "e10", "e15", "e85", "gasoline", "petrol", "biodiesel", "hgv_diesel", "HGV_diesel", "GTL_diesel")
DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]


def _query(body: str, ttl: int) -> list:
    q = f"[out:json][timeout:60];({body});out center tags;"
    d = lib.get(OVERPASS + "?data=" + urllib.parse.quote(q), timeout=90, ttl=ttl)
    return d.get("elements", []) if isinstance(d, dict) else []


def station(e: dict) -> dict | None:
    t = e.get("tags") or {}
    lat, lon = e.get("lat") or (e.get("center") or {}).get("lat"), e.get("lon") or (e.get("center") or {}).get("lon")
    if lat is None or lon is None or t.get("disused:amenity") or t.get("abandoned"):
        return None
    name = t.get("name") or t.get("brand") or "Gas station"
    brand = t.get("brand") if t.get("brand") and t.get("brand") != name else ""
    addr = " ".join(x for x in (t.get("addr:housenumber"), t.get("addr:street")) if x)
    town = t.get("addr:city") or ""
    fuels = [k[5:] for k, v in t.items() if k.startswith("fuel:") and v == "yes"]
    if fuels and not any(f.startswith(GAS_FUELS) for f in fuels):
        return None  # hydrogen-, CNG-, LPG- or charging-only sites are not gas stations
    return {"id": f"osm:{e['type'][0]}{e['id']}", "name": name, "brand": brand, "lat": lat, "lon": lon,
            "address": ", ".join(x for x in (addr, town) if x), "hours": t.get("opening_hours", ""),
            "diesel": "diesel" in fuels or None, "fuels": sorted(fuels)}


def _day_set(spec: str) -> set[int] | None:
    out = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            if a not in DAYS or b not in DAYS:
                return None
            i, j = DAYS.index(a), DAYS.index(b)
            out |= set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))
        elif part in DAYS:
            out.add(DAYS.index(part))
        else:
            return None
    return out


def _mins(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def open_state(hours: str, when: dt.datetime) -> tuple[str, str]:
    """('open' | 'closed' | 'unknown', detail) for a common-form opening_hours value at a local time. Handles 24/7,
    'Mo-Fr 06:00-22:00; Sa,Su 07:00-21:00', times past midnight and 'off'. Anything else: 'unknown'."""
    h = (hours or "").strip()
    if not h:
        return "unknown", "hours unknown"
    if h == "24/7":
        return "open", "open 24 hours"
    now_d, now_m = when.weekday(), when.hour * 60 + when.minute
    rules = []
    for rule in h.split(";"):
        rule = rule.strip()
        if not rule:
            continue
        m = re.match(r"^((?:[A-Z][a-z](?:-[A-Z][a-z])?,?\s*)+)?\s*(off|closed|(?:\d{1,2}:\d{2}-\d{1,2}:\d{2},?\s*)+)$", rule)
        if not m:
            return "unknown", f"hours: {h}"
        days = _day_set(m.group(1).replace(" ", "")) if m.group(1) else set(range(7))
        if days is None:
            return "unknown", f"hours: {h}"
        spans = [] if m.group(2) in ("off", "closed") else [tuple(map(_mins, s.split("-"))) for s in re.findall(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", m.group(2))]
        rules.append((days, spans))  # later rules override earlier ones for the same day (opening_hours semantics)

    def spans_for(d):
        out = None
        for days, spans in rules:
            if d in days:
                out = spans
        return out or []

    for a, b in spans_for(now_d):
        end = b if b > a else b + 1440
        if a <= now_m < end:
            return "open", "open 24 hours" if (a, b) in ((0, 1440), (0, 0)) else f"open until {b // 60 % 24:02d}:{b % 60:02d}"
    for a, b in spans_for((now_d - 1) % 7):  # yesterday's span running past midnight
        if b <= a and now_m < b:
            return "open", f"open until {b // 60:02d}:{b % 60:02d}"
    later = sorted(a for a, _ in spans_for(now_d) if a > now_m)
    return "closed", f"closed, opens {later[0] // 60:02d}:{later[0] % 60:02d}" if later else "closed now"


def annotate(s: dict, now: float) -> dict:
    tz = ZoneInfo(lib.tz_name(s["lon"], s["lat"]))
    state, detail = open_state(s["hours"], dt.datetime.fromtimestamp(now, tz))
    return {**s, "open": state, "open_detail": detail}


def along(route_key: str, max_off: float, now: float):
    r = lib.Route(route_key)
    pts = r.pts[:: max(1, len(r.pts) // 600)] + [r.pts[-1]]  # ~600 points: plenty for a 1-mile corridor search
    radius_m = int(max_off * 1609)
    seen, hits = set(), []
    for i in range(0, len(pts) - 1, CHUNK):
        line = ",".join(f"{la:.4f},{lo:.4f}" for lo, la in pts[i:i + CHUNK + 1])
        for e in _query(f'nwr["amenity"="fuel"](around:{radius_m},{line});', ROUTE_TTL):
            s = station(e)
            if not s or s["id"] in seen:
                continue
            seen.add(s["id"])
            off, mi = r.locate((s["lon"], s["lat"]), stride=3)
            if off <= max_off:
                hits.append({**annotate(s, now), "mi": round(mi, 1), "off_mi": round(off, 1)})
    hits.sort(key=lambda h: h["mi"])
    for a, b in zip(hits, hits[1:] + [None]):
        a["gap_to_next"] = round((b["mi"] if b else r.miles) - a["mi"], 1)
    return r, hits


def near(q: str, radius: float, limit: int, now: float):
    lo, la, label = geocode(q)
    radius = min(radius, 30)
    out = []
    for e in _query(f'nwr["amenity"="fuel"](around:{int(radius * 1609)},{la:.3f},{lo:.3f});', NEAR_TTL):
        s = station(e)
        if s:
            out.append({**annotate(s, now), "dist_mi": round(lib.hav((lo, la), (s["lon"], s["lat"])), 1)})
    return label, sorted(out, key=lambda h: h["dist_mi"])[:limit]


def lookup(sid: str) -> dict | None:
    """One station by id ('osm:n123', 'osm:w45'), for reports: name and location come from OpenStreetMap, never
    from the reporter."""
    m = re.match(r"^osm:([nwr])(\d{1,12})$", sid or "")
    if not m:
        return None
    kind = {"n": "node", "w": "way", "r": "relation"}[m.group(1)]
    for e in _query(f"{kind}({m.group(2)});", ROUTE_TTL):
        if (e.get("tags") or {}).get("amenity") == "fuel":
            return station(e)
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--route", choices=lib.load_routes())
    g.add_argument("--near", help='town ("Truckee, CA") or "lat,lon"')
    g.add_argument("--lookup", help="one station id, e.g. osm:n123")
    ap.add_argument("--max-off", type=float, default=1.0)
    ap.add_argument("--radius", type=float, default=10)
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--now", type=float)
    a = ap.parse_args()
    import time
    now = a.now or time.time()
    try:
        if a.lookup:
            print(json.dumps(lookup(a.lookup)))
        elif a.route:
            r, hits = along(a.route, min(a.max_off, 5), now)
            print(json.dumps({"attribution": ATTRIBUTION, "route": a.route, "name": r.meta["name"], "miles": r.miles,
                              "max_off_mi": a.max_off, "stations": hits}))
        else:
            label, hits = near(a.near, a.radius, a.limit, now)
            print(json.dumps({"attribution": ATTRIBUTION, "near": label, "radius_mi": a.radius, "stations": hits}))
    except (ValueError, RuntimeError, OSError) as e:
        print(json.dumps({"error": str(e)}))


if __name__ == "__main__":
    main()

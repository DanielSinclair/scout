# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Free, keyless hazard layers along a route:
  - road sensors: UDOT + NDOT 511 roadside weather stations (air/surface temp, surface status, gusts) + Caltrans RWIS
  - WSSI: NOAA/WPC Winter Storm Severity Index, impact-based, days 1-3 (Limited/Minor/Moderate/Major/Extreme)
  - avalanche: avalanche.org danger ratings (Sierra, Utah, Eastside...) where the route crosses a forecast zone

  uv run tools/hazards.py i80            # all three
  uv run tools/hazards.py i80 --only sensors
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

WSSI = "https://mapservices.weather.noaa.gov/vector/rest/services/outlooks/wpc_wssi/MapServer"
WSSI_DAYS = {1: 1, 2: 2, 3: 3}  # day -> Overall_Impact_Day_N layer id
WSSI_RANK = {"limited": 1, "minor": 2, "moderate": 3, "major": 4, "extreme": 5}
AVY = "https://api.avalanche.org/v2/public/products/map-layer"
AVY_NAME = {1: "Low", 2: "Moderate", 3: "Considerable", 4: "High", 5: "Extreme"}
BAD_SURFACE = ("ice", "snow", "frost", "slush", "freez")


# ---------- geometry ----------
def in_ring(x, y, ring):
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def in_rings(x, y, rings):
    """Even-odd over all rings (outer + holes), as Esri and GeoJSON polygons both allow."""
    return sum(in_ring(x, y, r) for r in rings) % 2 == 1


def geojson_rings(g):
    if g["type"] == "Polygon":
        return g["coordinates"]
    if g["type"] == "MultiPolygon":
        return [r for poly in g["coordinates"] for r in poly]
    return []


def bbox(route, pad=0.3):
    xs, ys = [p[0] for p in route.pts], [p[1] for p in route.pts]
    return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad


def spans(hits, step):
    """[(mi, value)] sorted by mi -> [(from_mi, to_mi, value)] merging neighbours with the same value."""
    out = []
    for mi, v in hits:
        if out and out[-1][2] == v and mi - out[-1][1] <= step * 1.5:
            out[-1][1] = mi
        else:
            out.append([mi, mi, v])
    return [tuple(x) for x in out]


# ---------- WSSI ----------
def wssi(route, every_mi=10):
    """{day: {"start","end","spans":[(from,to,impact)], "max": impact|None}} for days 1-3."""
    x0, y0, x1, y1 = bbox(route)
    pts = route.sample(every_mi)
    out = {}
    for day, layer in WSSI_DAYS.items():
        d = lib.get(f"{WSSI}/{layer}/query?where=1%3D1&geometry={x0},{y0},{x1},{y1}&geometryType=esriGeometryEnvelope"
                    f"&inSR=4326&outSR=4326&spatialRel=esriSpatialRelIntersects&outFields=impact,start_time,end_time,valid_time"
                    f"&returnGeometry=true&maxAllowableOffset=0.01&f=json", timeout=40, ttl=1800)
        feats = d.get("features", [])
        hits = []
        for mi, p in pts:
            best = None
            for f in feats:
                imp = (f["attributes"].get("impact") or "").strip()
                if WSSI_RANK.get(imp.lower(), 0) > WSSI_RANK.get((best or "").lower(), 0) and in_rings(p[0], p[1], f["geometry"].get("rings", [])):
                    best = imp
            if best:
                hits.append((round(mi), best))
        a = feats[0]["attributes"] if feats else {}
        mx = max((h[1] for h in hits), key=lambda v: WSSI_RANK.get(v.lower(), 0), default=None)
        out[day] = {"start": a.get("start_time"), "end": a.get("end_time"), "valid": a.get("valid_time"), "spans": spans(hits, every_mi), "max": mx}
    return out


WSSIP = "https://mapservices.weather.noaa.gov/vector/rest/services/outlooks/wpc_wssi_p/MapServer"
WSSIP_LAYERS = {"minor": 1, "moderate": 2, "major": 3, "extreme": 4}  # Overall winter-storm impact, P(>= level)


def wssi_prob(route, every_mi=10):
    """NOAA WPC probabilistic WSSI (WSSI-P): P(impact >= level) for 24-h windows stepped every 6 h out to ~7 days.
    -> [{"start","end","init","level","spans":[(from_mi,to_mi,prob)]}] (only windows/levels that touch the route)."""
    x0, y0, x1, y1 = bbox(route)
    pts = route.sample(every_mi)
    out = []
    for level, layer in WSSIP_LAYERS.items():
        d = lib.get(f"{WSSIP}/{layer}/query?where=1%3D1&geometry={x0},{y0},{x1},{y1}&geometryType=esriGeometryEnvelope"
                    f"&inSR=4326&outSR=4326&spatialRel=esriSpatialRelIntersects&outFields=prob,inittime,validstartdatetime,validenddatetime"
                    f"&returnGeometry=true&maxAllowableOffset=0.02&f=json", timeout=60, ttl=3600)
        win = {}
        for f in d.get("features", []):
            a = f["attributes"]
            win.setdefault((a["validstartdatetime"], a["validenddatetime"], a.get("inittime")), []).append(f)
        for (vs, ve, init), feats in sorted(win.items()):
            hits = []
            for mi, p in pts:
                pr = max((f["attributes"]["prob"] or 0 for f in feats if in_rings(p[0], p[1], f["geometry"].get("rings", []))), default=0)
                if pr:
                    hits.append((round(mi), int(pr)))
            if hits:
                out.append({"start": dt.datetime.fromtimestamp(vs / 1000, dt.timezone.utc), "end": dt.datetime.fromtimestamp(ve / 1000, dt.timezone.utc),
                            "init": init, "level": level, "spans": spans(hits, every_mi)})
    return out


def wssip_at(rows, mi, eta):
    """{level: prob} at route mile mi for the 24-h window centred nearest the ETA."""
    cands = [r for r in rows if r["start"] <= eta < r["end"]]
    out = {}
    for r in cands:
        mid = r["start"] + (r["end"] - r["start"]) / 2
        for a, b, pr in r["spans"]:
            if a - 5 <= mi <= b + 5:
                k = r["level"]
                if k not in out or abs(mid - eta) < out[k][1]:
                    out[k] = (pr, abs(mid - eta))
    return {k: v[0] for k, v in out.items()}


def wssi_ranges_utc(w):
    """[(start_utc, end_utc, [(from_mi,to_mi,impact)])] for scoring ETAs. Falls back to calendar days from today."""
    out, today = [], dt.datetime.now(dt.timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    for day, v in sorted(w.items()):
        s = _t(v.get("start")) or today + dt.timedelta(days=day - 1) - dt.timedelta(hours=12)
        e = _t(v.get("end")) or s + dt.timedelta(hours=24)
        out.append((s, e, v["spans"]))
    return out


def _t(x):
    if not x:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y%m%d%H", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(str(x)[:19], fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    try:
        return dt.datetime.fromisoformat(str(x)).astimezone(dt.timezone.utc)
    except ValueError:
        return None


# ---------- avalanche ----------
def avalanche(route, every_mi=10):
    """[(from_mi, to_mi, zone dict)] where the route crosses an avalanche-forecast zone with a rating."""
    d = lib.get(AVY, timeout=40, ttl=1800)
    x0, y0, x1, y1 = bbox(route)
    zones = []
    for f in d.get("features", []):
        rings = geojson_rings(f.get("geometry") or {"type": ""})
        if not rings:
            continue
        xs = [c[0] for r in rings for c in r]
        ys = [c[1] for r in rings for c in r]
        if max(xs) < x0 or min(xs) > x1 or max(ys) < y0 or min(ys) > y1:
            continue
        zones.append((f["properties"], rings))
    hits = []
    for mi, p in route.sample(every_mi):
        for props, rings in zones:
            if in_rings(p[0], p[1], rings):
                hits.append((round(mi), f'{props.get("center_id")}|{props.get("name")}'))
                break
    by = {f'{p.get("center_id")}|{p.get("name")}': p for p, _ in zones}
    return [(a, b, by[k]) for a, b, k in spans(hits, every_mi)]


# ---------- road sensors ----------
def _tooltip_fields(raw: bytes) -> dict:
    txt = html.unescape(re.sub(r"<[^>]+>", "\n", raw.decode("utf-8", "replace"))).replace("&degF", "°F")
    lines = [x.strip() for x in txt.splitlines() if x.strip()]
    f = {}
    for i, x in enumerate(lines[:-1]):
        f.setdefault(x, lines[i + 1])
    if "Weather Station" in lines:
        f["_name"] = lines[lines.index("Weather Station") + 1]
    return f


def _num(s):
    m = re.search(r"-?\d+(\.\d+)?", s or "")
    return float(m.group()) if m else None


def _age_h(updated: str, tz_name: str):
    """Hours since a 511 'Last Updated' like 'Dec 3 2026, 10:30 PM' (station-local time); None if unparseable."""
    from zoneinfo import ZoneInfo
    try:
        t = dt.datetime.strptime(updated.strip(), "%b %d %Y, %I:%M %p").replace(tzinfo=ZoneInfo(tz_name))
    except ValueError:
        return None
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 3600


def ibi_stations(route, base, label="", tz_name="America/Los_Angeles", max_off=2.0, limit=60, max_age_h=3.0):
    icons = lib.get(f"{base}/map/mapIcons/WeatherStations", timeout=30, ttl=86400)
    near = []
    for it in icons.get("item2", []):
        lat, lon = it["location"]
        off, mi = route.locate((lon, lat))
        if off <= max_off:
            near.append((mi, it["itemId"]))
    out = []
    for mi, sid in sorted(near)[:limit]:
        try:
            f = _tooltip_fields(lib.get(f"{base}/tooltip/WeatherStations/{sid}?lang=en", raw=True, timeout=20, ttl=600, retries=1))
        except Exception:  # noqa: BLE001
            continue
        age = _age_h(f.get("Last Updated", ""), tz_name)
        if age is None or age > max_age_h:  # test units and dead stations report months-old values
            continue
        out.append({"mi": round(mi), "name": f.get("_name", sid), "air_f": _num(f.get("Air Temperature")),
                    "surface_f": _num(f.get("Surface Temperature")), "surface": f.get("Surface Status") or "",
                    "precip": f.get("Rain") or f.get("Precipitation") or "", "gust_mph": _num(f.get("Wind Speed (gust)") or f.get("Wind Gust")),
                    "updated": f"{round(age * 60)} min ago", "src": label})
    return out


# Station timestamps in each ibi state's feed are local time (one zone per state is close enough for an age check).
STATE_TZ = {"WA": "America/Los_Angeles", "OR": "America/Los_Angeles", "CA": "America/Los_Angeles", "NV": "America/Los_Angeles",
            "ID": "America/Boise", "UT": "America/Denver", "CO": "America/Denver", "WY": "America/Denver", "MT": "America/Denver",
            "NM": "America/Denver", "AZ": "America/Phoenix", "AK": "America/Anchorage", "HI": "Pacific/Honolulu",
            "TX": "America/Chicago", "MN": "America/Chicago", "WI": "America/Chicago", "IA": "America/Chicago", "MO": "America/Chicago",
            "IL": "America/Chicago", "AL": "America/Chicago", "LA": "America/Chicago", "AR": "America/Chicago", "OK": "America/Chicago",
            "KS": "America/Chicago", "NE": "America/Chicago", "SD": "America/Chicago", "ND": "America/Chicago", "MS": "America/Chicago"}


def sensors(route):
    out = []
    provs = lib.providers()
    for st in route.meta.get("states", []):
        pv = provs.get(st, {})
        if pv.get("type") == "ibi":
            try:
                out += ibi_stations(route, pv["base"], pv.get("label", st), STATE_TZ.get(st, "America/New_York"))
            except Exception as e:  # noqa: BLE001
                out.append({"mi": None, "name": f"{pv.get('label', st)} weather stations unavailable: {type(e).__name__}", "surface": "UNKNOWN"})
    if "CA" in route.meta.get("states", []):
        import routecams
        health = []
        recs = routecams.ct_rwis(route, route.meta.get("caltrans_districts", []), health=health)
        for d, problem in health:
            out.append({"mi": None, "name": f"Caltrans D{d} road sensors unavailable: {problem}", "surface": "UNKNOWN", "src": "CT"})
        for r in recs:
            out.append({"mi": round(r["mi"]), "name": r["name"], "air_f": r["air"], "surface_f": None, "surface": r["surf"],
                        "precip": "", "gust_mph": None, "updated": f'{r["age_min"]} min ago', "src": "CT"})
    return sorted(out, key=lambda r: (r["mi"] is None, r["mi"] or 0))


def surface_bad(s: str) -> bool:
    return any(k in (s or "").lower() for k in BAD_SURFACE)


def sensor_flag(r) -> str:
    if surface_bad(r.get("surface")):
        return "ICY/SNOWY SURFACE"
    if r.get("surface_f") is not None and r["surface_f"] <= 32 and (r.get("precip") or "").lower() not in ("", "no precipitation", "none", "n/a", "unknown"):
        return "FREEZING PAVEMENT + PRECIP"
    pr = (r.get("precip") or "").lower()
    if "snow" in pr:
        return "SNOW FALLING"
    air = r.get("air_f")
    if air is not None and air <= 33 and any(k in pr for k in ("rain", "drizzle", "yes", "unidentified")):
        return "PRECIP NEAR FREEZING (ice risk)"
    if r.get("surface_f") is not None and r["surface_f"] <= 32:
        return "pavement at/below freezing"
    if r.get("gust_mph") and r["gust_mph"] >= 40:
        return "strong gusts"
    return ""


# ---------- render ----------
def render(route, only=""):
    L = [f'# Hazards along {route.meta.get("name", route.key)} ({route.miles:.0f} mi)']
    if only in ("", "wssi"):
        L.append("\n## Winter Storm Severity Index (NOAA WPC, impact-based; days 1-3)")
        try:
            for day, v in wssi(route).items():
                when = f'{v["start"] or ""} -> {v["end"] or ""}'.strip(" ->")
                if not v["spans"]:
                    L.append(f"  day {day} ({when}): no winter-storm impact on the route")
                else:
                    L.append(f"  day {day} ({when}): MAX {v['max'].upper()} - " + "; ".join(f"mi {a}-{b} {imp}" for a, b, imp in v["spans"]))
        except Exception as e:  # noqa: BLE001
            L.append(f"  WSSI UNAVAILABLE ({type(e).__name__}) - unknown, not clear")
    if only in ("", "avalanche"):
        L.append("\n## Avalanche danger where the route crosses a forecast zone (backcountry rating; High/Extreme often means highway avalanche control or holds)")
        try:
            av = avalanche(route)
            if not av:
                L.append("  route crosses no rated avalanche-forecast zone")
            for a, b, p in av:
                lvl = p.get("danger_level") or -1
                L.append(f'  mi {a}-{b} {p.get("center_id")} {p.get("name")}: {AVY_NAME.get(lvl, "no rating")} '
                         f'({(p.get("end_date") or "")[:16]}) {p.get("link", "")}' + ("  <-- HIGH" if lvl >= 4 else ""))
        except Exception as e:  # noqa: BLE001
            L.append(f"  avalanche data UNAVAILABLE ({type(e).__name__})")
    if only in ("", "sensors"):
        L.append("\n## Road sensors (measured now: roadside weather stations / RWIS)")
        try:
            ss = sensors(route)
            bad = [r for r in ss if sensor_flag(r)]
            L.append(f"  {len(ss)} stations within 2 mi of the route; {len(bad)} flagged")
            for r in ss:
                fl = sensor_flag(r)
                if r["mi"] is None:
                    L.append(f'  {r["name"]}')
                    continue
                air = f'air {round(r["air_f"])}F' if r.get("air_f") is not None else "air ?"
                surf = f' surface {round(r["surface_f"])}F' if r.get("surface_f") is not None else ""
                bits = [b for b in (r.get("surface") if r.get("surface") not in ("", "n/a") else "", r.get("precip") if r.get("precip") not in ("", "N/A", "No Precipitation") else "",
                                    f'gust {round(r["gust_mph"])}' if r.get("gust_mph") else "") if b]
                L.append(f'  {"!! " if fl.isupper() or fl.startswith(("ICY", "FREEZING", "SNOW", "PRECIP")) else "   "}mi {r["mi"]:>4} {r["src"][:7]:<7} '
                         f'{r["name"][:40]:<40} {air}{surf} {", ".join(bits)}{("  <- " + fl) if fl else ""}  ({r.get("updated", "")})')
        except Exception as e:  # noqa: BLE001
            L.append(f"  sensors UNAVAILABLE ({type(e).__name__}) - unknown, not clear")
    L.append("\nSensors are points; between them the road can differ. Official chain controls and closures override all of this.")
    return "\n".join(L)


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("route", help="route key from config/routes.json")
    ap.add_argument("--only", default="", choices=["", "wssi", "avalanche", "sensors"])
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = lib.Route(a.route)
    if a.json:
        print(json.dumps({"wssi": wssi(r), "avalanche": [(x, y, p) for x, y, p in avalanche(r)], "sensors": sensors(r)}, default=str))
    else:
        print(render(r, a.only))


if __name__ == "__main__":
    t0 = time.time()
    main()

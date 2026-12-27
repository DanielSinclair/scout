#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Road-specific official layers (all keyless, all from the DOTs / CHP themselves):

- UDOT Forecasted Road Weather Conditions: road segments with a forecast surface condition in 3-hour windows for the
  next 24 h (Wet / Slushy roads / Areas of road snow/ice / Snow covered / Unknown), issued by UDOT's weather desk.
- Snowplow breadcrumbs (UDOT + NDOT 511 "ServiceVehicles"): where plows actually drove in the last ~30 min.
  A plow pass is SUPPORTING evidence only - never proof of bare pavement.
- CHP CAD live incident log (cad.chp.ca.gov): closures, spinouts, chain controls, collisions with lat/lon and the
  dispatcher log, per communication center.

Usage: roadwx.py ROUTE [--only forecast|plows|chp|signs] [--json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

UDOT = "https://www.udottraffic.utah.gov"
NDOT = "https://www.nvroads.com"
UDOT_LAYERS = [(a, a + 3) for a in range(0, 24, 3)]   # DrivingConditions0To3 .. 21To24
# severity: 0 none, 1 wet, 2 slush / areas of snow-ice, 3 snow covered / icy, None = unknown (never clear)
COND_RANK = [("snow covered", 3), ("ice covered", 3), ("icy", 3), ("snow/ice", 2), ("areas of road snow", 2), ("slush", 2),
             ("wet", 1), ("dry", 0), ("unknown", None)]
COLOR_RANK = {"#008000": 1, "#FFFF00": 2, "#FF0000": 3, "#808080": None}


def cond_rank(text: str, color: str = ""):
    t = (text or "").lower()
    for k, r in COND_RANK:
        if k in t:
            return r
    return COLOR_RANK.get((color or "").upper(), None)


def decode_polyline(s: str, precision: int = 5) -> list[tuple[float, float]]:
    """Google encoded polyline -> [(lon, lat)]."""
    pts, i, lat, lon, f = [], 0, 0, 0, 10 ** precision
    while i < len(s):
        vals = []
        for _ in range(2):
            shift = result = 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            vals.append(~(result >> 1) if result & 1 else result >> 1)
        lat += vals[0]
        lon += vals[1]
        pts.append((lon / f, lat / f))
    return pts


def on_route_span(route, pts, max_off=0.35, every=4):
    """(from_mi, to_mi) of a polyline's overlap with the route, or None if it doesn't follow the route."""
    mis = []
    for p in pts[::every] + pts[-1:]:
        off, mi = route.locate(p)
        if off <= max_off:
            mis.append(mi)
    if len(mis) < 2 or max(mis) - min(mis) < 0.3:
        return None
    return round(min(mis), 1), round(max(mis), 1)


def _fields(raw: bytes) -> list[str]:
    t = html.unescape(re.sub(r"<[^>]+>", "\n", raw.decode("utf-8", "replace")))
    return [x.strip() for x in t.splitlines() if x.strip()]


def _window(timeframe: str, issued_utc: dt.datetime, offset_h: int, tz=ZoneInfo("America/Denver")):
    """'12 AM to 3 AM' + issue time + layer offset -> (start_utc, end_utc). Picks the calendar date whose start is
    nearest to (issue time + offset - 2h), since UDOT anchors windows to the forecast base hour."""
    m = re.match(r"\s*(\d{1,2})\s*(AM|PM)\s*to\s*(\d{1,2})\s*(AM|PM)", timeframe or "", re.I)
    if not m:
        return None, None

    def h24(h, ap):
        h = int(h) % 12
        return h + (12 if ap.upper() == "PM" else 0)
    sh = h24(m.group(1), m.group(2))
    target = issued_utc.astimezone(tz) + dt.timedelta(hours=offset_h - 2)
    best = None
    for d in (-1, 0, 1):
        day = (target + dt.timedelta(days=d)).date()
        cand = dt.datetime(day.year, day.month, day.day, sh, tzinfo=tz)
        if best is None or abs(cand - target) < abs(best - target):
            best = cand
    return best.astimezone(dt.timezone.utc), (best + dt.timedelta(hours=3)).astimezone(dt.timezone.utc)


MAP_SCRAPING = False  # keep off: robots.txt disallows the 511 /map/* and /tooltip/* pages


def udot_forecast(route) -> list[dict]:
    """UDOT forecast road condition segments along the route: one row per (3-h window, segment)."""
    # Off: these come from the 511 site's /map/* pages, which its robots.txt disallows. Scout uses only
    # the keyed developer API there.
    if not MAP_SCRAPING or "UT" not in route.meta.get("states", []):
        return []
    out = []
    for a, b in UDOT_LAYERS:
        layer = f"DrivingConditions{a}To{b}"
        try:
            icons = (lib.get(f"{UDOT}/map/mapIcons/{layer}", timeout=30, ttl=900) or {}).get("item2") or []
        except Exception as e:  # noqa: BLE001  (a missing window is UNKNOWN, reported as such)
            out.append({"layer": layer, "error": f"{type(e).__name__}: {str(e)[:100]}"})
            continue
        issued = None
        for x in icons:
            span = on_route_span(route, decode_polyline((x.get("polyline") or {}).get("path", "")))
            if not span:
                continue
            color = (x.get("polyline") or {}).get("color", "")
            row = {"layer": layer, "item": x["itemId"], "from_mi": span[0], "to_mi": span[1], "color": color}
            try:
                f = _fields(lib.get(f"{UDOT}/tooltip/{layer}/{x['itemId']}?lang=en", raw=True, timeout=20, ttl=1800, retries=1))
                kv = {f[i]: f[i + 1] for i in range(len(f) - 1)}
                row.update(roadway=kv.get("Roadway", ""), timeframe=kv.get("Timeframe", ""), forecast=kv.get("Forecast", ""))
            except Exception:  # noqa: BLE001
                row.update(roadway="", timeframe="", forecast="")
            if issued is None:
                try:
                    md = lib.get(f"{UDOT}/map/data/{layer}/{x['itemId']}", timeout=20, ttl=1800, retries=1)
                    issued = dt.datetime.fromisoformat(md["lastUpdated"].replace("Z", "+00:00")[:32])
                    if issued.tzinfo is None:
                        issued = issued.replace(tzinfo=dt.timezone.utc)
                except Exception:  # noqa: BLE001
                    issued = dt.datetime.now(dt.timezone.utc)
            row["issued"] = issued.strftime("%Y-%m-%dT%H:%MZ")
            s, e = _window(row["timeframe"], issued, a)
            row["start"] = s.strftime("%Y-%m-%dT%H:%MZ") if s else None
            row["end"] = e.strftime("%Y-%m-%dT%H:%MZ") if e else None
            row["rank"] = cond_rank(row["forecast"], color)
            out.append(row)
    return sorted(out, key=lambda r: (r.get("start") or "", r.get("from_mi", 0)))


def parse_rwa(raw: bytes) -> dict:
    """UDOT Road Weather Alert page -> {"period", "updated", "text", "routes": [line]} or {} when no alert is posted."""
    t = re.sub(r"(?s)<script.*?</script>|<style.*?</style>", "", raw.decode("utf-8", "replace"))
    lines = [re.sub(r"\s+", " ", x).strip() for x in html.unescape(re.sub(r"<[^>]+>", "\n", t)).replace("\xa0", " ").splitlines()]
    lines = [x for x in lines if x]
    i = next((k for k, x in enumerate(lines) if x.startswith("Forecast Period:")), None)
    if i is None:
        return {}
    out = {"period": lines[i].split(":", 1)[1].strip(), "updated": "", "text": [], "routes": []}
    k = i + 1
    if k < len(lines) and lines[k].startswith("Text Updated:"):
        out["updated"] = lines[k].split(":", 1)[1].strip()
        k += 1
    while k < len(lines) and not lines[k].startswith("The following routes"):
        out["text"].append(lines[k])
        k += 1
    for x in lines[k + 1:]:
        if re.match(r"^(I|US|SR)-\d+", x):
            out["routes"].append(x)
        elif out["routes"]:
            break
    out["text"] = re.sub(r"\s+([.,])", r"\1", " ".join(out["text"]))
    return out


DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def rwa_period(a: dict, tz=ZoneInfo("America/Denver")):
    """'10 PM Thursday Through 10 PM Friday' + 'Text Updated: 12:30 PM Thursday, December 3rd, 2026' -> (start_utc, end_utc)."""
    m = re.search(r"(?i)(\w+),?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", a.get("updated", ""))
    p = re.match(r"(?i)\s*(\d{1,2})(?::(\d\d))?\s*(AM|PM)\s+(\w+)\s+through\s+(\d{1,2})(?::(\d\d))?\s*(AM|PM)\s+(\w+)", a.get("period", ""))
    if not (m and p):
        return None
    try:
        base = dt.datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()
    except ValueError:
        return None

    def at(h, mi, ap, day):
        if day.lower() not in DAYS:
            return None
        d = base + dt.timedelta(days=(DAYS.index(day.lower()) - base.weekday()) % 7)
        hh = int(h) % 12 + (12 if ap.upper() == "PM" else 0)
        return dt.datetime(d.year, d.month, d.day, hh, int(mi or 0), tzinfo=tz)
    s, e = at(*p.group(1, 2, 3, 4)), at(*p.group(5, 6, 7, 8))
    if not (s and e):
        return None
    if e <= s:
        e += dt.timedelta(days=7)
    return s.astimezone(dt.timezone.utc), e.astimezone(dt.timezone.utc)


def udot_rwa(route) -> dict:
    """The current UDOT Road Weather Alert, with the affected-route lines that match this route's Utah highways."""
    if "UT" not in route.meta.get("states", []):
        return {}
    a = parse_rwa(lib.get(f"{UDOT}/roadweatheralert", raw=True, timeout=30, ttl=900))
    hws = [h.upper() for h in (route.meta.get("highways") or {}).get("UT", [])]
    a["on_route"] = [x for x in a.get("routes", []) if any(re.match(rf"^{re.escape(h)}\b", x.upper()) for h in hws)]
    a["window"] = rwa_period(a) if a else None
    return a


def udot_at(rows, mi: float, when_utc: dt.datetime):
    """The UDOT forecast covering route mile `mi` at time `when` -> row or None (outside coverage/horizon)."""
    w = when_utc.strftime("%Y-%m-%dT%H:%MZ")
    for r in rows:
        if r.get("start") and r["start"] <= w < r["end"] and r["from_mi"] - 0.5 <= mi <= r["to_mi"] + 0.5:
            return r
    return None


# ------------------------------- snowplows (UDOT + NDOT 511 ServiceVehicles) -------------------------------
def plows(route, near_mi=15.0, on_mi=0.35, max_vehicles=60, max_age_h=3.0) -> list[dict]:
    """Plow breadcrumb points that were ON the route (last ~30 min per vehicle): [{vehicle, mi, ts, speed, bearing, src}]."""
    if not MAP_SCRAPING:  # 511 /map/* pages are disallowed by robots.txt (see udot_forecast)
        return []
    sts = route.meta.get("states", [])
    usable = {st for st, _ in lib.ibi_states(sts)}  # blocked / disabled 511 sites (NDOT refuses this server) are skipped
    bases = [(UDOT, "UDOT")] if "UT" in usable else []
    bases += [(NDOT, "NDOT")] if "NV" in usable else []
    out = []
    for base, src in bases:
        try:
            icons = (lib.get(f"{base}/map/mapIcons/ServiceVehicles", timeout=30, ttl=240) or {}).get("item2") or []
        except Exception as e:  # noqa: BLE001
            out.append({"src": src, "error": f"{type(e).__name__}: {str(e)[:100]}"})
            continue
        near = []
        for x in icons:
            loc = x.get("location") or []
            if len(loc) == 2:
                off, mi = route.locate((loc[1], loc[0]))
                if off <= near_mi:
                    near.append((off, x["itemId"]))
        for _, vid in sorted(near)[:max_vehicles]:
            try:
                d = lib.get(f"{base}/map/data/ServiceVehicles/{vid}", timeout=20, ttl=240, retries=1)
            except Exception:  # noqa: BLE001
                continue
            for s in d.get("states") or []:
                try:
                    off, mi = route.locate((s["longitude"], s["latitude"]))
                except (KeyError, TypeError):
                    continue
                if off <= on_mi:
                    ts = dt.datetime.fromisoformat(s["updated"][:19]).replace(tzinfo=dt.timezone.utc).timestamp()
                    if time.time() - ts > max_age_h * 3600:  # parked/stale trucks report old breadcrumbs
                        continue
                    out.append({"src": src, "vehicle": f"{src}:{vid}", "mi": round(mi, 1), "ts": ts, "speed": s.get("speed"),
                                "bearing": s.get("bearing"), "lat": s["latitude"], "lon": s["longitude"]})
    return out


# ------------------------------- CHP CAD live incidents -------------------------------
CHP = "https://cad.chp.ca.gov/Traffic.aspx"
DISTRICT_CENTERS = {1: ["HMCC", "UKCC"], 2: ["RDCC", "SUCC", "CHCC", "YKCC"], 3: ["TKCC", "SACC", "CHCC"], 4: ["GGCC"],
                    5: ["MYCC", "SLCC"], 6: ["FRCC", "BFCC"], 7: ["LACC", "VTCC"], 8: ["INCC", "BSCC"], 9: ["BICC"],
                    10: ["SKCCSTCC", "MRCC"], 11: ["BCCC", "ECCC"], 12: ["OCCC"]}
RELEVANT = re.compile(r"closure|chain|snow|spin|sig ?alert|collision|hazard|road|weather|disabled|fire|1184|1125", re.I)


class _Cad:
    """Minimal ASP.NET postback client for the CHP CAD page (list per comm center, then each incident's details)."""

    def __init__(self):
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.page = None

    def _fetch(self, data=None):
        sem = lib._throttle("cad.chp.ca.gov")
        try:
            req = urllib.request.Request(CHP, data=urllib.parse.urlencode(data).encode() if data else None, headers=lib.UA)
            with self.op.open(req, timeout=30) as r:
                b = r.read()
            lib._prov_fetch(CHP, "network", time.time())
            self.page = b.decode("utf-8", "replace")
            return self.page
        except Exception as e:
            lib._prov_fetch(CHP, "error", time.time(), e)
            raise
        finally:
            sem.release()

    def _post(self, center, target, arg=""):
        f = {m.group(1): html.unescape(m.group(2)) for m in re.finditer(r'name="(__[A-Z]+)"[^>]*value="([^"]*)"', self.page)}
        f.update({"ddlComCenter": center, "ddlSearches": "Choose One", "ddlResources": "Choose One",
                  "__EVENTTARGET": target, "__EVENTARGUMENT": arg})
        return self._fetch(f)

    def center(self, code):
        self._fetch()
        page = self._post(code, "ddlComCenter")
        rows = []
        for i, row in enumerate(re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S)):
            if "Select$" not in row:
                continue
            sel = re.search(r"Select\$(\d+)", row).group(1)
            cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            cells = [c for c in cells if c and c != "Details"]
            if len(cells) >= 5:
                rows.append({"center": code, "select": sel, "no": cells[0], "time": cells[1], "type": cells[2], "location": cells[3],
                             "loc_desc": cells[4], "area": cells[5] if len(cells) > 5 else ""})
        return rows

    def details(self, code, sel):
        page = self._post(code, "gvIncidents", f"Select${sel}")
        txt = re.sub(r"[ \t]+", " ", html.unescape(re.sub(r"<[^>]+>", "\n", page)))
        lines = [x.strip() for x in txt.splitlines() if x.strip()]
        out = {}
        for i, x in enumerate(lines[:-1]):
            if x == "Lat/Lon:":
                m = re.match(r"(-?\d+\.\d+)\s+(-?\d+\.\d+)", lines[i + 1])
                if m:
                    out["lat"], out["lon"] = float(m.group(1)), float(m.group(2))
        if "Detail Information" in lines:
            j = lines.index("Detail Information")
            log = []
            for k in range(j + 1, min(len(lines), j + 90)):
                if lines[k].startswith("Click on Details"):
                    break
                if re.match(r"^\d{1,2}:\d\d [AP]M$", lines[k]) and k + 2 < len(lines):
                    log.append(f"{lines[k]} {lines[k + 2]}")
            out["log"] = log[:25]
        return out


def _hw_pattern(route):
    hws = [re.sub(r"[^0-9]", "", h) for h in (route.meta.get("highways") or {}).get("CA", [])]
    hws = [h for h in hws if h]
    return re.compile(r"(?i)(?:\b(?:i|sr|us|hwy|rt|route)[\s-]?|\b)(?:%s)\b" % "|".join(hws)) if hws else None


def chp(route, max_off=2.0, max_details=40) -> list[dict]:
    """Live CHP incidents near the route: [{center, no, time, type, location, loc_desc, area, lat, lon, mi, log}]."""
    if "CA" not in route.meta.get("states", []):
        return []
    centers = []
    for d in route.meta.get("caltrans_districts", []):
        centers += [c for c in DISTRICT_CENTERS.get(d, []) if c not in centers]
    pat = _hw_pattern(route)
    cad, out, n = _Cad(), [], 0
    for code in centers:
        try:
            rows = cad.center(code)
        except Exception as e:  # noqa: BLE001
            out.append({"center": code, "error": f"{type(e).__name__}: {str(e)[:100]}"})
            continue
        for r in rows:
            text = f'{r["type"]} {r["location"]} {r["loc_desc"]}'
            if not RELEVANT.search(text) or (pat and not pat.search(text) and not re.search(r"(?i)chain|snow|closure", r["type"])):
                continue
            if n >= max_details:
                break
            n += 1
            try:
                cad.center(code)  # re-select the center (the details postback needs the list page state)
                r.update(cad.details(code, r["select"]))
            except Exception:  # noqa: BLE001
                continue
            if "lat" in r:
                off, mi = route.locate((r["lon"], r["lat"]))
                if off <= max_off:
                    out.append({**r, "mi": round(mi, 1), "off_mi": round(off, 1)})
    return sorted(out, key=lambda r: r.get("mi", 1e9))


RAMP_RE = re.compile(r"(?i)\b(ofr|onr|off[- ]?ramp|on[- ]?ramp|connector|rest area|vista point|frontage)\b")
def cms(route, max_off=1.0) -> list[dict]:
    """Caltrans message signs within max_off miles of the route: [{mi, name, route, direction, text, msg_time}]."""
    if "CA" not in route.meta.get("states", []):
        return []
    out = []
    for d in route.meta.get("caltrans_districts", []):
        try:
            signs = lib.caltrans_cms(d)
        except Exception as e:  # noqa: BLE001
            out.append({"district": d, "error": f"{type(e).__name__}: {str(e)[:100]}"})
            continue
        for x in signs:
            off, mi = route.locate((x["lon"], x["lat"]))
            if off <= max_off:
                out.append({**x, "mi": round(mi, 1)})
    return sorted(out, key=lambda x: x.get("mi", 1e9))


SIGN_RE = re.compile(r"(?i)chain|closed|closure|snow|ice|icy|hold|stopped|no trucks|4wd|traction|spin|wreck|crash|accident|delay")


CLOSURE_RE = re.compile(r"(?i)\b(closed|closure|close the|hard closure|1184|sigalert|sig alert|holding traffic|hold(ing)? (all )?traffic|traffic (is )?held)\b")


def chp_flags(inc) -> list[str]:
    t = " ".join([inc.get("type", ""), inc.get("loc_desc", "")] + inc.get("log", [])[:8])
    f = []
    if CLOSURE_RE.search(t):
        f.append("ramp/connector closure (not the mainline)" if RAMP_RE.search(" ".join([inc.get("location", ""), inc.get("loc_desc", "")])) else "closure/hold mentioned")
    if any(re.search(r"(?i)unit cleared|\b1098\b|cleared", x) for x in inc.get("log", [])[:2]):
        f.append("cleared")
    if re.search(r"(?i)spin ?out", t):
        f.append("spinouts")
    if re.search(r"(?i)\bR[- ]?[123]\b|chain control", t):
        f.append("chain control")
    return f


# ------------------------------- render / CLI -------------------------------
def render(route, only=""):
    L = [f"# Road-specific official layers: {route.meta['name']}"]
    if only in ("", "forecast") and "UT" in route.meta.get("states", []):
        rows = udot_forecast(route)
        L += ["", "## UDOT forecasted road weather (3-h windows, next 24 h; Unknown = NOT clear)"]
        try:
            a = udot_rwa(route)
            if a:
                L.append(f'- UDOT Road Weather Alert ({a["period"]}; text updated {a["updated"]}): '
                         + ("**affects this route: " + " | ".join(a["on_route"]) + "**" if a["on_route"] else "no listed concern on this route's Utah highways"))
                L.append(f'  forecaster: {a["text"][:700]}')
            else:
                L.append("- no UDOT Road Weather Alert posted right now")
        except Exception as e:  # noqa: BLE001
            L.append(f"- UDOT Road Weather Alert unavailable ({type(e).__name__}): UNKNOWN")
        errs = [r for r in rows if r.get("error")]
        rows = [r for r in rows if not r.get("error")]
        if not rows:
            L.append("- no UDOT forecast segments on this route" + (f" (errors: {'; '.join(r['layer'] + ' ' + r['error'] for r in errs)})" if errs else ""))
        issued = sorted({r["issued"] for r in rows})
        if issued:
            L.append(f"- issued {', '.join(issued)} by UDOT weather operations (fetched {time.strftime('%H:%MZ', time.gmtime())})")
        cov = {}
        for r in rows:
            k = (r.get("start"), r.get("end"))
            cov.setdefault(k, [0, 0])[0 if r["rank"] is not None else 1] += 1
        for (s, e), (known, unk) in sorted(cov.items(), key=lambda x: x[0][0] or ""):
            L.append(f"  coverage {s}..{e}: {known} segment(s) forecast, {unk} Unknown" + (" (UDOT has not issued this window: NOT clear)" if not known else ""))
        bad = [r for r in rows if r["rank"] is None or r["rank"] >= 2]
        for r in bad[:40]:
            L.append(f'- {r["start"]}..{r["end"]} mi {r["from_mi"]}-{r["to_mi"]} {r["roadway"]}: **{r["forecast"] or "?"}**')
        if rows and not bad:
            L.append("- all forecast windows on-route: Wet or better")
        unk = sum(1 for r in rows if r["rank"] is None)
        if unk:
            L.append(f"- {unk} segment-windows are 'Unknown' (beyond UDOT's forecast issuance): treat as UNKNOWN, not clear")
    if only in ("", "plows") and set(route.meta.get("states", [])) & {"UT", "NV"}:
        pts = plows(route)
        L += ["", "## Snowplow passes on the route (last ~30 min; supporting evidence only, not proof of bare pavement)"]
        good = [p for p in pts if not p.get("error")]
        by = {}
        for p in good:
            k = int(p["mi"] // 10) * 10
            if k not in by or p["ts"] > by[k]["ts"]:
                by[k] = p
        for k in sorted(by):
            p = by[k]
            L.append(f'- mi {k}-{k + 10}: last pass {round((time.time() - p["ts"]) / 60)} min ago ({p["vehicle"]}, {p["speed"]:.0f} mph)')
        if not by:
            L.append("- no plow breadcrumbs on the route in the last ~30 min")
        for p in pts:
            if p.get("error"):
                L.append(f'- {p["src"]} plow feed error: {p["error"]}')
    if only in ("", "signs") and "CA" in route.meta.get("states", []):
        L += ["", "## Caltrans message signs on the route (what drivers see right now)"]
        sg = cms(route)
        shown = 0
        for x in sg:
            if x.get("error"):
                L.append(f'- district {x["district"]}: sign feed error {x["error"]} (signs UNKNOWN there)')
            elif SIGN_RE.search(x["text"]):
                shown += 1
                L.append(f'- mi {x["mi"]} {x["route"]} {x["direction"]} {x["name"]}: "{x["text"]}" (since {x["msg_time"]} PT)')
        if not shown:
            L.append(f"- {sum(1 for x in sg if not x.get('error'))} signs on the route; none mention chains/closures/snow/ice/holds")
    if only in ("", "chp") and "CA" in route.meta.get("states", []):
        L += render_chp(chp(route))
    return "\n".join(L)


def render_chp(inc, source="live") -> list[str]:
    L = ["", f"## CHP incidents near the route (cad.chp.ca.gov, {source})"]
    for i in inc:
        if i.get("error"):
            L.append(f'- {i["center"]}: CHP feed error {i["error"]}')
            continue
        fl = chp_flags(i)
        L.append(f'- mi {i["mi"]} {i["time"]} {i["type"]}: {i["location"]} / {i["loc_desc"]} ({i["area"]})' + (f" **{', '.join(fl)}**" if fl else ""))
        for line in i.get("log", [])[:4]:
            L.append(f"    {line}")
    if not inc:
        L.append("- no relevant CHP incidents within 2 mi of the route")
    return L


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("route")
    ap.add_argument("--only", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = lib.Route(a.route)
    if a.json:
        print(json.dumps({"forecast": udot_forecast(r) if a.only in ("", "forecast") else [],
                          "plows": plows(r) if a.only in ("", "plows") else [], "chp": chp(r) if a.only in ("", "chp") else []}, indent=1))
    else:
        print(render(r, a.only))


if __name__ == "__main__":
    main()

# /// script
# requires-python = ">=3.11"
# ///
"""Official road conditions along a route right now: chain controls, closures/incidents, NWS alerts.

  uv run tools/conditions.py --route i80
  uv run tools/conditions.py --route all          # every candidate route
  uv run tools/conditions.py --route ca70 --json  # machine-readable

Sources (no key):
  Caltrans CWWP2 chain-control feed (per checkpoint R-0/R-1/R-2/R-3), Caltrans highway text report
  (roads.dot.ca.gov), NDOT + UDOT 511 road conditions and incidents, NWS active alerts at points
  every ~40 miles along the route. Other states through tools/providers adapters (config/providers.json): WSDOT
  mountain passes, ODOT TripCheck road & weather + chain restrictions, COtrip traction/chain laws + winter driving,
  Montana 511 chain requirements + events, WYDOT route reports, NMRoads WZDx events.
"""
import argparse
import html
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
import providers  # noqa: E402  (tools/providers: WA, OR, CO, MT, WY, NM, ... adapters)

HIGHWAYS = {
    "i80": {"CA": ["80"], "NV": ["I-80"], "UT": ["I-80"]},
    "ca70": {"CA": ["70", "395"], "NV": ["I-80", "US-395"], "UT": ["I-80"]},
    "us50": {"CA": ["50"], "NV": ["US-50", "US-6"], "UT": ["US-6", "US-50", "I-15"]},
    "ca88": {"CA": ["88"], "NV": ["I-80", "US-395", "NV-88"], "UT": ["I-80"]},
    "ca36": {"CA": ["36", "395", "5"], "NV": ["I-80", "US-395"], "UT": ["I-80"]},
    "south": {"CA": ["15", "58", "5"], "NV": ["I-15"], "UT": ["I-15"]},
}
CC = {"R-0": "no controls", "R-1": "R1 chains or snow tires", "R-2": "R2 chains unless 4WD/AWD + snow tires",
      "R-3": "R3 chains on ALL vehicles", "HT": "TRAFFIC HELD", "FEED_DOWN": "STATUS UNKNOWN (Caltrans feed unavailable)", "FEED_DOWN_NONCRITICAL": "feed unavailable (no checkpoints there)", "TS": "truck screening",
      "MAX": "trucks: max chains", "MIN": "trucks: min chains"}
CAR_RELEVANT = ("R-1", "R-2", "R-3", "HT")  # TS/MAX/MIN only affect trucks


def chain_controls(route):
    out = []
    # districts whose checkpoints this route actually crosses; an explicit [] means none (valley/coastal corridors), so a
    # dead feed there is informational, not UNKNOWN. Only a route with no declaration falls back to every district.
    cc = route.meta.get("chain_control_districts")
    critical = set(cc if cc is not None else route.meta.get("caltrans_districts", []))
    for d in route.meta.get("caltrans_districts", []) if "CA" in route.meta.get("states", ["CA"]) else []:
        try:
            recs = lib.caltrans("cc", d)
        except Exception as e:  # noqa: BLE001  (report UNKNOWN, never "no controls")
            out.append({"mi": None, "route": f"District {d}", "where": f"chain-control feed: {str(e)[:80]}", "dir": "",
                        "elev_ft": None, "status": "FEED_DOWN" if d in critical else "FEED_DOWN_NONCRITICAL", "desc": "", "since": ""})
            continue
        for c in recs:
            L = c["location"]
            lon, lat = _ep(L.get("longitude")), _ep(L.get("latitude"))
            if lon is None or lat is None:  # Caltrans sometimes sends 'Not Reported'; can't place it on the route
                continue
            off, mi = route.locate((lon, lat))
            if off > 1.0:
                continue
            s = c.get("statusData", {})
            out.append({"mi": round(mi), "route": L["route"], "where": L["locationName"], "dir": L.get("direction", ""),
                        "elev_ft": L.get("elevation"), "status": s.get("status"),
                        "desc": s.get("statusDescription", ""),
                        "since": f'{s.get("statusTimestamp", {}).get("statusDate", "")} {s.get("statusTimestamp", {}).get("statusTime", "")}'})
    return sorted(out, key=lambda r: (r["mi"] is not None, r["mi"] or 0))


def _ep(x):
    """Float or None for Caltrans numeric fields, which can be '', None or 'Not Reported'."""
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


_COMPASS = {"north": 0, "northbound": 0, "east": 90, "eastbound": 90, "south": 180, "southbound": 180, "west": 270, "westbound": 270}


def on_route_highway(route, name) -> bool:
    """Caltrans 'SR-2' / 'I-210' / 'US-395' vs the route's configured CA highways (["15", "210", "5"]). Routes without a
    highway list accept everything (no false negatives)."""
    try:
        refs = route.roads()
    except Exception:  # noqa: BLE001
        refs = None
    if not refs:
        return True  # can't tell which roads the route uses: never drop a closure on a guess
    hws = {str(h).upper().split("-")[-1] for h in (route.meta.get("highways") or {}).get("CA", [])}
    hws |= {m for x in refs for m in re.findall(r"\d+", x)}
    m = re.search(r"(\d+)", str(name or ""))
    return bool(m) and m.group(1) in hws


def opposite_direction(route, mi, flow) -> bool:
    """True when a closure's travel direction is opposite to the route's travel at mile mi (> 135 degrees apart)."""
    d = _COMPASS.get(str(flow or "").strip().lower())
    if d is None:
        return False  # 'Both', blank, unknown: keep it
    try:
        b = route.bearing_at(mi)
    except Exception:  # noqa: BLE001
        return False
    return b is not None and abs((d - b + 180) % 360 - 180) > 135


def closures(route, max_off=0.5):
    """Caltrans planned/active lane and full closures on the route mainline (ramps ignored).
    active_now = crew reported the closure in place (code 1097) and not yet picked up (1098) / cancelled (1022)."""
    out = []
    for d in route.meta.get("caltrans_districts", []) if "CA" in route.meta.get("states", []) else []:
        try:
            recs = lib.caltrans("lcs", d)
        except Exception:  # noqa: BLE001
            out.append({"mi": None, "route": f"District {d}", "where": "lane-closure feed unavailable", "dir": "", "type": "FEED_DOWN",
                        "lanes": "", "of_lanes": "", "work": "", "delay": "", "start": None, "end": None, "indefinite": False, "active_now": False})
            continue
        for r in recs:
            cl, b = r["closure"], r["location"]["begin"]
            if cl.get("facility") not in ("Mainline", "Conventional Hwy"):
                continue
            lon, lat = _ep(b.get("beginLongitude")), _ep(b.get("beginLatitude"))
            if lon is None or lat is None:
                continue
            off, mi = route.locate((lon, lat))
            if off > max_off:
                continue
            if not on_route_highway(route, b.get("beginRoute")):
                continue  # a crossing or parallel road that happens to pass near the line (e.g. SR-2 near I-210)
            if opposite_direction(route, mi, r["location"].get("travelFlowDirection")):
                continue  # the other carriageway: doesn't block this direction of travel
            ts = cl.get("closureTimestamp", {})
            active = cl.get("code1097", {}).get("isCode1097") == "true" and cl.get("code1098", {}).get("isCode1098") != "true" \
                and cl.get("code1022", {}).get("isCode1022") != "true"
            out.append({"mi": round(mi), "route": b.get("beginRoute"), "where": f'{b.get("beginLocationName")} to {r["location"]["end"].get("endLocationName")}',
                        "dir": r["location"].get("travelFlowDirection"), "type": cl.get("typeOfClosure"), "lanes": cl.get("lanesClosed"),
                        "of_lanes": cl.get("totalExistingLanes"), "work": cl.get("typeOfWork"), "delay": cl.get("estimatedDelay"),
                        "start": _ep(ts.get("closureStartEpoch")), "end": _ep(ts.get("closureEndEpoch")),
                        "indefinite": ts.get("isClosureEndIndefinite") == "true", "active_now": active})
    return sorted(out, key=lambda x: (x["mi"] is not None, x["mi"] or 0))


def caltrans_text(rt):
    b = lib.get(f"https://roads.dot.ca.gov/roadscell.php?roadnumber={rt}", raw=True).decode("utf-8", "replace")
    b = re.sub(r"(?s)<(script|style).*?</\1>", " ", b)
    t = html.unescape(re.sub(r"<[^>]+>", "\n", b))
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    m = re.search(r"This highway information is the latest.*", t, re.S)
    t = m.group(0) if m else t
    t = t.split("&#160;")[0]
    lines = [ln.strip() for ln in t.splitlines() if ln.strip() and "-->" not in ln]
    return "\n".join(lines[:60])


TEXT_RANK = {"none": 0, "R-1": 1, "R-2": 2, "R-3": 3, "HT": 4, "CLOSED": 5}
# "Is closed to eastbound traffic single drive axle tractor-semitrailers towing double trailers": a closure for a vehicle
# class, not for passenger cars (kind CLOSED_VEHICLE_CLASS, informational, never a car veto). Only the clause naming who
# is closed counts, so "is closed due to a jackknifed truck" stays a full closure.
VEHICLE_CLASS_CLOSED = re.compile(
    r"closed to (?:(?:north|south|east|west)bound )?(?:traffic )?(?:for )?(?:all )?"
    r"(?:single|double|triple|tractor|semi|trucks?\b|big rigs?|commercial|permit loads|oversized?|high[- ]profile|vehicles (?:over|towing|with)|"
    r"buses|rvs?\b|trailers?|motorhomes)", re.I)
_NEW_ITEM = re.compile(r"^(\*\*|\[|Chains|Traffic|There is|Is closed|1-way|The |"
                       r"(North|South|East|West)bound|Northbound|Motorists|No traffic restrictions)")


def text_items(t: str) -> list[dict]:
    """Parse a Caltrans highway text report into items: {"kind", "dir", "region", "text", "fresh_min"}.
    kind: CLOSED | HT (held) | R-1 | R-2 | R-3 | screening | fog | incident | other."""
    lines = (t or "").splitlines()
    fresh = None
    m = re.search(r"as of \w+, (\w+ \d+)\w*, (\d{4}) at (\d+:\d+ [AP]M)", t or "")
    if m:
        import datetime as _dt
        from zoneinfo import ZoneInfo
        try:
            ts = _dt.datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y %I:%M %p").replace(tzinfo=ZoneInfo("America/Los_Angeles"))
            fresh = round((_dt.datetime.now(_dt.timezone.utc) - ts).total_seconds() / 60)
        except ValueError:
            pass
    items, region, dirn, cur = [], "", "", None
    prev_len = 0
    for ln in lines:
        if ln.startswith("This highway information") or re.match(r"^(I|US|SR) \d+$", ln):
            prev_len = 0
            continue
        if ln.startswith("["):
            region, dirn, cur, prev_len = ln.strip("[]"), "", None, 0
            continue
        md = re.match(r"^\*\*For (\w+) Traffic:?\s*(.*)$", ln)
        if md:
            dirn, ln = md.group(1).replace("bound", ""), md.group(2)
            cur = None
            if not ln:
                prev_len = 0
                continue
        if cur is None or prev_len < 60 or _NEW_ITEM.match(ln):
            cur = {"dir": dirn, "region": region, "text": ln}
            items.append(cur)
        else:
            cur["text"] += " " + ln
        prev_len = len(ln)
    for it in items:
        x = it["text"].lower()
        d = re.match(r"^(north|south|east|west)bound", x)
        if d:
            it["dir"] = d.group(1).capitalize()
        side = any(w in x.split(" closed")[0] for w in ("connector", "ramp", "rest area", "vista point", "exit ", "frontage", "weigh station"))
        if re.search(r"\bis closed\b|\btraffic is closed\b|\bclosed (from|at|in|to)\b|\bboth directions .*closed", x) and not side:
            k = "CLOSED_VEHICLE_CLASS" if VEHICLE_CLASS_CLOSED.search(x) else "CLOSED"
        elif "being held" in x or re.search(r"\bheld\b", x):
            k = "HT"
        elif "chains are required on all vehicles except 4-wheel" in x or "chains are required on all vehicles except four" in x:
            k = "R-2"
        elif "chains or snow tires are required" in x:
            k = "R-1"
        elif "chains" in x and "required" in x and "except" not in x:
            k = "R-3"
        elif "chains" in x and "required" in x:
            k = "R-1"
        elif "screened" in x or "screening" in x:
            k = "screening"
        elif "fog" in x:
            k = "fog"
        elif any(w in x for w in ("collision", "spinout", "jackknif", "disabled", "reduced to")):
            k = "incident"
        else:
            k = "other"
        it["kind"] = k
        it["fresh_min"] = fresh
        it["mountain"] = "SIERRA" in it["region"].upper() or "MOUNTAIN" in it["region"].upper()
    return items


_STRIP = re.compile(r"^(the |\d+(\.\d+)? mi (north|south|east|west) of (the )?|(north|south|east|west) of (the )?|"
                    r"(the )?(south |north |east |west )?jct of |near )+", re.I)


def item_places(text: str) -> list[tuple[str, str]]:
    """[(place, county)] named in a Caltrans item, best effort ('/in Truckee/' towns first)."""
    counties = re.findall(r"\(([A-Z][A-Za-z .,]+?) Co\)", text)
    county = counties[-1].split(",")[-1].strip() if counties else ""
    out = [(t, county) for t in re.findall(r"/in ([A-Z][\w .'-]+?)/", text)]
    for m in re.finditer(r"\b(?:from|to|at|of) (?:the )?([A-Z][\w .'/-]+?)(?= to | \(|/| - |$)", text):
        p = _STRIP.sub("", m.group(1)).strip(" /")
        if p and not re.match(r"^(SR|US|I|Jct|Nevada|Oregon|Arizona)\b", p) and len(p) > 2:
            out.append((p, county))
    return out


CA_SEATS = {  # county -> county seat (geocodable), for items that only name junctions
    "Alameda": "Oakland", "Alpine": "Markleeville", "Amador": "Jackson", "Butte": "Oroville", "Calaveras": "San Andreas",
    "Colusa": "Colusa", "Contra Costa": "Martinez", "Del Norte": "Crescent City", "El Dorado": "Placerville", "Fresno": "Fresno",
    "Glenn": "Willows", "Humboldt": "Eureka", "Imperial": "El Centro", "Inyo": "Independence", "Kern": "Bakersfield",
    "Kings": "Hanford", "Lake": "Lakeport", "Lassen": "Susanville", "Los Angeles": "Los Angeles", "Madera": "Madera",
    "Marin": "San Rafael", "Mariposa": "Mariposa", "Mendocino": "Ukiah", "Merced": "Merced", "Modoc": "Alturas",
    "Mono": "Bridgeport", "Monterey": "Salinas", "Napa": "Napa", "Nevada": "Nevada City", "Orange": "Santa Ana",
    "Placer": "Auburn", "Plumas": "Quincy", "Riverside": "Riverside", "Sacramento": "Sacramento", "San Benito": "Hollister",
    "San Bernardino": "San Bernardino", "San Diego": "San Diego", "San Francisco": "San Francisco", "San Joaquin": "Stockton",
    "San Luis Obispo": "San Luis Obispo", "San Mateo": "Redwood City", "Santa Barbara": "Santa Barbara",
    "Santa Clara": "San Jose", "Santa Cruz": "Santa Cruz", "Shasta": "Redding", "Sierra": "Downieville", "Siskiyou": "Yreka",
    "Solano": "Fairfield", "Sonoma": "Santa Rosa", "Stanislaus": "Modesto", "Sutter": "Yuba City", "Tehama": "Red Bluff",
    "Trinity": "Weaverville", "Tulare": "Visalia", "Tuolumne": "Sonora", "Ventura": "Ventura", "Yolo": "Woodland", "Yuba": "Marysville"}


def on_route(route, item, max_mi=15.0, county_mi=70.0) -> bool:
    """Does a Caltrans text item lie on this route? Keeps it when unsure (a missed hazard is worse than an extra one)."""
    import superchargers
    places = item_places(item["text"])
    located = 0
    for p, county in places[:4]:
        try:
            lon, lat, _ = superchargers.geocode(f"{p}, California")
        except (SystemExit, Exception):  # noqa: BLE001
            continue
        located += 1
        if route.locate((lon, lat))[0] <= max_mi:
            return True
    if located:
        return False
    counties = [c.strip() for grp in re.findall(r"\(([A-Z][A-Za-z .,]+?) Co\)", item["text"]) for c in grp.split(",")]
    seats = [CA_SEATS[c] for c in counties if c in CA_SEATS]
    if not seats:
        return True  # can't place it at all: keep (a missed hazard is worse than an extra one)
    for seat in seats:
        try:
            lon, lat, _ = superchargers.geocode(f"{seat}, California")
        except (SystemExit, Exception):  # noqa: BLE001
            return True
        if route.locate((lon, lat))[0] <= county_mi:
            return True
    return False


def text_worst(items, direction: str = "") -> str:
    """Worst car-relevant kind. With direction ('west', ...), items for the opposite direction are ignored (an
    eastbound closure does not close a westbound trip); items with no direction always count."""
    return max((i["kind"] for i in items if i["kind"] in TEXT_RANK and dir_applies(i, direction)), key=TEXT_RANK.get, default="none")


def dir_applies(item, direction: str) -> bool:
    d = str(item.get("dir") or "").lower()
    return not direction or not d or d[:4] == direction.lower()[:4]


def ibi_conditions(base, roads):
    out = []
    for r in lib.ibi_list(base, "RoadConditions"):
        rd = r.get("roadway", "")
        if not any(rd == h or rd.startswith(h + " ") or rd.startswith(h + ",") for h in roads):
            continue
        cond = r.get("roadCondition") or r.get("primaryCondition") or ""
        sec = [s if isinstance(s, str) else s.get("name", "") for s in r.get("secondaryConditions") or []]
        out.append({"road": rd, "segment": r.get("description", ""), "condition": cond, "weather": r.get("weatherCondition", ""),
                    "restriction": r.get("restriction", ""), "also": ", ".join(x for x in sec if x),
                    "updated": r.get("lastUpdated", ""), "stale": r.get("stale")})
    return out


def ibi_incidents(base, route):
    out = []
    for r in lib.ibi_list(base, "traffic"):
        p = lib.wkt_point(r)
        if not p:
            continue
        off, mi = route.locate(p)
        if off > 1.0:
            continue
        out.append({"mi": round(mi), "type": r.get("type", ""), "road": r.get("roadwayName", ""),
                    "desc": re.sub(r"<[^>]+>", " ", r.get("description", ""))[:240]})
    return sorted(out, key=lambda r: r["mi"])


def nws_alerts(route, every=60):
    """NWS alerts at points every ~60 mi. Points are snapped to a 0.1-degree grid so overlapping routes and repeated
    calls share the cached response (alerts are zone-level, ~7 mi snapping loses nothing)."""
    seen, asked = {}, set()
    for mi, (lo, la) in route.sample(every):
        key = (round(la, 1), round(lo, 1))
        if key in asked:
            continue
        asked.add(key)
        try:
            d = lib.nws(f"/alerts/active?point={key[0]:.1f},{key[1]:.1f}")
        except Exception:  # noqa: BLE001
            continue
        for f in d.get("features", []):
            p = f["properties"]
            k = p["id"]
            if k not in seen:
                seen[k] = {"from_mi": round(mi), "to_mi": round(mi), "event": p["event"], "severity": p["severity"],
                           "headline": p.get("headline", ""), "ends": p.get("ends") or p.get("expires"),
                           "what": (p.get("description") or "").split("\n\n")[0][:300]}
            else:
                seen[k]["to_mi"] = round(mi)
    return sorted(seen.values(), key=lambda a: a["from_mi"])


SKIP_TEXT = {"blocked_from_server": "not available from this server (the site refuses it); NWS alerts and weather still cover it",
             "disabled": "disabled in config", "adapter_stub": "adapter not built yet",
             "no_provider": "no state DOT feed yet; NWS alerts and weather only"}


def provider_states(states) -> list[tuple[str | None, dict | None, list[str]]]:
    """[(provider key, provider cfg, the route's states it serves)], one entry per provider (New England 511 serves VT,
    NH and ME once), plus (None, None, [st]) for each state without a provider."""
    provs = lib.providers()
    out, idx = [], {}
    for st in states:
        key, pv = providers.for_state(st, provs)
        if key is None:
            out.append((None, None, [st]))
        elif key in idx:
            idx[key][2].append(st)
        else:
            idx[key] = (key, pv, [st])
            out.append(idx[key])
    return out


def _err(e: Exception) -> dict:
    return {"status": "rate_limited" if isinstance(e, providers._util.RateLimited) else "error",
            "error": f"{type(e).__name__}: {str(e)[:120]}"}


def _layer(src: dict, name: str, fn):
    """Run one provider layer; record ok/error in src["layers"]. Returns (rows, exception or None)."""
    try:
        rows = fn()
    except Exception as e:  # noqa: BLE001  (one state's feed must never fail the whole route snapshot)
        src["layers"][name] = _err(e)
        return [], e
    src["layers"][name] = {"status": "ok", "n": len(rows)}
    return rows, None


def _overall(src: dict) -> str:
    st = [v["status"] for v in src["layers"].values() if v["status"] != "skipped"]
    if not st or all(x == "ok" for x in st):
        return "ok"
    return "error" if all(x != "ok" for x in st) else "partial"


def source_data(route, hw) -> tuple[dict, list[dict]]:
    """Condition rows, chain controls and incidents from every non-Caltrans provider on the route, isolated per
    provider and per layer, plus the per-source status list. A dead chain-control feed is FEED_DOWN (unknown, never
    clear); a dead condition feed a visible row; a dead incident feed only a status entry. Providers that are blocked,
    keyless-impossible, disabled or stubs are skipped quietly with their reason."""
    out = {"chain_controls": [], "conditions": {}, "incidents": []}
    sources = []
    for key, pv, sts in provider_states(route.meta.get("states", [])):
        if pv is None:
            sources.append({"provider": None, "states": sts, "label": sts[0], "type": None, "status": "no_provider", "layers": {}})
            continue
        label = pv.get("label", key)
        src = {"provider": key, "states": sts, "label": label, "type": pv.get("type"), "status": "ok", "layers": {}}
        sources.append(src)
        why = providers.skip_reason(pv)
        if why:
            src["status"] = why
            continue
        if pv.get("type") == "caltrans":
            continue  # chain controls, closures and the highway text are read by report() itself (status filled there)
        rkey = f"{sts[0].lower()}_conditions"
        roads = [r for st in sts for r in hw.get(st, [])]
        if pv.get("type") == "ibi":
            if providers.supplies(pv, "conditions"):
                if roads:
                    rows, e = _layer(src, "conditions", lambda: ibi_conditions(pv["base"], roads))
                    out["conditions"][rkey] = rows if e is None else \
                        [providers._util.condition_row(label, "condition feed", f"FEED UNAVAILABLE ({type(e).__name__})")]
                else:
                    src["layers"]["conditions"] = {"status": "skipped", "detail": "no highways configured for this state"}
            if providers.supplies(pv, "incidents"):
                rows, _ = _layer(src, "incidents", lambda: ibi_incidents(pv["base"], route))
                out["incidents"] += rows
        else:
            if providers.has(pv, "chain_controls"):
                rows, e = _layer(src, "chain_controls", lambda: providers.chain_controls(key, pv, route))
                out["chain_controls"] += rows if e is None else [providers._util.feed_down(key, label, "chain-control/traction-law feed", e)]
            if providers.has(pv, "conditions"):
                rows, e = _layer(src, "conditions", lambda: providers.conditions(key, pv, route, roads))
                out["conditions"][rkey] = rows if e is None else \
                    [providers._util.condition_row(label, "condition feed", f"FEED UNAVAILABLE ({type(e).__name__})")]
            if providers.has(pv, "incidents"):
                rows, _ = _layer(src, "incidents", lambda: providers.incidents(key, pv, route))
                out["incidents"] += rows
        src["status"] = _overall(src)
    return out, sources


def report(key, as_json=False):
    route = lib.Route(key)
    hw = route.meta.get("highways") or HIGHWAYS.get(key, {})
    extra, sources = source_data(route, hw)
    ca = next((s for s in sources if s["type"] == "caltrans" and s["status"] == "ok"), None)
    cc, text, clos = [], {}, []
    if ca is not None or "CA" not in route.meta.get("states", []):
        cc, _ = _layer(ca or {"layers": {}}, "chain_controls", lambda: chain_controls(route))
        clos, _ = _layer(ca or {"layers": {}}, "closures", lambda: closures(route))
        for rt in hw.get("CA", []) if "CA" in route.meta.get("states", []) else []:
            t, e = _layer({"layers": {}}, "text", lambda: caltrans_text(rt))
            text[rt] = t if e is None else f"(Caltrans highway report for route {rt} unavailable: {type(e).__name__})"
            if e is not None and ca is not None:
                ca["layers"][f"text {rt}"] = _err(e)
        if ca is not None:
            if any(r["status"] == "FEED_DOWN" for r in cc):
                ca["layers"]["chain_controls"] = {"status": "error", "error": "a chain-control district feed is down"}
            if any(x["type"] == "FEED_DOWN" for x in clos):
                ca["layers"]["closures"] = {"status": "error", "error": "a lane-closure district feed is down"}
            ca["status"] = _overall(ca)
    try:
        alerts = nws_alerts(route)
    except Exception:  # noqa: BLE001
        alerts = []
    data = {"route": key, "name": route.meta["name"], "miles": round(route.miles), "checked": time.strftime("%Y-%m-%d %H:%M %Z"),
            "chain_controls": sorted(cc + extra["chain_controls"], key=lambda r: (r["mi"] is not None, r["mi"] or 0)),
            "caltrans_text": text,
            **extra["conditions"],
            "incidents": sorted(extra["incidents"], key=lambda r: r["mi"]),
            "nws_alerts": alerts,
            "closures": clos,
            "sources": sources}
    data["caltrans_items"] = {rt: [i for i in text_items(t) if i["kind"] == "other" or on_route(route, i)]
                              for rt, t in data["caltrans_text"].items()}
    return data if as_json else render(data)


def render_sources(sources) -> list[str]:
    """Markdown lines for sources that are not fully OK (empty when every feed answered)."""
    L = []
    for s in sources or []:
        if s["status"] == "ok":
            continue
        who = f'{"/".join(s["states"])} ({s["label"]})' if s.get("provider") else "/".join(s["states"])
        st = s["status"]
        if st.startswith("needs_key:"):
            L.append(f"- {who}: needs an API key ({st.split(':', 1)[1]}), not configured yet")
        elif st in SKIP_TEXT:
            L.append(f"- {who}: {SKIP_TEXT[st]}")
        else:
            bad = "; ".join(f'{k}: {v.get("error") or v["status"]}' for k, v in s["layers"].items() if v["status"] not in ("ok", "skipped"))
            L.append(f"- ⚠️ {who}: feed problem ({bad}). Missing data is UNKNOWN, not clear")
    return L


def render(data) -> str:
    """Markdown report from a report(as_json=True) dict (also used to serve the collector's stored snapshot)."""
    data.setdefault("caltrans_items", {})
    L = [f'## {data["name"]} ({data["miles"]} mi) - checked {data["checked"]}']
    src_lines = render_sources(data.get("sources"))
    if src_lines:
        L += ["", "### Data sources with gaps"] + src_lines
    serious = [(rt, i) for rt, its in data["caltrans_items"].items() for i in its if i["kind"] in ("CLOSED", "CLOSED_VEHICLE_CLASS", "HT", "R-1", "R-2", "R-3")]
    if serious:
        L += ["", "### ⚠️ Caltrans highway report: closures / holds / chain controls (official text)"]
        L += [f'- **{i["kind"]}** {rt} {i["dir"] + "bound " if i["dir"] else ""}{i["text"]}' for rt, i in serious]
    srcs = data.get("sources")  # absent in snapshots stored before 2026-12-26: render as before
    has_ca = srcs is None or any(s.get("type") == "caltrans" for s in srcs)
    chain_feed = has_ca or any("chain_controls" in s.get("layers", {}) for s in srcs)
    others = sorted({c["src"] for c in data["chain_controls"] if c.get("src")})
    if not chain_feed and not data["chain_controls"]:
        L += ["", "### Chain controls", "- No official chain-control feed for these states: use the NWS alerts and cameras"]
    else:
        L += ["", "### Caltrans chain controls (per checkpoint)" if not others else
              f"### Chain controls and traction laws (Caltrans checkpoints{', ' if others else ''}{', '.join(others)} official feeds)"]
    groups = {}
    for c in data["chain_controls"]:
        if c["status"] == "FEED_DOWN":
            L.append(f'- ⚠️ **{c["route"]} {c["where"]}: chain-control status UNKNOWN, do not assume clear**')
            continue
        if c["status"] == "FEED_DOWN_NONCRITICAL":
            L.append(f'- ℹ️ {c["route"]} {c["where"]} (no mountain checkpoints on this route there)')
            continue
        if c["status"] in CAR_RELEVANT:
            groups.setdefault((c["mi"], c["route"], c["where"]), []).append(c)
    for (mi, rt, where), cs in sorted(groups.items()):
        st = "; ".join(sorted({f'{c["dir"] or "?"}: {CC.get(c["status"], c["status"])} (since {c["since"][11:16]})' for c in cs}))
        elev = f" ({cs[0]['elev_ft']} ft)" if cs[0].get("elev_ft") else ""
        L.append(f"- mi {mi}: {rt} {where}{elev}: **{st}**")
    if chain_feed and not groups and not any(c["status"] == "FEED_DOWN" for c in data["chain_controls"]):
        L.append(f'- No car-relevant controls at {len(data["chain_controls"])} checkpoints on this route')
    now = time.time()
    L += [f'- ⚠️ {x["route"]}: {x["where"]}' for x in data["closures"] if x["type"] == "FEED_DOWN"]
    soon = [x for x in data["closures"] if x["type"] != "FEED_DOWN" and x["active_now"] or (x["start"] and x["start"] < now + 36 * 3600 and (x["end"] or 1e12) > now)]
    if has_ca:
        L += ["", "### Caltrans closures on the route (active now or starting within 36 h; ramps ignored)"]
    L += [] if not has_ca else [f'- mi {x["mi"]}: {"**FULL CLOSURE**" if x["type"] == "Full" else x["type"]} {x["route"]} {x["dir"]} {x["where"]}: '
          f'lanes {x["lanes"]} of {x["of_lanes"]}, {x["work"]}, '
          f'{"IN PLACE NOW" if x["active_now"] else time.strftime("%a %H:%M", time.localtime(x["start"]))}'
          f'-{time.strftime("%a %H:%M", time.localtime(x["end"])) if x["end"] else "?"}' for x in soon] or ["- None"]
    L += ["", "### NWS alerts touching the route"]
    L += [f'- mi {a["from_mi"]}-{a["to_mi"]}: **{a["event"]}** until {a["ends"]}. {a["what"]}' for a in data["nws_alerts"]] or ["- None"]
    for st in [k[:-11] for k in data if k.endswith("_conditions") and k != "chain_controls"]:
        rows = [r for r in data[f"{st}_conditions"] if r["condition"] not in ("No Report", "", "#TATSStyleGreen") or r["restriction"] not in ("", "none")]
        L += ["", f"### {st.upper()} 511 road conditions (non-normal only, {len(data[f'{st}_conditions'])} segments checked)"]
        L += [f'- {r["road"]} {r["segment"]}: {r["condition"]} {r["weather"]} {r["also"]} restriction={r["restriction"]} ({r["updated"]})' for r in rows] or ["- Nothing unusual reported"]
    L += ["", "### 511 incidents & construction within 1 mi of route"]
    L += [f'- mi {i["mi"]}: {i["type"]} {i["road"]}: {i["desc"]}' for i in data["incidents"]] or ["- None"]
    for rt, t in data["caltrans_text"].items():
        L += ["", f"### Caltrans highway report, route {rt}", "```", t, "```"]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route", required=True, choices=[*lib.load_routes(), "all"])
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    keys = list(lib.load_routes()) if a.route == "all" else [a.route]
    if a.json:
        print(json.dumps([report(k, True) for k in keys], indent=1))
    else:
        print("\n\n".join(report(k) for k in keys))


if __name__ == "__main__":
    main()

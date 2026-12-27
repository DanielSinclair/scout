"""Read-only projections of collected road reports. No upstream requests on a page view."""
import bisect
import contextlib
import datetime as dt
import json
import math
import re
import time
from functools import lru_cache
from itertools import groupby, pairwise

import regions
from camnames import clean_name
from campage import CAM_BAD_FLAGS, MAX_FRAME_AGE_S, OFFLINE_FLAGS, pub_id, pub_key

RANK = {"unknown": -1, "clear": 0, "R-1": 4, "R-2": 5, "R-3": 6, "HT": 7, "CLOSED": 8}
LABEL = {"unknown": "No official report", "clear": "No controls reported", "R-1": "R-1 chains",
         "R-2": "R-2 chains", "R-3": "R-3 chains", "HT": "Traffic held", "CLOSED": "Closed"}
# Short names for routes whose label has no descriptor before the endpoint list (config/routes.json "short" wins).
SHORT = {"i64va_wv": "I-64 Afton Mountain", "i77wv_va": "I-77 East River Mountain", "us33": "US-33 Shenandoah Mountain",
         "ca20": "CA-20 Yuba Gap", "ca32": "CA-32 Butte Meadows", "sr410crystal": "SR-410 Crystal Mountain",
         "or35": "OR-35 Bennett Pass", "us97ca": "US-97 Klamath Falls", "us15pa": "US-15 / I-99 Williamsport"}
# Where a driver checks the official state report themselves (providers.json has feed roots, not traveler sites).
OFFICIAL = {"CA": ("Caltrans QuickMap", "https://quickmap.dot.ca.gov/"), "NV": ("NDOT 511", "https://www.nvroads.com/"),
            "UT": ("UDOT Traffic", "https://udottraffic.utah.gov/"), "WA": ("WSDOT", "https://wsdot.com/travel/real-time/map/"),
            "OR": ("ODOT TripCheck", "https://www.tripcheck.com/"), "ID": ("Idaho 511", "https://511.idaho.gov/"),
            "MT": ("Montana 511", "https://www.511mt.net/"), "CO": ("COtrip", "https://www.cotrip.org/"),
            "WY": ("WYDOT", "https://map.wyoroad.info/"), "AZ": ("AZ 511", "https://www.az511.gov/"),
            "NY": ("511NY", "https://511ny.org/"), "PA": ("511PA", "https://www.511pa.com/"),
            "VT": ("New England 511", "https://newengland511.org/"), "NH": ("New England 511", "https://newengland511.org/"),
            "ME": ("New England 511", "https://newengland511.org/"), "VA": ("511 Virginia", "https://www.511virginia.org/"),
            "WV": ("WV 511", "https://wv511.org/"), "NC": ("DriveNC", "https://drivenc.gov/"),
            "TN": ("TN SmartWay", "https://smartway.tn.gov/"), "GA": ("511GA", "https://511ga.org/"),
            "AK": ("Alaska 511", "https://511.alaska.gov/")}
ZONES = {"America/Los_Angeles": {"CA", "NV", "WA", "OR"}, "America/Denver": {"UT", "ID", "MT", "CO", "WY", "NM"},
         "America/Phoenix": {"AZ"}, "America/Anchorage": {"AK"}}
WINTER = re.compile(r"winter|snow|blizzard|ice storm|freezing rain|avalanche|sleet|wind chill|extreme cold", re.I)


def road_name(name):
    return (re.search(r"\b[A-Z]{1,3}-\d+[A-Z]?\b", name) or [name.split(" (")[0]])[0]


def short_name(key, meta):
    """("I-64 Afton Mountain", "Charleston WV – … – Charlottesville") from a routes.json label."""
    name = meta["name"]
    head, _, rest = name.partition(" (")
    via = rest.rstrip(")").replace(" - ", " – ") if rest else ""
    return meta.get("short") or SHORT.get(key) or head.strip() or name, via


def clock(ts, states):
    import zoneinfo  # noqa: PLC0415
    zone = next((z for z, s in ZONES.items() if states and states[0] in s), "America/New_York")
    return dt.datetime.fromtimestamp(ts, zoneinfo.ZoneInfo(zone)).strftime("%-I:%M %p %Z")


def age(ts, now):
    mins = max(0, int((now - ts) / 60))
    return "just now" if not mins else f"{mins} min ago" if mins < 60 else f"{mins // 60} h ago" if mins < 1440 else f"{mins // 1440} d ago"


def stamp(value):
    if isinstance(value, (float, int)):
        return value
    if value:
        try:
            return dt.datetime.fromisoformat(value).timestamp()
        except ValueError:
            pass
    return None


def official(srv, data, road, ts, now):
    """Keep only the newest report per directional checkpoint. Unlocated reports still matter to the route."""
    sources = [x for x in data.get("sources", []) if any(k in x.get("layers", {}) for k in ("chain_controls", "closures"))]
    default = " / ".join(dict.fromkeys(x["label"] for x in sources if x.get("label"))) or "State DOT"
    newest = {}
    for x in data.get("chain_controls", []):
        key = (srv._hwy_num(x.get("route")), srv._cmp(x.get("where")) or x.get("mi"), srv._dir1(x.get("dir")))
        if key not in newest or str(x.get("since") or "") >= str(newest[key].get("since") or ""):
            newest[key] = x
    reports = []

    def add(x, status):
        if status not in RANK or status == "unknown":
            return
        hwy = str(x.get("route") or road)
        if hwy.isdigit():
            hwy = road if road.endswith("-" + hwy) else "SR-" + hwy
        place = (x.get("place") or x.get("where") or "").strip()
        mi = x.get("mi")
        if not place and mi is not None:
            place = f"route mile {mi:g}"
        direction = srv._dir1(x.get("dir")) or ""
        reports.append(dict(status=status, road=hwy, place=place, direction=direction, mi=mi,
                            to_mi=x.get("to_mi"), source=x.get("source") or default))

    for x in newest.values():
        add(x, {"R-0": "clear", "RC": "CLOSED"}.get(x.get("status"), x.get("status")))
    for x in data.get("closures", []):
        if not x.get("active_now") or (stamp(x.get("end")) or math.inf) <= now or (stamp(x.get("start")) or 0) > now:
            continue
        kind = str(x.get("type", "")).lower()
        if kind in ("held", "hold", "ht"):
            add(x, "HT")
        elif kind.startswith("full") or kind == "closed" or x.get("full") or (x.get("lanes") and str(x["lanes"]) == str(x.get("of_lanes"))):
            add(x, "CLOSED")
    for num, items in (data.get("caltrans_items") or {}).items():
        hwy = next((x.get("route") for x in newest.values() if srv._hwy_num(x.get("route")) == num), num)
        for item in items:
            kind = item.get("kind")
            if kind in ("R-1", "R-2", "R-3", "HT") and (item.get("fresh_min") or 0) + (now-ts)/60 <= srv.PASS_STALE_MIN:
                if not any(x["status"] == kind and srv._on_hwy({"route": x["road"]}, hwy) for x in reports):
                    # Some highway text bulletins precede any checkpoint update.
                    text = item.get("text", "").split(" - ")[0]
                    match = re.search(r"\b(from|at|between|near) .+", text, re.I)
                    add(dict(route=hwy, place=match[0] if match else item.get("region"), dir=item.get("dir"),
                             source="Caltrans highway report"), kind)
        for x in srv._hwy_closures({"chain_controls": list(newest.values()), "caltrans_items": {num: items}}, hwy):
            if x["source"] == "Caltrans highway report" and (x.get("fresh_min") or 0) + (now-ts)/60 <= srv.PASS_STALE_MIN:
                add({**x, "route": hwy}, "CLOSED")
    return reports


def headline(x, directions):
    status, road, place = x["status"], x["road"], x["place"]
    both = "both" in directions or {"eastbound", "westbound"} <= directions or {"northbound", "southbound"} <= directions
    direction = "both ways" if both else " / ".join(sorted(directions - {""}))
    title = f"{road} {LABEL[status].lower()}" if status in ("CLOSED", "HT") else f"{LABEL[status]} on {road}"
    if direction:
        title += " " + direction
    if place:
        prep = " " if re.match(r"(at|from|in|near|between|on) ", place, re.I) else ", " if " to " in place else " at "
        title += prep + place
    return title


def problems(reports, data, road, ts, now, hazards):
    def spot(rank, title, source, checked, mi=None, **extra):
        return dict(rank=rank, headline=title, source=source, ts=checked, age=age(checked, now), mi=mi, **extra)

    def group(x):
        return x["status"], x["road"], x["place"], x["source"]
    for _, items in groupby(sorted(reports, key=group), group):
        xs = list(items)
        x = xs[0]
        if x["status"] != "clear":
            yield spot(RANK[x["status"]], headline(x, {v["direction"] for v in xs}), x["source"], ts, x["mi"], status=x["status"])
    for a in data.get("nws_alerts", []):
        event = a.get("event") or ""
        end = stamp(a.get("ends"))
        if not WINTER.search(event) or not re.search("warning|advisory|watch", event, re.I):
            continue
        if not ts or (end and end <= now) or (stamp(a.get("onset")) or 0) > now or (a.get("ends") and not end):
            continue
        mi, to = a.get("from_mi"), a.get("to_mi")
        where = a.get("areas") or (f"mile {mi:g}" + (f"–{to:g}" if to is not None and to != mi else "") if mi is not None else "")
        until = ""
        if end:
            local = dt.datetime.fromisoformat(a["ends"]) if isinstance(a["ends"], str) else dt.datetime.fromtimestamp(end, dt.timezone.utc)
            offset = local.strftime("%z")
            suffix = "UTC" if offset == "+0000" else f"UTC{offset[:3]}" if offset.endswith("00") else offset
            until = local.strftime(" until %a %-I:%M %p").replace(":00 ", " ") + " " + suffix
        yield spot(0 if "watch" in event.lower() else 3, f"{event} on {road}" + (f" · {where}" if where else "") + until,
                   "NWS", ts, mi, ends=end)
    for zone, (level, span) in hazards.get("avy", {}).items():
        if int(level) >= 3:
            yield spot(2, f"Avalanche danger {level}/5 along {road} · {zone}, {span}", "avalanche.org", hazards["ts"])
    for start, end, spans in hazards.get("wssi", []):
        if end > now and start < now + 86400:
            for a, b, impact in spans:
                if impact.lower() in ("moderate", "major", "extreme"):
                    yield spot(1, f"{impact.title()} winter storm impact on {road} · mi {a}–{b}", "NWS WSSI", hazards["ts"], a, ends=end)


def read_route(srv, c, key, meta, now, stale):
    row = c.execute("SELECT ts,worst,data FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
    ts = row["ts"] if row else None
    fresh = ts and not stale and now - ts <= srv.PASS_STALE_MIN * 60
    data = json.loads(row["data"]) if fresh else {}
    road = road_name(meta["name"])
    reports = official(srv, data, road, ts, now)
    highways = [h for values in meta.get("highways", {}).values() for h in values]
    # Nearby interchanges can report controls on entirely different roads (old US-40 beside I-80).
    relevant = [x for x in reports if not highways or any(srv._on_hwy({"route": x["road"]}, h) for h in highways)]
    reports = relevant
    missing = any(x.get("status") == "FEED_DOWN" for x in data.get("chain_controls", [])) or any(
        x.get("type") == "FEED_DOWN" for x in data.get("closures", []))
    status = max((x["status"] for x in reports), key=RANK.get, default="unknown")
    if missing or (fresh and row["worst"] == "unknown"):
        reports = [x for x in reports if x["status"] != "clear"]
    if status == "clear" and (missing or row["worst"] not in ("none", "R-0")):
        status = "unknown"
    hz = srv.store.kv_get(c, "road_impacts:" + key) or {}
    if stale or now - hz.get("ts", 0) > 3 * 3600:
        hz = {}
    spots = list(problems(reports, data, road, ts, now, hz))
    if (fresh and not data.get("caltrans_items") and not data.get("chain_controls") and not data.get("closures")
            and row["worst"] in RANK and RANK[row["worst"]] > RANK[status]):
        status = row["worst"]
        spots.append(dict(rank=RANK[status], headline=f"{road} · {LABEL[status]} · {data.get('worst_reason') or meta['name']}",
                          source="State DOT", status=status, ts=ts, age=age(ts, now), mi=None))
    # Unknown stays blank in the table: no "status unknown" filler.
    name = LABEL[status] if ts and status != "unknown" else ""
    short, via = short_name(key, meta)
    return dict(key=pub_key(key), name=meta["name"], short=short, via=via, road=road, status=status, summary=name, ts=ts,
                last=row["worst"] if row else None,
                age=age(ts, now) if ts else "", expires=ts + srv.PASS_STALE_MIN*60 if fresh else None), reports, spots


def on_route(c):
    # Read-only copies from before the kind migration contain only on-route cameras.
    if any(col["name"] == "kind" for col in c.execute("PRAGMA table_info(route_cameras)")):
        return "coalesce(rc.kind, 'route') = 'route'"
    return "1"


def board(srv):
    now = time.time()
    areas = regions.load_regions()
    by_key = {key: r for r in reversed(areas) for key in r.get("routes", [])}
    rows, issues = [], []
    with contextlib.closing(srv.ro_db()) as c:
        srv_heartbeat = srv.store.kv_get(c, "heartbeat") or 0
        stale = now - srv_heartbeat > 300
        counts = dict(c.execute(f"""SELECT route,count(*) FROM route_cameras rc JOIN cameras ON id=cam_id
                                  WHERE {on_route(c)} AND active=1 AND off_mi<=0.5 GROUP BY route"""))
        warm, storm = srv._route_sets(c, now)
        # Latest good picture per camera (last 2 h), for the live thumbnails in each route row.
        recent = {r[0]: r[1] for r in c.execute(
            "SELECT cam_id,MAX(ts) FROM frames WHERE ts>? AND usable=1 AND path IS NOT NULL GROUP BY cam_id", (now - 7200,))}
        thumbs = {}
        if recent:
            marks = ",".join("?" * len(recent))
            for r in c.execute(f"""SELECT rc.route,cam.id,cam.name,rc.mi FROM route_cameras rc JOIN cameras cam ON cam.id=rc.cam_id
                                    WHERE {on_route(c)} AND cam.active=1 AND rc.off_mi<=0.5 AND cam.id IN ({marks})
                                    ORDER BY rc.route,rc.mi""", list(recent)):
                thumbs.setdefault(r[0], []).append(dict(id=pub_id(r[1]), name=clean_name(r[2]) or "", ts=round(recent[r[1]]), mi=r[3]))
        for key, cams in thumbs.items():
            # Spread up to three pictures along the route rather than three neighbours.
            if len(cams) > 3:
                cams[:] = [cams[0], cams[len(cams) // 2], cams[-1]]
        for key, meta in srv.lib.load_routes().items():
            route, _, spots = read_route(srv, c, key, meta, now, stale)
            if key not in warm and key not in storm and not route["expires"]:
                route.update(summary="", age="")
            area = by_key.get(key, {})
            group = area.get("name") or " / ".join(meta.get("states", [])) or "Other routes"
            rows.append(dict(route, raw=key, cameras=counts.get(key, 0), group=group, thumbs=thumbs.get(key, []),
                             region=pub_key(area.get("key", ""))))
            issues.extend(dict(x, key=route["key"], group=group) for x in spots)
    issues.sort(key=lambda x: (-x["rank"], -x["ts"], x["headline"]))
    # Overlapping trip and corridor routes frequently report the very same bulletin.
    unique, storms = {}, {}
    for x in issues:
        if x["rank"]:
            unique.setdefault(x["headline"], x)
        if x["source"] in ("NWS", "NWS WSSI"):
            storms.setdefault(x["group"], x)
    try:
        import demand  # noqa: PLC0415
        pinned = demand.pinned_routes(now)
    except Exception:  # noqa: BLE001
        pinned = set()
    worst, hot, pin, states = {}, {}, {}, {}
    for r in rows:
        g = r["group"]
        worst[g] = max(worst.get(g, -1), RANK[r["status"]] if r["expires"] else -1)
        hot[g] = hot.get(g, 0) + (r["raw"] in warm or r["raw"] in storm)
        pin[g] = pin.get(g, False) or r["raw"] in pinned
        states.setdefault(g, by_key.get(r["raw"], {}).get("states") or [])
    # A pinned storm region leads; then the worst current status, then where people are asking, then A–Z.
    rows.sort(key=lambda x: (not pin[x["group"]], -worst[x["group"]], -hot[x["group"]], x["group"],
                             -RANK[x["status"]], x["short"]))
    for r in rows:
        r.pop("raw")
    notice = ""
    if stale:
        hb = srv_heartbeat or 0
        lead = [g for g in dict.fromkeys(r["group"] for r in rows)][:1]
        links = dict.fromkeys(OFFICIAL[s] for g in lead for s in states.get(g, []) if s in OFFICIAL)
        what = ("Caltrans chain reports" if lead and states.get(lead[0], [None])[0] == "CA" else "Official road reports")
        since = f"since {clock(hb, states.get(lead[0]) if lead else [])} ({age(hb, now)})" if hb else "recently"
        notice = (f"{what} haven't updated {since}. Treat every route as unknown and check the official source"
                  + (": " + " · ".join(f"[{n}]({u})" for n, u in links) if links else "") + ".")
    return dict(stale=stale, notice=notice, problems=list(unique.values()), storms=list(storms.values())[:6], routes=rows)


def simplify(points):
    """Douglas–Peucker in a local metre grid. Status boundaries are endpoints and always survive."""
    scale = math.cos(math.radians(points[0][1]))
    keep = {0, len(points)-1}
    stack = [(0, len(points)-1)]
    while stack:
        a, b = stack.pop()
        x, y = points[a]
        dx, dy = (points[b][0]-x)*scale, points[b][1]-y
        denom = dx*dx + dy*dy or 1
        far, cut = (100 / 111320)**2, None
        for i in range(a+1, b):
            u, v = (points[i][0]-x)*scale, points[i][1]-y
            t = min(1, max(0, (u*dx + v*dy)/denom))
            d = (u-t*dx)**2 + (v-t*dy)**2
            if d > far:
                far, cut = d, i
        if cut is not None:
            keep.add(cut)
            stack.extend([(a, cut), (cut, b)])
    return [[round(v, 5) for v in points[i]] for i in sorted(keep)]


def segments(geom, reports, inside):
    # A point observation covers only its immediate vicinity, never an unchecked highway.
    spans = []
    for x in reports:
        mi = x["mi"]
        if mi is None:
            continue
        end = x["to_mi"]
        a, b = sorted((mi, end)) if end is not None and end != mi else (mi-1, mi+1)
        spans.append((a, b, x["status"]))
    cuts = sorted({0, len(geom.pts)-1, *(min(len(geom.pts)-1, bisect.bisect_left(geom.cum, m))
                                          for a, b, _ in spans for m in (a, b))})
    runs = []
    for a, b in pairwise(cuts):
        mi = (geom.cum[a]+geom.cum[b])/2
        status = max((s for lo, hi, s in spans if lo <= mi <= hi), key=RANK.get, default="unknown")
        if runs and runs[-1][0] == status:
            runs[-1][2] = b
        else:
            runs.append([status, a, b])
    for status, a, b in runs:
        for ok, pts in groupby(geom.pts[a:b+1], key=inside):
            if ok and len(line := list(pts)) > 1:
                yield [status, simplify(line)]


@lru_cache(maxsize=4096)
def jpeg_width(path):
    """Pixel width from a JPEG's frame header (no decode); 0 if unreadable. Frame files never change once written."""
    try:
        with open(path, "rb") as f:
            data = f.read(65536)
    except OSError:
        return 0
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker, size = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[i + 7:i + 9], "big")
        i += 2 + size
    return 0


def cameras(c, key, bounds, reports, road, now, frames_dir=None):
    sensors = c.execute("""SELECT mi,air_f,MAX(ts) FROM sensor_history WHERE route=? AND ts>? AND air_f IS NOT NULL
                           AND mi IS NOT NULL GROUP BY station""", (key, now-3600)).fetchall()
    rows = c.execute(f"""SELECT cam.id,cam.name,cam.road,cam.lon,cam.lat,rc.mi,f.flags,g.ts good,g.flags good_flags,g.path good_path
                        FROM route_cameras rc JOIN cameras cam ON cam.id=rc.cam_id
                        LEFT JOIN frames f ON f.id=(SELECT id FROM frames WHERE cam_id=cam.id ORDER BY ts DESC LIMIT 1)
                        LEFT JOIN frames g ON g.id=(SELECT id FROM frames WHERE cam_id=cam.id AND usable=1
                                                    AND path IS NOT NULL ORDER BY ts DESC LIMIT 1)
                        WHERE {on_route(c)} AND rc.route=? AND rc.mi IS NOT NULL AND rc.off_mi<=0.5 AND cam.active=1 AND cam.lon BETWEEN ? AND ?
                        AND cam.lat BETWEEN ? AND ? ORDER BY rc.mi""", (key, bounds[0], bounds[2], bounds[1], bounds[3]))
    for r in rows:
        def distance(x, mi=r["mi"]):
            return abs(mi - x["mi"]) if x["mi"] is not None else math.inf
        near = min(reports, key=lambda x: (distance(x), -RANK[x["status"]]), default=None)
        sensor = min(sensors, key=distance, default=None)
        offline = bool(OFFLINE_FLAGS.intersection((r["flags"] or "").replace(",", " ").split()))
        bad = (OFFLINE_FLAGS | CAM_BAD_FLAGS).intersection((r["good_flags"] or "").replace(",", " ").split())
        good = None if bad else r["good"]
        name = clean_name(r["name"]) or r["road"] or road
        yield dict(id=pub_id(r["id"]), name=name, road=r["road"] or road, route=pub_key(key),
                   point=[round(r["lon"], 5), round(r["lat"], 5)], ts=good, offline=offline,
                   image=bool(not offline and good and now-good < MAX_FRAME_AGE_S),
                   air=round(sensor["air_f"]) if sensor and distance(sensor) <= 5 else None,
                   status=near["status"] if near and distance(near) <= 5 else "unknown",
                   w=jpeg_width(f"{frames_dir}/{r['good_path']}") if frames_dir and good and r["good_path"] else None)


WX_MAX_AGE_S = 3 * 3600  # forecasts older than this aren't "now": show no weather rather than a guess


def weather(c, area, now):
    """Where it is snowing, raining or foggy right now, from the hourly forecasts the collector already stores at points
    along the region's routes (no upstream request). A coarse grid (~0.25°), only active cells, so a calm day costs
    no bytes. Cells: [lon, lat, kind, intensity 0–1]; kind is snow, rain or fog."""
    b = area["bbox"]
    hour = time.strftime("%Y-%m-%dT%H:00", time.gmtime(now))
    # Newest run per route from the (route, ts, mi) index first, then only those rows: a correlated MAX per row scans
    # every stored forecast and its JSON blob (seconds on the droplet's 1 GB database).
    rows = c.execute("""WITH latest AS (SELECT route, MAX(ts) AS ts FROM weather GROUP BY route)
                        SELECT w.lon,w.lat,w.data,w.ts FROM latest l JOIN weather w ON w.route=l.route AND w.ts=l.ts
                        WHERE l.ts>? AND w.lon BETWEEN ? AND ? AND w.lat BETWEEN ? AND ?""",
                     (now - WX_MAX_AGE_S, b[0], b[2], b[1], b[3])).fetchall()
    cells, newest = {}, 0
    for row in rows:
        try:
            h = json.loads(row["data"])
            i = h["time"].index(hour)
        except (ValueError, KeyError, TypeError):
            continue

        def v(k, i=i, h=h):
            a = h.get(k) or []
            return (a[i] if i < len(a) else None) or 0
        snow, wet, code, vis = v("snowfall"), v("precipitation"), v("weather_code"), h.get("visibility", [None] * (i + 1))[i]
        if snow > 0 or 71 <= code <= 77 or code in (85, 86):
            kind, level = "snow", min(1, max(snow / 1.0, 0.25))      # 1 in/h and up = heavy
        elif wet > 0 or 51 <= code <= 67 or 80 <= code <= 82 or code >= 95:
            kind, level = "rain", min(1, max(wet / 0.3, 0.25))       # 0.3 in/h and up = heavy
        elif code in (45, 48) or (vis is not None and vis < 1000):
            kind, level = "fog", 0.5
        else:
            continue
        newest = max(newest, row["ts"])
        key = (round(row["lon"] * 4) / 4, round(row["lat"] * 4) / 4)
        old = cells.get(key)
        if not old or (old[2] != "snow" and kind == "snow") or (old[2] == kind and level > old[3]):
            cells[key] = [round(row["lon"], 3), round(row["lat"], 3), kind, round(level, 2)]
    if not cells:
        return None
    worst = max(cells.values(), key=lambda x: (x[2] == "snow", x[2] == "rain", x[3]))
    place = min(area.get("passes", []), key=lambda p: math.dist([p["lon"], p["lat"]], worst[:2]), default=None)
    near = place and math.dist([place["lon"], place["lat"]], worst[:2]) < 0.3
    strength = "Heavy" if worst[3] >= 0.8 else "Light" if worst[3] <= 0.3 else "Moderate"
    what = {"snow": f"{strength} snow", "rain": f"{strength} rain", "fog": "Fog"}[worst[2]]
    where = place["name"].split(" (")[0] if near else area.get("name", "the region")
    return dict(ts=newest, source="Open-Meteo hourly forecast (HRRR, NBM)", headline=f"{what} over {where} now",
                cells=list(cells.values()))


def region_live(srv, area):
    now = time.time()
    cfg = srv.lib.load_routes()
    bounds = area["bbox"]
    routes, cams, spots = [], {}, []

    def inside(p):
        return bounds[0] <= p[0] <= bounds[2] and bounds[1] <= p[1] <= bounds[3]

    with contextlib.closing(srv.ro_db()) as c:
        hb = srv.store.kv_get(c, "heartbeat") or 0
        stale = now-hb > 300
        for key in area.get("routes", []):
            if key not in cfg:
                continue
            route, reports, issues = read_route(srv, c, key, cfg[key], now, stale)
            try:
                geom = srv._route_obj(key) if srv._geom_fresh(key, cfg[key]) else None
            except (OSError, ValueError, KeyError, IndexError):
                geom = None
            route["segments"] = list(segments(geom, reports, inside)) if geom else []
            routes.append(route)
            for x in issues:
                if geom and x["mi"] is not None:
                    point = geom.pts[min(len(geom.pts)-1, bisect.bisect_left(geom.cum, x["mi"]))]
                    if not inside(point):
                        continue
                    x["point"] = point
                spots.append(dict(x, route=route["key"]))
            for cam in cameras(c, key, bounds, reports, route["road"], now, getattr(srv.store, "FRAMES", None)):
                cams.setdefault(cam["id"], cam)
        wx = None if stale else weather(c, area, now)
    clear = next((r for r in routes if r["status"] == "clear" and any(s == "clear" for s, _ in r["segments"])), None)
    order = [pub_key(key) for key in area.get("routes", [])]

    def priority(x):
        # Break ties in favour of a checkpoint by one of the region's named passes.
        p = x.get("point")
        distance = min((math.dist(p, [v["lon"], v["lat"]]) for v in area.get("passes", [])
                        if p and pub_key(v.get("route") or "") == x["route"]), default=math.inf)
        return x["rank"], "point" in x, -order.index(x["route"]), -distance, x["ts"]

    lead = max(spots, key=priority, default=None)
    if not lead and clear:
        location = next(line[0] for status, line in clear["segments"] if status == "clear")
        lead = dict(headline=f"All clear on {clear['road']}", route=clear["key"], ts=clear["ts"], status="clear", point=location)
    return dict(key=pub_key(area["key"]), bounds=bounds, routes=routes, cameras=list(cams.values()),
                stale=stale, expires=hb+300, lead=lead, **({"weather": wx} if wx else {}))


def route_row(r, base, plain):
    key = r["key"]
    status = r["summary"] + (" · " + r["age"] if r["summary"] and r["age"] else "")
    via = f" {plain(r['via'])}" if r.get("via") else ""
    pics = " ".join(f"[![{plain(t['name'])}]({base}/cam/{t['id']}/latest.jpg?t={t['ts']})]({base}/cams?route={key}&cam={t['id']})"
                    for t in r.get("thumbs", []))
    return f"| [{plain(r.get('short') or r['name'])}]({base}/map?route={key}){via} | {status} | {pics} |"


def notice_html(body):
    """The stale notice is the page's only blockquote: render it as a real notice, not a quotation."""
    return body.replace("<blockquote>", '<div class="notice" role="status">', 1).replace("</blockquote>", "</div>", 1)


def markdown(data, base):
    def plain(value):
        return re.sub(r"[\[\]|*\n`]", " ", value)

    out = ["# Routes", "", "## Problem spots right now", ""]
    if data["stale"]:
        out += ["> " + (data.get("notice") or "Reports are stale. Conditions are unknown. Check the state 511 service."), ""]
    elif not data["problems"]:
        out += ["No current problem reports. Unchecked roads may still have restrictions.", ""]
    for x in data["problems"]:
        key = x["key"]
        out += [f"- [{plain(x['headline'])}]({base}/api/v1/routes/{key}) · {plain(x['source'])} · {x['age']} "
                f"· [Cameras]({base}/cams?route={key}) · [Map]({base}/map?route={key})"]
    out += ["", "## Storms to watch", ""]
    for x in data["storms"]:
        out.append(f"- **{plain(x['group'])}** · {plain(x['headline'])} · {x['source']} · {x['age']}")
    if not data["storms"]:
        out.append("No recent winter alerts or major storm forecasts available.")
    out += ["", "## All routes", ""]
    for group, rows in groupby(data["routes"], key=lambda r: r["group"]):
        rows = list(rows)
        region = rows[0]["region"]
        out += [f"### {plain(group)}", ""]
        if region:
            out += [f"[Region details]({base}/r/{region})", ""]
        out += ["| Route | Official status | Live cameras |", "|---|---|---|"]
        for r in rows:
            out.append(route_row(r, base, plain))
        out.append("")
    return "\n".join(out)

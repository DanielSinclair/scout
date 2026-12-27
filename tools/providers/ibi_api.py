"""Iteris 511 developer API, keyed: '<base>/api/v2/get/<layer>?key=<KEY>&format=json'. Used for every Iteris 511 site
Scout covers (UT, NV, ID, AZ, NC, CT, GA, AK, WI, LA; key_env <ST>511_KEY in config/providers.json). The keyless
'/List/GetData/<layer>' path is disallowed by every Iteris robots.txt and is never requested (lib.ibi_list refuses it).
Without the key the registry skips the provider ('needs_key:<ENV>') and this module makes no request at all.

Camera images: each view's Url is the site's '/map/Cctv/<id>' still (not disallowed by robots.txt); a relative Url is
joined to the provider base.

Documented limit: "Ten calls every 60 seconds" per key. Each layer is one call returning everything (no paging), so
with the TTLs below one busy hour costs ~13 calls per state (1 cameras + 12 event). The config 'limits' are enforced
before every real upstream request (fetch_limited); a spent budget raises RateLimited, reported as a feed outage.

Layers used (fields as in https://www.az511.com/help/endpoint/cameras and /help/endpoint/event):
  cameras  [{Id, Source, Roadway, Direction, Latitude, Longitude, Location, Views:[{Id, Url, Status, Description}]}]
  event    [{ID, RoadwayName, DirectionOfTravel, Description, EventType, EventSubType, IsFullClosure, Latitude,
             Longitude, LatitudeSecondary, LongitudeSecondary, LastUpdated, ...}]
Road conditions are not used: the roadconditions help page 500s and the field list is unverified.

The key never leaves this module except inside the request URL (provenance and cache file names drop the query string).
"""
from __future__ import annotations

import urllib.parse

from . import _util as u

NEEDS_KEY = True


def _get(pv: dict, layer: str, ttl: int):
    key = u.key(pv)
    if not key:
        raise RuntimeError(f"{pv.get('key_env')} not set")
    url = f"{pv['base'].rstrip('/')}/api/v2/get/{layer}?key={urllib.parse.quote(key)}&format=json"
    d = u.fetch_limited(pv, pv.get("label") or pv["base"], url, ttl)
    if isinstance(d, dict):  # some deployments wrap the list
        d = d.get("data") or d.get(layer) or []
    return d or []


def parse_cameras(state: str, recs, base: str = "") -> list[dict]:
    base = base.rstrip("/")
    out = []
    for c in recs or []:
        for v in c.get("Views") or []:
            if str(v.get("Status") or "Enabled").lower() not in ("enabled", "active", ""):
                continue
            name = " ".join(x for x in (c.get("Roadway"), c.get("Location") or v.get("Description")) if x and x != "Unknown")
            url = v.get("Url") or ""
            if url.startswith("/") and base:
                url = base + url
            cam = u.camera(state, v.get("Id"), name, c.get("Roadway") or "", c.get("Longitude"), c.get("Latitude"), url)
            if cam:  # ids match the keyless List/GetData image ids, so existing catalog rows are updated, not duplicated
                out.append(cam)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    return parse_cameras(state, _get(pv, "cameras", u.CAMERAS_TTL), pv.get("base") or "")


def parse_incidents(recs, route, max_off: float = 1.0) -> list[dict]:
    out = []
    for r in recs or []:
        pts = [(r.get("Longitude"), r.get("Latitude")), (r.get("LongitudeSecondary"), r.get("LatitudeSecondary"))]
        pts = [(float(a), float(b)) for a, b in pts if a not in (None, "", 0) and b not in (None, "", 0)]
        hit = u.locate_any(route, pts, max_off)
        if not hit:
            continue
        typ = "closure" if r.get("IsFullClosure") else (r.get("EventSubType") or r.get("EventType") or "event")
        out.append({"mi": round(hit[1]), "type": typ, "road": r.get("RoadwayName") or "",
                    "desc": u.strip_html(r.get("Description"))[:240]})
    return sorted(out, key=lambda x: x["mi"])


def incidents(state: str, pv: dict, route) -> list[dict]:
    return parse_incidents(_get(pv, "event", int((pv.get("limits") or {}).get("events_ttl_s") or u.EVENTS_TTL)), route)

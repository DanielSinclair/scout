"""New Mexico: NMDOT NMRoads, keyless.

Events: https://nmroads.com/nmroads.json, a WZDx 4.x GeoJSON feed (CC0) with closures, alerts and 'Fair / Difficult /
Severe Driving Conditions' segments. Cameras: https://nmroads.com/RealMapWAR/GetCameraInfo (coordinates + names), images
via GetCameraImage.
"""
from __future__ import annotations

import re
import urllib.parse

from . import _util as u

NEEDS_KEY = False
BASE = "https://nmroads.com"
CONDITION_TYPES = ("Fair Driving Conditions", "Difficult Driving Conditions", "Severe Driving Conditions")


def parse_cameras(state, recs, base=BASE) -> list[dict]:
    out = []
    for r in recs or []:
        if not r.get("enabled", True) or r.get("mobile") or r.get("demo") or not r.get("name"):
            continue
        url = f"{base}/RealMapWAR/GetCameraImage?ts=0&cameraName={urllib.parse.quote(r['name'])}"
        cid = re.sub(r"[^A-Za-z0-9_.@-]+", "_", r["name"])
        c = u.camera(state, cid, r.get("title") or r["name"], (r.get("title") or "").split(" @ ")[0], r.get("lon"), r.get("lat"), url)
        if c:
            out.append(c)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    base = pv.get("base", BASE)
    return parse_cameras(state, (u.fetch(f"{base}/RealMapWAR/GetCameraInfo", u.CAMERAS_TTL) or {}).get("cameraInfo"), base)


def _feed(pv):
    return (u.fetch(f"{pv.get('base', BASE)}/nmroads.json", u.EVENTS_TTL) or {}).get("features", [])


def _core(f):
    return (f.get("properties") or {}).get("core_details") or {}


def parse_conditions(feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        c = _core(f)
        if c.get("event_type") not in CONDITION_TYPES or not u.locate_any(route, u.points(f.get("geometry")), max_off):
            continue
        out.append(u.condition_row(", ".join(c.get("road_names") or []), c.get("description", ""), c.get("name") or c["event_type"],
                                   restriction=c.get("vehicle_impact", "") if c.get("vehicle_impact") not in ("unknown", "all-lanes-open") else "",
                                   updated=u.since(c.get("update_date"))))
    return out


def parse_incidents(feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        c = _core(f)
        if c.get("event_type") in CONDITION_TYPES:
            continue
        hit = u.locate_any(route, u.points(f.get("geometry")), max_off)
        if not hit:
            continue
        out.append({"mi": round(hit[1]), "type": c.get("name") or c.get("event_type", ""), "road": ", ".join(c.get("road_names") or []),
                    "desc": c.get("description", "")[:240]})
    return sorted(out, key=lambda r: r["mi"])


def conditions(state, pv, route, roads):
    return parse_conditions(_feed(pv), route)


def incidents(state, pv, route):
    return parse_incidents(_feed(pv), route)

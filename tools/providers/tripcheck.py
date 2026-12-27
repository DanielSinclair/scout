"""Oregon: ODOT TripCheck, keyless. Uses the public map data files tripcheck.com itself loads (Esri JSON in .js files):
cameras (cctvinventory), road & weather reports with chain restrictions per snow zone (rw), incidents (INCD).

The documented TripCheck API (https://apiportal.odot.state.or.us/, free key) carries the same data; not needed here.
"""
from __future__ import annotations

import time

from . import _util as u

NEEDS_KEY = False
BASE = "https://www.tripcheck.com"
IMG = "https://tripcheck.com/RoadCams/cams/"


def _data(pv, name, ttl):
    return u.fetch_json_js(f"{pv.get('base', BASE)}/Scripts/map/data/{name}.js", ttl).get("features", [])


def _ll(f):
    a, g = f.get("attributes") or {}, f.get("geometry") or {}
    if a.get("longitude") is not None and a.get("latitude") is not None:
        return float(a["longitude"]), float(a["latitude"])
    if a.get("startLongitude") is not None and a.get("startLatitude") is not None:
        return float(a["startLongitude"]), float(a["startLatitude"])
    if g.get("x") is not None and g.get("y") is not None:
        x, y = float(g["x"]), float(g["y"])
        return (x, y) if abs(x) <= 180 and abs(y) <= 90 else u.merc2ll(x, y)
    return None


def parse_cameras(state, feats) -> list[dict]:
    out = []
    for f in feats:
        a = f.get("attributes") or {}
        p = _ll(f)
        if not p or not a.get("filename"):
            continue
        c = u.camera(state, f'{a.get("cameraId")}-{a.get("publishedImageId")}', a.get("title", ""), (a.get("route") or "").strip(),
                     p[0], p[1], IMG + a["filename"])
        if c:
            out.append(c)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    return parse_cameras(state, _data(pv, "cctvinventory", u.CAMERAS_TTL))


def _active_rw(feats, now=None):
    now = time.time() if now is None else now
    out = []
    for f in feats:
        a = f.get("attributes") or {}
        if a.get("activeReport") is False:
            continue
        exp = a.get("expirationTime")
        if exp:
            try:
                import datetime as dt
                if dt.datetime.fromisoformat(exp).timestamp() < now:
                    continue
            except ValueError:
                pass
        out.append(f)
    return out


def parse_conditions(feats, route, max_off=3.0, now=None) -> list[dict]:
    out = []
    for f in _active_rw(feats, now):
        a, p = f["attributes"], _ll(f)
        if not p or route.locate(p)[0] > max_off:
            continue
        w = ", ".join(str(x) for x in (a.get("weatherConditionDesc"), f'{a["tempCurr"]} F' if a.get("tempCurr") is not None else "",
                                         f'{a["snowfall"]} in new snow' if a.get("snowfall") else "") if x)
        rest = a.get("chainRestrictionDesc") if a.get("chainRestrictionCode") else ""
        zones = "; ".join(z.get("description", "") for z in a.get("snowZones") or [] if z.get("active", True))
        out.append(u.condition_row(a.get("linkName", ""), f'{a.get("locationName", "")}' + (f" ({zones})" if zones else ""),
                                   a.get("pavementConditionDesc", ""), w, rest, a.get("furtherText", ""), u.since(a.get("entryTime"))))
    return out


def parse_chain_controls(state, feats, route, max_off=3.0, now=None) -> list[dict]:
    out = []
    for f in _active_rw(feats, now):
        a, p = f["attributes"], _ll(f)
        if not p:
            continue
        off, mi = route.locate(p)
        if off > max_off:
            continue
        txt = a.get("chainRestrictionDesc") or ""
        st = u.chain_status(txt) if a.get("chainRestrictionCode") else "R-0"
        if a.get("commercialRestrictionCode") and st == "R-0":
            st = "MIN" if "chain" in str(a.get("commercialRestrictionDesc", "")).lower() else "R-0"
        out.append(u.chain_row(mi, a.get("linkName", ""), a.get("locationName", ""), "", st, txt, a.get("entryTime"), state))
    return out


def parse_incidents(feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        a, p = f.get("attributes") or {}, _ll(f)
        if not p:
            continue
        off, mi = route.locate(p)
        if off > max_off:
            continue
        desc = " ".join(x for x in (a.get("beginMarker", ""), u.strip_html(a.get("comments", ""))) if x)
        out.append({"mi": round(mi), "type": a.get("eventSubTypeName") or a.get("eventTypeName") or a.get("type", ""),
                    "road": a.get("route", ""), "desc": desc[:240]})
    return sorted(out, key=lambda r: r["mi"])


def conditions(state, pv, route, roads):
    return parse_conditions(_data(pv, "rw", u.EVENTS_TTL), route)


def chain_controls(state, pv, route):
    return parse_chain_controls(state, _data(pv, "rw", u.EVENTS_TTL), route)


def incidents(state, pv, route):
    return parse_incidents(_data(pv, "INCD", u.EVENTS_TTL), route)

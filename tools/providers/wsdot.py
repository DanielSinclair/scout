"""Washington: WSDOT.

Keyless (default): the mountain-pass report the wsdot.com travel site itself loads (conditions, weather, restrictions per
direction, summit coordinates) and the cameras each pass lists (placed at the pass summit: that list has no coordinates).
With WSDOT_ACCESS_CODE (free: https://wsdot.wa.gov/traffic/api/): the documented Traveler Information API instead, which
adds every highway camera statewide with exact coordinates.
"""
from __future__ import annotations

import re
import urllib.parse

from . import _util as u

NEEDS_KEY = "optional"
SITE = "https://wsdot.com/travel/real-time/service/api"
API = "https://wsdot.wa.gov/Traffic/api"


def _api(pv, path, key, ttl):
    base = pv.get("api", API)
    return u.fetch(f"{base}/{path}?AccessCode={urllib.parse.quote(key)}", ttl)


def _road(name: str, sr=None) -> str:
    """'Snoqualmie Pass I-90' -> 'I-90', 'White Pass  US 12' -> 'US 12'; else 'SR <id>'."""
    m = re.search(r"\b(I-\d+|US \d+|SR ?\d+)\s*$", re.sub(r"\s+", " ", name or ""))
    if m:
        return m.group(1)
    return f'SR {str(sr or "").lstrip("0")}'.strip() if sr else ""


def parse_passes(recs) -> list[dict]:
    """Either feed's mountain passes -> [{id, name, lon, lat, elev_ft, road, condition, weather, temp_f, updated,
    restrictions: [(direction, text)]}]."""
    out = []
    for r in recs or []:
        if "mountainPass" in r:  # wsdot.com site shape
            m, c = r.get("mountainPass") or {}, r.get("condition") or {}
            rs = [(x.get("travelDirectionName", ""), x.get("publicPage", "")) for x in (c.get("restrictionOne"), c.get("restrictionTwo")) if x]
            out.append({"id": m.get("mountainPassId"), "name": m.get("mountainPassName", ""), "lon": m.get("longitude"), "lat": m.get("latitude"),
                        "elev_ft": m.get("elevation"), "road": _road(m.get("mountainPassName", ""), m.get("stateRouteId")),
                        "condition": c.get("roadCondition", ""), "weather": c.get("weather", ""), "temp_f": c.get("temperature"),
                        "updated": c.get("displayDate", ""), "restrictions": rs, "cameras": m.get("cameras") or []})
        else:  # Traveler Information API shape (PascalCase)
            rs = [(x.get("TravelDirection", ""), x.get("RestrictionText", "")) for x in (r.get("RestrictionOne"), r.get("RestrictionTwo")) if x]
            out.append({"id": r.get("MountainPassId"), "name": r.get("MountainPassName", ""), "lon": r.get("Longitude"), "lat": r.get("Latitude"),
                        "elev_ft": r.get("ElevationInFeet"), "road": _road(r.get("MountainPassName", "")), "condition": r.get("RoadCondition", ""),
                        "weather": r.get("WeatherCondition", ""), "temp_f": r.get("TemperatureInFahrenheit"),
                        "updated": r.get("DateUpdated", ""), "restrictions": rs, "cameras": []})
    return out


def passes(pv) -> list[dict]:
    k = u.key(pv)
    if k:
        return parse_passes(_api(pv, "MountainPassConditions/MountainPassConditionsREST.svc/GetMountainPassConditionsAsJson", k, u.EVENTS_TTL))
    return parse_passes(u.fetch(f"{pv.get('base', SITE)}/MountainPass", u.EVENTS_TTL))


def parse_api_cameras(state, recs) -> list[dict]:
    out = []
    for r in recs or []:
        L = r.get("CameraLocation") or {}
        c = u.camera(state, r.get("CameraID"), r.get("Title") or L.get("Description", ""), L.get("RoadName", ""),
                     L.get("Longitude") or r.get("DisplayLongitude"), L.get("Latitude") or r.get("DisplayLatitude"),
                     r.get("ImageURL", ""), active=bool(r.get("IsActive", True)))
        if c:
            out.append(c)
    return out


def parse_pass_cameras(state, pass_list, site_cams) -> list[dict]:
    """Keyless: each pass's cameras, placed at its summit (the site camera list carries no coordinates)."""
    by_id = {c.get("cameraId"): c for c in site_cams or []}
    out = []
    for p in pass_list:
        for cid in p.get("cameras", []):
            sc = by_id.get(cid)
            if not sc:
                continue
            c = u.camera(state, cid, f'{p["name"]}: {sc.get("cameraLabel", "")}'.strip(": "), sc.get("stateRoute") or p["road"],
                         p["lon"], p["lat"], sc.get("cameraUrl", ""), p.get("elev_ft"))
            if c:
                out.append(c)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    k = u.key(pv)
    if k:
        return parse_api_cameras(state, _api(pv, "HighwayCameras/HighwayCamerasREST.svc/GetCamerasAsJson", k, u.CAMERAS_TTL))
    return parse_pass_cameras(state, passes(pv), u.fetch(f"{pv.get('base', SITE)}/Camera", u.CAMERAS_TTL))


def _on_route(route, p, max_off=3.0):
    try:
        off, mi = route.locate((float(p["lon"]), float(p["lat"])))
    except (TypeError, ValueError):
        return None
    return mi if off <= max_off else None


def conditions(state: str, pv: dict, route, roads) -> list[dict]:
    out = []
    for p in passes(pv):
        if _on_route(route, p) is None:
            continue
        rest = "; ".join(f"{d}: {t}" for d, t in p["restrictions"] if t and t.lower() != "no restrictions")
        w = ", ".join(x for x in (p["weather"], f'{p["temp_f"]:.0f} F' if isinstance(p["temp_f"], (int, float)) else "") if x)
        out.append(u.condition_row(p["road"] or p["name"], p["name"], p["condition"], w, rest, updated=u.since(p["updated"])))
    return out


def chain_controls(state: str, pv: dict, route) -> list[dict]:
    out = []
    for p in passes(pv):
        mi = _on_route(route, p)
        if mi is None:
            continue
        for d, t in p["restrictions"] or [("", "")]:
            out.append(u.chain_row(mi, p["road"] or p["name"], p["name"], d.replace("bound", ""), u.chain_status(t), t,
                                   p["updated"], state, p.get("elev_ft")))
    return out

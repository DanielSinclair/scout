"""Iteris ATIS 'SafeTravel' sites, keyless: Montana 511 (511mt.net). Data are static GeoJSON files on the site's CDN
(base = https://<xx>.cdn.iteris-atis.com): road weather stations with their cameras (icons.rwis), other cameras
(icons.cameras) and travel events incl. chain requirements (icons.events).

Road-condition colours on 511mt.net are vector map tiles, not a list, so this adapter reports no condition rows;
RWIS surface readings are left to tools/hazards.py-style consumers.
"""
from __future__ import annotations

from . import _util as u

NEEDS_KEY = False
BASE = "https://mt.cdn.iteris-atis.com"


def _layer(pv, name, ttl):
    return (u.fetch(f"{pv.get('base', BASE)}/geojson/icons/metadata/icons.{name}.geojson", ttl) or {}).get("features", [])


def parse_cameras(state, rwis, other) -> list[dict]:
    out = []
    for f in list(rwis) + list(other):
        p, pr = u.points(f.get("geometry")), f.get("properties") or {}
        if not p:
            continue
        surf = (pr.get("surface") or [{}])[0] if pr.get("surface") else {}
        elev = ((surf or {}).get("elevation") or {}).get("value")
        site = pr.get("name") or pr.get("description") or ""
        for c in pr.get("cameras") or []:
            cam = u.camera(state, c.get("id"), " - ".join(x for x in (pr.get("description"), c.get("name") or site) if x),
                           pr.get("route", ""), p[0][0], p[0][1], c.get("image", ""), elev)
            if cam:
                out.append(cam)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    return parse_cameras(state, _layer(pv, "rwis", u.CAMERAS_TTL), _layer(pv, "cameras", u.CAMERAS_TTL))


def _near(route, f, max_off):
    return u.locate_any(route, u.points(f.get("geometry")), max_off)


def parse_chain_controls(state, feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        pr = f.get("properties") or {}
        if pr.get("category") != "chains":
            continue
        hit = _near(route, f, max_off)
        if not hit:
            continue
        txt = f'{pr.get("headline", "")}. {u.strip_html(pr.get("report", ""))}'
        st = u.chain_status(txt)
        out.append(u.chain_row(hit[1], pr.get("route", ""), pr.get("location_description", ""),
                               {"N": "North", "S": "South", "E": "East", "W": "West"}.get(pr.get("dir"), ""),
                               "R-3" if st == "R-0" else st, txt, pr.get("last_update"), state))
    return out


def parse_incidents(feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        pr = f.get("properties") or {}
        if pr.get("category") == "chains":
            continue
        hit = _near(route, f, max_off)
        if not hit:
            continue
        out.append({"mi": round(hit[1]), "type": pr.get("headline", ""), "road": pr.get("route", ""),
                    "desc": f'{pr.get("location_description", "")}: {u.strip_html(pr.get("report", ""))}'[:240]})
    return sorted(out, key=lambda r: r["mi"])


def chain_controls(state, pv, route):
    return parse_chain_controls(state, _layer(pv, "events", u.EVENTS_TTL), route)


def incidents(state, pv, route):
    return parse_incidents(_layer(pv, "events", u.EVENTS_TTL), route)

"""Castle Rock '511x' platform, keyless: Colorado COtrip (api-511x-co.carsprogram.org) and 511NY
(api-511x-nysdot.carsprogram.org). Point 'base' at another state's api-511x-<xx> host to add one.

Layers ('<base>/<collection>/map-features[?eventClassifications=...]', GeoJSON): cameras, chainLaws (traction/chain
laws), winterDriving (non-normal road condition segments), roadClosures.

Big states: NY's event payloads are 18-23 MB. Config limits.events_ttl_s (NY: 900) sets how long one download is
reused, and a route's conditions are only built when something asks for that route (demand), so the feed is fetched
at most once per TTL and only while a NY route is warm. Parsed events are kept in memory in a slim form (the few
properties the parsers read, geometry cut to the vertices locate_any samples), keyed by the cache file's mtime.
"""
from __future__ import annotations

import os

import lib

from . import _util as u

NEEDS_KEY = False
BASE = "https://api-511x-co.carsprogram.org"
_MEMO: dict = {}  # url -> (cache mtime, slim features)
_KEEP = ("id", "title", "tooltip", "route", "active", "updated", "startTime", "description", "public")


def _layer(pv, path, ttl):
    url = f"{pv.get('base', BASE)}/{path}"
    get = (lambda: u.fetch_limited(pv, pv.get("label") or url, url, ttl)) if pv.get("limits") else (lambda: u.fetch(url, ttl))
    return (get() or {}).get("features", [])


def _slim(f: dict) -> dict:
    pr = f.get("properties") or {}
    out = {k: pr[k] for k in _KEEP if k in pr}
    full = ((pr.get("eventReport") or {}).get("eventDescription") or {}).get("descriptionFull")
    if full:
        out["eventReport"] = {"eventDescription": {"descriptionFull": str(full)[:600]}}
    pts = u.points(f.get("geometry"))
    step = max(1, len(pts) // 25)
    keep = (list(pts[::step]) + [pts[-1]]) if pts else []
    return {"properties": out, "geometry": {"type": "MultiPoint", "coordinates": [list(p) for p in keep]}}


def _events(pv, cls):
    ttl = int((pv.get("limits") or {}).get("events_ttl_s") or u.EVENTS_TTL)
    path = f"events/map-features?eventClassifications={cls}"
    url = f"{pv.get('base', BASE)}/{path}"
    try:
        m = os.path.getmtime(lib._cache_path(url))
    except OSError:
        m = None
    hit = _MEMO.get(url)
    if hit and m is not None and hit[0] == m and u._fresh(url, ttl):
        return hit[1]
    feats = [_slim(f) for f in _layer(pv, path, ttl)]
    try:
        _MEMO[url] = (os.path.getmtime(lib._cache_path(url)), feats)
    except OSError:
        pass
    return feats


def parse_cameras(state, feats) -> list[dict]:
    out = []
    for f in feats:
        p, pr = u.points(f.get("geometry")), f.get("properties") or {}
        if not p or pr.get("public") is False:
            continue
        for i, v in enumerate(pr.get("views") or []):
            if v.get("broken"):
                continue
            url = v.get("url") if v.get("type") == "STILL_IMAGE" else v.get("videoPreviewUrl")
            c = u.camera(state, f'{pr.get("id")}-{i}', v.get("name") or pr.get("name", ""), pr.get("route", ""), p[0][0], p[0][1], url)
            if c:
                out.append(c)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    return parse_cameras(state, _layer(pv, "cameras/map-features", u.CAMERAS_TTL))


def _desc(pr):
    return u.strip_html(((pr.get("eventReport") or {}).get("eventDescription") or {}).get("descriptionFull") or pr.get("description", ""))


def _dir(title: str) -> str:
    t = title.lower()
    for d in ("north", "south", "east", "west"):
        if f"{d}bound" in t:
            return d.capitalize()
    return ""


def parse_chain_controls(state, feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        pr = f.get("properties") or {}
        if pr.get("active") is False:
            continue
        hit = u.locate_any(route, u.points(f.get("geometry")), max_off)
        if not hit:
            continue
        title = pr.get("title") or pr.get("tooltip") or ""
        out.append(u.chain_row(hit[1], pr.get("route", ""), title, _dir(title), u.chain_status(title), _desc(pr),
                               pr.get("updated") or (pr.get("startTime") or {}).get("time"), state))
    return out


def parse_conditions(feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        pr = f.get("properties") or {}
        if pr.get("active") is False or not u.locate_any(route, u.points(f.get("geometry")), max_off):
            continue
        title = pr.get("title") or ""
        cond = title.split(":", 1)[1].strip() if ":" in title else title
        out.append(u.condition_row(pr.get("route", ""), _desc(pr)[:200], cond, updated=u.since(pr.get("updated"))))
    return out


def parse_incidents(feats, route, max_off=1.0) -> list[dict]:
    out = []
    for f in feats:
        pr = f.get("properties") or {}
        hit = u.locate_any(route, u.points(f.get("geometry")), max_off)
        if pr.get("active") is False or not hit:
            continue
        out.append({"mi": round(hit[1]), "type": "closure", "road": pr.get("route", ""), "desc": (pr.get("title", "") + " " + _desc(pr))[:240]})
    return sorted(out, key=lambda r: r["mi"])


def conditions(state, pv, route, roads):
    return parse_conditions(_events(pv, "winterDriving"), route)


def chain_controls(state, pv, route):
    return parse_chain_controls(state, _events(pv, "chainLaws"), route)


def incidents(state, pv, route):
    return parse_incidents(_events(pv, "roadClosures"), route)

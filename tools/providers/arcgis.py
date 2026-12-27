"""Official open-data camera layers published as ArcGIS feature services (state DOT data portals, e.g. Iowa DOT's
CC0 'Traffic Cameras' layer). Keyless; one paged query per catalog_every_h.

Config (config/providers.json):
  "base":   the layer URL, ending in /FeatureServer/<n> or /MapServer/<n>
  "fields": {"id": .., "name": .., "road": .., "url": ..}   attribute names in that layer ("name"/"road" optional).
            "id": "@url" derives a stable id from the image URL (a short hash), for layers whose object ids are
            renumbered on every reload and whose device ids repeat once per view (Iowa).
  "where":  optional SQL filter (default 1=1), e.g. "ImageURL IS NOT NULL"
  "page":   optional page size (default 1000; never above the layer's maxRecordCount)
  "order":  optional orderByFields for stable paging (e.g. the layer's object id field)

Geometry is requested as WGS84 GeoJSON points. Records without a still-image URL are skipped (video-only cameras can't
be catalogued).
"""
from __future__ import annotations

import hashlib
import urllib.parse

from . import _util as u

NEEDS_KEY = False
MAX_PAGES = 20  # 20 x 1000 records: far above any state's camera count; stops a runaway paging loop


def parse_cameras(state: str, pv: dict, feats) -> list[dict]:
    f = pv.get("fields") or {}
    out = []
    for ft in feats or []:
        pr, pts = ft.get("properties") or {}, u.points(ft.get("geometry"))
        url = str(pr.get(f.get("url", "url")) or "").strip()
        if not pts or not url.startswith(("http://", "https://")):
            continue
        if f.get("id") == "@url":
            cid = hashlib.sha1(url.encode()).hexdigest()[:10]
        else:
            cid = pr.get(f.get("id", "")) if f.get("id") else None
        cam = u.camera(state, cid if cid not in (None, "") else ft.get("id"), " ".join(str(pr.get(f.get("name", ""), "") or "").split()),
                       " ".join(str(pr.get(f.get("road", ""), "") or "").split()), pts[0][0], pts[0][1], url)
        if cam:
            out.append(cam)
    return out


def query_url(pv: dict, offset: int) -> str:
    f = pv.get("fields") or {}
    cols = sorted({v for v in f.values() if v and not v.startswith("@")})
    q = {"where": pv.get("where") or "1=1", "outFields": ",".join(cols) or "*", "returnGeometry": "true", "outSR": "4326",
         "f": "geojson", "resultOffset": offset, "resultRecordCount": int(pv.get("page") or 1000), "orderByFields": pv.get("order") or ""}
    return f"{pv['base'].rstrip('/')}/query?" + urllib.parse.urlencode({k: v for k, v in q.items() if v != ""})


def cameras(state: str, pv: dict) -> list[dict]:
    feats, page = [], int(pv.get("page") or 1000)
    for i in range(MAX_PAGES):
        d = u.fetch_limited(pv, pv.get("label") or pv["base"], query_url(pv, i * page), u.CAMERAS_TTL) or {}
        got = d.get("features") or []
        feats += got
        more = d.get("exceededTransferLimit") or (d.get("properties") or {}).get("exceededTransferLimit")
        if not got or not more:
            break
    return parse_cameras(state, pv, feats)

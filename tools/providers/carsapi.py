"""Castle Rock CARS 'next-gen' 511 sites (KanDrive, Indiana 511, Nebraska 511, ...), keyless camera list.

These 511 maps (React apps on <state>511 domains) read a public JSON camera list from the state's CARS host:
'<base>/cameras_v1/api/cameras' with base = https://<xx>tg.carsprogram.org. One request returns every camera:

  [{"id": 1, "public": true, "active": true, "name": "...", "location": {"latitude": .., "longitude": .., "routeId": "I-70"},
    "views": [{"type": "STILL_IMAGE", "url": "https://...jpg"} | {"type": "WMP", "url": "...m3u8", "videoPreviewUrl": "...jpg"}]}]

Video-only views are kept when they carry a videoPreviewUrl (a still snapshot); anything without a still is skipped.
States whose site also exposes the older GeoJSON 'api-511x-<xx>' host (CO, NY, MN) use the cars511x adapter instead,
which also gives chain laws, winter driving and closures. Cameras only here: one call per catalog_every_h.
"""
from __future__ import annotations

from . import _util as u

NEEDS_KEY = False


def view_name(site: str, view: str) -> str:
    """'South Cortland - North' when a view is only named for its direction or subject ('North', 'Surface'); the view's
    own name when it is a full description already (Indiana, Kansas)."""
    if not view or view == site:
        return site
    if not site or site in view or len(view) > 24:
        return view
    return f"{site} - {view}"


def parse_cameras(state: str, recs) -> list[dict]:
    out = []
    for c in recs or []:
        if c.get("public") is False or c.get("active") is False:
            continue
        loc = c.get("location") or {}
        for i, v in enumerate(c.get("views") or []):
            if v.get("broken"):
                continue
            url = v.get("url") if v.get("type") == "STILL_IMAGE" else v.get("videoPreviewUrl")
            cam = u.camera(state, f'{c.get("id")}-{i}', view_name(c.get("name") or "", v.get("name") or ""), loc.get("routeId", ""),
                           loc.get("longitude"), loc.get("latitude"), url)
            if cam:
                out.append(cam)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    url = f"{pv['base'].rstrip('/')}/cameras_v1/api/cameras"
    return parse_cameras(state, u.fetch_limited(pv, pv.get("label") or url, url, u.CAMERAS_TTL))

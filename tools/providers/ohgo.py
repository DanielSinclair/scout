"""Ohio OHGO public API (ODOT), free key: https://publicapi.ohgo.com/docs/registration.

GET https://publicapi.ohgo.com/api/v1/cameras?api-key=<key>&page-size=<n> returns
  {"results": [{"id", "location", "description", "latitude", "longitude",
                "cameraViews": [{"direction", "smallUrl", "largeUrl", "mainRoute"}]}], "totalPageCount": .., ...}
Field casing differs between the docs (PascalCase) and responses, so keys are read case-insensitively. largeUrl is the
full-resolution still (never the downscaled smallUrl). Terms: https://publicapi.ohgo.com/docs/terms-of-use (key on
every request, as is; example limit 25 req/s). Cameras only, one call per catalog_every_h (more pages only if paged).
"""
from __future__ import annotations

import urllib.parse

from . import _util as u

NEEDS_KEY = True
BASE = "https://publicapi.ohgo.com"
MAX_PAGES = 10


def _ci(d: dict, k: str):
    if not isinstance(d, dict):
        return None
    lk = k.lower()
    return next((v for kk, v in d.items() if kk.lower() == lk), None)


def parse_cameras(state: str, recs) -> list[dict]:
    out = []
    for c in recs or []:
        for i, v in enumerate(_ci(c, "cameraViews") or []):
            url = _ci(v, "largeUrl") or _ci(v, "smallUrl")
            name = " - ".join(x for x in (_ci(c, "location") or _ci(c, "description"), _ci(v, "direction")) if x)
            cam = u.camera(state, f'{_ci(c, "id")}-{i}', name, _ci(v, "mainRoute") or "", _ci(c, "longitude"),
                           _ci(c, "latitude"), url)
            if cam:
                out.append(cam)
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    key = u.key(pv)
    if not key:
        return []
    recs = []
    for page in range(1, MAX_PAGES + 1):
        q = urllib.parse.urlencode({"api-key": key, "page-size": 500, "page": page})
        d = u.fetch_limited(pv, pv.get("label") or "OHGO", f"{pv.get('base', BASE)}/api/v1/cameras?{q}", u.CAMERAS_TTL) or {}
        recs += _ci(d, "results") or []
        if page >= int(_ci(d, "totalPageCount") or 1):
            break
    return parse_cameras(state, recs)

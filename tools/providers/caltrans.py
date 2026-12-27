"""Caltrans CWWP2 (keyless). Chain controls, closures and the highway text report stay in tools/conditions.py."""
from __future__ import annotations

import hashlib

import lib

NEEDS_KEY = False
DISTRICTS = range(1, 13)


def cameras(state: str, pv: dict) -> list[dict]:
    out = []
    for d in DISTRICTS:
        try:
            recs = lib.caltrans("cctv", d)
        except Exception:  # noqa: BLE001  (a district feed being down must not empty the catalog)
            continue
        for c in recs:
            L = c["location"]
            url = c.get("imageData", {}).get("static", {}).get("currentImageURL")
            if not url:
                continue
            out.append({"id": f"CA-{hashlib.sha1(url.encode()).hexdigest()[:10]}", "state": "CA", "src": "CT",
                        "name": f'{L["route"]} {L["locationName"]}', "road": L["route"], "lon": float(L["longitude"]),
                        "lat": float(L["latitude"]), "url": url, "elevation_ft": int(float(L.get("elevation") or 0)) or None,
                        "_active": c.get("inService") == "true"})
    return out

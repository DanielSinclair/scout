"""RETIRED: Iteris 511 keyless 'List/GetData/<layer>'. Every Iteris 511 site's robots.txt disallows /list/getdata/, so
the registry always skips type 'ibi' (providers.RETIRED_TYPES) and lib.ibi_list raises before any request. Iteris sites
use the keyed developer API adapter (ibi_api). The parser stays for old fixtures/tests only."""
from __future__ import annotations

import lib

NEEDS_KEY = False


def record_state(state: str, pv: dict, rec: dict) -> str:
    """A multi-state site (New England 511: states VT/NH/ME under the VT key) tags each record with areaId; use it when it
    is one of the entry's states, else the config key."""
    area = str(rec.get("areaId") or "").upper()
    return area if area and area in (pv.get("states") or []) else state


def parse_cameras(state: str, pv: dict, recs) -> list[dict]:
    base = pv["base"]
    out = []
    for c in recs:
        p = lib.wkt_point(c)
        if not p:
            continue
        st = record_state(state, pv, c)
        for im in c.get("images", []):
            if im.get("disabled") or im.get("blocked"):
                continue
            name = " ".join(x for x in (c.get("roadway"), c.get("location") or im.get("description")) if x and x != "Unknown")
            out.append({"id": f"{st}-{im['id']}", "state": st, "src": state, "name": name or f"camera {im['id']}",
                        "road": c.get("roadway") or "", "lon": p[0], "lat": p[1], "url": base + im["imageUrl"], "elevation_ft": None})
    return out


def cameras(state: str, pv: dict) -> list[dict]:
    return parse_cameras(state, pv, lib.ibi_list(pv["base"], "Cameras"))

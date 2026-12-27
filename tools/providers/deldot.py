"""Delaware DelDOT TMC, keyless JSON: '<base>/json/advisory.json' ({advisories: [{id, type: {name}, where: {location,
lat, lon}, impact, timestamp}]}).

Incidents only. DelDOT cameras (json/videocamera.json) are HLS/RTMP streams with no still image, so they cannot feed the
camera catalog; they are deliberately not used.
"""
from __future__ import annotations

import re

from . import _util as u

NEEDS_KEY = False
BASE = "https://tmc.deldot.gov"


def parse_incidents(recs, route, max_off: float = 1.0) -> list[dict]:
    out = []
    for r in recs or []:
        w = r.get("where") or {}
        try:
            p = (float(w["lon"]), float(w["lat"]))
        except (KeyError, TypeError, ValueError):
            continue
        off, mi = route.locate(p)
        if off > max_off:
            continue
        loc = str(w.get("location") or "")
        full = re.search(r"\b(ROAD|BRIDGE|RAMP)? ?CLOSED\b", loc.upper()) and not re.search(r"\bLANES? CLOSED\b|SHOULDER", loc.upper())
        typ = "closure" if full else ((r.get("type") or {}).get("name") or "advisory")
        out.append({"mi": round(mi), "type": typ, "road": "", "desc": u.strip_html(f"{loc}. {r.get('impact') or ''}")[:240]})
    return sorted(out, key=lambda x: x["mi"])


def incidents(state: str, pv: dict, route) -> list[dict]:
    url = f"{pv.get('base', BASE).rstrip('/')}/json/advisory.json"
    d = u.fetch_limited(pv, pv.get("label", "DelDOT"), url, int((pv.get("limits") or {}).get("events_ttl_s") or u.EVENTS_TTL))
    return parse_incidents((d or {}).get("advisories") or [], route)

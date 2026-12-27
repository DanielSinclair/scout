"""Maryland CHART export service, keyless JSON: '<base>/CHARTExportClientService/getEventMapDataJSON.do'
({data: [{id, name, description, incidentType, closed, lat, lon, direction, lastCachedDataUpdateTime, ...}]}).

Incidents only. CHART cameras (getCameraMapDataJSON.do) are video streams with no still image, so they cannot feed the
camera catalog (which grabs stills); they are deliberately not used.
"""
from __future__ import annotations

from . import _util as u

NEEDS_KEY = False
BASE = "https://chartexp1.sha.maryland.gov"
NOISE = ("action event",)  # signal pre-emption and similar operator actions, not road events


def parse_incidents(recs, route, max_off: float = 1.0) -> list[dict]:
    out = []
    for r in recs or []:
        name = str(r.get("name") or r.get("description") or "")
        if name.lower().startswith(NOISE):
            continue
        try:
            p = (float(r["lon"]), float(r["lat"]))
        except (KeyError, TypeError, ValueError):
            continue
        off, mi = route.locate(p)
        if off > max_off:
            continue
        typ = "closure" if r.get("closed") else (r.get("incidentType") or "incident")
        out.append({"mi": round(mi), "type": typ, "road": "", "desc": u.strip_html(r.get("description") or name)[:240]})
    return sorted(out, key=lambda x: x["mi"])


def incidents(state: str, pv: dict, route) -> list[dict]:
    url = f"{pv.get('base', BASE).rstrip('/')}/CHARTExportClientService/getEventMapDataJSON.do"
    d = u.fetch_limited(pv, pv.get("label", "CHART"), url, int((pv.get("limits") or {}).get("events_ttl_s") or u.EVENTS_TTL))
    return parse_incidents((d or {}).get("data") or [], route)

"""Ad-hoc drive resolution for the Worker's route watches (POST /internal/resolve).

Geocodes origin and destination (towns or 'lat,lon'), routes the drive once with OSRM (lib.Route, cached 7 days on
disk), and returns a simplified polyline plus the configured routes that match by name. The Worker maps the line onto
the snapshot's routes itself, so nothing here loads other routes' geometry. Never logs or stores the place names.
"""
from __future__ import annotations

import feedback
import lib
import superchargers

MAX_POINTS = 400
MAX_PLACE = 120


def _simplify(pts: list, cum: list, max_points: int = MAX_POINTS) -> list:
    """Every ~N miles so the line has at most max_points points; always keeps both ends. Returns [[lat, lon], ...]."""
    if not pts:
        return []
    total = cum[-1] or 1.0
    step = max(total / max_points, 0.5)
    out, nxt = [], 0.0
    for p, m in zip(pts, cum):
        if m >= nxt:
            out.append([round(p[1], 5), round(p[0], 5)])
            nxt = m + step
    last = [round(pts[-1][1], 5), round(pts[-1][0], 5)]
    if out[-1] != last:
        out.append(last)
    return out[: max_points + 1]


def resolve(origin: str, destination: str) -> dict:
    """{origin, destination: {label, lat, lon}, miles, hours, points, matched_routes}. ValueError = can't map it."""
    origin, destination = str(origin or "").strip()[:MAX_PLACE], str(destination or "").strip()[:MAX_PLACE]
    if not origin or not destination:
        raise ValueError("Give both an origin and a destination.")
    olon, olat, olabel = superchargers.geocode(origin)
    dlon, dlat, dlabel = superchargers.geocode(destination)
    r = lib.Route("adhoc", {"start": {"lonlat": [olon, olat]}, "end": {"lonlat": [dlon, dlat]}, "via": []})
    return {
        "origin": {"label": olabel, "lat": round(olat, 5), "lon": round(olon, 5)},
        "destination": {"label": dlabel, "lat": round(dlat, 5), "lon": round(dlon, 5)},
        "miles": round(r.miles, 1),
        "hours": round(r.hours, 2),
        "points": _simplify(r.pts, r.cum),
        "states": lib.route_states(r),  # every state the drive crosses (Census boundaries, sampled every ~5 mi)
        "matched_routes": feedback.match_routes(origin, destination)[:6],
    }

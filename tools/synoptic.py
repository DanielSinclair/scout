#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Synoptic Data (MesoWest) road-weather and surface observations along a route: RWIS pavement temperature, surface
condition, air temperature and precipitation time series from every network Synoptic aggregates (state DOT RWIS,
ASOS/AWOS, mesonets).

Needs SYNOPTIC_TOKEN (free/open-access tier from https://customer.synopticdata.com/). Without it every function
returns {"error": "no token"} and callers report the layer as UNKNOWN, never as clear.

Usage: synoptic.py ROUTE [--hours 12]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

API = "https://api.synopticdata.com/v2/stations/timeseries"
VARS = ["air_temp", "road_temp", "road_subsurface_tmp", "road_surface_condition", "precip_accum_one_hour", "weather_cond_code",
        "wind_gust", "visibility"]


def token() -> str:
    return os.environ.get("SYNOPTIC_TOKEN", "").strip()


def _bboxes(route, chunk_mi=120, pad=0.15):
    """Route split into overlapping bounding boxes (Synoptic limits bbox size and result counts)."""
    pts = route.sample(10)
    out, cur = [], []
    for mi, p in pts:
        cur.append(p)
        if mi >= (len(out) + 1) * chunk_mi:
            out.append(cur)
            cur = [p]
    if len(cur) > 1 or not out:
        out.append(cur)
    return [(min(x for x, _ in b) - pad, min(y for _, y in b) - pad, max(x for x, _ in b) + pad, max(y for _, y in b) + pad) for b in out]


def parse(d: dict, route, max_off=2.0) -> list[dict]:
    """Synoptic timeseries JSON -> [{station, name, network, mi, off_mi, elev_ft, obs: [{t, air_f, road_f, sub_f, surface, precip_in, gust_mph}]}]."""
    if str((d.get("SUMMARY") or {}).get("RESPONSE_CODE")) not in ("1", "None") and d.get("STATION") is None:
        raise RuntimeError(f'Synoptic: {(d.get("SUMMARY") or {}).get("RESPONSE_MESSAGE", "bad response")}')
    out = []
    for s in d.get("STATION") or []:
        try:
            lon, lat = float(s["LONGITUDE"]), float(s["LATITUDE"])
        except (KeyError, TypeError, ValueError):
            continue
        off, mi = route.locate((lon, lat))
        if off > max_off:
            continue
        o = s.get("OBSERVATIONS") or {}

        def col(prefix):
            k = next((k for k in o if k.startswith(prefix + "_set_")), None)
            return o.get(k) or []
        times = o.get("date_time") or []
        air, road, sub, surf, pr, gust = (col("air_temp"), col("road_temp"), col("road_subsurface_tmp"), col("road_surface_condition"),
                                          col("precip_accum_one_hour"), col("wind_gust"))
        if not (road or surf):  # only stations that measure the pavement are useful here
            continue
        g = lambda a, i: a[i] if i < len(a) else None  # noqa: E731
        obs = [{"t": t, "air_f": g(air, i), "road_f": g(road, i), "sub_f": g(sub, i), "surface": g(surf, i), "precip_in": g(pr, i),
                "gust_mph": g(gust, i)} for i, t in enumerate(times)]
        out.append({"station": s.get("STID"), "name": s.get("NAME"), "network": s.get("MNET_ID"), "mi": round(mi, 1), "off_mi": round(off, 1),
                    "elev_ft": s.get("ELEVATION"), "obs": obs})
    return sorted(out, key=lambda x: x["mi"])


def stations(route, hours: float = 12) -> dict:
    """{"stations": [...]} or {"error": "..."} (no token / API failure: the caller must say UNKNOWN)."""
    tok = token()
    if not tok:
        return {"error": "no token (set SYNOPTIC_TOKEN)"}
    seen, out = set(), []
    try:
        for x0, y0, x1, y1 in _bboxes(route):
            q = urllib.parse.urlencode({"token": tok, "bbox": f"{x0:.3f},{y0:.3f},{x1:.3f},{y1:.3f}", "recent": int(hours * 60),
                                        "vars": ",".join(VARS), "units": "english", "obtimezone": "utc", "status": "active"})
            for s in parse(lib.get(f"{API}?{q}", timeout=60, ttl=600, retries=1), route):
                if s["station"] not in seen:
                    seen.add(s["station"])
                    out.append(s)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {str(e).replace(tok, '***')[:120]}"}
    return {"stations": sorted(out, key=lambda x: x["mi"])}


def trend(s) -> str:
    """One line: latest surface/pavement temp and the most recent change (wet->ice, crossing 32F)."""
    obs = [o for o in s["obs"] if o["road_f"] is not None or o["surface"]]
    if not obs:
        return "no pavement readings"
    cur = obs[-1]
    ev = []
    for a, b in zip(obs, obs[1:]):
        if (a["surface"] or "") != (b["surface"] or "") and b["surface"]:
            ev.append(f'{b["t"][11:16]}Z {a["surface"] or "?"}->{b["surface"]}')
        if a["road_f"] is not None and b["road_f"] is not None and (a["road_f"] > 32) != (b["road_f"] > 32):
            ev.append(f'{b["t"][11:16]}Z pavement {"below" if b["road_f"] <= 32 else "above"} 32F')
    return (f'{cur["surface"] or "?"}' + (f', pavement {cur["road_f"]:.0f}F' if cur["road_f"] is not None else "")
            + (f', air {cur["air_f"]:.0f}F' if cur["air_f"] is not None else "") + f' at {cur["t"][11:16]}Z'
            + (f'; changes: {"; ".join(ev[-4:])}' if ev else ""))


def render(route, hours=12):
    r = stations(route, hours)
    L = [f"# Synoptic / MesoWest pavement observations along {route.meta['name']} (last {hours:g} h)"]
    if r.get("error"):
        L.append(f"- UNAVAILABLE: {r['error']} -> pavement observations from Synoptic are UNKNOWN (DOT 511 / Caltrans sensors still apply)")
        return "\n".join(L)
    for s in r["stations"]:
        L.append(f'- mi {s["mi"]:.0f} {s["name"]} ({s["network"]}, {s["elev_ft"]} ft): {trend(s)}')
    if not r["stations"]:
        L.append("- no pavement-measuring stations within 2 mi of the route")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("route")
    ap.add_argument("--hours", type=float, default=12)
    a = ap.parse_args()
    print(render(lib.Route(a.route), a.hours))


if __name__ == "__main__":
    _ = dt
    main()

#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Short-range, high-resolution and probabilistic forecasts along a route, densely sampled near passes.

- NOAA HRRR (3 km, hourly, ~48 h): storm timing / precipitation type at the actual ETA.
- NOAA National Blend of Models (NBM, calibrated, ~7-11 days): P(precip), P(snow), P(freezing rain), P(ice pellets).
Both through Open-Meteo (free tier, keyless), with the model run (initialisation) time from Open-Meteo's model metadata.

Sampling: every 10 mi, densified to every 3 mi where the road is >= 5000 ft (Scipio, Cove Fort, Pequop, Donner...).
Limits (stated in every answer): model surface/air temperature is not pavement temperature; probabilities at
neighbouring points are not independent; a zero from one model is not proof of a dry road.

Usage: shortrange.py ROUTE [--depart 'YYYY-MM-DD HH:MM' (route-start local)] [--json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

OM = "https://api.open-meteo.com"
HRRR, NBM = "ncep_hrrr_conus", "ncep_nbm_conus"
HRRR_VARS = "temperature_2m,precipitation,rain,snowfall,wind_gusts_10m,visibility,weather_code"
NBM_VARS = ("precipitation_probability,snowfall_probability,freezing_rain_probability,ice_pellets_probability,"
            "snowfall,temperature_2m,wind_gusts_10m,visibility")
CHUNK = 100


def model_meta(model: str) -> dict:
    """{'init': ISO UTC of the model run in use, 'available': ISO UTC when Open-Meteo got it, 'end': data end}."""
    try:
        m = lib.get(f"{OM}/data/{model}/static/meta.json", timeout=20, ttl=600, retries=1)
        return {"init": lib._iso(m.get("last_run_initialisation_time")), "available": lib._iso(m.get("last_run_availability_time")),
                "end": lib._iso(m.get("data_end_time"))}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {str(e)[:80]}"}


def elevations(pts) -> list[float]:
    """Metres for [(lon, lat)] from Open-Meteo's elevation API (Copernicus DEM 90 m), cached 30 days."""
    out = []
    for i in range(0, len(pts), CHUNK):
        ch = pts[i:i + CHUNK]
        d = lib.get(f"{OM}/v1/elevation?latitude=" + ",".join(f"{p[1]:.4f}" for p in ch) + "&longitude=" + ",".join(f"{p[0]:.4f}" for p in ch),
                    timeout=30, ttl=30 * 86400, retries=1)
        out += d.get("elevation") or [0] * len(ch)
    return out


def dense_points(route, base_mi=10.0, pass_mi=3.0, pass_ft=5000):
    """[(mi, (lon, lat), elev_ft)] every base_mi, plus every pass_mi on stretches >= pass_ft (budget: Open-Meteo free
    tier counts every location; ~600/min, 10k/day shared with the collector)."""
    base = route.sample(base_mi)
    try:
        el = elevations([p for _, p in base])
    except Exception:  # noqa: BLE001
        el = [0] * len(base)
    high = [mi for (mi, _), e in zip(base, el) if (e or 0) * 3.281 >= pass_ft]
    out = {round(mi, 1): (p, (e or 0) * 3.281) for (mi, p), e in zip(base, el)}
    extra = []
    for mi, p in route.sample(pass_mi):
        if any(abs(mi - h) <= base_mi for h in high) and round(mi, 1) not in out:
            extra.append((mi, p))
    if extra:
        try:
            ee = elevations([p for _, p in extra])
        except Exception:  # noqa: BLE001
            ee = [0] * len(extra)
        for (mi, p), e in zip(extra, ee):
            out[round(mi, 1)] = (p, (e or 0) * 3.281)
    return sorted((mi, p, round(e)) for mi, (p, e) in out.items())


STALE_OK_S = 3 * 3600  # an hourly model run up to 3 h old is still evidence (labelled stale), older is not


def _fetch(model, pts, variables, days, stale=None):
    """Hourly series per point. If Open-Meteo refuses (429/budget/outage), reuse the last good response for the same
    points if it is < 3 h old and record that in stale[model] (never silently)."""
    res = []
    for i in range(0, len(pts), CHUNK):
        ch = pts[i:i + CHUNK]
        url = (f"{OM}/v1/forecast?latitude=" + ",".join(f"{p[1]:.4f}" for _, p, _ in ch) + "&longitude=" + ",".join(f"{p[0]:.4f}" for _, p, _ in ch)
               + f"&hourly={variables}&models={model}&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch"
               + f"&forecast_days={days}&timezone=UTC")
        try:
            d = lib.get(url, timeout=40, retries=2, ttl=1200)
        except Exception as e:  # noqa: BLE001
            cp = lib._cache_path(url)
            age = time.time() - os.path.getmtime(cp) if os.path.exists(cp) else None
            if age is None or age > STALE_OK_S or stale is None:
                raise
            d = json.loads(open(cp, "rb").read())
            stale[model] = f"live fetch failed ({type(e).__name__}: {str(e)[:60]}); using the cached response from {round(age / 60)} min ago"
            lib.prov_add({"source": f"Open-Meteo {model} (stale cache)", "via": "stale-cache", "fetched_at": time.time() - age, "error": str(e)[:80]})
        res += d if isinstance(d, list) else [d]
    return [r.get("hourly", {}) for r in res]


def fetch(route) -> dict:
    """Dense points + HRRR + NBM hourly series + model run metadata. Missing pieces are reported, never zero-filled."""
    pts = dense_points(route)
    out = {"pts": pts, "meta": {}, "hrrr": None, "nbm": None, "errors": {}, "stale": {}}
    for key, model, variables, days in (("hrrr", HRRR, HRRR_VARS, 2), ("nbm", NBM, NBM_VARS, 5)):
        try:
            st = {}
            out[key] = _fetch(model, pts, variables, days, st)
            if st:
                out["stale"][key] = st[model]
            out["meta"][key] = model_meta(model)
        except Exception as e:  # noqa: BLE001
            out["errors"][key] = f"{type(e).__name__}: {str(e)[:120]}"
    return out


def _idx(h, when):
    t = when.strftime("%Y-%m-%dT%H:00")
    try:
        i = h["time"].index(t)
    except (KeyError, ValueError):
        return None
    return i


def _v(h, k, i):
    a = h.get(k) or []
    return a[i] if i is not None and i < len(a) else None


def point_tags(hr: dict, j: int, eta: dt.datetime) -> tuple[list[str], dict]:
    """Tags + values for dense point j at ETA. A model with no value at the ETA is 'no data', never 'clear'."""
    tags, vals = [], {}
    if hr.get("hrrr") is not None:
        h = hr["hrrr"][j]
        i = _idx(h, eta)
        if i is not None and _v(h, "temperature_2m", i) is not None:
            sn, rn, t, wc, vis = (_v(h, "snowfall", i) or 0), (_v(h, "rain", i) or 0), _v(h, "temperature_2m", i), _v(h, "weather_code", i), _v(h, "visibility", i)
            sn3 = sum((_v(h, "snowfall", k) or 0) for k in range(max(0, i - 3), i + 1))
            vals.update(hrrr_snow_in=sn, hrrr_snow_3h=round(sn3, 2), hrrr_temp_f=t, hrrr_wcode=wc)
            if sn >= 0.3:
                tags.append("hrrr_heavy_snow")
            elif sn >= 0.03 or wc in (71, 73, 75, 77, 85, 86):
                tags.append("hrrr_snow")
            elif sn3 >= 0.3:
                tags.append("hrrr_recent_snow")
            if rn > 0.005 and t is not None and t <= 33:
                tags.append("hrrr_freezing_rain")
            if vis is not None and vis < 1609:
                tags.append("hrrr_low_visibility")
        else:
            vals["hrrr"] = "no data at ETA (beyond ~48 h)"
    if hr.get("nbm") is not None:
        h = hr["nbm"][j]
        i = _idx(h, eta)
        if i is not None and _v(h, "precipitation_probability", i) is not None:
            ps, pf, pi = _v(h, "snowfall_probability", i) or 0, _v(h, "freezing_rain_probability", i) or 0, _v(h, "ice_pellets_probability", i) or 0
            vals.update(nbm_p_precip=_v(h, "precipitation_probability", i), nbm_p_snow=ps, nbm_p_frz=pf, nbm_p_pellets=pi)
            if ps >= 60:
                tags.append("nbm_snow_p60")
            elif ps >= 30:
                tags.append("nbm_snow_p30")
            if max(pf, pi) >= 10:
                tags.append("nbm_ice_p10")
        else:
            vals["nbm"] = "no data at ETA"
    return tags, vals


def render(route, depart_utc=None):
    import timeline
    hr = fetch(route)
    L = [f"# High-resolution / probabilistic forecast along {route.meta['name']} ({len(hr['pts'])} points: 10 mi, 3 mi above 5000 ft)"]
    for k, m in hr["meta"].items():
        L.append(f"- {k.upper()} run {m.get('init')} (available {m.get('available')}, data to {m.get('end')})")
    for k, e in hr["errors"].items():
        L.append(f"- {k.upper()} UNAVAILABLE: {e} (temporary error or rate limit: that layer is UNKNOWN, not clear)")
    for k, e in hr.get("stale", {}).items():
        L.append(f"- {k.upper()} STALE: {e} (still evidence, but not the newest run)")
    L.append("- limits: model temperature is air/skin, not pavement; neighbouring-point probabilities are not independent")
    if depart_utc:
        ctx = timeline.build(route, every_mi=25)
        L.append(f"\n## At your ETA, departing {depart_utc:%Y-%m-%d %H:%MZ}")
        flagged = 0
        for j, (mi, p, el) in enumerate(hr["pts"]):
            eta = depart_utc + dt.timedelta(seconds=timeline._leg_seconds(ctx, 0, mi))
            tags, vals = point_tags(hr, j, eta)
            if tags:
                flagged += 1
                L.append(f"- mi {mi:.0f} ({el} ft) ETA {eta:%a %H:%MZ}: {', '.join(tags)} {json.dumps(vals)}")
        if not flagged:
            L.append("- no HRRR snow/freezing-rain and NBM P(snow) < 30%, P(ice) < 10% at any sampled ETA (not proof of a dry road)")
    else:
        L.append("\n## Next 48 h, worst per 20-mi block (HRRR snow total, NBM max P(snow) / P(ice))")
        blocks = {}
        for j, (mi, p, el) in enumerate(hr["pts"]):
            b = int(mi // 20) * 20
            h = hr["hrrr"][j] if hr["hrrr"] is not None else None
            n = hr["nbm"][j] if hr["nbm"] is not None else None
            sn = sum(x or 0 for x in (h.get("snowfall") or [])[:48]) if h is not None else None
            ps = max([x or 0 for x in (n.get("snowfall_probability") or [])[:48]] or [0]) if n is not None else None
            pi = max([max(a or 0, b or 0) for a, b in zip((n.get("freezing_rain_probability") or [])[:48], (n.get("ice_pellets_probability") or [])[:48])] or [0]) if n is not None else None
            cur = blocks.get(b, (None, None, None, 0))
            mx = lambda a, c: c if a is None else a if c is None else max(a, c)  # noqa: E731
            blocks[b] = (mx(cur[0], sn), mx(cur[1], ps), mx(cur[2], pi), max(cur[3], el))
        fmt = lambda v, f: "n/a (layer unavailable)" if v is None else f.format(v)  # noqa: E731
        for b, (sn, ps, pi, el) in sorted(blocks.items()):
            if (sn or 0) >= 0.1 or (ps or 0) >= 20 or (pi or 0) >= 5 or None in (sn, ps, pi):
                L.append(f'- mi {b}-{b + 20} (to {el} ft): HRRR snow {fmt(sn, "{:.1f}in")} / NBM P(snow) {fmt(ps, "{}%")} / P(ice) {fmt(pi, "{}%")}')
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("route")
    ap.add_argument("--depart", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = lib.Route(a.route)
    dep = None
    if a.depart:
        import planner
        from zoneinfo import ZoneInfo
        tz = planner.tz_of(*r.pts[0])
        dep = dt.datetime.strptime(a.depart, "%Y-%m-%d %H:%M").replace(tzinfo=tz).astimezone(dt.timezone.utc)
    if a.json:
        hr = fetch(r)
        print(json.dumps({"meta": hr["meta"], "errors": hr["errors"], "points": [{"mi": mi, "lon": p[0], "lat": p[1], "elev_ft": el} for mi, p, el in hr["pts"]]}))
    else:
        print(render(r, dep))


if __name__ == "__main__":
    t0 = time.time()
    main()

# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""What will the road be like WHEN you get there? ETA-aligned hazard timeline + best departure time.

  uv run tools/timeline.py --route i90wa --depart "2026-12-06 05:30"
  uv run tools/timeline.py --route i70co --best --window-start "2026-12-06 03:00" --window-end "2026-12-06 12:00"
  uv run tools/timeline.py --route i80 --depart "2026-12-11 07:00" --tz America/Denver --json

Times are local to the route's start (departures) and end (arrive-by), derived from the route's own coordinates;
--tz / --end-tz override. Each ETA row is shown in the timezone where that point is.

For each point every ~25 mi: ETA (OSRM drive time scaled by --slow, plus charging stops), forecast AT THAT HOUR
(snowfall, previous 6 h snow, gusts, temperature, precipitation, visibility, from Open-Meteo, up to 16 days ahead),
elevation, sun elevation at that place and time (daylight / dark), plus the current Caltrans chain controls near
that mile. Each point gets hazard tags and a score; --best tries every departure in a window and ranks them.
No API keys.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import camquality  # noqa: E402
import lib  # noqa: E402

WEIGHTS = {"wssi_minor": 1, "wssi_moderate": 3, "wssi_major": 8, "beyond_forecast": 2, "rain": 1, "heavy_rain": 3, "chains_unknown": 2, "road_closed_at_eta": 10, "lane_closure_at_eta": 1, "heavy_snow": 6, "snow": 3, "recent_snow": 2, "freezing_rain_risk": 5, "ice_risk": 3, "wind": 3, "high_wind": 6,
           "low_visibility": 4, "dark_mountain": 3, "dark": 1, "chains_now": 4, "closed_now": 8,
           # high-resolution / probabilistic / DOT road-forecast layers (dense points; see shortrange.py, roadwx.py)
           "hrrr_heavy_snow": 6, "hrrr_snow": 3, "hrrr_recent_snow": 2, "hrrr_freezing_rain": 6, "hrrr_low_visibility": 3,
           "nbm_snow_p30": 2, "nbm_snow_p60": 4, "nbm_ice_p10": 4, "udot_slush": 4, "udot_snow_ice": 8, "udot_unknown": 1, "vis_unknown": 1,
           "wssip_moderate_p30": 3, "wssip_major_p20": 5, "radar_snow_now": 4, "radar_heavy_now": 6, "udot_rwa": 3}

# Decision classes (for a rear-wheel-drive car without chains or snow tires): any VETO tag on the trip = NO-GO.
VETO = {"closed_now", "road_closed_at_eta", "chains_now", "udot_snow_ice", "hrrr_heavy_snow", "hrrr_freezing_rain",
        "freezing_rain_risk", "heavy_snow", "wssi_major", "nbm_ice_p10"}
CAUTION = {"snow", "hrrr_snow", "nbm_snow_p60", "udot_slush", "wssi_moderate", "high_wind", "low_visibility", "hrrr_low_visibility",
           "ice_risk", "recent_snow", "hrrr_recent_snow", "nbm_snow_p30", "wssi_minor", "wind", "heavy_rain", "lane_closure_at_eta",
           "wssip_moderate_p30", "wssip_major_p20", "radar_snow_now", "radar_heavy_now", "udot_rwa"}
# What each vehicle setup can handle: these veto tags drop to CAUTION for it (closures, R-3/HT, freezing rain and
# ice-pellet risk stay vetoes for everyone). R-2 exempts 4WD/AWD with snow tires on all four wheels.
VEHICLES = {
    "rwd_no_chains": set(),
    "carries_chains": {"chains_now"},
    "awd_snow_tires": {"chains_now", "udot_snow_ice"},
    "awd_snow_tires_chains": {"chains_now", "udot_snow_ice", "heavy_snow", "hrrr_heavy_snow", "wssi_major"},
}
VEHICLE_LABEL = {"rwd_no_chains": "RWD/2WD car, no chains or snow tires", "carries_chains": "2WD car carrying chains (willing to chain up)",
                 "awd_snow_tires": "AWD/4WD with snow tires on all four wheels",
                 "awd_snow_tires_chains": "AWD/4WD with snow tires, carrying chains"}
UDOT_UNKNOWN_H = 6  # UDOT 'Unknown' within this many hours of now = missing evidence; further out = beyond its issuance
UNKNOWN = {"beyond_forecast", "chains_unknown", "udot_unknown", "vis_unknown"}


def forecast(points):
    """Hourly forecast for many points: Open-Meteo in one call (16 days); if it is down or rate-limited, the official
    NWS gridded forecast per point (free, no key, ~7 days). points = [(lon, lat)]."""
    try:
        return _open_meteo(points)
    except Exception:  # noqa: BLE001
        out = []
        for p in points:
            try:
                out.append(lib.nws_grid_hourly(p[1], p[0]))
            except Exception:  # noqa: BLE001  (that point becomes 'beyond_forecast', never 'clear')
                out.append({"hourly": {}, "elevation": 0, "source": "none"})
        return out


def _open_meteo(points):
    lats = ",".join(f"{p[1]:.4f}" for p in points)
    lons = ",".join(f"{p[0]:.4f}" for p in points)
    d = lib.get(timeout=30, retries=2, url=(
        f"https://api.open-meteo.com/v1/forecast?latitude={lats}&longitude={lons}"
        "&hourly=temperature_2m,precipitation,rain,snowfall,wind_gusts_10m,visibility,weather_code"
        "&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch&forecast_days=16&timezone=UTC"))
    return d if isinstance(d, list) else [d]


def chain_now(route):
    """Car-relevant chain controls right now: [(route_mile, status, where)]. Empty outside California."""
    if "CA" not in route.meta.get("states", []):
        return []
    import conditions
    try:
        return [(c["mi"], c["status"], f'{c["route"]} {c["where"]}') for c in conditions.chain_controls(route)
                if c["status"] in conditions.CAR_RELEVANT or c["status"] == "FEED_DOWN"]
    except Exception:  # noqa: BLE001
        return []


SLOW_DEFAULT = 1.1  # OSRM drive time x 1.1 for winter driving: ONE default shared by plan_route and drive_timeline
STOP_EVERY_MI, STOP_MIN = 150, 25  # generic charging/food stop model (exact EV charging times: ev_charge_plan)


def assumptions(ctx) -> str:
    return (f"timing assumptions: router drive time x {ctx['slow']:g} (winter), plus a {ctx['stop_min']:g}-min stop every "
            f"{ctx['stop_every_mi']:g} mi (generic charge/food; exact Supercharger times: ev_charge_plan). Both plan_route and "
            "drive_timeline use these; a low score is not a safety clearance, read the verdict.")


def build(route_key, every_mi=25, slow=SLOW_DEFAULT, stop_every_mi=STOP_EVERY_MI, stop_min=STOP_MIN, hires=False):
    """Precompute route samples + forecast (independent of departure time) so many departures are cheap to score."""
    r = route_key if isinstance(route_key, lib.Route) else lib.Route(route_key)
    pts = r.sample(every_mi)
    fc = forecast([p for _, p in pts])
    try:
        import conditions
        cl = conditions.closures(r)
    except Exception:  # noqa: BLE001
        cl = []
    ctx = {"route": r, "pts": pts, "fc": fc, "slow": slow, "stop_every_mi": stop_every_mi, "stop_min": stop_min,
           "chains": chain_now(r), "closures": cl, "text_now": text_now(r), "missing": {}}
    if hires:
        add_hires(ctx)
    return ctx


def add_hires(ctx):
    """Attach dense HRRR + NBM (shortrange) and UDOT road forecasts (roadwx) to a ctx. Failures are recorded in
    ctx['missing'] so the verdict can say UNKNOWN instead of treating a dead layer as clear."""
    r = ctx["route"]
    try:
        import shortrange
        ctx["hr"] = shortrange.fetch(r)
        for k, e in ctx["hr"]["errors"].items():
            ctx["missing"][k] = e
    except Exception as e:  # noqa: BLE001
        ctx["missing"]["hrrr"] = ctx["missing"]["nbm"] = f"{type(e).__name__}: {str(e)[:100]}"
    try:
        import hazards
        ctx["wssip"] = hazards.wssi_prob(r)
    except Exception as e:  # noqa: BLE001
        ctx["missing"]["wssi_p"] = f"{type(e).__name__}: {str(e)[:100]}"
    if "UT" in r.meta.get("states", []):
        try:
            import roadwx
            rows = roadwx.udot_forecast(r)
            ctx["udot"] = [x for x in rows if not x.get("error")]
            try:
                a = roadwx.udot_rwa(r)
                if a.get("on_route") and a.get("window"):
                    ctx["rwa"] = a
            except Exception as e:  # noqa: BLE001
                ctx["missing"]["udot_rwa"] = f"{type(e).__name__}: {str(e)[:100]}"
            errs = [x for x in rows if x.get("error")]
            if errs and not ctx["udot"]:
                ctx["missing"]["udot"] = errs[0]["error"]
        except Exception as e:  # noqa: BLE001
            ctx["missing"]["udot"] = f"{type(e).__name__}: {str(e)[:100]}"
    return ctx


def add_radar(ctx):
    """MRMS radar precip along the route NOW (for departures within ~3 h). Radar is not pavement and misses shallow
    mountain snow under the beam: it can add caution, never clear a road."""
    try:
        import liveradar
        sm = liveradar.build(ctx["route"].key)
        ctx["radar"] = {"segments": sm["segments"], "time": sm["radar_time_utc"], "age_min": sm["age_min"]}
        if sm.get("stale"):
            ctx["missing"]["radar"] = f'MRMS radar {sm["age_min"]:.0f} min old'
    except Exception as e:  # noqa: BLE001
        ctx["missing"]["radar"] = f"{type(e).__name__}: {str(e)[:100]}"
    return ctx


def text_now(route):
    """Mountain items from the Caltrans highway text report: [(kind, dir)] for CLOSED/HT/R-2/R-3."""
    if "CA" not in route.meta.get("states", []):
        return []
    import conditions
    out = []
    for rt in (route.meta.get("highways") or {}).get("CA", []):
        try:
            out += [(i["kind"], i["dir"]) for i in conditions.text_items(conditions.caltrans_text(rt))
                    if i["mountain"] and i["kind"] in ("CLOSED", "HT", "R-2", "R-3") and conditions.on_route(route, i)]
        except Exception:  # noqa: BLE001
            pass
    return out


def planner_state(p):
    """US state at a (lon, lat) point (lib.state_at: Census boundaries, any state)."""
    return lib.state_at(*p)


def heading(ctx, mi):
    """Compass travel direction ('East'/'West'/'North'/'South') at a route mile."""
    pts = ctx["pts"]
    i = min(range(len(pts)), key=lambda k: abs(pts[k][0] - mi))
    a, b = pts[max(0, i - 1)][1], pts[min(len(pts) - 1, i + 1)][1]
    dx, dy = b[0] - a[0], b[1] - a[1]
    return ("East" if dx > 0 else "West") if abs(dx) >= abs(dy) else ("North" if dy > 0 else "South")


def _hour_index(times, t_utc):
    key = t_utc.strftime("%Y-%m-%dT%H:00")
    try:
        return times.index(key)
    except ValueError:
        return None


def every_half(ctx):
    p = ctx["pts"]
    return max(5, (p[1][0] - p[0][0]) / 2) if len(p) > 1 else 15


def _leg_seconds(ctx, from_mi, to_mi):
    r = ctx["route"]
    sec_per_mi = r.hours * 3600 * ctx["slow"] / r.miles
    d = to_mi - from_mi
    stops = int(d // ctx["stop_every_mi"]) if ctx["stop_every_mi"] else 0
    dwell = sum(m * 60 for smi, m in ctx.get("dwell", []) if from_mi < smi < to_mi)  # planned midway stops passed on the way
    return d * sec_per_mi + stops * ctx["stop_min"] * 60 + dwell


def evaluate(ctx, depart_utc: dt.datetime, from_mi: float = 0, to_mi: float | None = None) -> dict:
    """Score one leg [from_mi, to_mi] of the route leaving from_mi at depart_utc (default: the whole route)."""
    r, rows, total = ctx["route"], [], 0
    to_mi = r.miles if to_mi is None else to_mi
    now = dt.datetime.now(dt.timezone.utc)
    for (mi, p), w in zip(ctx["pts"], ctx["fc"]):
        if mi < from_mi - 1e-6 or mi > to_mi + 1e-6:
            continue
        eta = depart_utc + dt.timedelta(seconds=_leg_seconds(ctx, from_mi, mi))
        h = w.get("hourly", {})
        i = _hour_index(h.get("time", []), eta)
        elev_ft = round((w.get("elevation") or 0) * 3.281)
        sun = camquality.sun_elevation(p[1], p[0], eta)
        tags = []
        if i is None:
            tags.append("beyond_forecast")
            snow = snow6 = gust = temp = precip = rain = vis = None
        else:
            g = lambda k: h[k][i] if h.get(k) and h[k][i] is not None else 0  # noqa: E731
            snow, gust, temp, precip, rain, vis = g("snowfall"), g("wind_gusts_10m"), g("temperature_2m"), g("precipitation"), g("rain"), None
            vv = h.get("visibility") or []
            vis = vv[i] if i < len(vv) and vv[i] is not None and 0 <= vv[i] < 1e6 else None  # missing/sentinel = UNKNOWN, never unlimited
            snow6 = sum((h["snowfall"][j] or 0) for j in range(max(0, i - 6), i + 1))
            if snow >= 0.4:
                tags.append("heavy_snow")
            elif snow >= 0.05:
                tags.append("snow")
            elif snow6 >= 1.0:
                tags.append("recent_snow")
            if rain > 0.01 and temp <= 33:
                tags.append("freezing_rain_risk")
            elif rain >= 0.25:
                tags.append("heavy_rain")
            elif rain >= 0.02:
                tags.append("rain")
            elif temp <= 32 and (snow6 > 0 or precip > 0):
                tags.append("ice_risk")
            if gust >= 55:
                tags.append("high_wind")
            elif gust >= 40:
                tags.append("wind")
            if vis is not None and vis < 1609:
                tags.append("low_visibility")
            elif vis is None and elev_ft >= 4000 and (eta - now).total_seconds() < 72 * 3600:
                tags.append("vis_unknown")  # e.g. the NWS fallback grid has no visibility here
        if sun < -6:
            tags.append("dark_mountain" if elev_ft >= 4500 else "dark")
        feed_down = any(c[1] == "FEED_DOWN" for c in ctx["chains"])
        near = [c for c in ctx["chains"] if c[0] is not None and abs(c[0] - mi) <= 12]
        if feed_down and "CA" in r.meta.get("states", []) and abs((eta - now).total_seconds()) < 8 * 3600 and elev_ft >= 3000:
            tags.append("chains_unknown")
        if near and abs((eta - now).total_seconds()) < 8 * 3600:  # live controls only mean something for near-term ETAs
            tags.append("closed_now" if any(c[1] in ("R-3", "HT") for c in near) else "chains_now")
        if ctx.get("text_now") and elev_ft >= 4000 and abs((eta - now).total_seconds()) < 6 * 3600 and planner_state(p) == "CA":
            hd = heading(ctx, mi)
            for kind, d in ctx["text_now"]:
                if not d or d == hd:
                    t = "closed_now" if kind in ("CLOSED", "HT", "R-3") else "chains_now"
                    if t not in tags:
                        tags.append(t)
        te = eta.timestamp()
        for x in ctx.get("closures", []):
            if abs(x["mi"] - mi) <= every_half(ctx) and (x["start"] or 0) - 1800 <= te <= (x["end"] or (1e12 if x["indefinite"] else 0)) + 1800:
                t = "road_closed_at_eta" if x["type"] == "Full" else "lane_closure_at_eta"
                if t not in tags:
                    tags.append(t)
        for ws, we, sp in ctx.get("wssi", []):  # NOAA Winter Storm Severity Index (impact-based), days 1-3
            if ws <= eta < we:
                imp = next((v for a, b, v in sp if a - 5 <= mi <= b + 5), "").lower()
                t = {"minor": "wssi_minor", "moderate": "wssi_moderate", "major": "wssi_major", "extreme": "wssi_major"}.get(imp)
                if t:
                    tags.append(t)
        score = sum(WEIGHTS.get(t, 0) for t in tags)
        total += score
        rows.append({"mi": round(mi), "lat": round(p[1], 3), "lon": round(p[0], 3), "elev_ft": elev_ft, "eta_utc": eta.isoformat(timespec="minutes"),
                     "sun_elev": round(sun), "snow_in_hr": snow, "snow_6h": snow6 and round(snow6, 1), "gust_mph": gust, "temp_f": temp,
                     "vis_mi": round(vis / 1609, 1) if vis is not None else "unknown", "chains_near_now": [f"{c[2]} {c[1]}" for c in near], "tags": tags, "score": score})
    if ctx.get("hr") or ctx.get("udot") or ctx.get("wssip") or ctx.get("radar") or ctx.get("rwa"):
        total += _hires_rows(ctx, depart_utc, from_mi, to_mi, rows)
    arrive = depart_utc + dt.timedelta(seconds=_leg_seconds(ctx, from_mi, to_mi))
    dark_mi = sum(1 for x in rows if "dark" in x["tags"] or "dark_mountain" in x["tags"]) * ((to_mi - from_mi) / max(1, len(rows)))
    return {"route": r.key, "from_mi": round(from_mi), "to_mi": round(to_mi), "depart_utc": depart_utc.isoformat(timespec="minutes"), "arrive_utc": arrive.isoformat(timespec="minutes"),
            "score": total, "dark_miles": round(dark_mi), "worst": sorted(rows, key=lambda x: -x["score"])[:5], "points": rows}


def _hires_rows(ctx, depart_utc, from_mi, to_mi, rows) -> int:
    """Dense-point rows (HRRR, NBM, UDOT road forecast) at each ETA; appended to rows, returns their score."""
    import shortrange
    import roadwx
    hr, udot, total = ctx.get("hr"), ctx.get("udot") or [], 0
    now = dt.datetime.now(dt.timezone.utc)
    pts = hr["pts"] if hr else [(mi, p, None) for mi, p in ctx["pts"]]
    u_lo = min((x["start"] for x in udot if x.get("start")), default=None)
    u_hi = max((x["end"] for x in udot if x.get("end")), default=None)
    for j, (mi, p, el) in enumerate(pts):
        if mi < from_mi - 1e-6 or mi > to_mi + 1e-6:
            continue
        eta = depart_utc + dt.timedelta(seconds=_leg_seconds(ctx, from_mi, mi))
        tags, vals = shortrange.point_tags(hr, j, eta) if hr else ([], {})
        if udot and u_lo and u_lo <= eta.strftime("%Y-%m-%dT%H:%MZ") < u_hi:
            u = roadwx.udot_at(udot, mi, eta)
            if u:
                vals["udot"] = f'{u["forecast"] or "?"} ({u["roadway"]}, issued {u["issued"]})'
                if u["rank"] is None and (eta - now).total_seconds() > UDOT_UNKNOWN_H * 3600:
                    vals["udot_beyond"] = True  # 'Unknown' past UDOT's issued horizon: tentative, not missing evidence
                else:
                    t = {2: "udot_slush", 3: "udot_snow_ice", None: "udot_unknown"}.get(u["rank"])
                    if t:
                        tags.append(t)
        rwa = ctx.get("rwa")
        if rwa and rwa["window"][0] <= eta < rwa["window"][1] and planner_state(p) == "UT" \
                and ((el or 0) >= 5000 or any("entire route" in x.lower() for x in rwa["on_route"])):
            tags.append("udot_rwa")  # UDOT forecaster's alert names this highway: caution even when segment rows say Unknown
            vals["udot_rwa"] = "; ".join(rwa["on_route"])[:160]
        if ctx.get("wssip"):
            import hazards
            pw = hazards.wssip_at(ctx["wssip"], mi, eta)
            if pw:
                vals["wssi_p"] = pw
                if max(pw.get("major", 0), pw.get("extreme", 0)) >= 20:
                    tags.append("wssip_major_p20")
                elif max(pw.get("moderate", 0), pw.get("major", 0)) >= 30:
                    tags.append("wssip_moderate_p30")
        if ctx.get("radar") and abs((eta - now).total_seconds()) < 2 * 3600:
            for sg in ctx["radar"]["segments"]:
                if sg["from_mi"] - 3 <= mi <= sg["to_mi"] + 3:
                    vals["radar_now"] = f'{sg["intensity"]} {sg["type"]} ({sg["max_dbz"]} dBZ)'
                    if sg["type"] != "rain" or (el or 0) >= 4500:
                        tags.append("radar_heavy_now" if sg["intensity"].startswith(("heavy", "very heavy")) else "radar_snow_now")
                    break
        score = sum(WEIGHTS.get(t, 0) for t in tags)
        total += score
        rows.append({"mi": round(mi, 1), "lat": round(p[1], 3), "lon": round(p[0], 3), "elev_ft": el or 0, "eta_utc": eta.isoformat(timespec="minutes"),
                     "layer": "hires", "tags": tags, "score": score, **vals})
    return total


def verdict(ctx, legs) -> dict:
    """Decision for one plan (list of evaluate() results), for a RWD car without chains/snow tires:
    NO-GO (any veto) > UNKNOWN (missing evidence where it matters) > CAUTION > TENTATIVE (beyond short-range and DOT
    horizons: forecast-only) > VERIFIED OPENING (every layer present and clean on mountain stretches)."""
    now = dt.datetime.now(dt.timezone.utc)
    relaxed = VEHICLES.get(ctx.get("vehicle") or "rwd_no_chains", set())
    veto, unknown, caution, tentative = [], [], [], []
    mountain = lambda x: (x.get("elev_ft") or 0) >= 4500  # noqa: E731
    for e in legs:
        for x in e["points"]:
            tg = set(x["tags"])
            for t in tg & VETO:
                (caution if t in relaxed else veto).append(f'mi {x["mi"]:.0f} {t}')
            for t in tg & UNKNOWN:
                if mountain(x) or t != "udot_unknown":
                    unknown.append(f'mi {x["mi"]:.0f} {t}')
            for t in tg & CAUTION:
                if mountain(x) or t not in ("wind", "heavy_rain"):
                    caution.append(f'mi {x["mi"]:.0f} {t}')
            if x.get("layer") == "hires" and mountain(x):
                eta = dt.datetime.fromisoformat(x["eta_utc"])
                if "hrrr" in x and "no data" in str(x["hrrr"]):
                    tentative.append(f'mi {x["mi"]:.0f} beyond HRRR (~48 h)')
                if "nbm" in x and "no data" in str(x["nbm"]):
                    unknown.append(f'mi {x["mi"]:.0f} no NBM at ETA')
                if x.get("udot_beyond"):
                    tentative.append(f'mi {x["mi"]:.0f} beyond UDOT road-forecast issuance')
                elif "UT" in ctx["route"].meta.get("states", []) and ctx.get("udot") is not None and "udot" not in x \
                        and (eta - now).total_seconds() < 20 * 3600 and planner_state((x["lon"], x["lat"])) == "UT":
                    tentative.append(f'mi {x["mi"]:.0f} outside UDOT road forecast')
    near = min((dt.datetime.fromisoformat(e["depart_utc"]) for e in legs), default=now)
    for k, err in ctx.get("missing", {}).items():
        if k == "udot" and "UT" not in ctx["route"].meta.get("states", []):
            continue
        if k == "hrrr" and (near - now).total_seconds() > 48 * 3600:
            continue
        if k == "radar" and (near - now).total_seconds() > 3 * 3600:
            continue
        if k == "udot_rwa":
            tentative.append(f"UDOT Road Weather Alert unreadable ({err[:40]})")
            continue
        unknown.append(f"{k.upper()} layer unavailable ({err[:60]})")

    for k, msg in ((ctx.get("hr") or {}).get("stale") or {}).items():
        tentative.append(f"{k.upper()} stale: {msg[:90]}")
    if "hr" not in ctx and not ctx.get("missing"):  # fast mode: the hires layers were never attempted
        tentative.append("high-resolution layers not checked (detail=fast)")

    def uniq(a):
        return list(dict.fromkeys(a))
    veto, unknown, caution, tentative = uniq(veto), uniq(unknown), uniq(caution), uniq(tentative)
    if veto:
        v = "NO-GO"
    elif unknown:
        v = "UNKNOWN"
    elif caution:
        v = "CAUTION"
    elif tentative:
        v = "TENTATIVE"
    else:
        v = "VERIFIED OPENING"
    return {"verdict": v, "vehicle": ctx.get("vehicle") or "rwd_no_chains", "veto": veto[:12], "unknown": unknown[:12], "caution": caution[:12], "tentative": tentative[:6]}


def delay_sensitivity(ctx, legs, delays_h=(1, 2, 3)) -> list[dict]:
    """Re-score every leg with each delay (pickup / charging / traffic): [{delay_h, score, verdict, new_vetoes}]."""
    base = verdict(ctx, legs)
    out = []
    for d in delays_h:
        moved = [evaluate(ctx, dt.datetime.fromisoformat(e["depart_utc"]) + dt.timedelta(hours=d), e["from_mi"], e["to_mi"]) for e in legs]
        v = verdict(ctx, moved)
        out.append({"delay_h": d, "score": sum(m["score"] for m in moved), "verdict": v["verdict"],
                    "new_vetoes": [x for x in v["veto"] if x not in base["veto"]][:6]})
    return out


def best(ctx, start_utc, end_utc, step_min=60, arrive_by_utc=None):
    out = []
    t = start_utc
    while t <= end_utc:
        e = evaluate(ctx, t)
        if arrive_by_utc is None or dt.datetime.fromisoformat(e["arrive_utc"]) <= arrive_by_utc:
            out.append(e)
        t += dt.timedelta(minutes=step_min)
    return sorted(out, key=lambda e: (e["score"], e["dark_miles"], e["arrive_utc"]))


def overnight_towns(route, auto=True):
    """Candidate overnight towns on this route: (name, route mile). Configured towns (overnight.json) plus, so any
    route can be split, every town with a Supercharger within 3 mi of the route (they have lodging and charging)."""
    cfg = lib._cfg("overnight.json")
    out, names = [], set()
    for t in cfg.get("towns", []):
        off, mi = route.locate(tuple(t["lonlat"]))
        if off <= cfg.get("max_off_mi", 5) and 60 < mi < route.miles - 60:
            out.append((t["name"], mi))
            names.add(t["name"].split(",")[0].strip().lower())
    if auto:
        try:
            import superchargers
            xs, ys = [p[0] for p in route.pts], [p[1] for p in route.pts]
            box = (min(xs) - 0.2, min(ys) - 0.2, max(xs) + 0.2, max(ys) + 0.2)
            for s in superchargers.sites():
                g, a = s.get("gps") or {}, s.get("address") or {}
                lon, lat = g.get("longitude"), g.get("latitude")
                if lon is None or not (box[0] <= lon <= box[2] and box[1] <= lat <= box[3]):
                    continue
                city = (a.get("city") or "").strip()
                if not city or city.lower() in names:
                    continue
                off, mi = route.locate((lon, lat), stride=3)
                if off <= 3 and 60 < mi < route.miles - 60:
                    names.add(city.lower())
                    out.append((f'{city}, {a.get("state", "")}'.strip(", "), mi))
        except Exception:  # noqa: BLE001  (no auto towns: the configured ones still apply)
            pass
    return sorted(out, key=lambda x: x[1])


def _snap(ctx, mi):
    """Snap a town mile to the nearest sampled point so legs split cleanly."""
    return min((p[0] for p in ctx["pts"]), key=lambda m: abs(m - mi))


def best_two_day(ctx, day1_start, day1_end, day2_start, day2_end, step_min=60, arrive_by_utc=None,
                 daylight_only=True, max_day_hours=11.0, towns=None):
    """Rank (day-1 departure, overnight town, day-2 departure) plans. Each leg must fit max_day_hours; with
    daylight_only, plans that put any sampled point of either leg in darkness are dropped (score still ranks the rest)."""
    r = ctx["route"]
    towns = towns if towns is not None else overnight_towns(r)
    plans = []
    for name, mi_raw in towns:
        mi = _snap(ctx, mi_raw)
        if _leg_seconds(ctx, 0, mi) / 3600 > max_day_hours or _leg_seconds(ctx, mi, r.miles) / 3600 > max_day_hours:
            continue
        legs1, legs2 = [], []
        t = day1_start
        while t <= day1_end:
            legs1.append(evaluate(ctx, t, 0, mi)); t += dt.timedelta(minutes=step_min)
        t = day2_start
        while t <= day2_end:
            e = evaluate(ctx, t, mi, r.miles)
            if arrive_by_utc is None or dt.datetime.fromisoformat(e["arrive_utc"]) <= arrive_by_utc:
                legs2.append(e)
            t += dt.timedelta(minutes=step_min)
        for a in legs1:
            for b in legs2:
                if dt.datetime.fromisoformat(b["depart_utc"]) < dt.datetime.fromisoformat(a["arrive_utc"]) + dt.timedelta(hours=8):
                    continue  # need a real night's rest
                dark = a["dark_miles"] + b["dark_miles"]
                if daylight_only and dark > 0:
                    continue
                plans.append({"route": r.key, "overnight": name, "overnight_mi": round(mi), "day1": a, "day2": b,
                              "score": a["score"] + b["score"], "dark_miles": dark})
    return sorted(plans, key=lambda p: (p["score"], p["dark_miles"], p["day2"]["arrive_utc"]))


def zone_at(x: dict | None, fallback):
    """Timezone where a timeline point is (falls back when the point has no coordinates)."""
    if not x or x.get("lon") is None or x.get("lat") is None:
        return fallback
    return ZoneInfo(lib.tz_name(x["lon"], x["lat"]))


def render_two_day(plans, tz, end_tz, top=8):
    if not plans:
        return "No two-day plan fits (check windows, arrive-by, daylight_only and max_day_hours)."
    L = [f"Two-day plans ranked (lower score = safer), {plans[0]['route']}:", "",
         "| day 1 leave | overnight | arrive | day 2 leave | arrive | score | dark mi | worst stretch |", "|---|---|---|---|---|---|---|---|"]
    for p in plans[:top]:
        w = max(p["day1"]["worst"] + p["day2"]["worst"], key=lambda x: x["score"], default=None)
        ws = f'mi {w["mi"]} ({w["elev_ft"]} ft): {", ".join(w["tags"]) or "ok"}' if w else "ok"
        L.append(f'| {fmt_local(p["day1"]["depart_utc"], tz, True)} | {p["overnight"]} (mi {p["overnight_mi"]}) | '
                 f'{fmt_local(p["day1"]["arrive_utc"], zone_at((p["day1"].get("points") or [None])[-1], tz))} | '
                 f'{fmt_local(p["day2"]["depart_utc"], zone_at((p["day2"].get("points") or [None])[0], end_tz))} | {fmt_local(p["day2"]["arrive_utc"], end_tz, True)} | '
                 f'{p["score"]} | {p["dark_miles"]} | {ws} |')
    return "\n".join(L)


def fmt_local(iso, tz, label=False):
    t = dt.datetime.fromisoformat(iso).astimezone(tz)
    return t.strftime("%a %H:%M") + (f" {t.tzname()}" if label else "")


def chain_summary(items):
    if not items:
        return []
    codes = [x.rsplit(" ", 1)[-1] for x in items]
    parts = [f"{codes.count(c)}x {c}" for c in ("HT", "R-3", "R-2", "R-1") if c in codes]
    return [f"chains now: {', '.join(parts)}"]


def render(e, tz, end_tz=None):
    end_tz = end_tz or tz
    L = [f'**{e["route"]}**: leave {fmt_local(e["depart_utc"], tz, True)}, arrive {fmt_local(e["arrive_utc"], end_tz, True)}, '
         f'hazard score {e["score"]}, ~{e["dark_miles"]} mi in darkness. "chains now" = controls in effect at this moment '
         f'(they only count toward the score when the ETA is within 8 h).', "",
         "| mi | elev ft | ETA (local) | snow/h | 6h snow | gust | °F | vis mi | hazards |", "|---|---|---|---|---|---|---|---|---|"]
    for x in e["points"]:
        zone = zone_at(x, tz)
        g = lambda k: "-" if x.get(k) is None else x[k]  # noqa: E731  (high-res rows carry only their own layers)
        extra = [f"{k}={x[k]}" for k in ("hrrr", "nbm", "udot", "udot_rwa") if x.get(k)]
        L.append(f'| {x["mi"]} | {g("elev_ft")} | {fmt_local(x["eta_utc"], zone, True)} | {g("snow_in_hr")} | {g("snow_6h")} | '
                 f'{g("gust_mph")} | {g("temp_f")} | {g("vis_mi")} | '
                 f'{", ".join(x.get("tags", []) + chain_summary(x.get("chains_near_now") or []) + extra) or "ok"} |')
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route", required=True, help="route key from config/routes.json")
    ap.add_argument("--depart", help="local departure 'YYYY-MM-DD HH:MM'")
    ap.add_argument("--tz", default="", help="timezone of departure times (default: the route start's)")
    ap.add_argument("--end-tz", default="", help="timezone of arrive-by / day-2 times (default: the route end's)")
    ap.add_argument("--slow", type=float, default=1.1, help="multiply OSRM drive time (winter, default 1.1)")
    ap.add_argument("--stop-every-mi", type=float, default=150, help="charging/fuel stop every N miles (0 = none)")
    ap.add_argument("--stop-min", type=float, default=25)
    ap.add_argument("--best", action="store_true", help="rank departures in --window-start..--window-end")
    ap.add_argument("--window-start")
    ap.add_argument("--window-end")
    ap.add_argument("--step-min", type=int, default=60)
    ap.add_argument("--arrive-by", help="local (end tz) 'YYYY-MM-DD HH:MM' deadline")
    ap.add_argument("--two-day", action="store_true", help="rank day-1 departure x overnight town x day-2 departure")
    ap.add_argument("--day2-start")
    ap.add_argument("--day2-end")
    ap.add_argument("--allow-dark", action="store_true", help="two-day: keep plans with driving in darkness")
    ap.add_argument("--max-day-hours", type=float, default=11.0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    key = a.route
    stz, ez = lib.route_tz(lib.load_routes()[key]) if key in lib.load_routes() else ("UTC", "UTC")
    tz, etz = ZoneInfo(a.tz or stz), ZoneInfo(a.end_tz or ez)
    parse = lambda s, z: dt.datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=z).astimezone(dt.timezone.utc)  # noqa: E731
    ctx = build(key, slow=a.slow, stop_every_mi=a.stop_every_mi, stop_min=a.stop_min)
    if a.two_day:
        res = best_two_day(ctx, parse(a.window_start, tz), parse(a.window_end, tz), parse(a.day2_start, etz), parse(a.day2_end, etz),
                           a.step_min, parse(a.arrive_by, etz) if a.arrive_by else None, not a.allow_dark, a.max_day_hours)
        if a.json:
            print(json.dumps([{"overnight": p["overnight"], "score": p["score"], "dark_miles": p["dark_miles"],
                               "day1": {k: v for k, v in p["day1"].items() if k != "points"},
                               "day2": {k: v for k, v in p["day2"].items() if k != "points"}} for p in res[:20]], indent=1))
            return
        towns = ", ".join(f"{n} (mi {round(m)})" for n, m in overnight_towns(ctx["route"]))
        print(f"Overnight candidates on {key}: {towns or 'none'}\n")
        print(render_two_day(res, tz, etz))
        if res:
            print("\nBest plan, day 2 in detail:\n")
            print(render(res[0]["day2"], etz, etz))
        return
    if a.best:
        res = best(ctx, parse(a.window_start, tz), parse(a.window_end, tz), a.step_min, parse(a.arrive_by, etz) if a.arrive_by else None)
        if a.json:
            print(json.dumps([{k: v for k, v in e.items() if k != "points"} for e in res], indent=1))
            return
        if not res:
            print("No departure in that window meets the arrive-by deadline.")
            return
        print(f"Departures ranked (lower score = safer), {key}:\n")
        print("| leave | arrive | score | dark mi | worst stretch |\n|---|---|---|---|---|")
        for e in res:
            w = e["worst"][0] if e["worst"] and e["worst"][0]["score"] else None
            print(f'| {fmt_local(e["depart_utc"], tz, True)} | {fmt_local(e["arrive_utc"], etz, True)} | {e["score"]} | {e["dark_miles"]} | '
                  + (f'mi {w["mi"]} ({w["elev_ft"]} ft): {", ".join(w["tags"])}' if w else "none") + " |")
        print("\nBest option in detail:\n")
        print(render(res[0], tz, etz))
        return
    if not a.json:  # one departure: affordable to add the dense high-resolution layers plan_route uses
        try:
            add_hires(ctx)
        except Exception as ex:  # noqa: BLE001
            ctx["missing"]["hires"] = f"{type(ex).__name__}: {str(ex)[:100]}"
    e = evaluate(ctx, parse(a.depart, tz))
    if a.json:
        print(json.dumps(e, indent=1))
        return
    print(render(e, tz, etz))
    v = verdict(ctx, [e])
    print(f"\nVERDICT: **{v['verdict']}**" + "".join(f"\n  {k}: {'; '.join(v[k])}" for k in ("veto", "unknown", "caution", "tentative") if v[k]))
    ds = delay_sensitivity(ctx, [e])
    print("if delayed: " + "; ".join(f'+{d["delay_h"]}h -> {d["verdict"]} (score {d["score"]})'
                                     + (f' NEW: {", ".join(d["new_vetoes"][:3])}' if d["new_vetoes"] else "") for d in ds))
    print(assumptions(ctx))


if __name__ == "__main__":
    main()

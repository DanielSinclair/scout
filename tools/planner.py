# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""General multi-day route planner: any origin/destination, any number of days, fixed or auto-chosen overnight
stops, extra candidate towns, midway stops with dwell time, and per-day departure windows.

  uv run tools/planner.py --route i70co --start-date 2026-12-10 --window 07:00-11:00 --days 0
  uv run tools/planner.py --origin "Sacramento, CA" --destination "Reno, NV" --start-date 2026-12-10 --window 08:00-10:00
  uv run tools/planner.py --origin "Boise, ID" --destination "Sacramento, CA" --via "Reno, NV" \\
      --overnight "Winnemucca, NV" --stops "Elko, NV:40" --start-date 2026-12-10 --window 08:00-10:00

A route key or origin + destination is required (there is no default route).
  uv run tools/planner.py --route ca70 --day-windows "2026-12-10 08:00-11:00; 2026-12-12 07:00-10:00" \\
      --candidates "Battle Mountain, NV; Fernley, NV"

Scoring reuses timeline.evaluate (snow, ice, freezing rain, wind, visibility, darkness in the mountains, live chain
controls near-term, closures at the ETA). Lower score = safer. With daylight_only, any dark sampled point drops a plan.
"""
from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import os
import re
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
import timeline  # noqa: E402

MOUNTAIN_CC = [2, 3, 6, 7, 8, 9, 10]   # Caltrans districts with winter chain-control checkpoints


# ---------- geography ----------
def state_of(lon, lat):
    """Two-letter US state at a point (any of the 50 states + DC; lib.state_at, Census boundaries)."""
    return lib.state_at(lon, lat)


def tz_of(lon, lat) -> ZoneInfo:
    """Timezone at a point, anywhere in the US (lib.tz_name)."""
    return ZoneInfo(lib.tz_name(lon, lat))


def geocode(q: str):
    """(lon, lat, label) for 'City, ST' or 'lat,lon'."""
    import superchargers
    return superchargers.geocode(q)


def split_list(s: str) -> list[str]:
    return [x.strip() for x in re.split(r"[;|\n]", s or "") if x.strip()]


# ---------- route ----------
def adhoc_route(origin, destination, via=()):
    o, d = geocode(origin), geocode(destination)
    vs = [geocode(v) for v in via]
    pts = [(o[0], o[1])] + [(v[0], v[1]) for v in vs] + [(d[0], d[1])]
    for (lon, lat, label), q in zip([o, *vs, d], [origin, *via, destination]):
        if not (-125 <= lon <= -66 and 24 <= lat <= 50):
            raise ValueError(f"{q!r} resolved to {label} ({lat:.2f}, {lon:.2f}), outside the drivable continental US. "
                             "Add the state (e.g. 'St George, UT') or pass 'lat,lon'.")
    meta = {"name": f'{o[2]} -> {d[2]}' + (f' via {", ".join(v[2] for v in vs)}' if vs else ""),
            "start": {"label": o[2], "lonlat": list(pts[0])}, "end": {"label": d[2], "lonlat": list(pts[-1])},
            "via": [list(p) for p in pts[1:-1]], "states": [], "caltrans_districts": [],
            "chain_control_districts": MOUNTAIN_CC, "highways": {}}
    key = "adhoc_" + re.sub(r"[^a-z0-9]+", "_", meta["name"].lower())[:40]
    r = lib.Route(key, meta)
    states = lib.route_states(r)  # every state the driven geometry crosses (sampled every ~5 mi), in travel order
    meta["states"] = states
    meta["caltrans_districts"] = list(range(1, 13)) if "CA" in states else []
    return r


def locate_places(route, names, max_off=8.0):
    """[(label, route_mile)] for named places near the route (ordered by mile); far-off places are reported."""
    out, far = [], []
    for n in names:
        lon, lat, label = geocode(n)
        off, mi = route.locate((lon, lat))
        (out if off <= max_off else far).append((label, mi) if off <= max_off else f"{label} ({off:.0f} mi off route)")
    return sorted(out, key=lambda x: x[1]), far


def parse_stops(s):
    """'Elko, NV:40; Reno, NV:30' -> [('Elko, NV', 40), ('Reno, NV', 30)] (minutes default 30)."""
    out = []
    for item in split_list(s):
        m = re.match(r"^(.*?)(?::\s*(\d+))?$", item)
        out.append((m.group(1).strip(), int(m.group(2) or 30)))
    return out


# ---------- windows ----------
def parse_windows(start_date, window, days, day_windows):
    """List of (date, start_hhmm, end_hhmm) per driving day. Local time = where that day's leg starts."""
    if day_windows:
        out = []
        for item in split_list(day_windows):
            m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$", item)
            if not m:
                raise ValueError(f"bad day window {item!r}: use 'YYYY-MM-DD HH:MM-HH:MM'")
            out.append(m.groups())
        return out
    m = re.match(r"^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$", window.strip())
    if not m:
        raise ValueError("window must be 'HH:MM-HH:MM'")
    d0 = dt.date.fromisoformat(start_date)
    return [((d0 + dt.timedelta(days=i)).isoformat(), m.group(1), m.group(2)) for i in range(days)]


def departures(date, a, b, tz, step_min):
    t0 = dt.datetime.fromisoformat(f"{date}T{a}").replace(tzinfo=tz).astimezone(dt.timezone.utc)
    t1 = dt.datetime.fromisoformat(f"{date}T{b}").replace(tzinfo=tz).astimezone(dt.timezone.utc)
    out, t = [], t0
    while t <= t1:
        out.append(t)
        t += dt.timedelta(minutes=step_min)
    return out


# ---------- planning ----------
def plan(ctx, windows, nights=None, candidates=None, arrive_by_utc=None, daylight_only=True, max_day_hours=11.0,
         min_rest_h=8.0, step_min=60, beam=300):
    """Rank multi-day plans. nights: fixed [(label, mi)] in order (len = days-1), else chosen from candidates."""
    r = ctx["route"]
    days = len(windows)
    end = r.miles
    if nights is not None:
        night_sets = [nights]
    else:
        cands = sorted({(n, timeline._snap(ctx, m)) for n, m in (candidates or []) if 30 < m < end - 30}, key=lambda x: x[1])
        night_sets = [list(c) for c in itertools.combinations(cands, days - 1)] if days > 1 else [[]]
    plans = []
    for ns in night_sets:
        cuts = [0.0] + [timeline._snap(ctx, m) for _, m in ns] + [end]
        if any(b <= a for a, b in zip(cuts, cuts[1:])):
            continue
        if any(timeline._leg_seconds(ctx, a, b) / 3600 > max_day_hours for a, b in zip(cuts, cuts[1:])):
            continue
        partial = [([], 0, 0)]  # (legs, score, dark)
        for k in range(days):
            a, b = cuts[k], cuts[k + 1]
            p0 = next((p for m, p in ctx["pts"] if abs(m - a) < 1e-6), ctx["pts"][0][1])
            opts = []
            for t in departures(*windows[k], tz_of(*p0), step_min):
                e = timeline.evaluate(ctx, t, a, b)
                if daylight_only and e["dark_miles"] > 0:
                    continue
                if k == days - 1 and arrive_by_utc and dt.datetime.fromisoformat(e["arrive_utc"]) > arrive_by_utc:
                    continue
                opts.append(e)
            nxt = []
            for legs, sc, dk in partial:
                for e in opts:
                    if legs and dt.datetime.fromisoformat(e["depart_utc"]) < \
                            dt.datetime.fromisoformat(legs[-1]["arrive_utc"]) + dt.timedelta(hours=min_rest_h):
                        continue
                    nxt.append((legs + [e], sc + e["score"], dk + e["dark_miles"]))
            partial = sorted(nxt, key=lambda x: (x[1], x[2]))[:beam]
            if not partial:
                break
        for legs, sc, dk in partial:
            if len(legs) == days:
                plans.append({"route": r.key, "nights": [n for n, _ in ns], "night_mi": [round(m) for _, m in ns],
                              "legs": legs, "score": sc, "dark_miles": dk})
    return sorted(plans, key=lambda p: (p["score"], p["dark_miles"], p["legs"][-1]["arrive_utc"]))


def run(route="", origin="", destination="", via="", overnight="", candidates="", stops="", start_date="", window="07:00-11:00",
        days=0, day_windows="", arrive_by_local="", daylight_only=True, max_day_hours=11.0, min_rest_h=8.0, step_min=60,
        max_days=4, top=6, save_candidates=False, hires=True, vehicle="rwd_no_chains"):
    notes = []
    if vehicle not in timeline.VEHICLES:
        raise ValueError(f"vehicle must be one of {', '.join(timeline.VEHICLES)}")
    if route:
        r = lib.Route(route)
    elif origin and destination:
        r = adhoc_route(origin, destination, split_list(via))
    else:
        raise ValueError(lib.ASK_ROUTE)  # no default route: the caller names a route key or origin + destination
    ctx = timeline.build(r, hires=hires)
    ctx["vehicle"] = vehicle
    if not hires:
        notes.append("detail=fast: HRRR/NBM/UDOT road forecasts/WSSI-P skipped, so verdicts stop at TENTATIVE at best; re-run with detail=full before deciding")
    for k, e in ctx.get("missing", {}).items():
        notes.append(f"{k.upper()} layer unavailable ({e[:80]}): treated as UNKNOWN, not clear")
    try:
        import hazards
        ctx["wssi"] = hazards.wssi_ranges_utc(hazards.wssi(r))
    except Exception as e:  # noqa: BLE001
        notes.append(f"WSSI (winter storm impact) unavailable: {type(e).__name__}; ranking uses forecasts only")
    stop_list = parse_stops(stops)
    if stop_list:
        located, far = locate_places(r, [n for n, _ in stop_list])
        mins = dict((geocode(n)[2], m) for n, m in stop_list)
        ctx["dwell"] = [(mi, mins.get(lbl, 30)) for lbl, mi in located]
        notes += [f"midway stop {lbl} at mi {mi:.0f} ({mins.get(lbl, 30)} min)" for lbl, mi in located]
        notes += [f"ignored stop {x}" for x in far]
    fixed = None
    if overnight:
        fixed, far = locate_places(r, split_list(overnight))
        if far:
            notes.append(f"overnight stops not on this route: {', '.join(far)} - add them with via=... to route through them")
    cands = timeline.overnight_towns(r)
    if candidates:
        extra, far = locate_places(r, split_list(candidates))
        cands += extra
        notes += [f"candidate {x} skipped" for x in far]
        if save_candidates:
            cfg = lib._cfg("overnight.json")
            have = {t["name"] for t in cfg["towns"]}
            for n in split_list(candidates):
                lon, lat, label = geocode(n)
                if label not in have:
                    cfg["towns"].append({"name": label, "lonlat": [lon, lat]})
            lib._save_cfg("overnight.json", cfg)
            notes.append("saved extra candidates as overnight towns")
    arrive_by = None
    if arrive_by_local:
        end_tz = tz_of(*r.pts[-1])
        arrive_by = dt.datetime.fromisoformat(arrive_by_local.replace(" ", "T")).replace(tzinfo=end_tz).astimezone(dt.timezone.utc)
    if fixed is not None:
        n_days = [len(fixed) + 1]
    elif day_windows:
        n_days = [len(split_list(day_windows))]
    elif days:
        n_days = [days]
    else:  # auto: the fewest days that fit, plus one more for comparison
        need = max(1, int(-(-timeline._leg_seconds(ctx, 0, r.miles) / 3600 // max_day_hours)))
        n_days = [d for d in (need, need + 1) if d <= max_days]
    if not start_date and not day_windows:
        start_date = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    if hires:  # live radar only matters for a departure within ~3 h
        try:
            d0, a0, b0 = parse_windows(start_date, window, 1, day_windows)[0]
            first = departures(d0, a0, b0, tz_of(*r.pts[0]), 60)[0]
            if first - dt.datetime.now(dt.timezone.utc) < dt.timedelta(hours=3):
                timeline.add_radar(ctx)
        except Exception:  # noqa: BLE001
            pass
    results = {}
    for nd in n_days:
        w = parse_windows(start_date, window, nd, day_windows)
        results[nd] = plan(ctx, w, fixed, cands, arrive_by, daylight_only, max_day_hours, min_rest_h, step_min)
    for plans in results.values():  # decision + delay robustness for the top plans
        for i, p in enumerate(plans[:top]):
            p["verdict"] = timeline.verdict(ctx, p["legs"])
            if i == 0:
                p["delays"] = timeline.delay_sensitivity(ctx, p["legs"])
    meta = (ctx.get("hr") or {}).get("meta", {})
    return {"route": r, "results": results, "notes": notes, "candidates": cands, "top": top, "models": meta, "vehicle": vehicle,
            "assumptions": timeline.assumptions(ctx)}


def best_plan(out):
    """The single best plan across all day-counts tried, or None."""
    ps = [p for v in out["results"].values() for p in v[:1]]
    return min(ps, key=lambda p: (p["score"], p["dark_miles"], len(p["legs"]), p["legs"][-1]["arrive_utc"]), default=None)


def summary(out, p=None):
    """One line describing the best plan (used for saved-trip change alerts)."""
    p = p if p is not None else best_plan(out)
    if p is None:
        return "NO PLAN FITS the constraints"
    r = out["route"]
    leave = fmt(p["legs"][0]["depart_utc"], r.pts[0])
    arrive = fmt(p["legs"][-1]["arrive_utc"], r.pts[-1])
    return (f'{len(p["legs"])}-day, leave {leave}, arrive {arrive}' + (f', nights {", ".join(p["nights"])}' if p["nights"] else "")
            + f', score {p["score"]}')


def signature(out):
    p = best_plan(out)
    return "NONE" if p is None else json.dumps([p["nights"], [l["depart_utc"][:13] for l in p["legs"]], min(p["score"] // 3, 10)])


def fmt(iso, ref_lonlat):
    t = dt.datetime.fromisoformat(iso).astimezone(tz_of(*ref_lonlat))
    return t.strftime("%a %m-%d %H:%M ") + t.tzname()


def render(out):
    r = out["route"]
    L = [f'# {r.meta["name"]} ({r.miles:.0f} mi, ~{r.hours:.1f} h driving)']
    if out.get("assumptions"):
        L.append(out["assumptions"])
    try:
        rd = r.roads()
    except Exception:  # noqa: BLE001
        rd = None
    if rd:  # what the router actually drives, so a route's name can't hide a mountain detour
        main = [x for x in rd if not any(w in x for w in ("Hist", "Business", "Bypass", "Truck", "CR "))]
        L.append("roads (router path): " + " > ".join(main))
    L += [f"note: {n}" for n in out["notes"]]
    if not any(out["results"].values()):
        L.append("No plan fits. Loosen: wider departure windows, more days, max_day_hours, arrive_by, or daylight_only=false "
                 "(check overnight candidates with list of towns; add more with candidates=...).")
    for nd, plans in out["results"].items():
        L.append(f"\n## {nd}-day plans ranked (lower score = safer; dark mi = mountain/night exposure)")
        if not plans:
            L.append("  none fit")
            continue
        for i, p in enumerate(plans[:out["top"]], 1):
            v = p.get("verdict")
            L.append(f'{i}. ' + (f'**{v["verdict"]}** ' if v else "") + f'score {p["score"]}, dark {p["dark_miles"]} mi'
                     + (f', nights: {", ".join(p["nights"])}' if p["nights"] else ""))
            if v:
                for k in ("veto", "unknown", "caution", "tentative"):
                    if v[k]:
                        L.append(f'   {k}: {"; ".join(v[k][:6])}')
            if p.get("delays"):
                L.append("   if delayed: " + "; ".join(f'+{d["delay_h"]}h -> {d["verdict"]} (score {d["score"]})'
                                                     + (f' NEW: {", ".join(d["new_vetoes"][:3])}' if d["new_vetoes"] else "") for d in p["delays"]))
            for k, e in enumerate(p["legs"], 1):
                a_pt = r.pts[min(len(r.pts) - 1, int(len(r.pts) * e["from_mi"] / max(r.miles, 1)))]
                b_pt = r.pts[min(len(r.pts) - 1, int(len(r.pts) * e["to_mi"] / max(r.miles, 1)))]
                w = max(e["worst"], key=lambda x: x["score"], default=None)
                ws = f'worst mi {w["mi"]} ({w["elev_ft"]:,} ft): {", ".join(w["tags"])}' if w and w["score"] else "no hazards flagged"
                L.append(f'   day {k}: leave {fmt(e["depart_utc"], a_pt)} (mi {e["from_mi"]}) -> arrive {fmt(e["arrive_utc"], b_pt)} '
                         f'(mi {e["to_mi"]}), score {e["score"]}; {ws}')
    unk = sum(1 for ps in out["results"].values() for p in ps[:1] for e in p["legs"] for x in e["points"] if "beyond_forecast" in x["tags"])
    if unk:
        L.append(f"\nWARNING: {unk} route points in the top plan(s) have NO forecast at their ETA (too far out, or forecast "
                 "sources down). They are scored as UNKNOWN (penalised), not clear. Re-run closer to the date.")
    for k, m in (out.get("models") or {}).items():
        L.append(f"model {k.upper()}: run {m.get('init')} (available {m.get('available')})")
    L.append(f"\nVehicle assumed: {timeline.VEHICLE_LABEL.get(out.get('vehicle'), out.get('vehicle'))} (vehicle=... to change). "
             "VERDICT key (for an RWD car; other vehicles relax chain-control / snow-covered vetoes to CAUTION): NO-GO = a veto (closure, chain control, UDOT snow/ice, HRRR heavy snow or "
             "freezing rain, NBM P(ice) >= 10%, WSSI Major); UNKNOWN = evidence missing where it matters; CAUTION = snow/slush/wind "
             "signals; TENTATIVE = clean but beyond HRRR (~48 h) or UDOT (~24 h) horizons; VERIFIED OPENING = every layer present "
             "and clean on mountain stretches. Official chain controls/closures at the time override everything.")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route", default="")
    ap.add_argument("--origin", default="")
    ap.add_argument("--destination", default="")
    ap.add_argument("--via", default="", help="pass-through places, ';' separated")
    ap.add_argument("--overnight", default="", help="fixed overnight stops in order, ';' separated")
    ap.add_argument("--candidates", default="", help="extra overnight candidate towns, ';' separated")
    ap.add_argument("--stops", default="", help="midway stops 'Place:minutes; ...'")
    ap.add_argument("--start-date", default="")
    ap.add_argument("--window", default="07:00-11:00")
    ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--day-windows", default="")
    ap.add_argument("--arrive-by", default="")
    ap.add_argument("--allow-dark", action="store_true")
    ap.add_argument("--max-day-hours", type=float, default=11.0)
    ap.add_argument("--min-rest-h", type=float, default=8.0)
    ap.add_argument("--step-min", type=int, default=60)
    ap.add_argument("--top", type=int, default=6)
    ap.add_argument("--save-candidates", action="store_true")
    a = ap.parse_args()
    out = run(a.route, a.origin, a.destination, a.via, a.overnight, a.candidates, a.stops, a.start_date, a.window, a.days,
              a.day_windows, a.arrive_by, not a.allow_dark, a.max_day_hours, a.min_rest_h, a.step_min, 4, a.top, a.save_candidates)
    print(render(out))


if __name__ == "__main__":
    main()

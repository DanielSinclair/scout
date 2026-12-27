# /// script
# requires-python = ">=3.11"
# ///
"""Supercharger plan for a Tesla (pick a --vehicle profile) along ANY configured route, adjusted for forecast cold,
climbing and speed: which Superchargers to stop at, battery % on arrival, how far to charge, and minutes charging at each.
This is an ESTIMATE from published/community figures; the car's own trip planner is the truth.

  uv run tools/ev.py --route i80 --date 2026-12-06
  uv run tools/ev.py --route i80 --vehicle modely_lr
  uv run tools/ev.py --route south --date 2026-12-06 --speed 70 --reserve 20 --target 90
  uv run tools/ev.py --straight 2026-12-06 --via ca70          # legacy spelling (via = route key)

Model (rough, deliberately pessimistic; every assumption is printed with the plan):
  consumption = the vehicle's base Wh/mi at 75 mph (scaled 0.45 + 0.55 (v/75)^2) x cold factor (+0.8% per F below 60F,
  from the forecast daytime temperature near each segment) + climbing (loaded mass; descents give back 60%).
  Stops: greedy farthest-reachable Supercharger (<= 1.5 mi off route) arriving with >= reserve %, then charge only as
  far as the next hop needs (+ reserve + 5% buffer), capped at the target unless the gap forces more.
  Charging time: the vehicle's charge curve (kW by state of charge) capped at the site's max kW, slower when the air is
  below 32F (x0.75 for LFP packs, x0.85 for NCA/NMC; assumes the car preconditions the battery on the way, which it
  does when you navigate to the Supercharger), plus 3 min per stop to park and plug in.
A gap the car cannot cover is reported as NOT FEASIBLE, never hidden. The car's own trip planner is the real-time truth.
Sources (no key): OSRM route, Open-Meteo elevation + forecast, supercharge.info.
"""
import argparse
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

# Vehicle profiles. Rough highway figures from EPA/Tesla specs and community tests (e.g. EV-database, Bjorn Nyland,
# Out of Spec 70-75 mph range runs); mass = curb weight + ~190 kg of people and luggage. curve = [(soc upper bound %, kW)].
VEHICLES = {
    # Model 3 RWD (2021+), CATL LFP ~57 kWh usable; ~255 Wh/mi at 75 mph (real-world highway estimate); ~170 kW peak (the original model, unchanged)
    "model3_rwd": {"name": "Model 3 RWD", "kwh": 57.0, "mass_kg": 1950, "wh_mi_75": 255, "peak_kw": 170, "chem": "LFP",
                   "curve": [(10, 120), (20, 165), (30, 165), (40, 150), (50, 130), (60, 110), (70, 90), (80, 65), (90, 42), (100, 22)]},
    # Model 3 Long Range AWD (2021+ incl. Highland), NCA ~75 kWh usable, ~265 Wh/mi at 75 mph, 250 kW peak on V3
    "model3_lr": {"name": "Model 3 Long Range", "kwh": 75.0, "mass_kg": 2030, "wh_mi_75": 265, "peak_kw": 250, "chem": "NCA",
                  "curve": [(10, 200), (20, 250), (30, 225), (40, 185), (50, 150), (60, 120), (70, 95), (80, 70), (90, 45), (100, 20)]},
    # Model Y RWD (2025+ US), NMC ~60 kWh usable, ~290 Wh/mi at 75 mph, ~225 kW peak
    "modely_rwd": {"name": "Model Y RWD", "kwh": 60.0, "mass_kg": 2110, "wh_mi_75": 290, "peak_kw": 225, "chem": "NMC",
                   "curve": [(10, 180), (20, 225), (30, 200), (40, 165), (50, 135), (60, 110), (70, 88), (80, 65), (90, 42), (100, 20)]},
    # Model Y Long Range AWD, NCA/NMC ~78 kWh usable, ~300 Wh/mi at 75 mph, 250 kW peak
    "modely_lr": {"name": "Model Y Long Range", "kwh": 78.0, "mass_kg": 2180, "wh_mi_75": 300, "peak_kw": 250, "chem": "NCA",
                  "curve": [(10, 200), (20, 250), (30, 225), (40, 185), (50, 150), (60, 120), (70, 95), (80, 70), (90, 45), (100, 20)]},
    # Model Y Performance, same ~78 kWh pack, bigger wheels: ~325 Wh/mi at 75 mph, 250 kW peak
    "modely_performance": {"name": "Model Y Performance", "kwh": 78.0, "mass_kg": 2210, "wh_mi_75": 325, "peak_kw": 250, "chem": "NCA",
                           "curve": [(10, 200), (20, 250), (30, 225), (40, 185), (50, 150), (60, 120), (70, 95), (80, 70), (90, 45), (100, 20)]},
    # Cybertruck AWD, 4680 NMC ~123 kWh usable, ~500 Wh/mi at 75 mph (all-terrain tires), 325 kW peak on V4 (V3 sites cap at 250)
    "cybertruck_awd": {"name": "Cybertruck AWD", "kwh": 123.0, "mass_kg": 3190, "wh_mi_75": 500, "peak_kw": 325, "chem": "NMC",
                       "curve": [(10, 250), (20, 325), (30, 300), (40, 250), (50, 200), (60, 165), (70, 135), (80, 100), (90, 60), (100, 30)]},
    # Model S Long Range (2021+), NCA ~95 kWh usable, ~290 Wh/mi at 75 mph, 250 kW peak
    "models_lr": {"name": "Model S Long Range", "kwh": 95.0, "mass_kg": 2260, "wh_mi_75": 290, "peak_kw": 250, "chem": "NCA",
                  "curve": [(10, 230), (20, 250), (30, 230), (40, 190), (50, 160), (60, 130), (70, 105), (80, 80), (90, 50), (100, 25)]},
    # Model X Long Range (2021+), NCA ~95 kWh usable, ~355 Wh/mi at 75 mph, 250 kW peak
    "modelx_lr": {"name": "Model X Long Range", "kwh": 95.0, "mass_kg": 2560, "wh_mi_75": 355, "peak_kw": 250, "chem": "NCA",
                  "curve": [(10, 230), (20, 250), (30, 230), (40, 190), (50, 160), (60, 130), (70, 105), (80, 80), (90, 50), (100, 25)]},
}
DEFAULT_VEHICLE = "model3_rwd"
COLD_RATE_BY_CHEM = {"LFP": 0.75, "NCA": 0.85, "NMC": 0.85}  # charge-rate multiplier below 32F (preconditioned); LFP suffers most
USABLE_KWH = VEHICLES[DEFAULT_VEHICLE]["kwh"]  # back-compat aliases for the default profile
MASS_KG = VEHICLES[DEFAULT_VEHICLE]["mass_kg"]
SAMPLE_MI = 2.0
TEMP_EVERY_MI = 100
MAX_OFF_MI = 1.5
BUFFER_PCT = 5
STOP_OVERHEAD_MIN = 3
COLD_RATE = COLD_RATE_BY_CHEM["LFP"]
ASSUMED_TEMP_F = 20  # used only when the forecast is unavailable, and said so
CURVE = VEHICLES[DEFAULT_VEHICLE]["curve"]


def vehicle(key: str | None = None) -> dict:
    """Profile dict (with its key) for a vehicle key; None = the default. Unknown keys raise KeyError listing the options."""
    k = key or DEFAULT_VEHICLE
    if k not in VEHICLES:
        raise KeyError(f"unknown vehicle {k!r}; known: {', '.join(VEHICLES)}")
    return {"key": k, **VEHICLES[k]}


def base_wh(speed: float, veh: str | None = None) -> float:
    return vehicle(veh)["wh_mi_75"] * (0.45 + 0.55 * (speed / 75) ** 2)


def cold_factor(t: float) -> float:
    return 1 + 0.008 * max(0, 60 - t)


def charge_minutes(frm: float, to: float, site_kw: float | None, temp_f: float, veh: str | None = None) -> float:
    """Minutes to charge from frm% to to% (curve capped at the site's kW, slower below 32F); excludes the plug-in overhead."""
    if to <= frm:
        return 0.0
    v = vehicle(veh)
    curve = v["curve"]
    cap = float(site_kw) if site_kw else 150.0
    mult = COLD_RATE_BY_CHEM[v["chem"]] if temp_f < 32 else 1.0
    mins, soc = 0.0, frm
    while soc < to - 1e-9:
        kw = next(k for hi, k in curve if soc < hi or hi == 100)
        hi = next(h for h, _ in curve if soc < h or h == 100)
        step = min(to, hi) - soc
        mins += step / 100 * v["kwh"] / (min(kw, v["peak_kw"], cap) * mult) * 60
        soc += step
    return mins


def energy_profile(samples, elev_ft, temps, speed, wh_mi=None, veh=None):
    """Cumulative kWh at each sample (index-aligned with samples)."""
    base = wh_mi or base_wh(speed, veh)
    mass = vehicle(veh)["mass_kg"]
    cum = [0.0]
    for i in range(1, len(samples)):
        d = samples[i][0] - samples[i - 1][0]
        t = temps(samples[i][0])
        dh = (elev_ft[i] - elev_ft[i - 1]) / 3.28084
        climb = mass * 9.81 * (dh if dh > 0 else 0.6 * dh) / 3.6e6
        cum.append(cum[-1] + d * base * cold_factor(t) / 1000 + climb)
    return cum


def kwh_at(samples, cum, mi):
    """Linear interpolation of cumulative kWh at route mile mi."""
    if mi <= samples[0][0]:
        return 0.0
    for i in range(1, len(samples)):
        if samples[i][0] >= mi:
            m0, m1 = samples[i - 1][0], samples[i][0]
            f = 0 if m1 == m0 else (mi - m0) / (m1 - m0)
            return cum[i - 1] + f * (cum[i] - cum[i - 1])
    return cum[-1]


def fmt_arrive(x):
    return "**cannot reach**" if x < 0 else f"**{x:.0f}%**"


def pct(kwh, veh=None):
    return kwh / vehicle(veh)["kwh"] * 100


def choose_stops(stops, need_pct, start_soc, target, reserve):
    """stops: [{mi,name,kw}] with the destination last. need_pct(a_mi, b_mi) -> % used. Greedy farthest-reachable.
    Returns (plan rows, problems)."""
    rows, problems = [], []
    pos, soc, i = 0.0, start_soc, -1  # i = index of the current stop (-1 = origin)
    while True:
        best = None
        for j in range(i + 1, len(stops)):
            if soc - need_pct(pos, stops[j]["mi"]) >= reserve:
                best = j
            else:
                break
        if best is None:  # can't reach even the next site: charge to 100 here and report it
            j = i + 1
            if j >= len(stops):
                break
            gap = need_pct(pos, stops[j]["mi"])
            problems.append(f"NOT FEASIBLE at {target:g}% target: mi {pos:.0f} -> {stops[j]['name']} (mi {stops[j]['mi']:.0f}) uses "
                            f"{gap:.0f}% and must arrive with {reserve:g}% reserve")
            best = j
        rows.append({"stop": stops[best], "arrive_pct": soc - need_pct(pos, stops[best]["mi"]), "from_mi": pos})
        if best == len(stops) - 1:
            break
        pos, i = stops[best]["mi"], best
        soc = target  # provisional (greedy look-ahead assumes leaving at target); trimmed below
    return rows, problems


def plan(route_key, date, speed, target, reserve, start_soc=None, wh_mi=None, data=None, veh=None):
    """data (tests): {"route": Route-like, "samples", "elev", "temp_points": [(mi, F)], "sites": [{mi,name,kw}]}"""
    v = vehicle(veh)
    notes = []
    if data:
        r, samples, elev, tpts, sites = data["route"], data["samples"], data["elev"], data["temp_points"], data["sites"]
    else:
        r = lib.Route(route_key)
        samples = r.sample(SAMPLE_MI)
        import routes  # noqa: E402  (shares the cached Open-Meteo elevation fetch)
        try:
            elev = routes.elevations(samples, f"ev_{route_key}_{SAMPLE_MI:g}")
        except Exception as e:  # noqa: BLE001
            elev = [0.0] * len(samples)
            notes.append(f"elevation UNAVAILABLE ({str(e)[:80]}): climbing is NOT included, so mountain legs use MORE than "
                         "shown (roughly +1% per 1,000 ft net climb); re-run in a few minutes")
        tpts = temperatures(r, date, notes)
        import superchargers  # noqa: E402
        _, hits = superchargers.along(route_key, MAX_OFF_MI)
        sites = [{"mi": h["mi"], "name": h["site"].get("name", "?"), "kw": h["site"].get("powerKilowatt"),
                  "stalls": h["site"].get("stallCount")} for h in hits]

    def temp(mi):
        return min(tpts, key=lambda x: abs(x[0] - mi))[1]
    cum = energy_profile(samples, elev, temp, speed, wh_mi, v["key"])
    miles = samples[-1][0]
    sites = [s for s in sites if 1 < s["mi"] < miles - 1]
    stops = sites + [{"mi": miles, "name": "destination", "kw": None}]

    def need(a, b):
        return pct(kwh_at(samples, cum, b) - kwh_at(samples, cum, a), v["key"])
    start = target if start_soc is None else start_soc
    rows, problems = choose_stops(stops, need, start, target, reserve)
    # charge each stop only as far as the next hop needs (+ reserve + buffer); more than target only if the gap forces it
    total_min = 0.0
    for k, row in enumerate(rows):
        nxt = rows[k + 1] if k + 1 < len(rows) else None
        if not nxt:
            row.update(depart_pct=None, charge_min=0.0)
            continue
        hop = need(row["stop"]["mi"], nxt["stop"]["mi"])
        want = min(100.0, max(min(target, hop + reserve + BUFFER_PCT), hop + reserve))
        frm = max(row["arrive_pct"], 0.0)
        want = max(want, frm)
        m = charge_minutes(frm, want, row["stop"]["kw"], temp(row["stop"]["mi"]), v["key"])
        row.update(depart_pct=want, charge_min=m + (STOP_OVERHEAD_MIN if want > frm else 0), hop_pct=hop,
                   temp_f=temp(row["stop"]["mi"]))
        nxt["arrive_pct"] = want - hop
        total_min += row["charge_min"]
        if want > target + 0.5:
            notes.append(f"{row['stop']['name']}: the next hop needs {want:.0f}% (above your {target:g}% target)")
    for row in rows:
        if row["arrive_pct"] < 0:
            problems.append(f"CANNOT REACH {row['stop']['name']} on one charge (would need {100 - row['arrive_pct']:.0f}%): this route has "
                            "a Supercharger gap the car cannot cover; pick another route or plan non-Tesla / destination charging")
        elif row["arrive_pct"] < reserve - 0.5:
            problems.append(f"arrive {row['stop']['name']} with {row['arrive_pct']:.0f}% (< {reserve:g}% reserve)")
    drive_h = r.hours * 1.1
    meta = getattr(r, "meta", None) or {}
    return {"route": route_key, "route_name": meta.get("name") or route_key,
            "from": (meta.get("start") or {}).get("label"), "to": (meta.get("end") or {}).get("label"),
            "vehicle": v, "date": date, "miles": round(miles), "speed_mph": speed, "base_wh_mi": round(wh_mi or base_wh(speed, v["key"])),
            "target_pct": target, "reserve_pct": reserve, "start_pct": start, "kwh_total": round(cum[-1], 1),
            "sites_on_route": len(sites), "stops": rows, "charge_min_total": round(total_min), "drive_h": round(drive_h, 2),
            "total_h": round(drive_h + total_min / 60, 2), "generic_stop_model_min": round(miles / 150) * 25,
            "temps_f": tpts, "problems": problems, "notes": notes, "feasible": not problems}


def temperatures(r, date, notes):
    """[(mi, daytime-weighted temp F)] every ~TEMP_EVERY_MI, one Open-Meteo call. Falls back to a stated assumption."""
    pts = r.sample(TEMP_EVERY_MI)
    la = ",".join(f"{p[1]:.4f}" for _, p in pts)
    lo = ",".join(f"{p[0]:.4f}" for _, p in pts)
    try:
        d = lib.get(f"https://api.open-meteo.com/v1/forecast?latitude={la}&longitude={lo}&daily=temperature_2m_min,temperature_2m_max"
                    f"&temperature_unit=fahrenheit&timezone=auto&start_date={date}&end_date={date}", retries=2, ttl=3600)
        d = d if isinstance(d, list) else [d]
        return [(mi, (x["daily"]["temperature_2m_min"][0] + 2 * x["daily"]["temperature_2m_max"][0]) / 3) for (mi, _), x in zip(pts, d)]
    except Exception as e:  # noqa: BLE001
        nws = nws_temps(pts, date)
        if nws:
            notes.append(f"Open-Meteo unavailable ({str(e)[:70]}); daytime temperatures from the NWS gridded forecast instead")
            return nws
        notes.append(f"temperature forecast UNAVAILABLE for {date} ({type(e).__name__}): ASSUMED {ASSUMED_TEMP_F}F everywhere "
                     "(pessimistic); re-run when the forecast reaches this date (16-day horizon)")
        return [(mi, float(ASSUMED_TEMP_F)) for mi, _ in pts]


def daytime_mean(hourly: dict, date: str) -> float | None:
    """Mean temperature over 15Z-00Z (about 8 am-5 pm in the West) on date, from an Open-Meteo-style hourly dict."""
    d0 = dt.date.fromisoformat(date)
    want = {f"{date}T{h:02d}:00" for h in range(15, 24)} | {f"{d0 + dt.timedelta(days=1)}T00:00"}
    v = [x for t, x in zip(hourly.get("time", []), hourly.get("temperature_2m", [])) if t in want and x is not None]
    return sum(v) / len(v) if v else None


def nws_temps(pts, date):
    """[(mi, F)] from NWS (about 7 days out), or None if any point is missing."""
    out = []
    for mi, p in pts:
        try:
            t = daytime_mean(lib.nws_grid_hourly(p[1], p[0])["hourly"], date)
        except Exception:  # noqa: BLE001
            return None
        if t is None:
            return None
        out.append((mi, t))
    return out


def _hm(minutes: float) -> str:
    m = int(round(minutes))
    return f"{m} min" if m < 60 else f"{m // 60} h" + (f" {m % 60} min" if m % 60 else "")


def summary(p) -> str:
    """One short speakable sentence (voice assistants read this first)."""
    v = p.get("vehicle") or vehicle()
    where = f"{p['from']} to {p['to']}" if p.get("from") and p.get("to") else p.get("route_name") or p["route"]
    n = len(p["stops"]) - 1
    stops = "no Supercharger stops" if n == 0 else f"{n} Supercharger stop{'s' if n != 1 else ''}"
    if not p["feasible"]:
        return f"{v['name']}, {where}: not feasible as planned, there is a Supercharger gap or reserve problem; see details."
    charge = f", about {_hm(p['charge_min_total'])} charging" if p["charge_min_total"] else ""
    arrive = p["stops"][-1]["arrive_pct"]
    return f"{v['name']}, {where}: {stops}{charge}, arrive with {arrive:.0f}%."


def render(p) -> str:
    v = p.get("vehicle") or vehicle()
    L = [summary(p), "",
         f"# EV charge plan: {p['route']} on {p['date']} ({p['miles']} mi), {v['name']} ({v['chem']}, {v['kwh']:.0f} kWh usable)",
         f"{'FEASIBLE' if p['feasible'] else 'NOT FEASIBLE as planned'}: {len(p['stops']) - 1} Supercharger stop(s), "
         f"{p['charge_min_total']} min charging (incl. {STOP_OVERHEAD_MIN} min/stop plug-in), drive ~{p['drive_h']:.1f} h "
         f"(router x1.1) -> ~{p['total_h']:.1f} h door to door before meals/rest.",
         f"(The generic stop model in plan_route/drive_timeline allows {p['generic_stop_model_min']} min of stops for this distance.)", "",
         "| Stop | Route mi | Site kW | Arrive | Charge to | Charging | Air | Next hop uses |", "|---|---|---|---|---|---|---|---|",
         f"| start | 0 | | | {p['start_pct']:g}% | | | |"]
    for s in p["stops"]:
        st = s["stop"]
        if s.get("depart_pct") is None:
            L.append(f"| **{st['name']}** | {st['mi']:.0f} | | {fmt_arrive(s['arrive_pct'])} | | | | |")
        else:
            L.append(f"| {st['name']} | {st['mi']:.0f} | {st.get('kw') or '?'} | {fmt_arrive(s['arrive_pct'])} | {s['depart_pct']:.0f}% | "
                     f"{s['charge_min']:.0f} min | {s['temp_f']:.0f}F | {s['hop_pct']:.0f}% |")
    L += [""] + [f"- PROBLEM: {x}" for x in p["problems"]] + [f"- NOTE: {x}" for x in p["notes"]]
    t = p["temps_f"]
    L += ["", "Assumptions: "
          f"{p['speed_mph']:g} mph -> {p['base_wh_mi']} Wh/mi base, +0.8%/F below 60F (forecast daytime temps "
          f"{min(x for _, x in t):.0f}-{max(x for _, x in t):.0f}F), climbing at {v['mass_kg']:,} kg with 60% regen; total {p['kwh_total']} kWh. "
          f"Leave the start at {p['start_pct']:g}%; arrive everywhere with >= {p['reserve_pct']:g}% reserve; charge only what the next hop "
          f"needs + {BUFFER_PCT}% (cap {p['target_pct']:g}% unless the gap forces more). {v['chem']} charge curve (peak {v['peak_kw']} kW) "
          f"capped at site kW, x{COLD_RATE_BY_CHEM[v['chem']]} rate below 32F (navigate to each Supercharger so the car preconditions; "
          f"without it a cold pack can charge at <50 kW), "
          f"{p['sites_on_route']} open Superchargers within {MAX_OFF_MI} mi of the route (supercharge.info). "
          "This is an ESTIMATE from published/community vehicle figures, not Tesla data: the car's own trip planner is the "
          "truth; check stall availability in the Tesla app. Supercharger locations: supercharge.info (community-maintained)."]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route", help="route key (any key from config/routes.json)")
    ap.add_argument("--via", help="legacy alias for --route")
    ap.add_argument("--date", help="travel date YYYY-MM-DD (temperature forecast); default today")
    ap.add_argument("--straight", help="legacy alias for --date")
    ap.add_argument("--vehicle", default=DEFAULT_VEHICLE, choices=list(VEHICLES), help=f"vehicle profile (default {DEFAULT_VEHICLE})")
    ap.add_argument("--speed", type=float, default=75, help="cruise mph")
    ap.add_argument("--wh-mi", type=float, help="override base Wh/mi")
    ap.add_argument("--target", type=float, default=90, help="normal max charge %% at a stop")
    ap.add_argument("--reserve", type=float, default=20, help="minimum %% on arrival anywhere (cold-weather reserve)")
    ap.add_argument("--start", type=float, help="%% when leaving the start (default: target)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    key = a.route or a.via
    if not key:
        ap.error("--route is required (a route key from config/routes.json)")
    routes_cfg = lib.load_routes()
    if key not in routes_cfg:
        ap.error(f"unknown route {key!r}; known routes: {', '.join(sorted(routes_cfg))}")
    if not (20 <= a.speed <= 90) or not (10 <= a.target <= 100) or not (0 <= a.reserve < a.target):
        ap.error("need 20 <= speed <= 90, 10 <= target <= 100 and 0 <= reserve < target")
    date = a.date or a.straight or dt.date.today().isoformat()
    p = plan(key, date, a.speed, a.target, a.reserve, a.start, a.wh_mi, veh=a.vehicle)
    print(json.dumps(p, default=str) if a.json else render(p))


if __name__ == "__main__":
    _ = time
    main()

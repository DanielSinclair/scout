# /// script
# requires-python = ">=3.11"
# ///
"""Compare every candidate Salt Lake City -> SF Bay Area route for a given travel day.

  uv run tools/routes.py --date 2026-12-07
  uv run tools/routes.py --date 2026-12-07 --routes i80 ca70 --md routes.md

For each route: distance, drive time, highest point, miles above 6,000 ft, longest gap between
Superchargers (what matters for an EV in the cold), and the forecast on that day along the
route (max snowfall at any point, coldest low, strongest gust, where the worst stretch is).
Sources (no key): OSRM, Open-Meteo forecast + elevation, supercharge.info.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402


def chunks(xs, n):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def elevations(samples, key):
    """Terrain height (ft) at each sample; cached per route since it never changes."""
    cp = os.path.join(lib.CACHE, f"elev_{key}.json")
    if os.path.exists(cp):
        cached = json.load(open(cp))
        if len(cached) == len(samples):
            return cached
    out = []
    for ch in chunks(samples, 100):
        la = ",".join(f"{p[1]:.4f}" for _, p in ch)
        lo = ",".join(f"{p[0]:.4f}" for _, p in ch)
        out += lib.get(f"https://api.open-meteo.com/v1/elevation?latitude={la}&longitude={lo}", retries=4)["elevation"]
        time.sleep(1.0)
    out = [e * 3.28084 for e in out]
    os.makedirs(lib.CACHE, exist_ok=True)
    json.dump(out, open(cp, "w"))
    return out


def forecast(samples, date):
    res = []
    for ch in chunks(samples, 50):
        la = ",".join(f"{p[1]:.4f}" for _, p in ch)
        lo = ",".join(f"{p[0]:.4f}" for _, p in ch)
        d = lib.get("https://api.open-meteo.com/v1/forecast?"
                    f"latitude={la}&longitude={lo}&daily=snowfall_sum,temperature_2m_min,wind_gusts_10m_max,precipitation_probability_max"
                    f"&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch&timezone=auto"
                    f"&start_date={date}&end_date={date}", retries=4)
        d = d if isinstance(d, list) else [d]
        for (mi, _), x in zip(ch, d):
            dd = x["daily"]
            res.append({"mi": mi, "snow": dd["snowfall_sum"][0] or 0, "tmin": dd["temperature_2m_min"][0],
                        "gust": dd["wind_gusts_10m_max"][0] or 0, "pop": dd["precipitation_probability_max"][0] or 0})
        time.sleep(1.0)
    return res


def sc_gap(route):
    sites = []
    for s in lib.superchargers():
        if s.get("status") not in ("OPEN", "EXPANDING") or s["address"].get("country") != "USA":
            continue
        p = (s["gps"]["longitude"], s["gps"]["latitude"])
        if not (33.5 < p[1] < 42.5 and -123.5 < p[0] < -110.5):
            continue
        off, mi = route.locate(p, stride=4)
        if off <= 1.5:
            sites.append((mi, s["name"]))
    sites.sort()
    marks = [(0.0, "start")] + sites + [(route.miles, "end")]
    gap = max(((b[0] - a[0]), a[1], b[1]) for a, b in zip(marks, marks[1:]))
    return len(sites), gap


def analyse(key, date):
    r = lib.Route(key)
    el_s = r.sample(3)
    el = elevations(el_s, key)
    hi = max(range(len(el)), key=lambda i: el[i])
    above6k = sum(3 for e in el if e >= 6000)
    n_sc, gap = sc_gap(r)
    base = {"key": key, "name": r.meta["name"], "miles": r.miles, "hours": r.hours, "max_ft": el[hi], "max_at_mi": el_s[hi][0],
            "mi_above_6k": above6k, "n_sc": n_sc, "gap": gap}
    try:
        fc = forecast(r.sample(25), date)
    except Exception as e:  # noqa: BLE001  (terrain + charger columns don't need the forecast; never lose them)
        return {**base, "fc_error": f"{type(e).__name__}: {e}"[:160]}
    worst_snow = max(fc, key=lambda f: f["snow"])
    return {**base, "snow_max": worst_snow["snow"], "snow_at": worst_snow["mi"],
            "snow_total": sum(f["snow"] for f in fc), "tmin": min(f["tmin"] for f in fc), "gust": max(f["gust"] for f in fc),
            "pop": max(f["pop"] for f in fc)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", required=True, help="travel day, YYYY-MM-DD (within ~15 days)")
    ap.add_argument("--routes", nargs="+", default=list(lib.load_routes()), choices=lib.load_routes())
    ap.add_argument("--md", help="also write the table to this markdown file")
    a = ap.parse_args()
    rows = [analyse(k, a.date) for k in a.routes]
    hdr = ("| Route | Miles | Drive h | Highest point | Miles >6,000 ft | Superchargers | Longest charger gap "
           "| Max snow on any point | Snow summed along route | Coldest low | Max gust | Max precip chance |")
    L = [f"Forecast day {a.date} (checked {time.strftime('%Y-%m-%d %H:%M %Z')}; forecast points every 25 mi)", "",
         hdr, "|" + "---|" * 12]
    for x in rows:
        fixed = (f'| **{x["key"]}** {x["name"]} | {x["miles"]:.0f} | {x["hours"]:.1f} | {x["max_ft"]:,.0f} ft @ mi {x["max_at_mi"]:.0f} '
                 f'| {x["mi_above_6k"]} | {x["n_sc"]} | {x["gap"][0]:.0f} mi ({x["gap"][1]} -> {x["gap"][2]}) ')
        if "fc_error" in x:
            L.append(fixed + "| forecast unavailable " * 6 + "|")
        else:
            L.append(fixed + f'| {x["snow_max"]:.1f}" @ mi {x["snow_at"]:.0f} | {x["snow_total"]:.1f}" | {x["tmin"]:.0f}F | {x["gust"]:.0f} mph | {x["pop"]}% |')
    errs = [f'{x["key"]}: {x["fc_error"]}' for x in rows if "fc_error" in x]
    if errs:
        L += ["", "WARNING: weather forecast UNAVAILABLE (not clear!) for " + "; ".join(errs)
              + ". Terrain and charger columns are valid. Retry in a minute, or use drive_timeline / best_departure."]
    txt = "\n".join(L)
    print(txt)
    if a.md:
        open(a.md, "w").write(txt + "\n")


if __name__ == "__main__":
    main()

# /// script
# requires-python = ">=3.11"
# ///
"""Do the weather models agree? Per-model snow / gust / low at the key passes, plus what NWS forecasters wrote.

  uv run tools/models.py                                   # next 7 days, all key points
  uv run tools/models.py --start 2026-12-08 --end 2026-12-11
  uv run tools/models.py --no-afd                          # skip the forecaster discussions

One model calling for a storm while the others are dry (e.g. GFS 6" at Donner, ECMWF 0") means LOW
confidence. Watch whether the others come around as the day approaches. The NWS Area Forecast
Discussions (Reno, Elko, Sacramento, Salt Lake) give the forecasters' own read on that disagreement.
Sources (no key): Open-Meteo (GFS, ECMWF IFS, ICON, GEM, JMA), api.weather.gov AFD products.
"""
import argparse
import datetime as dt
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

MODELS = {"gfs_seamless": "GFS (US)", "ecmwf_ifs025": "ECMWF (EU)", "icon_seamless": "ICON (DE)",
          "gem_seamless": "GEM (CA)", "jma_seamless": "JMA (JP)"}
POINTS = {
    "Donner Summit (I-80, 7,240 ft)": (-120.33, 39.32),
    "Beckwourth Pass (CA-70, 5,221 ft)": (-120.11, 39.79),
    "Reno": (-119.81, 39.53),
    "Emigrant Pass (I-80 NV)": (-116.30, 40.65),
    "Pequop Summit (I-80 NV)": (-114.62, 41.03),
    "Salt Lake City": (-111.89, 40.76),
}
AFD_OFFICES = {"REV": "Reno (Sierra, Donner, western NV)", "LKN": "Elko (central/eastern NV I-80)",
               "STO": "Sacramento (west slope, Valley)", "SLC": "Salt Lake City"}


def model_table(start, end):
    rows = []
    for name, (lo, la) in POINTS.items():
        d = lib.get("https://api.open-meteo.com/v1/forecast?"
                    f"latitude={la}&longitude={lo}&daily=snowfall_sum,wind_gusts_10m_max,temperature_2m_min"
                    f"&models={','.join(MODELS)}&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch"
                    f"&timezone=America/Los_Angeles&start_date={start}&end_date={end}", retries=4)["daily"]
        for i, day in enumerate(d["time"]):
            snow = {m: d.get(f"snowfall_sum_{m}", [None] * 99)[i] for m in MODELS}
            gust = {m: d.get(f"wind_gusts_10m_max_{m}", [None] * 99)[i] for m in MODELS}
            tmin = {m: d.get(f"temperature_2m_min_{m}", [None] * 99)[i] for m in MODELS}
            vals = [v for v in snow.values() if v is not None]
            stormy = sum(1 for v in vals if v >= 1.0)
            agree = ("all dry" if stormy == 0 else
                     f"ALL {len(vals)} models snow" if stormy == len(vals) else
                     f"{stormy}/{len(vals)} models snow (low confidence)")
            rows.append({"point": name, "day": day, "snow": snow, "gust": gust, "tmin": tmin, "agree": agree,
                         "max_snow": max(vals) if vals else 0, "n_stormy": stormy, "n": len(vals)})
        time.sleep(1.0)
    return rows


def afd(office):
    g = lib.nws(f"/products/types/AFD/locations/{office}")["@graph"][0]
    t = lib.nws(f"/products/{g['id']}")["productText"]
    m = re.search(r"\.KEY MESSAGES\.\.\.(.*?)(?:\n&&|\n\.[A-Z ]+\.\.\.)", t, re.S)
    body = m.group(1) if m else (re.search(r"\.(?:DISCUSSION|LONG TERM)[^\n]*\n(.*?)\n&&", t, re.S) or [None, t[:1500]])[1]
    body = re.sub(r"\s+\n", "\n", body).strip()
    return g.get("issuanceTime", ""), body[:1800]


def render(rows, with_afd=True):
    L = ["### Model agreement (snow inches / max gust mph / low F)", "",
         "| Point | Day | " + " | ".join(MODELS.values()) + " | Verdict |", "|" + "---|" * (len(MODELS) + 3)]
    for r in rows:
        cells = []
        for m in MODELS:
            s, g, t = r["snow"][m], r["gust"][m], r["tmin"][m]
            cells.append("n/a" if s is None else f'{s:.1f}" / {g if g is None else round(g)} / {t if t is None else round(t)}')
        dow = dt.date.fromisoformat(r["day"]).strftime("%a %m/%d")
        flag = "**" if r["n_stormy"] else ""
        L.append(f'| {r["point"]} | {dow} | ' + " | ".join(cells) + f' | {flag}{r["agree"]}{flag} |')
    if with_afd:
        for off, label in AFD_OFFICES.items():
            try:
                when, body = afd(off)
                L += ["", f"### NWS forecaster discussion: {label} (issued {when})", "```", body, "```"]
            except Exception as e:  # noqa: BLE001
                L += ["", f"### NWS {off}: unavailable ({e})"]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    today = dt.date.today()
    ap.add_argument("--start", default=str(today))
    ap.add_argument("--end", default=str(today + dt.timedelta(days=7)))
    ap.add_argument("--no-afd", action="store_true")
    a = ap.parse_args()
    print(render(model_table(a.start, a.end), not a.no_afd))


if __name__ == "__main__":
    main()

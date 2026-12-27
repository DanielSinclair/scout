# /// script
# requires-python = ">=3.11"
# ///
"""Forecasts by US ZIP code: hourly (next 48 h) + daily (next 10 days) + the official NWS 7-day text forecast.

  uv run tools/places.py 96161 89501          # Truckee, Reno
  uv run tools/places.py 96161 --hours 24 --days 7
  uv run tools/places.py --route i80          # ZIP codes along a route (every 25 mi)

Sources: zippopotam.us (ZIP -> place, cached 30 days); Open-Meteo hourly + daily (one request for all ZIPs);
api.weather.gov forecast periods (the NWS forecaster's own words). Reverse ZIP lookup along a route uses
OpenStreetMap Nominatim at <= 1 request/s, cached 30 days.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

HOURLY = "temperature_2m,precipitation_probability,precipitation,rain,showers,snowfall,wind_gusts_10m,visibility,weather_code"
DAILY = ("weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,rain_sum,snowfall_sum,"
         "precipitation_probability_max,wind_gusts_10m_max")
WMO = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog", 51: "light drizzle",
       53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "heavy freezing drizzle", 61: "light rain", 63: "rain",
       65: "heavy rain", 66: "freezing rain", 67: "heavy freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
       77: "snow grains", 80: "rain showers", 81: "rain showers", 82: "violent rain showers", 85: "snow showers",
       86: "heavy snow showers", 95: "thunderstorm", 96: "thunderstorm + hail", 99: "thunderstorm + heavy hail"}


def zip_info(z: str) -> dict:
    z = z.strip()[:5]
    if not re.fullmatch(r"\d{5}", z):
        raise ValueError(f"not a US ZIP code: {z!r}")
    d = lib.get(f"https://api.zippopotam.us/us/{z}", ttl=30 * 86400)
    p = d["places"][0]
    return {"zip": z, "label": f'{p["place name"]}, {p["state abbreviation"]}', "lat": float(p["latitude"]), "lon": float(p["longitude"])}


def fetch(places: list[dict], days: int = 10) -> list[dict]:
    """Open-Meteo hourly + daily for all places in one request; each place gets 'hourly', 'daily', 'tz'."""
    if not places:
        return []
    d = lib.get("https://api.open-meteo.com/v1/forecast?latitude=" + ",".join(f'{p["lat"]:.4f}' for p in places)
                + "&longitude=" + ",".join(f'{p["lon"]:.4f}' for p in places)
                + f"&hourly={HOURLY}&daily={DAILY}&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch"
                + f"&forecast_days={max(2, min(days, 16))}&timezone=auto", timeout=40, retries=2, ttl=900)
    d = d if isinstance(d, list) else [d]
    return [{**p, "hourly": w.get("hourly", {}), "daily": w.get("daily", {}), "tz": w.get("timezone", "UTC"),
             "elev_ft": round((w.get("elevation") or 0) * 3.281)} for p, w in zip(places, d)]


def nws_hourly(lat, lon, hours=48) -> list[dict]:
    """Official NWS hourly forecast (fallback when Open-Meteo is unreachable)."""
    pt = lib.get(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", ttl=30 * 86400)
    fc = lib.get(pt["properties"]["forecastHourly"], ttl=1800)
    return [{"time": x["startTime"][:16], "temp": x["temperature"], "pop": (x.get("probabilityOfPrecipitation") or {}).get("value"),
             "wind": x.get("windSpeed"), "wx": x.get("shortForecast")} for x in fc["properties"]["periods"][:hours]]


def alerts(lat, lon) -> list[dict]:
    """Active NWS watches/warnings/advisories at a point (snapped to 0.1 deg so nearby places share the cache)."""
    d = lib.nws(f"/alerts/active?point={round(lat, 1):.1f},{round(lon, 1):.1f}")
    return [{"event": f["properties"]["event"], "severity": f["properties"].get("severity"),
             "headline": f["properties"].get("headline", ""), "ends": f["properties"].get("ends") or f["properties"].get("expires"),
             "what": (f["properties"].get("description") or "").split("\n\n")[0][:400],
             "instruction": (f["properties"].get("instruction") or "")[:300], "from_mi": None, "to_mi": None}
            for f in d.get("features", [])]


def nws_text(lat, lon) -> list[dict]:
    """Official NWS forecast periods (12 h, ~7 days). [] if NWS is unreachable (the numbers still come from Open-Meteo)."""
    try:
        pt = lib.get(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", ttl=30 * 86400)
        fc = lib.get(pt["properties"]["forecast"], ttl=1800)
        return [{"name": x["name"], "text": x["detailedForecast"]} for x in fc["properties"]["periods"]]
    except Exception:  # noqa: BLE001
        return []


def daily_rows(f, days=10):
    d = f["daily"]
    out = []
    for i, day in enumerate(d.get("time", [])[:days]):
        g = lambda k: (d.get(k) or [None] * (i + 1))[i]  # noqa: E731
        out.append({"date": day, "wx": WMO.get(g("weather_code"), str(g("weather_code"))), "hi": g("temperature_2m_max"),
                    "lo": g("temperature_2m_min"), "snow": g("snowfall_sum") or 0, "rain": g("rain_sum") or 0,
                    "pop": g("precipitation_probability_max"), "gust": g("wind_gusts_10m_max")})
    return out


def hourly_rows(f, hours=48, start=None):
    h = f["hourly"]
    t = h.get("time", [])
    now = start or dt.datetime.now(dt.timezone.utc).astimezone(_tz(f["tz"])).strftime("%Y-%m-%dT%H:00")
    i0 = next((i for i, x in enumerate(t) if x >= now), 0)
    out = []
    for i in range(i0, min(len(t), i0 + hours)):
        g = lambda k: (h.get(k) or [None] * len(t))[i]  # noqa: E731
        out.append({"time": t[i], "temp": g("temperature_2m"), "pop": g("precipitation_probability"),
                    "snow": g("snowfall") or 0, "rain": (g("rain") or 0) + (g("showers") or 0), "gust": g("wind_gusts_10m"),
                    "vis_mi": round((g("visibility") or 0) / 1609, 1) if g("visibility") is not None else None,
                    "wx": WMO.get(g("weather_code"), str(g("weather_code")))})
    return out


def _tz(name):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return dt.timezone.utc


def flags_daily(r):
    f = []
    if (r["snow"] or 0) >= 0.1:
        f.append(f'SNOW {r["snow"]:.1f}"')
    if r["lo"] is not None and r["lo"] <= 32 and (r["rain"] or 0) >= 0.05:
        f.append("ICE RISK")
    if (r["gust"] or 0) >= 45:
        f.append(f'WIND {r["gust"]:.0f}')
    return " ".join(f)


def render(f, hours=24, days=10, nws=None):
    L = [f'## {f["zip"]} {f["label"]} ({f["elev_ft"]:,} ft, {f["tz"]})', "Daily (next %d days):" % days]
    for r in daily_rows(f, days):
        L.append(f'  {r["date"]} {dt.date.fromisoformat(r["date"]).strftime("%a")}: {r["wx"]:<18} {r["lo"]:.0f}-{r["hi"]:.0f}F '
                 f'precip {r["pop"]}%  snow {r["snow"]:.1f}"  rain {r["rain"]:.2f}"  gust {r["gust"]:.0f} mph  {flags_daily(r)}')
    if hours:
        L.append(f"Hourly (next {hours} h, local time):")
        for r in hourly_rows(f, hours):
            hz = (" SNOW" if r["snow"] >= 0.05 else "") + (" ICE" if r["rain"] > 0.01 and (r["temp"] or 99) <= 33 else "") + \
                 (" WIND" if (r["gust"] or 0) >= 45 else "") + (" LOW-VIS" if r["vis_mi"] is not None and r["vis_mi"] < 1 else "")
            L.append(f'  {r["time"][5:16].replace("T", " ")} {r["temp"]:.0f}F {r["wx"]:<16} pop {r["pop"]}% '
                     f'snow {r["snow"]:.2f}" rain {r["rain"]:.2f}" gust {r["gust"]:.0f} vis {r["vis_mi"]} mi{hz}')
    if nws:
        L.append("NWS forecast (official text):")
        L += [f'  {p["name"]}: {p["text"]}' for p in nws[:6]]
    return "\n".join(L)


def render_fallback(p, hours, err):
    """When Open-Meteo is down: the NWS hourly + 7-day text forecast (official), so a ZIP forecast is never empty."""
    L = [f'## {p["zip"]} {p["label"]}  (Open-Meteo unavailable: {type(err).__name__}; showing the official NWS forecast)']
    try:
        for r in nws_hourly(p["lat"], p["lon"], hours):
            L.append(f'  {r["time"][5:16].replace("T", " ")} {r["temp"]}F pop {r["pop"]}% wind {r["wind"]} - {r["wx"]}')
        L += [f'  {x["name"]}: {x["text"]}' for x in nws_text(p["lat"], p["lon"])[:8]]
    except Exception as e2:  # noqa: BLE001
        L.append(f"  NWS also unavailable ({type(e2).__name__}): forecast UNKNOWN for this ZIP right now")
    return "\n".join(L)


def adv_severity(event: str) -> int:
    if event.endswith("Warning") or any(w in event for w in ("Blizzard", "Ice Storm", "Avalanche")):
        return 3
    if "Advisory" in event or "Watch" in event:
        return 2
    return 1


def advisory_changes(old: list[dict], new: list[dict]) -> list[tuple[int, str]]:
    """New / extended / ended NWS alerts between two snapshots: [(severity, message)]. Pure, unit-tested."""
    def key(a):
        return f'{a["event"]}|{(a.get("from_mi") or 0) // 60}'
    o = {key(a): a for a in old}
    n = {key(a): a for a in new}
    out = []
    for k, a in n.items():
        span = f' (mi {a["from_mi"]}-{a["to_mi"]})' if a.get("from_mi") is not None else ""
        if k not in o:
            out.append((adv_severity(a["event"]), f'NEW {a["event"]}{span} until {a.get("ends") or "?"}: {(a.get("what") or a.get("headline") or "")[:160]}'))
        elif (a.get("ends") or "") > (o[k].get("ends") or ""):
            out.append((adv_severity(a["event"]), f'{a["event"]}{span} EXTENDED until {a["ends"]}'))
    for k, a in o.items():
        if k not in n:
            span = f' (mi {a["from_mi"]}-{a["to_mi"]})' if a.get("from_mi") is not None else ""
            out.append((0, f'{a["event"]}{span} ended / cancelled'))
    return out


def daily_changes(old_daily: list[dict], new_daily: list[dict]) -> list[tuple[int, str]]:
    """Material day-by-day forecast changes: [(severity, message)]. Snow appearing/growing, ice risk, strong wind."""
    old = {r["date"]: r for r in old_daily}
    out = []
    for r in new_daily:
        o = old.get(r["date"])
        if not o:
            continue
        day = dt.date.fromisoformat(r["date"]).strftime("%a %b %d")
        ds = (r["snow"] or 0) - (o["snow"] or 0)
        if (r["snow"] or 0) >= 1 and ds >= max(1.0, 0.5 * (o["snow"] or 0)):
            out.append((3 if r["snow"] >= 4 else 2, f'{day}: snow forecast up {o["snow"]:.1f}" -> {r["snow"]:.1f}"'))
        elif (o["snow"] or 0) >= 1 and ds <= -max(1.0, 0.5 * o["snow"]):
            out.append((0, f'{day}: snow forecast down {o["snow"]:.1f}" -> {r["snow"]:.1f}"'))
        ice_o = o["lo"] is not None and o["lo"] <= 32 and (o["rain"] or 0) >= 0.05
        ice_n = r["lo"] is not None and r["lo"] <= 32 and (r["rain"] or 0) >= 0.05
        if ice_n and not ice_o:
            out.append((3, f'{day}: new ICE risk (rain {r["rain"]:.2f}" with low {r["lo"]:.0f}F)'))
        if (r["gust"] or 0) >= 50 and (o["gust"] or 0) < 50:
            out.append((2, f'{day}: gusts now {r["gust"]:.0f} mph (was {o["gust"]:.0f})'))
    return out


def route_zips(route: str, every_mi: float = 25) -> list[dict]:
    """ZIP codes along a route via Nominatim reverse geocoding (1 req/s, cached 30 days)."""
    r = lib.Route(route)
    seen, out = set(), []
    for mi, (lon, lat) in r.sample(every_mi):
        before = lib.STATS["nominatim.openstreetmap.org net"]
        a = {}
        for zoom in (14, 10):  # street level first; rural highway points often only have a postcode at town level
            try:
                d = lib.get(f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom={zoom}&addressdetails=1&lat={lat:.4f}&lon={lon:.4f}",
                            ttl=30 * 86400)
            except Exception:  # noqa: BLE001
                break
            a = d.get("address", {})
            if a.get("postcode"):
                break
            if lib.STATS["nominatim.openstreetmap.org net"] != before:
                time.sleep(1.1)
                before = lib.STATS["nominatim.openstreetmap.org net"]
        z = (a.get("postcode") or "")[:5]
        if re.fullmatch(r"\d{5}", z) and z not in seen:
            seen.add(z)
            out.append({"mi": round(mi), "zip": z, "label": f'{a.get("city") or a.get("town") or a.get("village") or a.get("hamlet") or a.get("county", "")}, '
                                                             f'{a.get("ISO3166-2-lvl4", "")[-2:]}'})
        if lib.STATS["nominatim.openstreetmap.org net"] != before:
            time.sleep(1.1)  # Nominatim usage policy: max 1 request per second
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("zips", nargs="*")
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--route")
    ap.add_argument("--no-nws", action="store_true")
    a = ap.parse_args()
    if a.route:
        for z in route_zips(a.route):
            print(f'mi {z["mi"]:>4}  {z["zip"]}  {z["label"]}')
        return
    infos = [zip_info(z) for z in a.zips]
    try:
        fs = fetch(infos, a.days)
    except Exception as e:  # noqa: BLE001
        for p in infos:
            print(render_fallback(p, a.hours, e))
        return
    for f in fs:
        print(render(f, a.hours, a.days, None if a.no_nws else nws_text(f["lat"], f["lon"])), "\n")


if __name__ == "__main__":
    main()

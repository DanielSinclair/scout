# /// script
# requires-python = ">=3.11"
# ///
"""Find Tesla Superchargers along a route or near a place.

  uv run tools/superchargers.py --route i80                 # every Supercharger on the route, with route mile + gaps
  uv run tools/superchargers.py --route ca70 --max-off 3    # include sites up to 3 mi off the route
  uv run tools/superchargers.py --near "Winnemucca, NV"     # closest sites to a town (geocoded)
  uv run tools/superchargers.py --near 39.94,-120.94 --radius 40
  uv run tools/superchargers.py --route i80 --json

Shows stalls, max kW, status, address and the gap to the next site (the number that matters for range).
Data: supercharge.info's community-maintained list (refreshed daily). Check the Tesla app for live stall
availability and pricing. Geocoding: Open-Meteo (no key).
"""
import argparse
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

OK = ("OPEN", "EXPANDING")
ATTRIBUTION = "Supercharger locations: supercharge.info (community-maintained)."


def sites(include_planned=False):
    for s in lib.superchargers():
        if s.get("status") in OK or (include_planned and s.get("status") in ("CONSTRUCTION", "PERMIT")):
            yield s


def fmt(s):
    a = s.get("address", {})
    stalls = s.get("stallCount") or "?"
    kw = s.get("powerKilowatt") or "?"
    other = " · open to other EVs" if s.get("otherEVs") else ""
    st = "" if s.get("status") == "OPEN" else f" [{s.get('status')}]"
    sid = f' [sc:{s["id"]}]' if s.get("id") is not None else ""  # station id for driver reports (report_station)
    return f'{s["name"]}{st}: {stalls} stalls, {kw} kW · {a.get("street", "")}, {a.get("city", "")} {a.get("state", "")}{other}{sid}'


US_STATES = {k: v for k, v in lib.STATE_NAMES.items() if k != "DC"}  # the 50 states


def _name_variants(name):
    """'St George' -> also 'St. George', 'Saint George' (geocoders index one spelling); same for Mt/Ft."""
    out = [name]
    for short, long_ in (("St", "Saint"), ("Mt", "Mount"), ("Ft", "Fort")):
        m = re.match(rf"^{short}\.?\s+(.*)$", name, re.I)
        if m:
            out += [f"{short}. {m.group(1)}", f"{long_} {m.group(1)}", f"{short} {m.group(1)}"]
        m = re.match(rf"^{long_}\s+(.*)$", name, re.I)
        if m:
            out += [f"{short}. {m.group(1)}", f"{short} {m.group(1)}"]
    return list(dict.fromkeys(out))


def geocode(q):
    """(lon, lat, label) for 'lat,lon' or 'Place, ST' / 'Place, State' / 'Place, Country'. With a state/country hint
    the result MUST match it (never silently another continent's namesake); without one, US results win."""
    m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", q)
    if m:
        return float(m.group(2)), float(m.group(1)), q
    name = q.split(",")[0].strip()
    hint = q.split(",")[1].strip() if "," in q else ""
    want_state = US_STATES.get(hint.upper(), hint if hint.title() in US_STATES.values() else "")
    seen, ids = [], set()
    for n in _name_variants(name):  # gather every spelling first: 'St George' alone finds only the airport
        d = lib.get("https://geocoding-api.open-meteo.com/v1/search?count=20&language=en&format=json&name=" + urllib.parse.quote(n))
        for r in d.get("results") or []:
            k = r.get("id") or (r.get("name"), r.get("latitude"), r.get("longitude"))
            if k not in ids:
                ids.add(k)
                seen.append(r)
    # towns first (GeoNames PPL*), then by population: 'St George, UT' is the city, not its airport
    seen.sort(key=lambda r: (not str(r.get("feature_code", "")).startswith("PPL"), -(r.get("population") or 0)))
    for r in seen:
            a1, cc = (r.get("admin1") or "").lower(), (r.get("country_code") or "").lower()
            if want_state:
                ok = cc == "us" and a1 == want_state.lower()
            elif hint:
                ok = hint.lower() in (a1, cc, (r.get("country") or "").lower())
            else:
                ok = cc == "us"
            if ok:
                return r["longitude"], r["latitude"], f'{r["name"]}, {r.get("admin1", "")}'
    if seen and not hint:
        r = seen[0]
        return r["longitude"], r["latitude"], f'{r["name"]}, {r.get("admin1", "")}, {r.get("country_code", "")}'
    near = "; ".join(f'{r["name"]}, {r.get("admin1", "")}, {r.get("country_code", "")}' for r in seen[:5])
    raise ValueError(f"Couldn't find {q!r}" + (f" in {want_state or hint}" if hint else "") + (f" (closest names: {near})" if near else "")
                     + ". Try another spelling, a nearby town, or 'lat,lon'.")


def along(route_key, max_off):
    r = lib.Route(route_key)
    # cheap prefilter: the route's own bounding box padded ~0.5 deg (any region, not just the West)
    los, las = [x for x, _ in r.pts], [y for _, y in r.pts]
    box = (min(los) - 0.5, max(los) + 0.5, min(las) - 0.5, max(las) + 0.5)
    hits = []
    for s in sites():
        p = (s["gps"]["longitude"], s["gps"]["latitude"])
        if not (box[0] < p[0] < box[1] and box[2] < p[1] < box[3]):
            continue
        off, mi = r.locate(p, stride=3)
        if off <= max_off:
            hits.append({"mi": round(mi, 1), "off_mi": round(off, 1), "site": s})
    hits.sort(key=lambda h: h["mi"])
    for a, b in zip(hits, hits[1:] + [None]):
        a["gap_to_next"] = round((b["mi"] if b else r.miles) - a["mi"], 1)
    return r, hits


def near(q, radius, limit):
    lo, la, label = geocode(q)
    out = []
    for s in sites():
        d = lib.hav((lo, la), (s["gps"]["longitude"], s["gps"]["latitude"]))
        if d <= radius:
            out.append({"dist_mi": round(d, 1), "site": s})
    return label, sorted(out, key=lambda h: h["dist_mi"])[:limit]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--route", choices=lib.load_routes())
    g.add_argument("--near", help='town ("Elko, NV") or "lat,lon"')
    ap.add_argument("--max-off", type=float, default=1.5, help="miles off the route to include (default 1.5)")
    ap.add_argument("--radius", type=float, default=50, help="search radius in miles for --near (default 50)")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.route:
        r, hits = along(a.route, a.max_off)
        if a.json:
            print(json.dumps({"attribution": ATTRIBUTION, "sites": [
                {**{k: v for k, v in h.items() if k != "site"}, "name": h["site"]["name"],
                 "stalls": h["site"].get("stallCount"), "kw": h["site"].get("powerKilowatt"),
                 "lat": h["site"]["gps"]["latitude"], "lon": h["site"]["gps"]["longitude"],
                 "address": h["site"].get("address")} for h in hits]}, indent=1))
            return
        big = max(hits, key=lambda h: h["gap_to_next"]) if hits else None
        gap = f'; longest gap {big["gap_to_next"]:.0f} mi' if big else ""
        print(f'{r.meta["name"]}: {len(hits)} Superchargers within {a.max_off:g} miles of the route{gap}.\n')
        print("| Route mi | Off route | Next site in | Supercharger |\n|---|---|---|---|")
        for h in hits:
            warn = " ⚠️" if h["gap_to_next"] > 120 else ""
            print(f'| {h["mi"]:.0f} | {h["off_mi"]} mi | {h["gap_to_next"]:.0f} mi{warn} | {fmt(h["site"])} |')
        if big:
            print(f'\nLongest gap: {big["gap_to_next"]:.0f} mi after {big["site"]["name"]} (mile {big["mi"]:.0f}). '
                  "Winter cold and mountain climbs can cut highway range by 30-40%; run the EV charge plan for your car.")
        print(f"\n{ATTRIBUTION} Check the Tesla app for live stall availability.")
    else:
        label, hits = near(a.near, a.radius, a.limit)
        if a.json:
            print(json.dumps({"attribution": ATTRIBUTION, "sites": [
                {"dist_mi": h["dist_mi"], "name": h["site"]["name"], "stalls": h["site"].get("stallCount"),
                 "kw": h["site"].get("powerKilowatt"), "address": h["site"].get("address")} for h in hits]}, indent=1))
            return
        first = f'nearest is {hits[0]["site"]["name"]}, {hits[0]["dist_mi"]:.0f} mile{"" if round(hits[0]["dist_mi"]) == 1 else "s"} away' if hits else "none found"
        print(f"{len(hits)} Superchargers within {a.radius:.0f} miles of {label}; {first}.\n")
        for h in hits:
            print(f'- {h["dist_mi"]} mi: {fmt(h["site"])}')
        if not hits:
            print("- none")
        print(f"\n{ATTRIBUTION} Check the Tesla app for live stall availability.")


if __name__ == "__main__":
    main()

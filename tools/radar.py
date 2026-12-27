# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Weather radar for the candidate routes.

  uv run tools/radar.py                 # composite map with every route drawn + per-station loops
  uv run tools/radar.py --routes i80 ca70
  uv run tools/radar.py --no-loops      # composite map only

Output (radar/<timestamp>/):
  composite_routes.png   NEXRAD base-reflectivity mosaic (Iowa Environmental Mesonet) with the routes
                         overlaid and labelled, so you can see which corridor the precipitation sits on.
  <STATION>_loop.gif     NWS RIDGE ~1-hour animated loop for each radar along the routes.
  <STATION>_latest.gif   Latest single frame.
Radar shows precipitation, not road surface: snow often shows weaker (blue/green) than rain. Pair it
with conditions.py (chain controls) and routecams.py (what the road looks like).
"""
import argparse
import io
import os
import sys
import time

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

# NEXRAD sites covering each corridor
STATIONS = {
    "KMTX": "Salt Lake City (Wasatch, I-80/I-15 north)",
    "KICX": "Cedar City (I-15 south Utah)",
    "KLRX": "Elko (I-80 central Nevada, US-50 east)",
    "KRGX": "Reno (I-80 Reno, Donner east side, US-395, US-50 west)",
    "KBBX": "Beale AFB (Donner west slope, CA-70 Feather River, Sacramento)",
    "KDAX": "Sacramento (I-80 Sacramento, US-50/CA-88 west slopes)",
    "KMUX": "San Francisco Bay (I-80 Bay Area, Alameda)",
    "KBHX": "Eureka (far north, CA-36 west end)",
    "KESX": "Las Vegas (I-15 Nevada)",
    "KEYX": "Edwards AFB (Mojave, CA-58)",
    "KHNX": "Hanford (CA-58 Tehachapi, San Joaquin Valley)",
}
ROUTE_STATIONS = {
    "i80": ["KMTX", "KLRX", "KRGX", "KBBX", "KDAX", "KMUX"],
    "ca70": ["KMTX", "KLRX", "KRGX", "KBBX", "KDAX", "KMUX"],
    "us50": ["KMTX", "KLRX", "KRGX", "KDAX", "KMUX"],
    "ca88": ["KMTX", "KLRX", "KRGX", "KDAX", "KMUX"],
    "ca36": ["KMTX", "KLRX", "KRGX", "KBBX", "KBHX", "KDAX", "KMUX"],
    "south": ["KMTX", "KICX", "KESX", "KEYX", "KHNX", "KMUX"],
}
COLORS = {"i80": "#ff2d2d", "ca70": "#ff9f1a", "us50": "#c86bff", "ca88": "#ff5cc8", "ca36": "#ffe14d", "south": "#4dd2ff"}
BBOX = (-123.2, 34.2, -111.2, 42.2)  # lon_min, lat_min, lon_max, lat_max
W, H = 1500, 1000


PALETTE = ["#ff2d2d", "#ff9f1a", "#c86bff", "#ff5cc8", "#ffe14d", "#4dd2ff", "#7dff6b", "#ffffff"]


def composite(routes, out):
    rs = {k: lib.Route(k) for k in routes}
    xs = [p[0] for r in rs.values() for p in r.pts]
    ys = [p[1] for r in rs.values() for p in r.pts]
    pad = 0.6
    lo0, la0, lo1, la1 = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad  # fit any route, not just the West
    url = ("https://mesonet.agron.iastate.edu/GIS/radmap.php?layers%5B%5D=nexrad&layers%5B%5D=uscounties"
           f"&layers%5B%5D=interstates&bbox={lo0},{la0},{lo1},{la1}&width={W}&height={H}")
    im = Image.open(io.BytesIO(lib.get(url, raw=True, timeout=90))).convert("RGB")
    dr = ImageDraw.Draw(im)
    font = ImageFont.load_default(size=16)
    xy = lambda p: ((p[0] - lo0) / (lo1 - lo0) * W, (la1 - p[1]) / (la1 - la0) * H)  # noqa: E731  (plain lat/lon grid)
    legend_y = 60
    for i, (k, r) in enumerate(rs.items()):
        color = r.meta.get("color") or COLORS.get(k) or PALETTE[i % len(PALETTE)]
        pts = [xy(p) for p in r.pts[::3]]
        dr.line(pts, fill="black", width=7)
        dr.line(pts, fill=color, width=3)
        dr.rectangle([W - 470, legend_y, W - 450, legend_y + 14], fill=color)
        dr.text((W - 445, legend_y - 1), f"{k}: {r.meta['name'][:48]}", fill="white", font=font, stroke_width=2, stroke_fill="black")
        legend_y += 22
    marks = {}
    for r in rs.values():
        for end in ("start", "end"):
            e = r.meta.get(end, {})
            if e.get("lonlat"):
                marks[e.get("label", end)[:24]] = tuple(e["lonlat"])
        for ps in r.meta.get("passes", []):
            marks[ps["name"]] = (ps["lon"], ps["lat"])
    for name, p in marks.items():
        x, y = xy(p)
        dr.ellipse([x - 4, y - 4, x + 4, y + 4], fill="white", outline="black")
        dr.text((x + 6, y - 8), name, fill="white", font=font, stroke_width=2, stroke_fill="black")
    p = os.path.join(out, "composite_routes.png")
    im.save(p)
    return p


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--routes", nargs="+", default=list(lib.load_routes()), choices=lib.load_routes())
    ap.add_argument("--no-loops", action="store_true")
    a = ap.parse_args()
    out = os.path.join(lib.ROOT, "radar", time.strftime("%Y%m%d-%H%M"))
    os.makedirs(out, exist_ok=True)
    print(composite(a.routes, out))
    if not a.no_loops:
        routes_cfg = lib.load_routes()
        stations = sorted({s for k in a.routes for s in routes_cfg[k].get("radar_stations") or ROUTE_STATIONS.get(k, [])})
        for s in stations:
            for kind in ("loop", "0"):
                try:
                    b = lib.get(f"https://radar.weather.gov/ridge/standard/{s}_{kind}.gif", raw=True, timeout=60)
                    p = os.path.join(out, f"{s}_{'latest' if kind == '0' else 'loop'}.gif")
                    open(p, "wb").write(b)
                except Exception as e:  # noqa: BLE001
                    print(f"{s} {kind}: failed ({e})")
            print(f"{s}  {STATIONS[s]}")
    print(out)


if __name__ == "__main__":
    main()

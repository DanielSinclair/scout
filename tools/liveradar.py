# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Live, high-resolution radar along a route segment or around a place, with what it means for the road.

  uv run tools/liveradar.py --route i80 --from-mi 480 --to-mi 600
  uv run tools/liveradar.py --near "Truckee, CA" --radius-mi 40 --loop-min 60
  uv run tools/liveradar.py --route ca70 --site KBBX           # add a single-radar super-resolution panel

Sources (free, public, US government):
- NOAA MRMS (Multi-Radar Multi-Sensor) via the NWS opengeo.ncep.noaa.gov GeoServer WMS:
  - conus_bref_qcd: quality-controlled base reflectivity, a ~1 km mosaic of every NEXRAD plus gap-fillers, every ~2 min.
  - conus_pcpn_typ: MRMS precipitation flag (rain / snow / convective / hail / cool-season rain) at the same resolution.
- Single-site NEXRAD super-resolution reflectivity (<site>_sr_bref, 0.5 deg x 250 m): sharper near the radar, but
  blocked or overshooting in mountains. MRMS blends radars and is usually better over the Sierra.
- Basemap: USGS The National Map (public domain) in the same Web-Mercator frame, so overlays line up exactly.

Output (--out, default radar/live-<timestamp>/):
- radar.png: MRMS reflectivity + precipitation type, plus the site panel when asked.
- loop.gif: reflectivity animation, when --loop-min is set.
- summary.json: route-mile segments with precipitation type and intensity.

Caveat: radar sees precipitation aloft, not the road. In the mountains, low snow is often under the beam. No echo is
NOT proof of a dry road: pair with chain controls and cameras.
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

WMS = "https://opengeo.ncep.noaa.gov/geoserver/{ws}/{layer}/ows"
CAPS = "https://opengeo.ncep.noaa.gov/geoserver/{ws}/ows?service=WMS&request=GetCapabilities&version=1.3.0"
USGS = "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/export"
R = 6378137.0
SITES = {  # NEXRAD WSR-88D sites in the western US (lat, lon)
    "KMTX": (41.263, -112.448), "KICX": (37.591, -112.862), "KLRX": (40.740, -116.803), "KRGX": (39.754, -119.462),
    "KBBX": (39.496, -121.632), "KDAX": (38.501, -121.678), "KMUX": (37.155, -121.898), "KHNX": (36.314, -119.632),
    "KESX": (35.701, -114.891), "KEYX": (35.098, -117.561), "KVTX": (34.412, -119.179), "KSOX": (33.818, -117.636),
    "KNKX": (32.919, -117.042), "KYUX": (32.495, -114.657), "KBHX": (40.498, -124.292), "KCBX": (43.490, -116.236),
    "KSFX": (43.106, -112.686), "KMAX": (42.081, -122.717), "KFSX": (34.574, -111.198), "KIWA": (33.289, -111.670),
    "KGJX": (39.062, -108.214), "KRTX": (45.715, -122.965), "KPDT": (45.691, -118.853),
}
PTYPE = [  # MRMS precip flag legend order (left to right), fallback colours measured from the legend
    ("warm rain", (4, 80, 164)), ("snow", (200, 200, 200)), ("convective rain", (255, 50, 50)), ("hail", (150, 0, 150)),
    ("cool rain (near freezing)", (110, 255, 255)), ("tropical rain", (0, 249, 0)), ("tropical convective", (0, 160, 0)),
]
UA_NOTE = "Radar: NOAA/NWS MRMS (opengeo.ncep.noaa.gov) - Basemap: USGS The National Map"


# ---------- projection ----------
def merc(lon, lat):
    return R * math.radians(lon), R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def frame_bbox(points, width, pad=0.12, min_span_m=60000, aspect=(0.45, 1.4)):
    """Web-Mercator bbox around (lon,lat) points with padding, reshaped to a sane aspect. Returns (bbox, w, h)."""
    xs, ys = zip(*(merc(*p) for p in points))
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    sx, sy = max(x1 - x0, min_span_m) * (1 + 2 * pad), max(y1 - y0, min_span_m) * (1 + 2 * pad)
    a = sy / sx
    if a < aspect[0]:
        sy = sx * aspect[0]
    elif a > aspect[1]:
        sx = sy / aspect[1]
    h = int(round(width * sy / sx))
    return (cx - sx / 2, cy - sy / 2, cx + sx / 2, cy + sy / 2), width, h


def to_px(lon, lat, bbox, w, h):
    x, y = merc(lon, lat)
    return (x - bbox[0]) / (bbox[2] - bbox[0]) * w, (bbox[3] - y) / (bbox[3] - bbox[1]) * h


# ---------- fetch ----------
def times(ws, layer):
    """Available ISO times for a layer, oldest first (GetCapabilities, cached 60 s)."""
    txt = lib.get(CAPS.format(ws=ws), raw=True, ttl=60).decode("utf-8", "replace")
    i = txt.find(f"<Name>{layer}</Name>")
    if i < 0:
        raise ValueError(f"layer {layer} not offered by {ws}")
    m = re.search(r'<Dimension name="time"[^>]*>([^<]+)<', txt[i:i + 20000])
    return [t.strip() for t in m.group(1).split(",")] if m else []


def getmap(ws, layer, bbox, w, h, t=None):
    url = (WMS.format(ws=ws, layer=layer) + "?service=WMS&version=1.3.0&request=GetMap&styles=&format=image/png&transparent=true"
           f"&layers={layer}&crs=EPSG:3857&bbox={','.join(f'{v:.1f}' for v in bbox)}&width={w}&height={h}"
           + (f"&time={t}" if t else ""))
    b = lib.get(url, raw=True, timeout=60, ttl=86400 if t else 90)
    return Image.open(io.BytesIO(b)).convert("RGBA")


def basemap(bbox, w, h):
    url = (f"{USGS}?bbox={','.join(f'{v:.1f}' for v in bbox)}&bboxSR=3857&imageSR=3857&size={w},{h}&format=png&transparent=false&f=image")
    try:
        im = Image.open(io.BytesIO(lib.get(url, raw=True, timeout=60, ttl=30 * 86400))).convert("RGB").resize((w, h))
    except Exception:  # noqa: BLE001  (radar without a basemap beats no radar)
        return Image.new("RGBA", (w, h), (235, 235, 235, 255))
    gray = im.convert("L").convert("RGB")
    return Image.blend(Image.blend(im, gray, 0.55), Image.new("RGB", (w, h), (255, 255, 255)), 0.35).convert("RGBA")


def legend(ws, layer):
    try:
        b = lib.get(f"{WMS.format(ws=ws, layer=layer)}?service=WMS&request=GetLegendGraphic&format=image/png&layer={layer}",
                    raw=True, ttl=7 * 86400)
        return Image.open(io.BytesIO(b)).convert("RGBA")
    except Exception:  # noqa: BLE001
        return None


# ---------- decoding colours ----------
def refl_table(leg):
    """[(rgb, dBZ)] from the reflectivity legend: a linear ramp, ticks every 10 dBZ 50 px apart, 0 dBZ at x=137."""
    if leg is None:
        return []
    w = leg.size[0]
    return [(leg.getpixel((x, 4))[:3], (x - 137) / 5.0) for x in range(w)]


def ptype_table(leg):
    if leg is None or leg.size[0] < 400:
        return PTYPE
    step = leg.size[0] / len(PTYPE)
    return [(name, leg.getpixel((int(step * i + step / 2), 4))[:3]) for i, (name, _) in enumerate(PTYPE)]


def _d2(a, b):
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


def dbz_at(im, x, y, table, r=2):
    """Max dBZ in a (2r+1)^2 window (~a few km): radar pixels are noisy and the road is a line."""
    best = None
    for dx in range(-r, r + 1):
        for dy in range(-r, r + 1):
            px, py = int(x) + dx, int(y) + dy
            if 0 <= px < im.size[0] and 0 <= py < im.size[1]:
                c = im.getpixel((px, py))
                if c[3] < 40:
                    continue
                rgb, v = min(table, key=lambda t: _d2(t[0], c[:3]))
                if _d2(rgb, c[:3]) < 2500 and (best is None or v > best):
                    best = v
    return best


def ptype_at(im, x, y, table, r=1):
    votes = {}
    for dx in range(-r, r + 1):
        for dy in range(-r, r + 1):
            px, py = int(x) + dx, int(y) + dy
            if 0 <= px < im.size[0] and 0 <= py < im.size[1]:
                c = im.getpixel((px, py))
                if c[3] < 40:
                    continue
                name, rgb = min(table, key=lambda t: _d2(t[1], c[:3]))
                if _d2(rgb, c[:3]) < 3600:
                    votes[name] = votes.get(name, 0) + 1
    # most hazardous type present wins ties (hail > snow > cool rain > ...)
    order = ["hail", "snow", "cool rain (near freezing)", "convective rain", "tropical convective", "warm rain", "tropical rain"]
    return min(votes, key=lambda n: (-votes[n], order.index(n))) if votes else None


def intensity(ptype, dbz):
    if dbz is None or dbz < 5:
        return None
    if ptype == "snow":
        return "light" if dbz < 10 else "moderate" if dbz < 20 else "heavy" if dbz < 30 else "very heavy (wet snow?)"
    return "light" if dbz < 20 else "moderate" if dbz < 35 else "heavy" if dbz < 45 else "very heavy"


def route_segments(samples, refl, ptyp, rt, pt, bbox, w, h):
    """Contiguous route stretches with precipitation: [{from_mi, to_mi, type, intensity, max_dbz}]."""
    segs, cur = [], None
    for mi, (lon, lat) in samples:
        x, y = to_px(lon, lat, bbox, w, h)
        v = dbz_at(refl, x, y, rt)
        ty = ptype_at(ptyp, x, y, pt) if v is not None and v >= 5 else None
        it = intensity(ty, v)
        key = (ty or "precipitation", it) if it else None
        if key and cur and cur["key"] == key:
            cur["to_mi"], cur["max_dbz"] = mi, max(cur["max_dbz"], v)
        else:
            if cur:
                segs.append(cur)
            cur = {"key": key, "from_mi": mi, "to_mi": mi, "max_dbz": v} if key else None
    if cur:
        segs.append(cur)
    return [{"from_mi": round(s["from_mi"]), "to_mi": round(s["to_mi"]), "type": s["key"][0], "intensity": s["key"][1],
             "max_dbz": round(s["max_dbz"])} for s in segs]


# ---------- drawing ----------
def font(size):
    for f in ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def draw_route(im, line, ticks, bbox, color="#ff2d2d"):
    w, h = im.size
    d = ImageDraw.Draw(im)
    lw = max(3, w // 320)
    pts = [to_px(lon, lat, bbox, w, h) for lon, lat in line]
    d.line(pts, fill="white", width=lw + 4, joint="curve")
    d.line(pts, fill=color, width=lw, joint="curve")
    f = font(max(12, w // 90))
    for mi, (lon, lat) in ticks:
        x, y = to_px(lon, lat, bbox, w, h)
        if 0 <= x < w and 0 <= y < h:
            d.ellipse((x - lw, y - lw, x + lw, y + lw), fill="black", outline="white")
            d.text((x + lw + 3, y - lw - 3), f"mi {mi:.0f}", fill="black", font=f, stroke_width=3, stroke_fill="white")


def draw_place(im, lon, lat, label, bbox):
    w, h = im.size
    d = ImageDraw.Draw(im)
    x, y = to_px(lon, lat, bbox, w, h)
    r = max(6, w // 160)
    d.ellipse((x - r, y - r, x + r, y + r), fill="#ff2d2d", outline="white", width=3)
    d.text((x + r + 4, y - r), label, fill="black", font=font(max(13, w // 80)), stroke_width=3, stroke_fill="white")


def panel(base, overlay, title, leg, draw_fn):
    w, h = base.size
    im = Image.alpha_composite(base, overlay)
    draw_fn(im)
    hdr = max(30, w // 40)
    lh = (leg.size[1] + 8) if leg is not None else 0
    out = Image.new("RGBA", (w, h + hdr + lh), (255, 255, 255, 255))
    ImageDraw.Draw(out).text((10, hdr // 6), title, fill="black", font=font(max(14, w // 75)))
    out.paste(im, (0, hdr))
    if leg is not None:
        out.paste(leg, (10, h + hdr + 4), leg)
    return out


def age_str(t):
    ts = dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
    mins = (dt.datetime.now(dt.timezone.utc) - ts).total_seconds() / 60
    local = ts.astimezone(dt.timezone(dt.timedelta(hours=-8))).strftime("%H:%M PT")
    return ts.strftime("%Y-%m-%d %H:%M UTC"), local, mins


# ---------- main ----------
def build(route=None, from_mi=None, to_mi=None, near=None, radius_mi=40.0, width=1400, loop_min=0, site=None, out=None):
    if not route and not near:
        raise ValueError(lib.ASK_ROUTE)  # no default route: give a route (segment) or a place (near)
    width = max(600, min(int(width), 2400))
    line, ticks, samples, place, color = [], [], [], None, "#ff2d2d"
    if near:
        import superchargers
        lon, lat, label = superchargers.geocode(near)
        place = (lon, lat, label)
        dlat = radius_mi / 69.0
        dlon = radius_mi / (69.0 * math.cos(math.radians(lat)))
        pts = [(lon - dlon, lat - dlat), (lon + dlon, lat + dlat)]
    if route:
        r = lib.Route(route)
        color = r.meta.get("color", color)
        lo = 0 if from_mi is None else max(0, from_mi)
        hi = r.miles if to_mi is None else min(r.miles, to_mi)
        line = [tuple(p) for m, p in zip(r.cum, r.pts) if lo <= m <= hi]
        span = hi - lo
        step = 10 if span <= 150 else 25 if span <= 400 else 50
        ticks = [(m, p) for m, p in r.sample(step) if lo <= m <= hi]
        samples = [(m, p) for m, p in r.sample(2) if lo <= m <= hi]
        if not near:
            pts = line
    bbox, w, h = frame_bbox(pts, width)

    t_refl = times("conus", "conus_bref_qcd")
    t_typ = times("conus", "conus_pcpn_typ")
    if not t_refl:
        raise RuntimeError("MRMS reflectivity has no available times (service problem): radar UNKNOWN")
    latest = t_refl[-1]
    base = basemap(bbox, w, h)
    refl = getmap("conus", "conus_bref_qcd", bbox, w, h, latest)
    ptyp = getmap("conus", "conus_pcpn_typ", bbox, w, h, t_typ[-1] if t_typ else None)
    leg_r, leg_p = legend("conus", "conus_bref_qcd"), legend("conus", "conus_pcpn_typ")
    utc, local, age = age_str(latest)

    def overlay(im):
        if line:
            draw_route(im, line, ticks, bbox, color)
        if place:
            draw_place(im, *place, bbox)

    panels = [panel(base, refl, f"MRMS reflectivity (QC, ~1 km)  {utc} / {local}  ({age:.0f} min old)", leg_r, overlay),
              panel(base, ptyp, "MRMS precipitation type   WS warm rain - S SNOW - C convective - H hail - CS cool rain "
                                "(near freezing) - ST/CT tropical", leg_p, overlay)]
    site_note = None
    if site or (route and samples and (samples[-1][0] - samples[0][0]) <= 200):
        cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        lon_c = math.degrees(cx / R)
        lat_c = math.degrees(2 * math.atan(math.exp(cy / R)) - math.pi / 2)
        s = (site or min(SITES, key=lambda k: lib.hav((lon_c, lat_c), (SITES[k][1], SITES[k][0])))).upper()
        if site or lib.hav((lon_c, lat_c), (SITES[s][1], SITES[s][0])) < 120:
            try:
                ws, layer = s.lower(), f"{s.lower()}_sr_bref"
                ts_ = times(ws, layer)
                sim = getmap(ws, layer, bbox, w, h, ts_[-1] if ts_ else None)
                su, sl, sa = age_str(ts_[-1]) if ts_ else ("?", "?", float("nan"))
                panels.append(panel(base, sim, f"{s} super-resolution reflectivity (single radar, 250 m)  {su} / {sl}  "
                                               f"({sa:.0f} min old)", legend(ws, layer), overlay))
                site_note = s
            except Exception as e:  # noqa: BLE001
                site_note = f"{s} unavailable: {e}"[:120]
    tot_h = sum(p.size[1] for p in panels) + 24
    sheet = Image.new("RGB", (w, tot_h), "white")
    y = 0
    for p in panels:
        sheet.paste(p.convert("RGB"), (0, y))
        y += p.size[1]
    ImageDraw.Draw(sheet).text((10, y + 4), UA_NOTE + " - radar shows precipitation aloft, not the road surface",
                               fill="#555", font=font(max(11, w // 120)))

    out = out or os.path.join(lib.ROOT, "radar", "live-" + time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out, exist_ok=True)
    png = os.path.join(out, "radar.png")
    sheet.save(png, optimize=True)
    jpg = os.path.join(out, "radar.jpg")
    sheet.save(jpg, quality=88)

    gif = None
    if loop_min and loop_min > 0:
        cutoff = dt.datetime.fromisoformat(latest.replace("Z", "+00:00")) - dt.timedelta(minutes=min(loop_min, 120))
        ts = [t for t in t_refl if dt.datetime.fromisoformat(t.replace("Z", "+00:00")) >= cutoff]
        ts = ts[:: max(1, math.ceil(len(ts) / 12))]
        if ts[-1] != latest:
            ts.append(latest)
        frames = []
        lw = min(w, 1000)
        for t in ts:
            im = Image.alpha_composite(base, getmap("conus", "conus_bref_qcd", bbox, w, h, t))
            overlay(im)
            u, lo_, _ = age_str(t)
            ImageDraw.Draw(im).text((10, 10), f"{u} / {lo_}", fill="black", font=font(max(16, w // 60)),
                                    stroke_width=3, stroke_fill="white")
            im = im.convert("RGB").resize((lw, int(h * lw / w)))
            frames.append(im.convert("P", palette=Image.ADAPTIVE, colors=255))
        gif = os.path.join(out, "loop.gif")
        frames[0].save(gif, save_all=True, append_images=frames[1:], duration=[450] * (len(frames) - 1) + [1600], loop=0,
                       optimize=True)

    segs = route_segments(samples, refl, ptyp, refl_table(leg_r), ptype_table(leg_p), bbox, w, h) if samples else []
    summary = {"radar_time_utc": latest, "age_min": round(age, 1), "route": route,
               "from_mi": samples[0][0] if samples else None, "to_mi": samples[-1][0] if samples else None,
               "near": place[2] if place else None, "segments": segs, "site_panel": site_note,
               "png": png, "jpg": jpg, "gif": gif, "stale": age > 20}
    json.dump(summary, open(os.path.join(out, "summary.json"), "w"), indent=1)
    return summary


def describe(s):
    L = [f'Radar (NOAA MRMS) at {s["radar_time_utc"]}, {s["age_min"]:.0f} min old'
         + (" - STALE: treat radar as UNKNOWN" if s["stale"] else "")]
    if s["route"]:
        L.append(f'{s["route"]} mi {s["from_mi"]:.0f}-{s["to_mi"]:.0f}:')
        if s["segments"]:
            for g in s["segments"]:
                warn = "  <-- winter hazard" if g["type"] in ("snow", "hail", "cool rain (near freezing)") else ""
                L.append(f'  mi {g["from_mi"]}-{g["to_mi"]}: {g["intensity"]} {g["type"]} (max {g["max_dbz"]} dBZ){warn}')
        else:
            L.append("  no precipitation echo on the route right now (mountain snow can sit under the beam: "
                     "this is NOT proof of a dry road)")
    if s["near"]:
        L.append(f'centered on {s["near"]}')
    if s["site_panel"]:
        L.append(f'single-site panel: {s["site_panel"]}')
    L.append("Radar shows precipitation, not road surface; official chain controls and cameras override it.")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route")
    ap.add_argument("--from-mi", type=float)
    ap.add_argument("--to-mi", type=float)
    ap.add_argument("--near", help='place name ("Truckee, CA") or "lat,lon"')
    ap.add_argument("--radius-mi", type=float, default=40)
    ap.add_argument("--width", type=int, default=1400)
    ap.add_argument("--loop-min", type=int, default=0, help="also render an animated loop of the last N minutes (<=120)")
    ap.add_argument("--site", help="add a single-radar super-resolution panel (e.g. KRGX); auto for short segments")
    ap.add_argument("--out")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    s = build(a.route, a.from_mi, a.to_mi, a.near, a.radius_mi, a.width, a.loop_min, a.site, a.out)
    print(json.dumps(s, indent=1) if a.json else describe(s))
    print(os.path.dirname(s["png"]))


if __name__ == "__main__":
    main()

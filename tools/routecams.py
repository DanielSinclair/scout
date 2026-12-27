# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Live traffic-camera snapshots + Caltrans pavement sensors along a route, as contact sheets.

  uv run tools/routecams.py --route i80                 # every camera on the I-80 route
  uv run tools/routecams.py --route i80 --every 10      # at most one camera per 10 route-miles
  uv run tools/routecams.py --route i80 --from-mi 500 --to-mi 620   # just Reno -> Auburn (Donner)

Output: cameras/<route>_<timestamp>/sheet_NN.jpg (3x3 grids, each tile labelled with route mile,
source and camera name) plus summary.txt. Open the sheets yourself, or hand them to Claude to read.
Sources (no key): UDOT + NDOT 511 camera lists, Caltrans CWWP2 CCTV + RWIS.
"""
import argparse
import concurrent.futures as cf
import io
import json
import os
import re
import sys
import time

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import camquality  # noqa: E402
import lib  # noqa: E402
import datetime as dt  # noqa: E402

SURF = {"3": "DRY", "4": "trace moisture", "5": "WET", "6": "chem-wet", "7": "ICE WARNING", "8": "ice watch",
        "9": "SNOW WARNING", "10": "snow watch", "11": "absorption", "12": "dew", "13": "FROST"}


def ibi_cams(base, tag):
    out = []
    for c in lib.ibi_list(base, "Cameras"):
        p = lib.wkt_point(c)
        if not p:
            continue
        for im in c.get("images", []):
            if im.get("disabled") or im.get("blocked"):
                continue
            name = " ".join(x for x in (c.get("roadway"), c.get("location") or im.get("description")) if x and x != "Unknown")
            out.append({"p": p, "name": name, "url": base + im["imageUrl"], "src": tag})
    return out


def ct_cams(d):
    out = []
    try:
        recs = lib.caltrans("cctv", d)
    except Exception:  # noqa: BLE001
        return []
    for c in recs:
        if c.get("inService") != "true":
            continue
        L = c["location"]
        out.append({"p": (float(L["longitude"]), float(L["latitude"])),
                    "name": f'{L["route"]} {L["locationName"]} {L["elevation"]}ft',
                    "url": c["imageData"]["static"]["currentImageURL"], "src": "CT"})
    return out


def ct_rwis(route, districts, max_age_h=3, health=None):
    """Latest fresh pavement-sensor reading per station. The feed mixes in months-old records, so filter by age.
    health (optional list) receives (district, problem) for a feed that failed or has no fresh record at all, so callers
    can say UNKNOWN instead of 'no stations'."""
    now, best = time.time(), {}
    for d in districts:
        try:
            recs = lib.caltrans("rwis", d)
        except Exception as e:  # noqa: BLE001
            if health is not None:
                health.append((d, f"feed error {type(e).__name__}: {str(e)[:60]}"))
            continue
        newest = max((lib.ct_epoch(r) or 0 for r in recs), default=0)
        if health is not None and now - newest > max_age_h * 3600:
            health.append((d, "feed stale, newest record " + (time.strftime("%Y-%m-%d", time.gmtime(newest)) if newest else "none")))
        for r in recs:
            ep = lib.ct_epoch(r)
            if r.get("inService") != "true" or ep is None or now - ep > max_age_h * 3600:
                continue
            L = r["location"]
            off, mi = route.locate((float(L["longitude"]), float(L["latitude"])))
            if off > 1.0:
                continue
            k = L["locationName"]
            if k in best and best[k]["ep"] >= ep:
                continue
            data = r.get("rwisData", {})
            try:
                a = int(data["temperatureData"]["essTemperatureSensorTable"][0]["essTemperatureSensorEntry"]["essAirTemperature"])
                air = None if a > 1000 else round(a / 10 * 9 / 5 + 32)
            except Exception:  # noqa: BLE001
                air = None
            surf = [SURF.get(s["essPavementSensorEntry"].get("essSurfaceStatus"), "n/a")
                    for s in data.get("pavementSensorData", {}).get("essPavementSensorTable", [])]
            best[k] = {"ep": ep, "mi": mi, "name": f'{L["route"]} {k} ({L["elevation"]} ft)', "air": air,
                       "surf": "/".join(surf) or "n/a", "age_min": round((now - ep) / 60)}
    return sorted(best.values(), key=lambda r: r["mi"])


def fetch(c):
    try:
        b = lib.get(c["url"] + ("&" if "?" in c["url"] else "?") + f"t={int(time.time())}", timeout=25, raw=True, retries=1, ttl=0)
    except Exception:  # noqa: BLE001
        b = None
    q = camquality.assess(b, c["p"][1], c["p"][0], dt.datetime.now(dt.timezone.utc))
    c["quality"] = q
    c["raw"] = b
    if b is None or "corrupt" in q["flags"]:
        return c, None
    im = Image.open(io.BytesIO(b)).convert("RGB")
    im.thumbnail((480, 300))
    return c, im


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route", required=True, choices=lib.load_routes())
    ap.add_argument("--max-off", type=float, default=0.4, help="max miles from the route line (default 0.4)")
    ap.add_argument("--every", type=float, default=0, help="keep at most one camera per N route-miles (0 = all)")
    ap.add_argument("--from-mi", type=float, default=0)
    ap.add_argument("--to-mi", type=float, default=1e9)
    ap.add_argument("--out", help="output dir (default cameras/<route>_<time>)")
    ap.add_argument("--save-frames", action="store_true", help="also save each original frame + quality.json (for labelling / evals)")
    a = ap.parse_args()

    route = lib.Route(a.route)
    out = a.out or os.path.join(lib.ROOT, "cameras", f'{a.route}_{time.strftime("%Y%m%d-%H%M")}')
    os.makedirs(out, exist_ok=True)

    cams = [c for st, base in lib.ibi_states(route.meta["states"]) for c in ibi_cams(base, st)]
    if "CA" in route.meta["states"]:
        for d in route.meta.get("caltrans_districts", []):
            cams += ct_cams(d)
    cams += [{"p": tuple(c["lonlat"]), "name": c["name"], "url": c["url"], "src": c.get("src", "X")} for c in lib.extra_cameras()]
    on = []
    for c in cams:
        off, mi = route.locate(c["p"])
        if off <= a.max_off and a.from_mi <= mi <= a.to_mi:
            c["mi"] = mi
            on.append(c)
    on.sort(key=lambda c: c["mi"])
    if a.every:
        kept, last = [], -1e9
        for c in on:
            if c["mi"] - last >= a.every:
                kept.append(c)
                last = c["mi"]
        on = kept

    with cf.ThreadPoolExecutor(12) as ex:
        res = list(ex.map(fetch, on))
    ok = [(c, im) for c, im in res if im is not None]

    font = ImageFont.load_default(size=15)
    cols, rows, W, H = 3, 3, 480, 320
    sheets = []
    for s in range(0, len(ok), cols * rows):
        sheet = Image.new("RGB", (cols * W, rows * H), "black")
        dr = ImageDraw.Draw(sheet)
        for k, (c, im) in enumerate(ok[s:s + cols * rows]):
            x, y = (k % cols) * W, (k // cols) * H
            sheet.paste(im, (x, y + 20))
            dr.rectangle([x, y, x + W, y + 19], fill="#222")
            q = c.get("quality", {})
            bad = [f for f in q.get("flags", []) if f != "twilight"]
            dr.text((x + 4, y + 2), f'mi {c["mi"]:.0f} [{c["src"]}] {c["name"]}'[:62], fill="yellow", font=font)
            if bad:
                tag = ("UNUSABLE: " if not q.get("usable", True) else "LOW CONF: ") + ",".join(bad)
                dr.rectangle([x, y + 20, x + 10 + 8 * len(tag), y + 40], fill="#b00000")
                dr.text((x + 4, y + 22), tag, fill="white", font=font)
        p = os.path.join(out, f"sheet_{len(sheets) + 1:02d}.jpg")
        sheet.save(p, quality=80)
        sheets.append(p)

    lines = [f'{route.meta["name"]}: {len(on)} cameras within {a.max_off} mi, {len(ok)} images fetched, '
             f'{len(sheets)} sheets, {time.strftime("%Y-%m-%d %H:%M %Z")}']
    lines += [f'  no image: mi {c["mi"]:.0f} [{c["src"]}] {c["name"]}' for c, im in res if im is None]
    unusable = [(c, c["quality"]) for c, _ in res if not c["quality"]["usable"]]
    lowc = [(c, c["quality"]) for c, _ in res if c["quality"]["usable"] and c["quality"]["confidence"] == "low"]
    lines.append(f"Quality gates: {len(res) - len(unusable)} usable, {len(unusable)} unusable, {len(lowc)} low-confidence (night/twilight)")
    lines += [f'  UNUSABLE mi {c["mi"]:.0f} [{c["src"]}] {c["name"][:50]}: {",".join(q["flags"])}' for c, q in unusable]
    if a.save_frames:
        fd = os.path.join(out, "frames")
        os.makedirs(fd, exist_ok=True)
        meta = []
        for c, _ in res:
            if not c.get("raw"):
                continue
            slug = re.sub(r"[^A-Za-z0-9]+", "_", c["name"])[:50].strip("_")
            fn = f'mi{c["mi"]:04.0f}_{c["src"]}_{slug}.jpg'
            open(os.path.join(fd, fn), "wb").write(c["raw"])
            meta.append({"file": fn, "mi": round(c["mi"], 1), "src": c["src"], "name": c["name"], "lat": c["p"][1], "lon": c["p"][0],
                         "url": c["url"], "quality": {k: v for k, v in c["quality"].items() if k not in ("hash", "sig")}})
        json.dump(meta, open(os.path.join(fd, "frames.json"), "w"), indent=1)
        lines.append(f"Saved {len(meta)} original frames to {fd}")
    rw = ct_rwis(route, route.meta.get("caltrans_districts", [])) if "CA" in route.meta["states"] else []
    lines.append(f"Caltrans pavement sensors on route (readings < 3 h old): {len(rw)}")
    lines += [f'  mi {r["mi"]:5.0f} {r["name"][:46]:46} air {r["air"]}F  surface {r["surf"]}  ({r["age_min"]} min old)' for r in rw]
    open(os.path.join(out, "summary.txt"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(out)


if __name__ == "__main__":
    main()

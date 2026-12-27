"""Camera pages: stable "latest image" URLs, the drive view (/cams), its JSON feed (/cams.json), the camera_page MCP
tool, and frame variants (width + AVIF/WebP/JPEG/PNG). Pure functions over the Worker snapshot (build_snapshot), a
line-by-line port of worker/src/cams.ts: keep the two in step. tests/test_camera_page.py and worker/test/cams.test.ts
both compare against worker/test/fixtures/camera_page.golden.json.

Public URLs never contain underscores: camera ids map "_" -> "--", frame paths "<cam>_HHMMSS.jpg" -> "<cam>-HHMMSS.jpg",
route/pass/region keys use hyphens in query strings (the resolvers accept either)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import urllib.parse

from camnames import clean_name

WIDTHS = (160, 320, 640, 1280)  # accepted in ?w= / .wNNN for old links; ignored: images are always native resolution
FORMATS = ("avif", "webp", "jpeg", "png", "original")
# Visually lossless re-encodes only, kept only when smaller than the original (else the original bytes are served).
QUALITY = {"jpeg": 95, "webp": 92, "avif": 88}  # explicit ?format= requests only; browsers get the original
REFRESH_S = 60
PAGE_MAX = 40
PAGE_MAX_CAP = 60
TOOL_MAX = 12
MAX_FRAME_AGE_S = 6 * 3600
PASS_SPAN_MI = 30
DRIVE_PAD_MI = 3

NOTE = ("To show the driver, open page_url in the browser (drive view: big current image, thumbnails in route order below; tap through to see ahead). "
        "To build your own page, use latest_image_url in <img> tags and refresh every 60 s (poll json_url with If-None-Match for changes); "
        "official chain controls override what images look like.")
FORMATS_DOC = ("Images are always served at the camera's native resolution (never resized; ?w= is accepted for old links and ignored). "
               "?format=avif|webp|jpeg|png|original picks the encoding; without it the agency's original image is served. "
               "Re-encodes are visually lossless and used only when smaller than the original, otherwise the original bytes are served. "
               "Variants are made once per frame and cached; frame URLs are immutable, latest URLs redirect (60 s).")

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE_FILE = os.path.join(HERE, "static", "cams.html")

# ------------------------------------------------------------------ URL-safe ids and frame paths


def pub_id(cid: str) -> str:
    return cid.replace("_", "--")


def internal_ids(pid: str) -> list[str]:
    return [pid, pid.replace("--", "_")] if "--" in pid else [pid]


def pub_key(k: str) -> str:
    return k.replace("_", "-")


_STEM_CANON = re.compile(r"^(\d{8}/.+)_(\d{6})$")
_STEM_PUB = re.compile(r"^(\d{8}/.+)-(\d{6})$")
_VARIANT = re.compile(r"^(\d{8}/[A-Za-z0-9._~@:+-]+?)(?:\.w(\d{2,4}))?\.(jpe?g|png|webp|avif)$")


def pub_path(path: str) -> str:
    m = re.match(r"^(\d{8}/)(.+)_(\d{6})(\..+)$", path)
    return f"{m[1]}{m[2].replace('_', '--')}-{m[3]}{m[4]}" if m else path.replace("_", "--")


def canonical_url(path: str, query: str) -> str | None:
    """Only canonicalize public Scout paths. Keep signatures and non-Scout parameters intact."""
    new = path
    if path.startswith("/f/"):
        prefix = re.match(r"^/f/(?:[0-9a-f]{24}/)?", path)[0]
        new = prefix + pub_path(path[len(prefix):])
    elif path.startswith("/cam/"):
        new = pub_id(path)
    elif path.startswith(("/r/", "/og/", "/static/", "/api/v1/")) or path == "/api/chain_controls":
        new = pub_key(path)
    params = query
    if path.rstrip("/") in ("/map", "/cams", "/cams.json", "/api/search"):
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
        clean = [(k, pub_id(v) if k in ("ids", "cam") else pub_key(v) if k in ("region", "pass", "route", "from", "to", "q") else v)
                 for k, v in pairs]
        if clean != pairs:
            params = urllib.parse.urlencode(clean)
    if new != path or params != query:
        return urllib.parse.quote(new, safe="/:@+~") + ("?" + params if params else "")
    return None


def snap_width(w) -> int | None:
    """Always None: images are never resized (owner rule: native resolution only). Kept so old ?w= / .wNNN links work."""
    return None


def parse_frame_path(p: str):
    """(orig canonical path, width | None, fmt | None) for a public or canonical frame path, or None."""
    if ".." in p or len(p) > 200:
        return None
    m = _VARIANT.match(p)
    if not m:
        return None
    stem, ext = m[1], m[3].lower()
    if _STEM_CANON.match(stem):
        pass
    elif _STEM_PUB.match(stem):
        s = _STEM_PUB.match(stem)
        stem = f"{s[1].replace('--', '_')}_{s[2]}"
    else:
        return None
    orig_ext = "png" if ext == "png" else "jpg"
    w = snap_width(int(m[2])) if m[2] else None
    fmt = "webp" if ext == "webp" else "avif" if ext == "avif" else ("png" if ext == "png" else "jpeg") if m[2] else None
    return f"{stem}.{orig_ext}", w, fmt


def pick_format(explicit, accept) -> str:
    """The agency's original bytes unless a format is asked for explicitly (?format= or a .webp/.avif path). Accept
    headers are ignored: re-encoding an already-compressed DOT JPEG is a second lossy generation that smears detail
    (snow, road texture, the camera's own text) for a few KB."""
    e = (explicit or "").lower().replace("jpg", "jpeg")
    return e if e in FORMATS else "original"


def variant_path(orig: str, w, fmt: str) -> str:
    orig_fmt = "png" if orig.endswith(".png") else "jpeg"
    f = orig_fmt if fmt == "original" else fmt
    if not w and f == orig_fmt:
        return orig
    stem = re.sub(r"\.(jpe?g|png)$", "", orig)
    return f"{stem}{f'.w{w}' if w else ''}.{'jpg' if f == 'jpeg' else f}"


MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "avif": "image/avif"}


def make_variant(frames_root: str, variants_root: str, vpath: str, negotiated: bool = False) -> str | None:
    """File path of a stored variant (made once with Pillow, written atomically), the original, or None.
    Never resizes: every output has the source's pixel dimensions. A re-encode (visually lossless quality) is kept only
    when it is smaller than the original; otherwise the original bytes are returned (DOT JPEGs are often tiny already).
    `negotiated` is kept for call-site compatibility; the rule is the same for explicit formats."""
    ref = parse_frame_path(vpath)
    if not ref:
        return None
    orig, w, fmt = ref
    src = os.path.realpath(os.path.join(frames_root, orig))
    if not src.startswith(os.path.realpath(frames_root) + os.sep) or not os.path.isfile(src):
        return None
    want = variant_path(orig, w, fmt or "original")
    if want == orig:
        return src
    dst = os.path.realpath(os.path.join(variants_root, want))
    if not dst.startswith(os.path.realpath(variants_root) + os.sep):
        return None
    if os.path.isfile(dst):
        return src if os.path.isfile(dst + ".big") else dst
    from PIL import Image  # noqa: PLC0415
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    f = want.rsplit(".", 1)[1]
    with Image.open(src) as im:
        im.load()
        if f in ("jpg", "avif") and im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        tmp = f"{dst}.tmp{os.getpid()}"
        if f == "jpg":
            im.save(tmp, "JPEG", quality=QUALITY["jpeg"], optimize=True, progressive=True)
        elif f == "webp":
            im.save(tmp, "WEBP", quality=QUALITY["webp"], method=4)
        elif f == "avif":
            im.save(tmp, "AVIF", quality=QUALITY["avif"], speed=6)
        else:
            im.save(tmp, "PNG", optimize=True)
    os.replace(tmp, dst)
    if os.path.getsize(dst) >= os.path.getsize(src):
        open(dst + ".big", "w").close()  # remembered: later requests get the (smaller) original straight away
        return src
    return dst


# ------------------------------------------------------------------ snapshot helpers (ports of worker/src/status.ts)

RANK = {"none": 0, "R-1": 1, "R-2": 2, "R-3": 3, "HT": 4, "CLOSED": 5}
CC_LONG = {"R-0": "no controls", "R-1": "R1 chains or snow tires", "R-2": "R2 chains unless 4WD/AWD + snow tires",
           "R-3": "R3 chains on ALL vehicles", "HT": "TRAFFIC HELD", "CLOSED": "CLOSED", "FEED_DOWN": "STATUS UNKNOWN (feed unavailable)"}
CAR_RELEVANT = {"R-1", "R-2", "R-3", "HT", "CLOSED"}
CAM_BAD_FLAGS = {"frozen_feed", "stale_timestamp", "fetch_error", "blank", "placeholder"}
OFFLINE_FLAGS = {"camera_offline", "placeholder", "blank"}  # camquality.assess() reason "offline": show "Camera offline", not the photo


def js(x) -> str:
    """A number as JavaScript prints it (560.0 -> 560)."""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x)


def jround(x: float) -> int:
    return math.floor(x + 0.5)


def ago(ts, now) -> str:
    if not ts:
        return "unknown"
    m = max(0, jround((now - ts) / 60))
    if m < 1:
        return "just now"
    if m < 90:
        return f"{m} min ago"
    return f"{m / 60:.{1 if m < 600 else 0}f} h ago"


def norm(t: str, strip: bool = False) -> str:
    s = (t or "").lower().replace("mt.", "mt").replace("'", "")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    if strip:
        s = re.sub(r"\b(pass|summit|the|road|roads|conditions?|status|how is|hows)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def compact(s: str) -> str:
    return norm(s).replace(" ", "")


def within(x: dict, mi: float, r: float) -> bool:
    if x.get("mi") is None:
        return False
    to = x.get("to_mi") if x.get("to_mi") is not None else x["mi"]
    return min(x["mi"], to) - r <= mi <= max(x["mi"], to) + r


def norm_status(s) -> str:
    t = (s or "none").strip()
    if t.upper().startswith("CLOSED"):
        return "CLOSED"
    return t if t in RANK else "none"


def good_frame(c: dict):
    f = c.get("last_good_frame") or ((c.get("latest_frame") or {}).get("usable") and c.get("latest_frame")) or None
    if not f or not f.get("path") or not f.get("usable"):
        return None
    if any(x in CAM_BAD_FLAGS for x in f.get("flags") or []):
        return None
    return f


def all_passes(snap: dict, table: dict) -> list[dict]:
    out = {}
    for k, p in (table or {}).items():
        ll = p.get("ll") or (None, None)
        out[k] = {"key": k, "name": p.get("name", k), "hwy": p.get("hwy"), "region": p.get("region"), "lat": ll[0], "lon": ll[1],
                  "seasonal": p.get("seasonal"), "aliases": list(p.get("aliases", [])), "routes": []}
    for p in snap.get("passes") or []:
        base = out.get(p["key"], {})
        aliases = list(dict.fromkeys([*base.get("aliases", []), *(p.get("aliases") or [])]))
        out[p["key"]] = {**base, **p, "aliases": aliases, "routes": p.get("routes") or []}
    known = {r["key"] for r in snap.get("routes", [])} | {r["key"] for r in snap.get("cold") or []}
    for p in out.values():
        p["routes"] = [r for r in p["routes"] if r["route"] in known]
    return list(out.values())


def resolve_pass(name: str, snap: dict, table: dict):
    ps = all_passes(snap, table)
    for strip in (False, True):
        q = norm(name, strip)
        if not q:
            continue
        for p in ps:
            for n in (p["key"].replace("_", " "), p.get("name", ""), *(p.get("aliases") or [])):
                nn = norm(n, strip)
                if q == nn or q.replace(" ", "") == nn.replace(" ", ""):
                    return p
    q = norm(name, True)
    if not q:
        return None
    for p in ps:
        for n in (p.get("name", ""), *(p.get("aliases") or [])):
            words = norm(n, True).split(" ")
            if all(w in words for w in q.split(" ")):
                return p
    return None


def resolve_route(q: str, snap: dict, table: dict):
    if not q:
        return None
    routes = snap.get("routes", [])
    cq = compact(q)
    for r in routes:
        if r["key"].lower() == q.lower() or compact(r["key"]) == cq:
            return r
    for r in routes:
        if compact(r["label"]) == cq:
            return r
    p = resolve_pass(q, snap, table)
    if p and p["routes"]:
        hit = next((r for r in routes if r["key"] == p["routes"][0]["route"]), None)
        if hit:
            return hit
        return None
    words = [w for w in norm(q.replace("-", ""), True).split(" ") if w]
    if words:
        hits = [r for r in routes if all(w in norm(f'{r["key"]} {r["label"].replace("-", "")}').split(" ") for w in words)]
        if hits:
            return sorted(hits, key=lambda r: 1 if r.get("kind") == "corridor" else 0)[0]
    return None


def resolve_cold(q: str, snap: dict, table: dict):
    cold = snap.get("cold") or []
    if not q or not cold:
        return None
    cq = compact(q)
    hit = next((r for r in cold if compact(r["key"]) == cq or compact(r["label"]) == cq), None)
    if hit:
        return hit
    p = resolve_pass(q, snap, table)
    if p and p["routes"]:
        c = next((r for r in cold if r["key"] == p["routes"][0]["route"]), None)
        if c:
            return c
    words = [w for w in norm(q.replace("-", ""), True).split(" ") if w]
    if words:
        return next((r for r in cold if all(w in norm(f'{r["key"]} {r["label"].replace("-", "")}').split(" ") for w in words)), None)
    return None


def resolve_region(q: str, snap: dict):
    if not q:
        return None
    cq = compact(q)
    regs = snap.get("regions", [])
    for r in regs:
        if compact(r["key"]) == cq or compact(r["name"]) == cq:
            return r
    words = [w for w in norm(q, True).split(" ") if len(w) > 2]
    scored = []
    for r in regs:
        hay = norm(f'{r["key"].replace("_", " ")} {r["name"]} {r.get("blurb") or ""} {" ".join(r.get("states") or [])}').split(" ")
        n = sum(1 for w in words if w in hay)
        if n:
            scored.append((n, r))
    if scored:
        return sorted(scored, key=lambda x: -x[0])[0][1]
    st = q.strip().upper()
    return next((r for r in regs if st in (r.get("states") or [])), None)


def warming_text(label: str) -> str:
    return f"Scout is just starting to collect conditions for {label}; ask again in a few minutes. Until then, check the state 511 site and weather.gov."


def official_near(route: dict, mi, now: float, radius: float = 10) -> str:
    if mi is None:
        return ""
    if route.get("feed_down"):
        return "OFFICIAL: chain-control status UNKNOWN (feed down); do not assume clear"
    full = [c for c in route.get("closures", []) if c.get("active_now") and c.get("full") and within(c, mi, radius)]
    if full:
        c = sorted(full, key=lambda c: abs(c["mi"] - mi))[0]
        return re.sub(r"\s+", " ", f'OFFICIAL: CLOSED {c.get("dir") or ""} at {c.get("location") or c.get("road")} (mi {js(c["mi"])})')
    cc = [x for x in route.get("chain_controls", []) if x["status"] in CAR_RELEVANT and within(x, mi, radius)]
    if not cc:
        return f"OFFICIAL: no chain controls within {js(radius)} mi" if route.get("official") else "OFFICIAL: no chain-control feed for this road yet"
    w = sorted(cc, key=lambda x: (-RANK.get(norm_status(x["status"]), 0), abs(x["mi"] - mi)))[0]
    s = f'OFFICIAL: {CC_LONG.get(w["status"], w["status"])} at {w["location"]} {w.get("dir") or ""} (mi {js(w["mi"])}, checked {ago(route.get("checked_ts"), now)})'
    return re.sub(r"\s+\(", " (", s, count=1)


def official_level(route: dict, mi, radius: float = 10) -> str:
    if mi is None or route.get("feed_down"):
        return "unknown"
    if any(c.get("active_now") and c.get("full") and within(c, mi, radius) for c in route.get("closures", [])):
        return "CLOSED"
    cc = [norm_status(x["status"]) for x in route.get("chain_controls", []) if x["status"] in CAR_RELEVANT and within(x, mi, radius)]
    if not cc:
        return "none" if route.get("official") else "unknown"
    return sorted(cc, key=lambda s: -RANK[s])[0]


def num(x, d: int = 1):
    if x is None or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return math.floor(x * 10 ** d + 0.5) / 10 ** d


def weather_at(route: dict, mi):
    if mi is None:
        return None
    pts = sorted([p for p in (route.get("weather") or {}).get("points") or [] if abs(p["mi"] - mi) <= 10], key=lambda p: abs(p["mi"] - mi))
    if not pts:
        return None
    p = pts[0]
    return {"name": p.get("name"), "mi": num(p["mi"]), "now": p.get("now"), "temp_f": num(p.get("temp_f"), 0),
            "snow_next_12h_in": num(p.get("snow_next_12h_in")), "max_gust_next_12h_mph": num(p.get("max_gust_next_12h_mph"), 0)}


# ------------------------------------------------------------------ selection


def _cams_of(r: dict, now: float) -> list[dict]:
    return [c for c in r.get("cameras", []) if good_frame(c) and now - good_frame(c)["ts"] < MAX_FRAME_AGE_S]


def on_route(cam) -> bool:
    """False for a nearby town street camera (service/routematch.py); absent = on route (older snapshots)."""
    return cam.get("on_route") is not False and cam.get("kind") != "nearby"


def _mile(p) -> tuple:
    """Mile order; within a ~2-mile stretch on-route cameras come before nearby street cameras (as worker/src/cams.ts)."""
    m = p[0].get("route_mile") or 0
    return (math.floor(m / 2), not on_route(p[0]), m)


def travel(picks) -> str | None:
    if len(picks) < 2:
        return None
    a, b = picks[0][0], picks[-1][0]
    dx = (b["lon"] - a["lon"]) * math.cos((a["lat"] + b["lat"]) / 2 * math.pi / 180)
    dy = b["lat"] - a["lat"]
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return None
    if abs(dx) >= abs(dy):
        return "eastbound" if dx > 0 else "westbound"
    return "northbound" if dy > 0 else "southbound"


def orient(picks, d: str | None):
    d = re.sub(r"bound$", "", (d or "").lower())
    if not d or len(picks) < 2:
        return picks
    if d == "desc":
        return picks[::-1]
    if d == "asc":
        return picks
    t = travel(picks)
    if not t:
        return picks
    want = {"east": "eastbound", "west": "westbound", "north": "northbound", "south": "southbound"}.get(d)
    opposite = {"eastbound": "westbound", "westbound": "eastbound", "northbound": "southbound", "southbound": "northbound"}[t]
    return picks[::-1] if want == opposite else picks


def thin(xs: list, n: int, keep):
    if len(xs) <= n:
        return xs
    step = len(xs) / n
    idx = []
    for i in range(n):
        j = math.floor(i * step)
        if j not in idx:
            idx.append(j)
    if keep is not None and keep not in idx:
        near = sorted(idx, key=lambda a: abs(a - keep))[0]
        idx.remove(near)
        idx.append(keep)
    return [xs[i] for i in sorted(idx)]


def select_cameras(snap: dict, q: dict, now: float, table: dict, drive: dict | None = None) -> dict:
    """q: route, pass, region, ids, from, to, dir, max (all optional). drive: {route, from_mi, to_mi, from_label, to_label}."""
    try:
        mx = int(q.get("max") or PAGE_MAX)
    except (TypeError, ValueError):
        mx = PAGE_MAX
    mx = max(1, min(PAGE_MAX_CAP, mx))

    def sel(kind, key, title, where, picks, center=None, **extra):
        center_id = picks[center][0]["id"] if center is not None and center < len(picks) else None
        picks = thin(picks, mx, center)
        if kind not in ("ids", "region"):
            picks = orient(picks, q.get("dir"))
        center = next((i for i, p in enumerate(picks) if p[0]["id"] == center_id), None) if center_id else None
        direction = None if kind in ("region", "ids") else travel(picks)
        return {"kind": kind, "key": key, "title": title, "where": where, "picks": picks, "center": center, "direction": direction, **extra}

    ids = [x.strip() for x in (q.get("ids") or "").split(",") if x.strip()][:PAGE_MAX_CAP]
    if ids:
        picks = []
        for pid in ids:
            want = internal_ids(pid)
            for r in snap.get("routes", []):
                cam = next((c for c in r.get("cameras", []) if c["id"] in want), None)
                if cam:
                    if not any(p[0]["id"] == cam["id"] for p in picks):
                        picks.append((cam, r))
                    break
        return sel("ids", ",".join(ids), "Selected cameras", "you asked for", picks)
    if drive:
        r = next((x for x in snap.get("routes", []) if x["key"] == drive["route"]), None)
        label = f'{drive.get("from_label") or q.get("from")} to {drive.get("to_label") or q.get("to")}'
        if not r:
            c = next((x for x in snap.get("cold") or [] if x["key"] == drive["route"]), None)
            return sel("drive", drive["route"], label, f"from {label}", [],
                       warming={"kind": "route", "key": drive["route"], "label": c["label"] if c else drive["route"]})
        picks = [(c, r) for c in _cams_of(r, now)]
        fm, tm = drive.get("from_mi"), drive.get("to_mi")
        if fm is not None and tm is not None:
            lo, hi = min(fm, tm) - DRIVE_PAD_MI, max(fm, tm) + DRIVE_PAD_MI
            picks = [p for p in picks if p[0].get("route_mile") is not None and lo <= p[0]["route_mile"] <= hi]
        picks.sort(key=_mile)
        if not q.get("dir") and fm is not None and tm is not None and fm > tm:
            picks.reverse()
        return sel("drive", r["key"], f'{r["label"]}: {label}', f'on {r["label"]} from {label}', picks, 0 if picks else None)
    if not (q.get("pass") or q.get("route") or q.get("region")):  # no default pass or route: say how to ask
        import lib  # noqa: PLC0415
        return {"kind": "region", "key": "", "title": "", "where": "", "picks": [], "center": None, "direction": None,
                "error": lib.ASK_ROUTE}
    if q.get("pass"):
        p = resolve_pass(q["pass"], snap, table)
        if p:
            pr = p["routes"][0] if p["routes"] else None
            r = next((x for x in snap.get("routes", []) if pr and x["key"] == pr["route"]), None)
            where = f'on {p["hwy"] + " near " if p.get("hwy") else ""}{p["name"]}'
            if not pr:
                return sel("pass", p["key"], p["name"], where, [], error=f'{p["name"]} is not covered by Scout yet. Check weather.gov and the state 511 site.')
            if not r:
                c = next((x for x in snap.get("cold") or [] if x["key"] == pr["route"]), None)
                return sel("pass", p["key"], p["name"], where, [], warming={"kind": "route", "key": pr["route"], "label": c["label"] if c else p["name"]})
            picks = sorted([(c, r) for c in _cams_of(r, now) if c.get("route_mile") is not None and abs(c["route_mile"] - pr["mi"]) <= PASS_SPAN_MI], key=_mile)
            center = None
            for i, x in enumerate(picks):
                if not on_route(x[0]):
                    continue  # centre on a camera on the highway, never a street camera
                if center is None or abs(x[0]["route_mile"] - pr["mi"]) < abs(picks[center][0]["route_mile"] - pr["mi"]):
                    center = i
            return sel("pass", p["key"], p["name"] + (f', {p["hwy"]}' if p.get("hwy") else ""), where, picks, center)
        if q.get("pass"):
            if not resolve_route(q["pass"], snap, table):
                return _unknown(snap, q["pass"], table)
            q = {**q, "route": q["pass"], "pass": None}
    if q.get("route"):
        r = resolve_route(q["route"], snap, table)
        if not r:
            return _unknown(snap, q["route"], table)
        return sel("route", r["key"], r["label"], f'on {r["label"]}', sorted([(c, r) for c in _cams_of(r, now)], key=_mile))
    reg = resolve_region(q.get("region") or "", snap)
    if not reg:
        return {"kind": "region", "key": q.get("region") or "", "title": q.get("region") or "", "where": "", "picks": [], "center": None,
                "direction": None, "error": f'I don\'t know a region called "{q.get("region")}". Regions: {", ".join(pub_key(r["key"]) for r in snap.get("regions", []))}.'}
    picks, seen = [], set()
    keys = reg.get("routes") or []
    for k in keys:
        r = next((x for x in snap.get("routes", []) if x["key"] == k), None)
        if not r:
            continue
        for cam in [x for x, _ in sorted([(c, r) for c in _cams_of(r, now)], key=_mile)]:
            if cam["id"] in seen:
                continue
            seen.add(cam["id"])
            picks.append((cam, r))
    cold = any(any(c["key"] == k for c in snap.get("cold") or []) for k in keys)
    extra = {"warming": {"kind": "region", "key": reg["key"], "label": reg["name"]}} if not picks and cold else {}
    return sel("region", reg["key"], reg["name"], f'in {reg["name"]}', picks, **extra)


def _unknown(snap, q, table):
    c = resolve_cold(q, snap, table)
    if c:
        return {"kind": "route", "key": c["key"], "title": c["label"], "where": f'on {c["label"]}', "picks": [], "center": None, "direction": None,
                "warming": {"kind": "route", "key": c["key"], "label": c["label"]}}
    routes = ", ".join([pub_key(r["key"]) for r in snap.get("routes", []) if r.get("cameras")][:30])
    return {"kind": "route", "key": q, "title": q, "where": "", "picks": [], "center": None, "direction": None,
            "error": f'I don\'t know a route or pass called "{q}". Routes with cameras: {routes}.'}


# ------------------------------------------------------------------ payload


def page_params(s: dict, q: dict) -> str:
    u = []
    if s["kind"] == "ids":
        u.append(("ids", ",".join(pub_id(p[0]["id"]) for p in s["picks"])))
    elif s["kind"] == "drive":
        u += [("from", q.get("from") or ""), ("to", q.get("to") or "")]
    else:
        u.append(({"pass": "pass", "route": "route"}.get(s["kind"], "region"), pub_key(s["key"])))
    if q.get("dir"):
        u.append(("dir", q["dir"].lower()))
    return urllib.parse.urlencode([(k, pub_key(v)) for k, v in u])


def _jsnum(o):
    """Floats that are whole numbers become ints, so json.dumps matches JSON.stringify."""
    if isinstance(o, float) and o.is_integer():
        return int(o)
    if isinstance(o, dict):
        return {k: _jsnum(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_jsnum(v) for v in o]
    return o


def build_payload(snap: dict, s: dict, q: dict, base: str, frame_url, now: float, tool_max: int | None = None) -> dict:
    """frame_url(orig canonical path) -> public immutable URL."""
    params = page_params(s, q)
    page_url = f"{base}/cams?{params}"
    shown = thin(s["picks"], tool_max, s["center"]) if tool_max else s["picks"]
    cams = []
    for cam, route in shown:
        f = good_frame(cam)
        cid = pub_id(cam["id"])
        fu = frame_url(f["path"]) if f else None
        cams.append({
            "id": cid, "name": clean_name(cam["name"]) if on_route(cam) else cam.get("caption") or clean_name(cam["name"]),
            "road": cam.get("road", ""), "on_route": on_route(cam), "kind": "route" if on_route(cam) else "nearby", "route": pub_key(route["key"]), "route_label": route["label"],
            "mile": num(cam.get("route_mile")), "lat": cam["lat"], "lon": cam["lon"],
            "latest_image_url": f"{base}/cam/{cid}/latest.jpg", "latest_frame_url": fu, "thumb_url": fu,
            "frame_ts": jround(f["ts"]) if f else None, "age_s": max(0, jround(now - f["ts"])) if f else None,
            "usable": bool((cam.get("latest_frame") or {}).get("usable")) and bool(f),
            "offline": bool(OFFLINE_FLAGS & set((cam.get("latest_frame") or {}).get("flags") or [])),  # newest poll is an offline card / blank
            "status": official_level(route, cam.get("route_mile")),
            "nearest_official_status": official_near(route, cam.get("route_mile"), now) or "OFFICIAL: unknown (camera not on a tracked route mile)",
            "weather": weather_at(route, cam.get("route_mile")),
        })
    n = len(s["picks"])
    if s.get("error"):
        speakable = s["error"]
    elif s.get("warming"):
        speakable = warming_text(s["warming"]["label"])
    elif n:
        speakable = f'I found {n} camera{"s" if n > 1 else ""} {s["where"]}; here\'s a live page: {page_url}'
    else:
        speakable = (f'I couldn\'t find usable live camera images {s["where"]} right now (night, storm or feed outage). '
                     "Official chain controls and closures still apply; ask pass_status or route_status.")
    if tool_max:
        cid = s["picks"][s["center"]][0]["id"] if s["center"] is not None else None
        selected = next((i for i, p in enumerate(shown) if p[0]["id"] == cid), -1) if cid else 0
    else:
        selected = s["center"] or 0
    return _jsnum({"speakable": speakable, "title": s["title"], "page_url": page_url, "grid_url": f"{page_url}&view=grid",
                   "json_url": f"{base}/cams.json?{params}", "direction": s["direction"], "selected": max(0, selected), "count": n,
                   "refresh_s": REFRESH_S, "data_as_of": snap.get("generated_at"), "note": NOTE, "formats": FORMATS_DOC, "cameras": cams})


def payload_etag(p: dict) -> str:
    core = json.dumps([p["title"], p["direction"], [[c["id"], c["latest_frame_url"], c["status"],
                                                     re.sub(r"checked [^)]*", "", c["nearest_official_status"]), c["weather"]] for c in p["cameras"]]],
                      separators=(",", ":"))
    return '"' + hashlib.sha1(core.encode()).hexdigest()[:20] + '"'


def tool_text(p: dict) -> str:
    return f'{p["speakable"]}\n{NOTE}\n{json.dumps(p, indent=1, ensure_ascii=False)}'


_page_cache: dict = {}


def page_html() -> str:
    st = os.stat(PAGE_FILE)
    if _page_cache.get("mtime") != st.st_mtime:
        _page_cache.update(mtime=st.st_mtime, html=open(PAGE_FILE, encoding="utf-8").read())
    return _page_cache["html"]


# ------------------------------------------------------------------ from/to drives -> a configured route


def match_drive(origin: str, destination: str, routes: dict | None = None, geocode=None, route_cls=None) -> dict:
    """{route, from_mi, to_mi, from_label, to_label, off_mi} for a drive between two places, or {"error"}. Text match on
    configured route endpoints first (feedback.match_routes); otherwise geocode both places and pick the configured
    route that passes closest to both (the nearest Scout covers)."""
    import lib  # noqa: PLC0415
    import feedback  # noqa: PLC0415
    routes = routes if routes is not None else lib.load_routes()
    route_cls = route_cls or lib.Route
    if geocode is None:
        def geocode(qq):
            import superchargers  # noqa: PLC0415
            return superchargers.geocode(qq)
    try:
        o, d = geocode(origin), geocode(destination)
    except Exception:  # noqa: BLE001
        o = d = None
    keys = feedback.match_routes(origin, destination, routes=routes)
    best = None
    for k in (keys or list(routes)):
        try:
            r = route_cls(k)
        except Exception:  # noqa: BLE001
            continue
        if not (o and d):
            if keys:  # text match without coordinates: the whole route
                return {"route": k, "from_mi": None, "to_mi": None, "from_label": origin.split(",")[0].strip().title(),
                        "to_label": destination.split(",")[0].strip().title(), "off_mi": None}
            continue
        (off_o, mi_o), (off_d, mi_d) = r.locate((o[0], o[1])), r.locate((d[0], d[1]))
        score = max(off_o, off_d)
        if best is None or score < best[0]:
            best = (score, k, mi_o, mi_d)
    if not best:
        return {"error": f"Scout couldn't place {origin!r} and {destination!r} on a route it covers. Try a route or pass name."}
    score, k, mi_o, mi_d = best
    return {"route": k, "from_mi": round(mi_o, 1), "to_mi": round(mi_d, 1), "from_label": origin.split(",")[0].strip().title(),
            "to_label": destination.split(",")[0].strip().title(), "off_mi": round(score, 1)}

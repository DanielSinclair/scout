"""OpenGraph card generator: 1200x630 JPEG built from real, recent traffic-camera frames.

    python service/og.py --db data/route_watch.db --frames data/frames --out data/og/og.jpg [--region sierra_tahoe]
    python service/og.py --db data/route_watch.db --frames data/frames --all data/og    # og.jpg + og-<key>.jpg per active region

Picks up to 4 usable frames from the last 30 min (normal confidence, not night / frozen first; one per camera,
spread across the region's routes), tiles them 2x2, and adds a bottom bar with the title, region, camera names,
"updated HH:MM PT" and the worst official chain-control status. Falls back to a text card when there are no frames.
Writes atomically (tmp + rename). Pillow + stdlib only. Images are JPEG-draft decoded and thumbnailed (low memory).

Run every 10 minutes from systemd (example; not installed by this repo):

    # /etc/systemd/system/scout-og.service
    [Unit]
    Description=Scout OG image render
    [Service]
    Type=oneshot
    User=scout
    Environment=RW_DATA=/var/lib/scout
    ExecStart=/opt/scout/.venv/bin/python /opt/scout/service/og.py --db /var/lib/scout/route_watch.db \
        --frames /var/lib/scout/frames --all /var/lib/scout/og
    Nice=10

    # /etc/systemd/system/scout-og.timer
    [Unit]
    Description=Render Scout OG images every 10 minutes
    [Timer]
    OnBootSec=2min
    OnUnitActiveSec=10min
    [Install]
    WantedBy=timers.target
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import time
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

W, H = 1200, 630
BAR_H = 150
PT = ZoneInfo("America/Los_Angeles")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGIONS_PATH = os.path.join(ROOT, "config", "regions.json")
STALE_S = 60 * int(os.environ.get("RW_PASS_STALE_MIN", "45"))  # same limit as server.PASS_STALE_MIN
RANK = {"unknown": -1, "none": 0, "R-1": 1, "R-2": 2, "R-3": 3, "HT": 4, "CLOSED": 5}
STATUS_TEXT = {"R-1": "Chain control R-1", "R-2": "Chain control R-2", "R-3": "Chain control R-3",
               "HT": "Traffic held", "CLOSED": "Road closed", "none": "No chain controls",
               "unknown": "Status unknown (data stale)"}
# shared status palette (--clear, --chain-r1/2/3, --closed in region.html, docs.css, cams.html)
STATUS_COLOR = {"unknown": (181, 191, 195), "none": (138, 210, 195), "R-1": (255, 210, 122), "R-2": (255, 169, 77), "R-3": (255, 122, 61),
                "HT": (255, 107, 107), "CLOSED": (255, 107, 107)}


def load_regions(path: str = REGIONS_PATH) -> list[dict]:
    with open(path) as f:
        return json.load(f)["regions"]


def _connect(db) -> sqlite3.Connection:
    if isinstance(db, sqlite3.Connection):
        db.row_factory = sqlite3.Row
        return db
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _has_table(c, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def norm_status(s: str | None) -> str:
    s = (s or "none").strip()
    return "CLOSED" if s.upper().startswith("CLOSED") else (s if s in RANK else "none")


def worst_status(c, routes: list[str]) -> tuple[str, str | None]:
    """Worst latest official status across routes -> (status, route). Route is None when there is no official data."""
    if not routes or not _has_table(c, "conditions"):
        return "none", None
    best, where, stale = "none", None, False
    for r in routes:
        row = c.execute("SELECT worst, ts FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (r,)).fetchone()
        if not row:
            continue
        st = norm_status(row["worst"])
        if st == "none" and time.time() - (row["ts"] or 0) > STALE_S:
            stale = True  # an old "no controls" proves nothing: it must not paint the badge green
            continue
        if where is None or RANK[st] > RANK[best]:
            best, where = st, r
    if stale and best == "none":
        return "unknown", where or routes[0]
    return best, where


def region_cameras(c, region: dict | None) -> dict[str, str]:
    """cam_id -> route key (or state) for the region; {} = no restriction (site-wide card)."""
    if not region:
        return {}
    out: dict[str, str] = {}
    routes = region.get("routes") or []
    if routes and _has_table(c, "route_cameras"):
        q = f"SELECT route, cam_id FROM route_cameras WHERE route IN ({','.join('?' * len(routes))})"
        for r in c.execute(q, routes):
            out.setdefault(r["cam_id"], r["route"])
    states = region.get("states") or []
    if states:
        q = f"SELECT id, state FROM cameras WHERE state IN ({','.join('?' * len(states))})"
        for r in c.execute(q, states):
            out.setdefault(r["id"], r["state"])
    return out


def pick_frames(c, region: dict | None = None, n: int = 4, max_age_s: float = 1800, now: float | None = None) -> list[dict]:
    """Latest frame per camera, best first: daytime/normal confidence, then spread across routes, then newest."""
    now = now or time.time()
    rows = c.execute("""SELECT f.cam_id, f.ts, f.confidence, f.flags, f.path, cam.name, cam.road, cam.state
                        FROM frames f JOIN (SELECT cam_id, MAX(ts) mts FROM frames
                                            WHERE ts>=? AND usable=1 AND path IS NOT NULL AND path!='' GROUP BY cam_id) m
                          ON f.cam_id=m.cam_id AND f.ts=m.mts
                        LEFT JOIN cameras cam ON cam.id=f.cam_id""", (now - max_age_s,)).fetchall()
    allowed = region_cameras(c, region)
    if region and allowed:
        rows = [r for r in rows if r["cam_id"] in allowed]
    elif region:
        rows = []
    cands = []
    for r in rows:
        flags = set(filter(None, (r["flags"] or "").split(",")))
        if flags & {"frozen_feed", "stale_timestamp", "fetch_error", "blank", "placeholder"}:
            continue
        penalty = (1 if "night" in flags or "night_glare" in flags else 0) + (1 if r["confidence"] == "low" else 0)
        cands.append((penalty, -r["ts"], dict(r), allowed.get(r["cam_id"]) or r["state"] or "?"))
    cands.sort(key=lambda x: (x[0], x[1]))
    # round-robin over groups (routes/states) so the tiles aren't all one corridor
    groups: dict[str, list[dict]] = {}
    for _, _, d, g in cands:
        groups.setdefault(g, []).append(d)
    picked: list[dict] = []
    while len(picked) < n and any(groups.values()):
        for g in list(groups):
            if groups[g] and len(picked) < n:
                picked.append(groups[g].pop(0))
    return picked


def _font(size: int, bold: bool = False):
    names = (["DejaVuSans-Bold.ttf", "Arial Bold.ttf", "Helvetica-Bold.ttf"] if bold else
             ["DejaVuSans.ttf", "Arial.ttf", "Helvetica.ttf"])
    dirs = ["/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "/System/Library/Fonts/Supplemental",
            "/Library/Fonts", "/System/Library/Fonts", ""]
    for d in dirs:
        for nm in names:
            try:
                return ImageFont.truetype(os.path.join(d, nm) if d else nm, size)
            except OSError:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def _fit(draw, text: str, font, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text + "…"


def _tile(path: str, w: int, h: int) -> Image.Image | None:
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            # cover-crop to w x h. Never downscale (owner rule: native resolution): a big frame is centre-cropped at
            # 1:1; only a frame smaller than the tile is scaled up to cover it.
            sw, sh = im.size
            scale = max(1.0, w / sw, h / sh)
            im = im.resize((max(w, int(sw * scale + 0.5)), max(h, int(sh * scale + 0.5))), Image.BILINEAR)
            x, y = (im.width - w) // 2, (im.height - h) // 2
            return im.crop((x, y, x + w, y + h))
    except Exception:
        return None


def _when(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, PT).strftime("%-I:%M %p PT").lower().replace(" pt", " PT")


def compose(frames: list[dict], frames_dir: str, region_name: str | None, status: tuple[str, str | None],
            now: float | None = None) -> Image.Image:
    now = now or time.time()
    img = Image.new("RGB", (W, H), (33, 54, 52))
    draw = ImageDraw.Draw(img)
    grid_h = H - BAR_H
    tiles = []
    for f in frames:
        full = os.path.realpath(os.path.join(frames_dir, f["path"]))
        if full.startswith(os.path.realpath(frames_dir) + os.sep) and os.path.isfile(full):
            tiles.append((f, full))
    n = len(tiles)
    if n:
        cells = {1: [(0, 0, W, grid_h)],
                 2: [(0, 0, W // 2, grid_h), (W // 2, 0, W, grid_h)],
                 3: [(0, 0, W // 2, grid_h), (W // 2, 0, W, grid_h // 2), (W // 2, grid_h // 2, W, grid_h)]}.get(
            n, [(0, 0, W // 2, grid_h // 2), (W // 2, 0, W, grid_h // 2),
                (0, grid_h // 2, W // 2, grid_h), (W // 2, grid_h // 2, W, grid_h)])
        lab = _font(18, bold=True)
        for (f, full), (x0, y0, x1, y1) in zip(tiles, cells):
            t = _tile(full, x1 - x0 - 2, y1 - y0 - 2)
            if t is None:
                continue
            img.paste(t, (x0 + 1, y0 + 1))
            name = _fit(draw, f.get("name") or f["cam_id"], lab, x1 - x0 - 24)
            tw = draw.textlength(name, font=lab)
            draw.rectangle((x0 + 8, y1 - 36, x0 + 20 + tw, y1 - 8), fill=(0, 0, 0))
            draw.text((x0 + 14, y1 - 33), name, font=lab, fill=(255, 255, 255))
    else:
        big = _font(64, bold=True)
        draw.text((60, 150), "Scout", font=big, fill=(138, 210, 195))
        draw.text((60, 240), _fit(draw, region_name or "Live winter pass conditions", _font(40), W - 120),
                  font=_font(40), fill=(241, 243, 243))
        draw.text((60, 300), "Chain controls · closures · live road cameras", font=_font(28), fill=(181, 191, 195))
    # bottom bar
    y = grid_h
    draw.rectangle((0, y, W, H), fill=(24, 27, 30))
    st, st_route = status
    title = "Scout · Winter road conditions"
    draw.text((32, y + 18), title, font=_font(36, bold=True), fill=(138, 210, 195))
    badge_font = _font(26, bold=True)
    if st_route or region_name:  # no official feed for a region -> grey "coming soon" badge, never a false "all clear"
        label, color = (STATUS_TEXT[st], STATUS_COLOR[st]) if st_route else ("Chain data coming soon", (181, 191, 195))
        bw = draw.textlength(label, font=badge_font) + 32
        draw.rounded_rectangle((W - 32 - bw, y + 18, W - 32, y + 60), radius=22, fill=color)
        draw.text((W - 32 - bw + 16, y + 24), label, font=badge_font, fill=(20, 39, 38))
    sub = region_name or "Sierra · Cascades · Rockies"
    cams = ", ".join((f.get("name") or f["cam_id"]) for f, _ in tiles) if tiles else "no recent camera frames"
    upd = f"updated {_when(max([f['ts'] for f in frames], default=now))}"
    draw.text((32, y + 70), _fit(draw, f"{sub} · {upd}", _font(26), W - 64), font=_font(26), fill=(241, 243, 243))
    draw.text((32, y + 108), _fit(draw, cams, _font(20), W - 64), font=_font(20), fill=(181, 191, 195))
    return img


def generate_og(db_path, frames_dir: str, out_path: str, region: dict | str | None = None,
                now: float | None = None) -> dict:
    """Render one card; returns {'path', 'frames': [cam names], 'status'}."""
    if isinstance(region, str):
        region = next((r for r in load_regions() if r["key"] == region), None)
    c = _connect(db_path)
    try:
        frames = pick_frames(c, region, now=now)
        routes = (region or {}).get("routes") or []
        if not region:
            routes = [r["route"] for r in c.execute("SELECT DISTINCT route FROM conditions")] if _has_table(c, "conditions") else []
        status = worst_status(c, routes)
    finally:
        if not isinstance(db_path, sqlite3.Connection):
            c.close()
    img = compose(frames, frames_dir, (region or {}).get("name"), status, now=now)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = f"{out_path}.tmp{os.getpid()}"
    img.save(tmp, "JPEG", quality=82, optimize=True, progressive=True)
    os.replace(tmp, out_path)
    return {"path": out_path, "frames": [f.get("name") or f["cam_id"] for f in frames], "status": status[0] if status[1] else None}


def generate_all(db_path, frames_dir: str, out_dir: str, regions: list[dict] | None = None) -> list[dict]:
    regions = load_regions() if regions is None else regions
    res = [generate_og(db_path, frames_dir, os.path.join(out_dir, "og.jpg"))]
    for r in regions:
        if r.get("active", True):
            res.append(generate_og(db_path, frames_dir, os.path.join(out_dir, f"og-{r['key']}.jpg"), r))
    return res


def main(argv=None) -> int:
    data = os.environ.get("RW_DATA", os.path.join(ROOT, "data"))
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--db", default=os.path.join(data, "route_watch.db"))
    p.add_argument("--frames", default=os.path.join(data, "frames"))
    p.add_argument("--out", default=os.path.join(data, "og", "og.jpg"))
    p.add_argument("--region", help="region key from config/regions.json")
    p.add_argument("--all", metavar="DIR", nargs="?", const=os.path.join(data, "og"),
                   help="render og.jpg + og-<key>.jpg for every active region into DIR")
    a = p.parse_args(argv)
    res = generate_all(a.db, a.frames, a.all) if a.all else [generate_og(a.db, a.frames, a.out, a.region)]
    for r in res:
        print(f"{r['path']}: {len(r['frames'])} frames, status {r['status'] or 'no data'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

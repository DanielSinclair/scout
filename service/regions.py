"""Region landing pages (/r/<key>) and the /routes index. Pure functions: server.py wires the routes.

render_region(db, region_cfg, base_url, sign=frame_url) -> HTML. `sign(path) -> url` is server.frame_url (signed /f/ URL);
without it, camera images are omitted. Regions come from config/regions.json (load_regions()).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import sqlite3
import time
from pathlib import Path
from string import Template

from campage import pub_key
from camnames import clean_name
from typing import Callable
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGIONS_PATH = os.path.join(ROOT, "config", "regions.json")
ROUTES_PATH = os.path.join(ROOT, "config", "routes.json")
TEMPLATES = Path(__file__).parent
MCP_URL = "https://scout.danielsinclair.me/mcp"
PT = ZoneInfo("America/Los_Angeles")
STALE_S = 60 * int(os.environ.get("RW_PASS_STALE_MIN", "45"))  # same limit as server.PASS_STALE_MIN
RANK = {"unknown": -1, "none": 0, "R-1": 1, "R-2": 2, "R-3": 3, "HT": 4, "CLOSED": 5}
LABEL = {"unknown": "Status unknown (data stale)", "none": "No chain controls", "R-1": "R-1 chains (snow tires OK)", "R-2": "R-2 chains (4WD w/ snow tires OK)",
         "R-3": "R-3 chains on all vehicles", "HT": "Traffic held", "CLOSED": "Closed"}
UNCHECKED = "Scout checks these routes when someone asks. Ask your assistant about a road to check it now."
e = html.escape


def load_regions(path: str = REGIONS_PATH) -> list[dict]:
    with open(path) as f:
        return json.load(f)["regions"]


def _route_names() -> dict[str, str]:
    try:
        with open(ROUTES_PATH) as f:
            return {k: v.get("name", k) for k, v in json.load(f)["routes"].items()}
    except Exception:
        return {}


def _conn(db) -> tuple[sqlite3.Connection, bool]:
    if isinstance(db, sqlite3.Connection):
        db.row_factory = sqlite3.Row
        return db, False
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c, True


def _has(c, t: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone() is not None


def _norm(s) -> str:
    s = (s or "none").strip()
    return "CLOSED" if s.upper().startswith("CLOSED") else (s if s in RANK else "none")


def _ago(ts: float, now: float) -> str:
    m = max(0, int((now - ts) / 60))
    return ("just now" if m < 1 else f"{m} min ago" if m < 90 else f"{m // 60} h ago" if m < 48 * 60
            else f"{m // 1440} days ago")


def route_status(c, routes: list[str], now: float) -> list[dict]:
    """Latest official snapshot per known route: worst status + the checkpoints that have controls."""
    names = _route_names()
    out = []
    for r in routes:
        if r not in names:
            continue  # route key not configured (yet): skip gracefully
        row = c.execute("SELECT id, ts, worst FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (r,)).fetchone() \
            if _has(c, "conditions") else None
        d = {"key": r, "name": names[r], "status": None, "ts": None, "where": []}
        if row:
            d.update(status=_norm(row["worst"]), ts=row["ts"])
            if d["status"] == "none" and now - (row["ts"] or 0) > STALE_S:
                d["status"] = "unknown"  # an old "no chain controls" proves nothing: say unknown, never all-clear
            if _has(c, "chain_controls"):
                for x in c.execute("SELECT location, road, status FROM chain_controls WHERE cond_id=?", (row["id"],)):
                    st = _norm(x["status"])
                    if st != "none":
                        d["where"].append((st, x["location"] or x["road"] or ""))
                d["where"].sort(key=lambda w: -RANK[w[0]])
        out.append(d)
    out.sort(key=lambda d: -RANK.get(d["status"] or "none", -1))
    return out


OFFLINE_FLAGS = {"camera_offline", "placeholder", "blank"}  # camquality reason "offline" (same set as campage.OFFLINE_FLAGS)
OLD_FRAME_S = 7200  # images older than this are shown muted, "Last image 3 days ago"


def region_frames(c, region: dict, n: int = 8, max_age_s: float = 7 * 86400, now: float | None = None) -> list[dict]:
    """Newest usable frame per camera (fresh first). `offline` marks cameras whose newest poll is an offline card or
    blank: the page shows "Camera offline" with the last good image's age instead of the photo."""
    now = now or time.time()
    cams: set[str] = set()
    routes = region.get("routes") or []
    if routes and _has(c, "route_cameras"):
        cams |= {r[0] for r in c.execute(f"SELECT cam_id FROM route_cameras WHERE route IN ({','.join('?' * len(routes))})", routes)}
    if not cams and region.get("states"):
        st = region["states"]
        cams |= {r[0] for r in c.execute(f"SELECT id FROM cameras WHERE state IN ({','.join('?' * len(st))})", st)}
    if not cams:
        return []
    rows = c.execute("""SELECT f.cam_id, f.ts, f.path, f.flags, f.confidence, f.surface, cam.name, cam.road
                        FROM frames f JOIN (SELECT cam_id, MAX(ts) mts FROM frames
                                            WHERE cam_id IN (SELECT value FROM json_each(?)) AND ts>=? AND usable=1
                                              AND path IS NOT NULL AND path!='' GROUP BY cam_id) m
                          ON f.cam_id=m.cam_id AND f.ts=m.mts LEFT JOIN cameras cam ON cam.id=f.cam_id""",
                     (json.dumps(sorted(cams)), now - max_age_s)).fetchall()
    rows = [dict(r) for r in rows if r["cam_id"] in cams and "frozen_feed" not in (r["flags"] or "")]
    latest = {r[0]: r[1] or "" for r in c.execute(
        """SELECT f.cam_id, f.flags FROM frames f JOIN (SELECT cam_id, MAX(ts) mts FROM frames
                                                WHERE cam_id IN (SELECT value FROM json_each(?)) AND ts>=? GROUP BY cam_id) m
           ON f.cam_id=m.cam_id AND f.ts=m.mts""", (json.dumps(sorted(cams)), now - max_age_s))}
    for r in rows:
        r["offline"] = any(fl in OFFLINE_FLAGS for fl in latest.get(r["cam_id"], "").replace(",", " ").split())
    rows.sort(key=lambda r: (r["offline"], now - r["ts"] > OLD_FRAME_S, "night" in (r["flags"] or ""), r["confidence"] == "low", -r["ts"]))
    return rows[:n]


def _badge(st: str | None) -> str:
    if st is None:
        return '<span class="b s-nodata">Not checked yet</span>'  # corridors are checked on demand, not on a schedule'
    if st == "unknown":
        return f'<span class="b s-nodata">{e(LABEL[st])}</span>'
    return f'<span class="b s-{st}">{e(LABEL[st])}</span>'


def render_region(db, region: dict, base_url: str, sign: Callable[[str], str] | None = None,
                  now: float | None = None) -> str:
    now = now or time.time()
    base_url = base_url.rstrip("/")
    c, close = _conn(db)
    try:
        routes = route_status(c, region.get("routes") or [], now)
        frames = region_frames(c, region, now=now)
    finally:
        if close:
            c.close()
    covered = region.get("covered")
    worst = max((r["status"] for r in routes if r["status"]), key=RANK.get, default=None)
    title = f"{region['name']} road conditions — Scout"
    desc = region.get("blurb", "")
    if worst:
        desc = f"{LABEL[worst]} now. {desc}"

    if routes and all(r["status"] is None for r in routes):
        routes_html = f'<p class="soon">{UNCHECKED}</p>'  # nothing collected yet: one line, not a table of "Not checked yet"
    elif routes:
        rows = []
        for r in routes:
            where = "; ".join(f"{e(st)} {e(loc)}" for st, loc in r["where"][:4])
            age = f'<div class="mut">{_ago(r["ts"], now)}</div>' if r["ts"] else ""
            rows.append(f'<tr><td><a href="/map?route={e(pub_key(r["key"]))}">{e(r["name"])}</a>{age}</td><td>{_badge(r["status"])}'
                        f"{f'<div class=mut>{where}</div>' if where else ''}</td></tr>")
        routes_html = f"<table><tr><th>Route</th><th>Status</th></tr>{''.join(rows)}</table>"
    else:
        routes_html = '<p class="soon">Official chain-control feeds for this region are coming soon.</p>'

    if frames and sign:
        figs = []
        for f in frames:
            nm = e(clean_name(f.get("name")) or f["cam_id"])
            surf = f" · {e(f['surface'])}" if f.get("surface") and f["surface"] != "unknown" else ""
            url = e(sign(f["path"]))
            old = now - f["ts"] > OLD_FRAME_S
            when = f"Last image {_ago(f['ts'], now)}" if old or f.get("offline") else _ago(f["ts"], now)
            pic = ('<div class="offline">Camera offline</div>' if f.get("offline")
                   else f'<a href="{url}"><img loading="lazy" src="{url}" alt="{nm} camera"></a>')
            figs.append(f'<figure{" class=old" if old or f.get("offline") else ""}>{pic}'
                        f'<figcaption>{nm}<div class="mut">{e(f.get("road") or "")} · {e(when)}{surf}</div>'
                        f"</figcaption></figure>")
        cams_html = f'<div class="grid">{"".join(figs)}</div>'
    elif covered is False:
        cams_html = '<p class="soon">Coming soon — camera data sources for this region are being added.</p>'
    else:
        cams_html = '<p class="soon">No recent usable camera frames (night, storm or feed outage). Check back shortly.</p>'

    passes = []
    for p in region.get("passes") or []:
        st = next((r["status"] for r in routes if r["key"] == p.get("route")), None)
        badge = _badge(st) if p.get("route") and any(r["key"] == p["route"] for r in routes) else ""
        passes.append(f'<li><strong>{e(p["name"])}</strong> {badge}'
                      f'<a href="/map?at={p["lat"]},{p["lon"]}&amp;z=11">View on map →</a></li>')
    passes_html = f'<ul class="passes">{"".join(passes)}</ul>' if passes else '<p class="mut">—</p>'

    coverage_html = ""
    if covered is False:
        coverage_html = ('<p class="soon"><strong>Coming soon.</strong> Data sources for this region are being added; '
                         "the alert summary above is from the National Weather Service.</p>")
    elif covered == "partial":
        coverage_html = '<p class="soon">Partial coverage: some routes and cameras in this region are still being added.</p>'

    slug = pub_key(region["key"])
    return _page(slug=e(slug),
        title=e(title), description=e(desc), url=e(f"{base_url}/r/{slug}"),
        og_image=e(f"{base_url}/og/{slug}.jpg"), name=e(region["name"]),
        blurb=e(region.get("blurb", "")),
        alert_html=f'<div class="alert">{e(region["alert"])}</div>' if region.get("alert") else "",
        coverage_html=coverage_html, routes_html=routes_html, cams_html=cams_html, passes_html=passes_html,
        mcp_url=e(MCP_URL), questions_html="".join(f"<li>“{e(q)}”</li>" for q in region.get("questions") or []),
        updated=e(dt.datetime.fromtimestamp(now, PT).strftime("%b %-d, %-I:%M %p PT")))


def _page(body="region.html", **values):
    shell = (TEMPLATES / "region.html").read_text()
    if body != "region.html":
        shell = shell.partition("<main>")[0] + "<main>" + (TEMPLATES / body).read_text() + "</main>" + shell.partition("</main>")[2]
    return Template(shell).substitute(values)


def region_summary(c, region: dict, now: float) -> dict:
    """For the /routes cards: worst official status (None = nothing checked yet), cameras on the region's routes
    (or in its states), and distinct active NWS alerts on those routes."""
    routes = route_status(c, region.get("routes") or [], now)
    worst = max((r["status"] for r in routes if r["status"]), key=RANK.get, default=None)
    keys = region.get("routes") or []
    cams = 0
    if keys and _has(c, "route_cameras"):
        cams = c.execute(f"SELECT COUNT(DISTINCT cam_id) FROM route_cameras WHERE route IN ({','.join('?' * len(keys))})", keys).fetchone()[0]
    if not cams and region.get("states") and _has(c, "cameras"):
        st = region["states"]
        cams = c.execute(f"SELECT COUNT(*) FROM cameras WHERE state IN ({','.join('?' * len(st))})", st).fetchone()[0]
    alerts: set[str] = set()
    if keys and _has(c, "conditions"):
        iso_now = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        for k in keys:
            row = c.execute("SELECT data FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (k,)).fetchone()
            try:
                items = json.loads(row["data"]).get("nws_alerts") or [] if row and row["data"] else []
            except ValueError:
                items = []
            for a in items:
                try:
                    if a.get("ends") and dt.datetime.fromisoformat(a["ends"]) < iso_now:
                        continue
                except ValueError:
                    pass
                alerts.add(a.get("headline") or a.get("event") or "")
    return {"worst": worst, "cams": cams, "alerts": len(alerts - {""})}


def status_strip(worst: str | None, cams: int, alerts: int) -> str:
    """Card strip shared with the Worker (templates/region.ts statusStrip): coloured dot + words, cameras, alerts."""
    st = worst or "nodata"
    words = "Not checked yet" if worst is None else LABEL[worst]
    cam = f"{cams} camera{'' if cams == 1 else 's'}" if cams else "No cameras yet"
    al = f"{alerts} active alert{'' if alerts == 1 else 's'}" if alerts else "No active alerts"
    return (f'<span class="st s-{e(st)}"><span class="dot" aria-hidden="true"></span>{e(words)}</span>'
            f'<span>{e(cam)}</span><span{" class=al" if alerts else ""}>{e(al)}</span>')


def render_index(regions: list[dict], base_url: str = "", db=None, now: float | None = None) -> str:
    base_url = base_url.rstrip("/")
    now = now or time.time()
    template = Template((TEMPLATES / "region-card.html").read_text())
    cards = []
    c, close = _conn(db) if db is not None else (None, False)
    try:
        for r in regions:
            if not r.get("active", True):
                continue
            tag = "" if r.get("covered") is True else (" · partial coverage" if r.get("covered") == "partial" else " · coming soon")
            sm = region_summary(c, r, now) if c is not None else {"worst": None, "cams": 0, "alerts": 0}
            cards.append(template.substitute(slug=e(pub_key(r["key"])), name=e(r["name"]), summary=e(r.get("alert", "") + tag),
                                             status_html=status_strip(sm["worst"], sm["cams"], sm["alerts"])))
    finally:
        if close:
            c.close()
    return _page("regions.html", cards="".join(cards) or "<p>No active storm regions.</p>",
                 title="Winter storm regions — Scout", description="Live chain controls, closures and road cameras where winter weather is active now.",
                 url=e(base_url + "/routes"), og_image=e(base_url + "/og.jpg"))


def render_error(base_url: str) -> str:
    msg = "Try the live map or choose a region to check current road conditions."
    return _page("error.html", title="Page not found — Scout", heading="Page not found", message=msg,
                 description=msg, url=e(base_url + "/routes"), og_image=e(base_url + "/og.jpg"))

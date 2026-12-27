# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.2,<2", "pillow", "uvicorn", "pyjwt[crypto]"]
# ///
"""Scout: winter road conditions as a remote MCP server + web map (one process).

  /             landing page (how to connect Scout to Grok, ChatGPT, Claude)            public
  /map          live map dashboard                                                      public
  /mcp          PUBLIC MCP (streamable HTTP): read-only tools answered from collected data, no auth, rate limited
  /admin/mcp    ADMIN MCP: every tool, incl. watches/config/planning  (Authorization: Bearer $RW_ADMIN_TOKEN)
  /api/state, /api/chain-controls, /api/search, /api/changelog   public JSON (anonymous callers get no host/watch internals)
  /api/requests                                     admin only
  /f/<sig>/...  signed, unguessable frame-image URLs (no auth; expire with the frame), so models can open them
  /routes, /r/<key>  region pages (fallback until the Cloudflare Worker serves them)                   public
  /internal/*   origin API for the Cloudflare Worker (snapshot.json, demand, frame/<path>, usage, feedback): needs
                X-Scout-Origin-Key == $RW_ORIGIN_KEY, else 404. See docs/ORIGIN_API.md
  /health       liveness probe

Run: RW_ADMIN_TOKEN=... uv run service/server.py   (port $RW_PORT, default 8787; a TLS proxy / tunnel sits in front)
RW_TOKEN is still accepted as an alias of RW_ADMIN_TOKEN. RW_FRAME_SECRET signs frame URLs (default: derived from the
admin token). No Cloudflare Access or other identity proxy is needed.
"""
from __future__ import annotations

import anyio
import contextlib
import hashlib
import hmac
import json
import re
import os
import secrets
import sqlite3
import subprocess
import tempfile
import sys
import time
import threading
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from mcp.server.fastmcp import FastMCP, Image  # noqa: E402
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.middleware.gzip import GZipMiddleware  # noqa: E402
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response  # noqa: E402
from starlette.staticfiles import StaticFiles  # noqa: E402
from starlette.routing import Mount, Route as HttpRoute  # noqa: E402

import campage  # noqa: E402
from camnames import clean_name  # noqa: E402
import mapdata  # noqa: E402
import routematch  # noqa: E402
import catalog  # noqa: E402
import feedback  # noqa: E402
import stations  # noqa: E402
import lib  # noqa: E402
import mcp_events  # noqa: E402
import store  # noqa: E402
import telemetry  # noqa: E402
import analytics  # noqa: E402  (product analytics schema on top of telemetry; docs/ANALYTICS.md)

BRAND = "Scout"
# Admin token: RW_ADMIN_TOKEN, with RW_TOKEN accepted as a backward-compatible alias (either one works as the bearer).
ADMIN_TOKEN = os.environ.get("RW_ADMIN_TOKEN", "")
TOKEN = os.environ.get("RW_TOKEN", "")
ADMIN_TOKENS = [t for t in (ADMIN_TOKEN, TOKEN) if t]
# frame-URL signing key: its own secret if set, else the (legacy) RW_TOKEN so existing URLs stay valid, else the admin
# token, else random per process start (frame URLs then stop working after a restart)
FRAME_SECRET = os.environ.get("RW_FRAME_SECRET") or TOKEN or ADMIN_TOKEN or secrets.token_hex(32)
PUBLIC_URL = os.environ.get("RW_PUBLIC_URL", "http://localhost:8787").rstrip("/")
PORT = int(os.environ.get("RW_PORT", "8787"))
SNAPSHOT_MIN_S = int(os.environ.get("RW_SNAPSHOT_MIN_S", "60"))  # never hit one camera more than once a minute
if not ADMIN_TOKENS:
    print("scout: no RW_ADMIN_TOKEN / RW_TOKEN set: admin endpoints are disabled, public endpoints still work", file=sys.stderr)

from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

# DNS-rebinding protection stays ON; the public hostname(s) must be listed (comma-separated, from RW_PUBLIC_URL by default)
_pub_host = PUBLIC_URL.split("://", 1)[-1].split("/", 1)[0]
ALLOWED_HOSTS = sorted({"127.0.0.1:*", "localhost:*", _pub_host,
                        *[h.strip() for h in os.environ.get("RW_ALLOWED_HOSTS", "").split(",") if h.strip()]})
SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=ALLOWED_HOSTS,
                                     allowed_origins=[f"https://{h}" for h in ALLOWED_HOSTS if "*" not in h] +
                                     ["https://chatgpt.com", "https://chat.openai.com", "https://grok.com", "https://x.ai",
                                      "https://claude.ai"])

_COMMON_RULES = (
    "Vision models (including you) misread camera images: in a labelled eval a model called snow-covered Donner lanes "
    "'wet' and 'dry', especially at dusk/night. So: (1) OFFICIAL chain controls / closures OVERRIDE what a picture seems to "
    "show; (2) if a picture looks clear but controls say R2/R3/held, report the controls; (3) answer 'unknown' for night "
    "glare or fog rather than guessing; (4) only ever use images to report WORSE conditions than official data, never "
    "better. Missing data is UNKNOWN, never clear. A rear-wheel-drive car without snow tires must chain under R2. "
    "Scout has NO default route: every route tool needs the road or trip the driver means (a route key or highway from "
    "list_routes, a pass name, a region/state, or origin + destination towns). If the driver has not said, ask (e.g. "
    "'Sacramento to Reno', 'Donner Pass', 'Snoqualmie', 'I-70 Eisenhower', 'Denver to Vail'); never assume a road. "
    "Read the route-safety-briefing skill (skill:// resource or the read_skill tool) before any go/no-go advice.")
PUBLIC_INSTRUCTIONS = (
    "Scout: live winter road conditions for mountain passes and highways (DOT 511 / Caltrans chain controls, closures, "
    "NWS alerts, forecasts, DOT cameras, Tesla Superchargers). Answers come from data Scout collects every few minutes. "
    "Answers are often read aloud (e.g. a driver talking to Grok from the car): START every reply with one short, "
    "speakable sentence (the pass/road, chain controls or closures, weather), then details only if asked. "
    "For 'how is <pass>' questions call pass_status(pass_name) first: one call, first line is speakable. "
    "Otherwise: list_routes, then route_status(route); road_conditions for the official report; camera_frames to see the "
    "road. To SHOW the driver live cameras ('build me a live traffic camera page', 'open the cameras in my browser') call "
    "camera_page: it returns a ready-made drive-view page_url to open, plus per-camera latest_image_url links (any size/format) "
    "for building your own HTML page. If Scout's data looks wrong or missing, or something is broken, offer to report it with report_issue "
    "(say what the driver saw vs what Scout said; never include personal info). request_route asks Scout to cover a "
    "new drive; request_data asks for missing data (a state, pass, cameras). " + _COMMON_RULES)
ADMIN_INSTRUCTIONS = (
    "Scout (admin connection): plan and monitor drives through possibly unsafe winter conditions. "
    "Call get_alerts first in every conversation: it returns road/service alerts queued for you since your last visit "
    "(most severe first). If Scout lacks a tool or data you need, call request_feature / request_data_source instead of "
    "guessing; users' reports (report_issue / request_route / request_data) are in list_feedback / update_feedback. "
    "Start with list_routes and route_status(route); pass_status for a single pass. To SEE the road, call "
    "camera_snapshot (live) or camera_frames (stored). Use watch_route / watch_camera to make the server poll more "
    "cameras; sticky watches persist until removed. machine_health shows whether the service itself is healthy. "
    + _COMMON_RULES)

# Two MCP servers over one tool set: the public one (/mcp) gets only tools registered with public=True.
mcp = FastMCP(BRAND, host="127.0.0.1", port=PORT, stateless_http=True, json_response=True, transport_security=SECURITY,
              streamable_http_path="/admin/mcp", instructions=ADMIN_INSTRUCTIONS)
mcp_public = FastMCP(BRAND, host="127.0.0.1", port=PORT, stateless_http=True, json_response=True, transport_security=SECURITY,
                     streamable_http_path="/mcp", instructions=PUBLIC_INSTRUCTIONS)


def db():
    return store.connect()


def ro_db():
    c = sqlite3.connect(f"file:{store.DB}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def sign(path: str) -> str:
    return hmac.new(FRAME_SECRET.encode(), path.encode(), hashlib.sha256).hexdigest()[:24]


def frame_url(path: str | None) -> str | None:
    return frame_url_pub(path) if path else None


import contextvars  # noqa: E402

ENDPOINT = contextvars.ContextVar("rw_endpoint", default="admin")  # "public" while a /mcp (public) tool call runs
ANON = contextvars.ContextVar("rw_anon", default="")  # anonymous client id of the current HTTP request
CACHE_HIT = contextvars.ContextVar("rw_cache_hit", default=None)  # tools set True/False when they know

# At most N subprocess-running tool calls at once (each `uv run` costs ~60-150 MB on a 1 GB box). Others wait, then get
# a friendly busy answer instead of piling up.
MAX_SUBPROC = int(os.environ.get("RW_MAX_SUBPROCESS_TOOLS", "2"))
_SUBPROC = threading.BoundedSemaphore(MAX_SUBPROC)
SUBPROC_WAIT_PUBLIC_S = float(os.environ.get("RW_SUBPROC_WAIT_S", "20"))
SUBPROC_WAIT_ADMIN_S = 90.0
BUSY_MSG = (f"{BRAND} is busy right now (other people are running heavy lookups). Please try again in a minute. "
            "Stored conditions (route_status, pass_status, road_conditions) still answer instantly.")


def is_public() -> bool:
    return ENDPOINT.get() == "public"


@contextlib.contextmanager
def _subproc_slot():
    """Yield True when a subprocess slot was acquired (released on exit), False when the wait timed out."""
    ok = _SUBPROC.acquire(timeout=SUBPROC_WAIT_PUBLIC_S if is_public() else SUBPROC_WAIT_ADMIN_S)
    try:
        yield ok
    finally:
        if ok:
            _SUBPROC.release()


def _run(script, *args, timeout=600):
    with _subproc_slot() as ok:
        if not ok:
            return BUSY_MSG
        return _run_locked(script, *args, timeout=timeout)


def _run_locked(script, *args, timeout=600):
    fd, pf = tempfile.mkstemp(prefix="rwprov-", suffix=".jsonl")
    os.close(fd)
    try:
        r = subprocess.run(["uv", "run", "-q", os.path.join(ROOT, "tools", script), *map(str, args)],
                           capture_output=True, text=True, cwd=ROOT, timeout=timeout, env={**os.environ, "RW_PROV_FILE": pf})
    finally:
        try:  # the subprocess logged every upstream read; merge into this tool call's provenance
            for line in open(pf):
                try:
                    lib.prov_add(json.loads(line))
                except ValueError:
                    pass
            os.remove(pf)
        except OSError:
            pass
    out = r.stdout.strip()
    if r.returncode:
        out += f"\n\n[exit {r.returncode}] {r.stderr.strip()[-1500:]}"
    return out or r.stderr.strip()[-1500:]


def _vis_m(h: dict, i: int):
    """Visibility in metres at hour i, or None when missing or a sentinel (>= 1,000 km)."""
    v = (h.get("visibility") or [None] * (i + 1))
    v = v[i] if i < len(v) else None
    return v if isinstance(v, (int, float)) and 0 <= v < 1e6 else None


TOOL_BUDGET_S = 80  # Cloudflare drops a response at ~100 s


def _run_budget(jobs: list[tuple[str, list]], budget: float = TOOL_BUDGET_S) -> list[str]:
    """Run tool scripts in parallel; return each output in order. A job still running at the budget is reported as
    UNKNOWN for this call and left running in the background, where it fills the shared HTTP cache so the next call is
    fast. Per-host spacing is shared across processes, so parallel jobs don't raise the load on any upstream."""
    with _subproc_slot() as ok:
        if not ok:
            return [BUSY_MSG]
        return _run_budget_locked(jobs, budget)


def _run_budget_locked(jobs: list[tuple[str, list]], budget: float) -> list[str]:
    procs = []
    for script, args in jobs:
        fd, pf = tempfile.mkstemp(prefix="rwprov-", suffix=".jsonl")
        os.close(fd)
        pr = subprocess.Popen(["uv", "run", "-q", os.path.join(ROOT, "tools", script), *map(str, args)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, cwd=ROOT, env={**os.environ, "RW_PROV_FILE": pf})
        procs.append((script, args, pr, pf))
    end = time.time() + budget
    out = []
    for script, args, pr, pf in procs:
        try:
            so, se = pr.communicate(timeout=max(1.0, end - time.time()))
        except subprocess.TimeoutExpired:
            def reap(pr=pr, pf=pf):
                try:
                    pr.communicate(timeout=600)
                except subprocess.TimeoutExpired:
                    pr.kill()
                try:
                    os.remove(pf)
                except OSError:
                    pass
            threading.Thread(target=reap, daemon=True).start()
            label = " ".join(map(str, [script, *args]))
            out.append(f"## {label}: still fetching after {round(budget)} s (upstream slow). This layer is UNKNOWN in this answer, "
                       "NOT clear. The fetch continues in the background and fills the cache: call again in 1-2 minutes.")
            continue
        try:
            for line in open(pf):
                try:
                    lib.prov_add(json.loads(line))
                except ValueError:
                    pass
            os.remove(pf)
        except OSError:
            pass
        o = (so or "").strip()
        if pr.returncode:
            o += f"\n\n[exit {pr.returncode}] {(se or '').strip()[-1500:]}"
        out.append(o or (se or "").strip()[-1500:])
    return out


def _cam_scope(route_key, name, mi, off_mi) -> list[str]:
    import camquality
    try:
        b = lib.Route(route_key).bearing_at(mi)
    except Exception:  # noqa: BLE001
        b = None
    return camquality.view_scope(name, b, off_mi)


def _stored(c, kind, key, label, ts, oldest=None):
    """Record that this answer used Scout's stored data, with the upstream sources the collector fetched it from."""
    up = None
    try:
        up = store.kv_get(c, f"prov:{kind}:{key}") if key else None
    except Exception:  # noqa: BLE001
        pass
    lib.prov_stored(label, ts, upstream=up, oldest=oldest)


def _alert_prov(rows):
    ts = [r["ts"] for r in rows if r["ts"]]
    if ts:
        lib.prov_stored("alert log (cond_events: changes detected by collector jobs from the official feeds)", max(ts), oldest=min(ts))


def official_near(c, route, mi, radius=10):
    """Car-relevant chain controls within `radius` route-miles of a camera, from the latest stored snapshot."""
    if not route or mi is None:
        return ""
    row = c.execute("SELECT data, ts FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (route,)).fetchone()
    if not row:
        return ""
    _stored(c, "conditions", route, f"conditions snapshot {route}", row["ts"])
    import conditions as cmod
    allcc = json.loads(row["data"])["chain_controls"]
    if any(x["status"] == "FEED_DOWN" for x in allcc):
        return " | OFFICIAL: chain-control status UNKNOWN (Caltrans feed down); do not assume clear"
    near = [x for x in allcc if x["status"] in cmod.CAR_RELEVANT and x.get("mi") is not None and abs(x["mi"] - mi) <= radius]
    if not near and time.time() - row["ts"] > PASS_STALE_MIN * 60:  # old snapshot: absence of controls proves nothing
        return f" | OFFICIAL: chain-control status UNKNOWN (last official data {ago(row['ts'])}); do not assume clear"
    if not near:
        return " | OFFICIAL: no chain controls within %d mi" % radius if "CA" in lib.load_routes().get(route, {}).get("states", []) else ""
    worst = max(near, key=lambda x: {"R-1": 1, "R-2": 2, "R-3": 3, "HT": 4}[x["status"]])
    return f' | OFFICIAL: {cmod.CC[worst["status"]]} at {worst["where"]} (mi {worst["mi"]}, checked {ago(row["ts"])})'


def ago(ts):
    if not ts:
        return None
    s = time.time() - ts
    return f"{s / 60:.0f} min ago" if s < 5400 else f"{s / 3600:.1f} h ago"


def _route_key(route: str) -> str:
    """The route the caller asked for. There is no default route: an empty route raises ValueError(lib.ASK_ROUTE), a
    short how-to-ask message the client shows instead of an answer about some other road. On the public endpoint only
    configured route keys are accepted (no ad-hoc places)."""
    key = (route or "").strip()
    if not key:
        raise ValueError(lib.ASK_ROUTE)
    if is_public() and key not in lib.load_routes():
        raise ValueError(f"unknown route {key!r}: {BRAND}'s public tools work on configured routes only (list_routes shows them)")
    return key


# =============================== status & data ===============================

def _route_closed_now(d: dict) -> list[str]:
    """One speakable line per highway with a full closure now, with direction and place ('I-80: CLOSED in both
    directions: eastbound at Colfax (route mile 596, spinouts), westbound in Truckee ...'). Empty = none reported."""
    names = {}
    for x in d.get("chain_controls", []):
        n = _hwy_num(x.get("route"))
        if n and re.match(r"^(I|US|SR|CA)-?\s*\d", str(x.get("route") or "")):
            # Caltrans' checkpoint feed labels Donner Pass Road (old US-40, next to I-80) as "I-40"
            names.setdefault(n, "Old US-40 (Donner Pass Rd)" if n == "40" and "donner" in str(x.get("where")).lower() else str(x["route"]))
    nums = list(dict.fromkeys([*(d.get("caltrans_items") or {}).keys(),
                               *[_hwy_num(x.get("route")) for x in d.get("chain_controls", []) if x.get("status") in ("RC", "CLOSED")],
                               *[_hwy_num(x.get("route")) for x in d.get("closures", []) if x.get("active_now")]]))
    out = []
    for n in nums:
        if not n:
            continue
        hwy = names.get(n, n)
        cl = _hwy_closures(d, hwy)
        if cl:
            out.append(f"{hwy}: {_closure_phrase(cl, hwy)}")
    return out


def _route_status(c, key: str, max_cams: int = 0) -> dict:
    out = {"route": key}
    r = lib.Route(key)
    out.update(name=r.meta["name"], miles=round(r.miles), drive_hours=round(r.hours, 1))
    cond = c.execute("SELECT * FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
    if cond:
        _stored(c, "conditions", key, f"conditions snapshot {key}", cond["ts"])
        d = json.loads(cond["data"])
        import conditions as cmod
        cc = [x for x in d["chain_controls"] if x["status"] in cmod.CAR_RELEVANT or x["status"] == "FEED_DOWN"]
        out["conditions"] = {"checked": ago(cond["ts"]), "worst_chain_control": cond["worst"],
                             "worst_reason": d.get("worst_reason", "(snapshot predates worst_reason; refresh_now)"),
                             "closures_soon": [f'mi {x["mi"]} {x["type"]} {x["route"]} {x["where"]}: {"IN PLACE" if x["active_now"] else time.strftime("%a %H:%M", time.localtime(x["start"] or 0))}'
                                               for x in d.get("closures", []) if x["type"] == "FEED_DOWN" or x["active_now"] or ((x["start"] or 0) < time.time() + 36 * 3600 and (x["end"] or 1e12) > time.time())][:20],
                             "closed_now": _route_closed_now(d),
                             "chain_controls": [f'mi {x["mi"]} {x["route"]} {x["where"]} {x["dir"]}: {cmod.CC.get(x["status"], x["status"])} since {x["since"][11:16]}' for x in cc],
                             "nws_alerts": [f'mi {a["from_mi"]}-{a["to_mi"]}: {a["event"]} until {a["ends"]}' for a in d["nws_alerts"]],
                             "incidents": [f'mi {i["mi"]}: {i["type"]} {i["road"]}: {i["desc"][:140]}' for i in d.get("incidents", [])][:15]}
    else:
        out["conditions"] = "not collected yet: call watch_route first (collector refreshes every 10 min)"
    w = c.execute("SELECT * FROM weather WHERE route=? AND ts=(SELECT MAX(ts) FROM weather WHERE route=?) ORDER BY mi", (key, key)).fetchall()
    if w:
        _stored(c, "weather", key, f"route weather forecast {key}", w[0]["ts"])
        now_h = time.strftime("%Y-%m-%dT%H:00", time.gmtime())
        rows, vis_unknown = [], 0
        for x in w:
            h = json.loads(x["data"])
            idx = [i for i, t in enumerate(h.get("time", [])) if t >= now_h][:24]
            if not idx:
                continue
            snow = sum((h["snowfall"][i] or 0) for i in idx)
            gust = max((h["wind_gusts_10m"][i] or 0) for i in idx)
            tmin = min((h["temperature_2m"][i] or 99) for i in idx)
            vv = [v for v in (_vis_m(h, i) for i in idx) if v is not None]
            vis = min(vv) if vv else None  # missing visibility (e.g. NWS fallback) is UNKNOWN, never unlimited
            if vis is None:
                vis_unknown += 1
            if snow >= 0.5 or gust >= 40 or (vis is not None and vis < 1600):
                rows.append(f'mi {x["mi"]:.0f} ({x["elev_ft"]:.0f} ft): next 24h snow {snow:.1f}", gust {gust:.0f} mph, low {tmin:.0f}F, '
                            + (f"min vis {vis / 1609:.1f} mi" if vis is not None else "visibility UNKNOWN"))
        out["weather_next_24h"] = {"checked": ago(w[0]["ts"]), "hazard_points": rows or ["no snow >= 0.5in, gusts >= 40 mph or low visibility forecast along the route"]}
        if vis_unknown:
            out["weather_next_24h"]["visibility"] = (f"UNKNOWN at {vis_unknown} of {len(w)} points (this forecast source has no visibility "
                                                     "there; fog/blowing snow are not ruled out: check hrrr layers via road_weather or cameras)")
    cams = c.execute("""SELECT f.cam_id, cam.name, rc.mi, f.ts, f.usable, f.confidence, f.flags, f.path, f.surface
                        FROM route_cameras rc JOIN cameras cam ON cam.id=rc.cam_id
                        JOIN frames f ON f.id = (SELECT id FROM frames WHERE cam_id=rc.cam_id ORDER BY ts DESC LIMIT 1)
                        WHERE rc.route=? AND rc.off_mi<=0.5 AND COALESCE(rc.kind, 'route')='route' ORDER BY rc.mi""", (key,)).fetchall()
    if cams:
        lib.prov_stored("camera frames (DOT CCTV, polled by Scout)", max(x["ts"] for x in cams), oldest=min(x["ts"] for x in cams))
    scoped = [(x, _cam_scope(key, x["name"], x["mi"], None)) for x in cams]
    out["cameras"] = {"note": "supporting evidence only: a camera image never clears an official closure, chain control or "
                              "restriction, and night/glare/placeholder frames are unusable",
                      "opposite_or_cross_direction": [f'mi {x["mi"]:.0f} {clean_name(x["name"])[:40]}: {"; ".join(s)}' for x, s in scoped if s][:20],
                      "with_recent_frames": len(cams), "usable": sum(x["usable"] for x in cams),
                      "unusable": [f'mi {x["mi"]:.0f} {clean_name(x["name"])[:40]}: {x["flags"]}' for x in cams if not x["usable"]][:20]}
    surf = [x for x in cams if x["surface"]]
    if surf:
        out["cameras"]["server_classified"] = [f'mi {x["mi"]:.0f} {clean_name(x["name"])[:40]}: {x["surface"]}' for x in surf if x["surface"] != "dry"]
    return out


# ------------------------- MCP audit: log every tool call, push changes + session starts -------------------------
import functools  # noqa: E402
import inspect  # noqa: E402

CLIENT = contextvars.ContextVar("rw_client", default="local")
MUTATING = {"watch_route", "watch_camera", "unwatch", "refresh_camera_catalog", "upsert_route", "delete_route", "add_provider",
            "add_camera", "remove_camera", "add_overnight_town", "subscribe_camera", "unsubscribe_camera",
            "update_request", "track_zips", "untrack_zips", "set_route_tracking", "remove_overnight_town",
            "save_trip", "delete_trip", "refresh_now", "report_issue", "request_route", "request_data", "update_feedback"}
PRIVATE_ARGS = {"contact"}  # never copied into client_log / events / pushes
# plan_route mutates only with save_candidates=true; audited as a read otherwise
PUSH_MCP = os.environ.get("RW_PUSH_MCP", "changes,sessions")  # any of: changes, sessions, all; or "off"
_last_session = {}


def _push(text):
    url = os.environ.get("RW_PUSH_URL") or os.environ.get("RW_NTFY_URL")
    if not url or PUSH_MCP == "off":
        return

    def go():
        try:
            urllib.request.urlopen(urllib.request.Request(url, data=text.encode(), headers={"Content-Type": "text/plain; charset=utf-8"}), timeout=10)
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=go, daemon=True).start()


def _clip(v, n=2000):
    t = v if isinstance(v, str) else json.dumps(v, default=str)
    return t if len(t) <= n else t[:n] + f"...[{len(t)} chars]"


def client_log(kind, name, args=None, ok=True, dt_s=0.0, err="", result=None, client=None):
    """Persist one client request/change. Mutating tools keep up to 4000 chars of their result (what changed)."""
    mut = int(name in MUTATING or (name == "plan_route" and bool((args or {}).get("save_candidates"))))
    res = None if result is None else _clip(result, 4000 if mut else 600)
    try:
        with contextlib.closing(db()) as c:
            c.execute("INSERT INTO client_log (ts, client, kind, name, mutating, args, ok, duration_s, error, result, result_chars) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (time.time(), client or CLIENT.get(), kind, name, mut, json.dumps({k: "[redacted]" if k in PRIVATE_ARGS and v else _clip(v) for k, v in (args or {}).items()}, default=str),
                       int(ok), round(dt_s, 2), err[:500] or None, res, None if result is None else len(str(result))))
            c.commit()
    except Exception:  # noqa: BLE001  (logging must never break a tool)
        pass


_poll_seen: dict = {}


def _log_rpc(method, params):
    """Protocol requests other than tool calls (connect, list tools, skills, resources, event polls)."""
    if method in ("tools/call", "ping") or method.startswith("notifications/"):
        return
    who = CLIENT.get()
    if method == "initialize" and isinstance(params, dict):  # analytics: client family label + protocol only
        ci = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        analytics.track("mcp_session_start", {"client_family": analytics.client_family("", str(ci.get("name") or "")),
                                              "protocol": params.get("protocolVersion"), "surface": ENDPOINT.get()},
                        distinct_id="admin" if who in ("admin", "local") else (ANON.get() or None))
    if method == "events/poll":  # agents poll every ~30 s: log the first poll per client per hour
        if time.time() - _poll_seen.get(who, 0) < 3600:
            return
        if len(_poll_seen) > 5000:  # anonymous ids rotate daily: keep this bounded
            _poll_seen.clear()
        _poll_seen[who] = time.time()
    p = params if isinstance(params, dict) else {}
    keep = {k: p[k] for k in ("name", "uri", "clientInfo", "protocolVersion", "events", "cursor", "arguments") if k in p}
    client_log("rpc", method, keep)


mcp_events.on_request = _log_rpc


def _audit(name, kwargs, ok, dt_s, err="", result=None):
    who = CLIENT.get()
    ep = ENDPOINT.get()
    client_log("tool", name, kwargs, ok, dt_s, err, result)
    # analytics (service/analytics.py): anonymous id (or "admin"); the route only as a configured key, the error only
    # as a code: never emails, IPs, arguments or error text
    distinct = "admin" if who in ("admin", "local") else (ANON.get() or "anon")
    rk = analytics.canonical_route(kwargs.get("route"))
    analytics.track("mcp_tool_call", {"tool": name, "surface": ep, "latency_ms": round(dt_s * 1000), "ok": ok,
                                      "error_code": None if ok else ("timeout" if "timeout" in err.lower() else "tool_error"),
                                      "cache_hit": CACHE_HIT.get(), "key": rk, "key_kind": "route" if rk else None},
                    distinct_id=distinct, force=not ok)
    args = ", ".join(f"{k}={str(v)[:40]}" for k, v in kwargs.items() if v not in (None, "", [], {}) and k not in PRIVATE_ARGS)[:160]
    msg = f"{name}({args}) {'ok' if ok else 'ERROR ' + err[:80]} {dt_s:.1f}s"
    try:
        with contextlib.closing(db()) as c:
            store.event(c, "mcp" if ok else "warn", f"mcp:{who if ep == 'admin' else 'public'}", msg)
    except Exception:  # noqa: BLE001
        pass
    if who == "local" or ep == "public":  # public traffic never pushes to the owner's phone
        return
    now = time.time()
    if "all" in PUSH_MCP or (name in MUTATING and "changes" in PUSH_MCP):
        _push(f"{BRAND} MCP [{who}]: {msg}")
    elif "sessions" in PUSH_MCP and now - _last_session.get(who, 0) > 1800:
        _push(f"{BRAND} MCP [{who}]: agent session started ({name})")
    _last_session[who] = now


def _with_provenance(out, recs):
    """Attach where every piece of data came from and when it was fetched. JSON objects get a "provenance" key;
    text gets a footer; image/content lists get a trailing text item. Tools that read no data get nothing."""
    summ = lib.prov_summary(recs)
    if not summ:
        return out
    if isinstance(out, str):
        st = out.lstrip()
        if st.startswith("{"):
            try:
                d = json.loads(out)
                if isinstance(d, dict):
                    d["provenance"] = summ
                    return json.dumps(d, indent=1, default=str)
            except ValueError:
                pass
        return out + "\n" + lib.prov_footer(summ)
    if isinstance(out, dict):
        return {**out, "provenance": summ}
    if isinstance(out, list):
        return out + [lib.prov_footer(summ).strip()]
    if isinstance(out, CallToolResult):
        if out.content and isinstance(out.content[-1], TextContent):
            out.content[-1].text += "\n" + lib.prov_footer(summ)
        if isinstance(out.structuredContent, dict):
            out.structuredContent["provenance"] = summ
    return out


_orig_tool = mcp.tool
_orig_public_tool = mcp_public.tool
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
PUBLIC_TOOLS: set[str] = set()


def _audited_tool(*dargs, public: bool = False, **dkw):
    """Register a tool on the admin server, and also on the public server when public=True (marked readOnlyHint).
    Every call is audited, gets a provenance footer, and runs in a worker thread."""
    if public and "annotations" not in dkw:
        dkw["annotations"] = READ_ONLY
    reg = _orig_tool(*dargs, **dkw)
    reg_public = _orig_public_tool(*dargs, **dkw) if public else None

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            t0 = time.time()
            bound = inspect.signature(fn).bind_partial(*a, **kw).arguments
            outer = lib.PROV.get()
            recs = lib.prov_start()
            try:
                out = _with_provenance(fn(*a, **kw), recs)
                _audit(fn.__name__, bound, True, time.time() - t0, result=out if isinstance(out, str) else None)
                return out
            except Exception as e:
                _audit(fn.__name__, bound, False, time.time() - t0, str(e))
                raise
            finally:
                if outer is not None:  # a tool called from another tool: its sources count for the outer answer too
                    outer.extend(recs)
                lib.PROV.set(outer)

        def in_endpoint(ep, *a, **kw):
            ENDPOINT.set(ep)
            CACHE_HIT.set(None)
            if ep == "public":  # someone asked about this route/pass/region: tell the demand queue (lazy, never raises)
                try:
                    _touch_from_args(inspect.signature(fn).bind_partial(*a, **kw).arguments)
                except TypeError:
                    pass
            return wrapper(*a, **kw)

        def make_async(ep):
            @functools.wraps(fn)
            async def async_wrapper(*a, **kw):
                # tools are blocking (HTTP, subprocesses): run them in a worker thread so one slow call never stalls others
                ctx = contextvars.copy_context()
                return await anyio.to_thread.run_sync(functools.partial(ctx.run, in_endpoint, ep, *a, **kw))
            return async_wrapper
        reg(make_async("admin"))
        if reg_public is not None:
            reg_public(make_async("public"))
            PUBLIC_TOOLS.add(fn.__name__)
        return wrapper  # module-level name stays a plain function (used directly by tests / other tools)
    return deco


mcp.tool = _audited_tool


@mcp.tool(public=True)
def route_status(route: str = "") -> str:
    """One-call summary of a route from the database: latest chain controls, NWS alerts, incidents, 24h weather hazard
    points along the route, and camera health. route = key from list_routes (required: e.g. i90wa, i70co, us50tahoe)."""
    key = _route_key(route)
    with contextlib.closing(db()) as c:
        return json.dumps(_route_status(c, key), indent=1)


# =============================== pass_status (one call, voice-first) ===============================

# Well-known passes: summit (lat, lon) + aliases. A pass is "covered" when any configured route runs within
# PASS_MAX_OFF_MI of its summit; adding a route over a pass (upsert_route / config/routes.json) covers it automatically.
# config/passes.json (optional, {"passes": {key: {...same fields...}}}) adds or overrides entries.
PASS_MAX_OFF_MI = 2.0  # per-pass "max_off_mi" overrides (e.g. a pass on a side road right next to an interstate)
PASS_RADIUS_MI = 15.0  # chain controls / closures / incidents within this many route miles count for the pass
PASS_STALE_MIN = int(os.environ.get("RW_PASS_STALE_MIN", "45"))  # older official data => status reported as unknown
PASSES = {
    "donner": {"name": "Donner Pass", "hwy": "I-80", "ll": (39.3403, -120.3448), "region": "Sierra Nevada, CA",
               "aliases": ["donner", "donner summit", "i80", "i 80", "i80 sierra", "truckee", "interstate 80"],
               "keywords": ["donner", "truckee", "kingvale", "soda springs", "colfax", "nyack", "applegate", "drum", "emigrant gap", "baxter",
                            "nevada state line", "cisco", "rainbow", "yuba gap", "gold run", "dutch flat", "alta", "floriston", "boca",
                            "hirschdale", "castle peak"]},
    "echo": {"name": "Echo Summit", "hwy": "US-50", "ll": (38.8126, -120.0300), "region": "Sierra Nevada, CA",
             "aliases": ["echo", "echo summit", "us50", "us 50", "highway 50", "hwy 50", "50"],
             "keywords": ["echo", "meyers", "twin bridges", "kyburz", "strawberry", "south lake tahoe", "placerville", "pollock pines",
                          "riverton", "ice house", "pacific house", "whitehall", "phillips", "sierra-at-tahoe", "camino", "lake tahoe"]},
    "carson": {"name": "Carson Pass", "hwy": "CA-88", "ll": (38.6950, -119.9890), "region": "Sierra Nevada, CA",
               "aliases": ["carson", "kit carson", "ca88", "ca 88", "sr88", "sr 88", "highway 88", "hwy 88", "88"],
               "keywords": ["carson", "kirkwood", "silver lake", "picketts", "woodfords"]},
    "mt_rose": {"name": "Mount Rose Summit", "hwy": "NV-431", "ll": (39.3127, -119.8857), "region": "Carson Range, NV",
                "aliases": ["mt rose", "mount rose", "mt rose highway", "mount rose highway", "nv431", "nv 431", "sr431", "431"]},
    "spooner": {"name": "Spooner Summit", "hwy": "US-50", "ll": (39.1050, -119.8970), "region": "Carson Range, NV",
                "aliases": ["spooner", "spooner summit"]},
    "kingsbury": {"name": "Kingsbury Grade", "hwy": "NV-207", "ll": (38.9700, -119.8850), "region": "Carson Range, NV", "max_off_mi": 0.5,
                  "aliases": ["kingsbury", "kingsbury grade", "daggett", "daggett pass", "nv207", "nv 207"]},
    "yuba": {"name": "Yuba Pass", "hwy": "CA-49", "ll": (39.6163, -120.4911), "region": "Sierra Nevada, CA", "aliases": ["yuba", "yuba pass", "ca49"]},
    "tioga": {"name": "Tioga Pass", "hwy": "CA-120", "ll": (37.9110, -119.2580), "region": "Yosemite, CA", "seasonal": True,
              "aliases": ["tioga", "tioga pass", "ca120", "ca 120", "highway 120", "yosemite"]},
    "sonora": {"name": "Sonora Pass", "hwy": "CA-108", "ll": (38.3280, -119.6370), "region": "Sierra Nevada, CA", "seasonal": True,
               "aliases": ["sonora pass", "ca108", "ca 108", "highway 108"]},
    "ebbetts": {"name": "Ebbetts Pass", "hwy": "CA-4", "ll": (38.5445, -119.8135), "region": "Sierra Nevada, CA", "seasonal": True,
                "aliases": ["ebbetts", "ebbetts pass", "ca4", "ca 4"]},
    "monitor": {"name": "Monitor Pass", "hwy": "CA-89", "ll": (38.6705, -119.6150), "region": "Sierra Nevada, CA", "seasonal": True,
                "aliases": ["monitor", "monitor pass"]},
    "grapevine": {"name": "Tejon Pass (the Grapevine)", "hwy": "I-5", "ll": (34.8020, -118.8760), "region": "Southern California",
                  "aliases": ["grapevine", "the grapevine", "tejon", "tejon pass", "i5 grapevine"]},
    "cajon": {"name": "Cajon Pass", "hwy": "I-15", "ll": (34.3160, -117.4740), "region": "Southern California", "aliases": ["cajon", "cajon pass"]},
    "tehachapi": {"name": "Tehachapi Pass", "hwy": "CA-58", "ll": (35.1010, -118.3180), "region": "Southern California",
                  "aliases": ["tehachapi", "tehachapi pass", "ca58", "ca 58"]},
    "siskiyou": {"name": "Siskiyou Summit", "hwy": "I-5", "ll": (42.0767, -122.6037), "region": "CA/OR border",
                 "aliases": ["siskiyou", "siskiyou summit", "siskiyou pass", "i5 oregon"]},
    "parleys": {"name": "Parleys Summit", "hwy": "I-80", "ll": (40.7610, -111.6290), "region": "Wasatch, UT",
                "aliases": ["parleys", "parley's", "parleys summit", "parleys canyon", "i80 utah", "park city"]},
    "soldier": {"name": "Soldier Summit", "hwy": "US-6", "ll": (39.9294, -111.0786), "region": "Utah", "aliases": ["soldier summit", "soldier", "us6", "us 6"]},
    "daniels": {"name": "Daniels Summit", "hwy": "US-40", "ll": (40.3020, -111.2580), "region": "Utah", "aliases": ["daniels", "daniels summit", "us40 utah"]},
    "sherman": {"name": "Sherman Summit", "hwy": "I-80", "ll": (41.1306, -105.3989), "region": "Wyoming",
                "aliases": ["sherman", "sherman summit", "sherman hill", "sherwood", "i80 summit", "i 80 summit", "i80 wyoming", "laramie summit", "summit wy"]},
    "elk_mountain": {"name": "Elk Mountain (I-80 Arlington)", "hwy": "I-80", "ll": (41.5940, -106.2100), "region": "Wyoming",
                     "aliases": ["elk mountain", "arlington", "arlington wy"]},
    "teton": {"name": "Teton Pass", "hwy": "WY-22", "ll": (43.4975, -110.9550), "region": "Wyoming", "aliases": ["teton", "teton pass", "wy22"]},
    "vail": {"name": "Vail Pass", "hwy": "I-70", "ll": (39.5310, -106.2170), "region": "Colorado", "aliases": ["vail", "vail pass"]},
    "eisenhower": {"name": "Eisenhower Tunnel", "hwy": "I-70", "ll": (39.6797, -105.9300), "region": "Colorado",
                   "aliases": ["eisenhower", "eisenhower tunnel", "johnson tunnel", "i70 tunnel", "i70 colorado", "i 70 colorado"]},
    "loveland": {"name": "Loveland Pass", "hwy": "US-6", "ll": (39.6633, -105.8792), "region": "Colorado", "max_off_mi": 0.5, "aliases": ["loveland", "loveland pass"]},
    "berthoud": {"name": "Berthoud Pass", "hwy": "US-40", "ll": (39.7980, -105.7770), "region": "Colorado", "aliases": ["berthoud", "berthoud pass"]},
    "monarch": {"name": "Monarch Pass", "hwy": "US-50", "ll": (38.4967, -106.3253), "region": "Colorado", "aliases": ["monarch", "monarch pass"]},
    "wolf_creek": {"name": "Wolf Creek Pass", "hwy": "US-160", "ll": (37.4829, -106.8017), "region": "Colorado", "aliases": ["wolf creek", "wolf creek pass"]},
    "snoqualmie": {"name": "Snoqualmie Pass", "hwy": "I-90", "ll": (47.4245, -121.4137), "region": "Cascades, WA",
                   "aliases": ["snoqualmie", "snoqualmie pass", "i90", "i 90", "i90 washington"]},
    "stevens": {"name": "Stevens Pass", "hwy": "US-2", "ll": (47.7462, -121.0890), "region": "Cascades, WA", "aliases": ["stevens", "stevens pass", "us2", "us 2"]},
    "white_pass": {"name": "White Pass", "hwy": "US-12", "ll": (46.6385, -121.3922), "region": "Cascades, WA", "aliases": ["white pass", "us12", "us 12"]},
    "blewett": {"name": "Blewett Pass", "hwy": "US-97", "ll": (47.3350, -120.5780), "region": "Cascades, WA", "aliases": ["blewett", "blewett pass", "swauk pass"]},
    "chinook": {"name": "Chinook Pass", "hwy": "SR-410", "ll": (46.8720, -121.5160), "region": "Cascades, WA", "seasonal": True, "aliases": ["chinook", "chinook pass"]},
    "santiam": {"name": "Santiam Pass", "hwy": "US-20", "ll": (44.4251, -121.8572), "region": "Cascades, OR", "aliases": ["santiam", "santiam pass"]},
    "willamette": {"name": "Willamette Pass", "hwy": "OR-58", "ll": (43.5965, -122.0379), "region": "Cascades, OR", "aliases": ["willamette", "willamette pass"]},
    "government_camp": {"name": "Government Camp (Mount Hood)", "hwy": "US-26", "ll": (45.3036, -121.7520), "region": "Cascades, OR",
                        "aliases": ["government camp", "mt hood", "mount hood", "us26"]},
    "lookout": {"name": "Lookout Pass", "hwy": "I-90", "ll": (47.4566, -115.6967), "region": "Idaho/Montana", "aliases": ["lookout", "lookout pass"]},
    "fourth_of_july": {"name": "Fourth of July Pass", "hwy": "I-90", "ll": (47.5383, -116.4886), "region": "Idaho", "aliases": ["fourth of july", "4th of july pass"]},
}
SHORT_CC = {"R-1": "chains or snow tires required", "R-2": "chains required (4WD with snow tires exempt)",
            "R-3": "chains required on all vehicles", "HT": "traffic held"}
CC_RANK = {"R-1": 1, "R-2": 2, "R-3": 3, "HT": 4}
_route_memo: dict = {}


def _passes() -> dict:
    out = {k: dict(v) for k, v in PASSES.items()}
    try:
        extra = lib._cfg("passes.json").get("passes", {})
    except (OSError, ValueError):
        extra = {}
    for k, v in extra.items():
        if isinstance(v, dict):
            out[k] = {**out.get(k, {}), **v}
            if "lat" in v and "lon" in v:
                out[k]["ll"] = (v["lat"], v["lon"])
    return out


def _norm(t: str, strip: bool = False) -> str:
    t = re.sub(r"[^a-z0-9 ]+", " ", (t or "").lower().replace("mt.", "mt").replace("'", ""))
    if strip:
        t = re.sub(r"\b(pass|summit|the|road|roads|conditions?|status|how is|hows)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def resolve_pass(name: str):
    """(key, pass dict) for a spoken/typed pass name, or (None, None). Exact alias first, then without filler words
    (pass/summit/the...), then every query word inside one name."""
    ps = _passes()
    for strip in (False, True):
        q = _norm(name, strip)
        if not q:
            continue
        for k, p in ps.items():
            for n in (k.replace("_", " "), p.get("name", ""), *p.get("aliases", [])):
                nn = _norm(n, strip)
                if q == nn or q.replace(" ", "") == nn.replace(" ", ""):
                    return k, p
    q = _norm(name, True)
    for k, p in ps.items():
        if q and any(all(w in _norm(n, True).split() for w in q.split()) for n in (p.get("name", ""), *p.get("aliases", []))):
            return k, p
    return None, None


def _route_obj(key):
    meta = lib.load_routes().get(key)
    sig = json.dumps(meta, sort_keys=True, default=str)
    hit = _route_memo.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    r = lib.Route(key)
    _route_memo[key] = (sig, r)
    return r


_pass_geo_memo: dict = {}


def _pass_geo(ll, max_off: float = PASS_MAX_OFF_MI) -> list[tuple[str, float, float]]:
    """[(route key, route mile of the point, miles off route)] for configured routes within PASS_MAX_OFF_MI.
    Memoised per routes.json version (geometry only changes when routes do)."""
    try:
        ver = os.path.getmtime(os.path.join(lib.CONFIG, "routes.json"))
    except OSError:
        ver = 0
    mk = (tuple(ll), max_off, ver)
    if mk in _pass_geo_memo:
        return _pass_geo_memo[mk]
    lat, lon = ll
    out = []
    for key in lib.load_routes():
        try:
            off, mi = _route_obj(key).locate((lon, lat))
        except Exception:  # noqa: BLE001  (a route whose geometry is unavailable just doesn't count)
            continue
        if off <= max_off:
            out.append((key, mi, off))
    if len(_pass_geo_memo) > 500:
        _pass_geo_memo.clear()
    _pass_geo_memo[mk] = out
    return out


def _pass_routes(c, p) -> list[tuple[str, float, float]]:
    """Routes over this pass, best first: freshest conditions snapshot, then closest to the summit."""
    found = []
    for key, mi, off in _pass_geo(p["ll"], p.get("max_off_mi", PASS_MAX_OFF_MI)):
        row = c.execute("SELECT MAX(ts) t FROM conditions WHERE route=?", (key,)).fetchone()
        found.append((key, mi, off, (row["t"] if row else None) or 0))
    found.sort(key=lambda x: (-x[3], x[2]))
    return [(k, mi, off) for k, mi, off, _ in found]


def _dirs(xs) -> str:
    d = set()
    for x in xs:
        t = (x.get("dir") or "").strip().lower()
        if t.startswith("both"):
            d.add("both")
            continue
        for full in ("northbound", "southbound", "eastbound", "westbound"):
            if t and (t == full[0] or t == full[0] + "b" or t.startswith(full[:4])):
                d.add(full)
    if "both" in d or d in ({"eastbound", "westbound"}, {"northbound", "southbound"}):
        return "both directions"
    return " and ".join(sorted(d))


# ---- closures and directions for one highway (pass_status / route_status; worker/src/status.ts mirrors this) ----
# Regression (Dec 26 2026): Donner read "CLOSED both directions; chains required ... eastbound and northbound and
# southbound and westbound": SR-89/SR-267 checkpoints at Truckee leaked their N/S directions into an I-80 answer, and
# closures carried no place (the eastbound closure was at Colfax, 40 mi west of the summit).
CLOSURE_RADIUS_MI = 50.0  # a full closure this many route miles from the summit still blocks the drive over it
_DIR_ORDER = ("eastbound", "westbound", "northbound", "southbound")


def _dir1(s) -> str | None:
    """'East' / 'EB' / 'eastbound' -> 'eastbound'; 'Both' / 'East / West' -> 'both'; blank or unknown -> None."""
    t = str(s or "").strip().lower()
    if not t:
        return None
    if t.startswith("both") or re.search(r"(east|west)\w*\s*[/&]\s*(east|west)|(north|south)\w*\s*[/&]\s*(north|south)", t):
        return "both"
    for full in _DIR_ORDER:
        if t == full[0] or t == full[0] + "b" or t.startswith(full[:4]):
            return full
    return None


def _hwy_num(s) -> str:
    m = re.search(r"\d+", str(s or ""))
    return m.group(0) if m else ""


def _hwy_axis(hwy) -> tuple[str, str] | None:
    """Signed directions of an Interstate / US route by number parity (even = east-west); None for state routes."""
    n = _hwy_num(hwy)
    if not n or not re.match(r"^\s*(I|US|Interstate)\b", str(hwy or ""), re.I):
        return None
    return ("eastbound", "westbound") if int(n) % 2 == 0 else ("northbound", "southbound")


def _on_hwy(x, hwy) -> bool:
    """Record on this highway's mainline (by route number). Records with no route number are kept (never drop a
    hazard on a guess); other highways at the same junction (SR-89 / SR-267 at Truckee, SR-20, 'I-40' Donner Summit
    Canyon = old US-40) are not this highway."""
    n, rn = _hwy_num(hwy), _hwy_num(x.get("route"))
    return not n or not rn or n == rn


def _axis_dirs(xs, hwy) -> str:
    """Speakable directions of records on one highway, limited to its axis ('both directions' only when both are)."""
    axis = _hwy_axis(hwy)
    d = {_dir1(x.get("dir")) for x in xs} - {None}
    if "both" in d or (axis and set(axis) <= d) or d in ({"eastbound", "westbound"}, {"northbound", "southbound"}):
        return "both directions"
    if axis:
        d &= set(axis)
    return " and ".join(x for x in _DIR_ORDER if x in d)


def _cmp(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _closure_place(text: str) -> tuple[str, str]:
    """('at Colfax', 'spinouts') from 'Is closed to eastbound traffic at Colfax (Placer Co) - Due to spin spinouts - ...'."""
    t = re.sub(r"\s*\([^)]*\bCo\)", "", text or "").replace("/", " ")
    t = re.sub(r"\s+", " ", t)
    m = re.search(r"\bclosed\b(?: to (?:(?:north|south|east|west)bound )?traffic| in both directions)?\s+"
                  r"((?:at|in|from|near|between|on)\s.+?)(?=\s+-\s|\s+at \d{3,4}\b|\s+due to\b|\.|$)", t, re.I)
    place = m.group(1).strip() if m else ""
    place = re.sub(r"\b(state line)\b", "State Line", place, flags=re.I)
    r = re.search(r"\bdue to (?:an? |the )?(.+?)(?:\s+-\s|\.|$)", t, re.I)
    reason = re.sub(r"\bspin spinouts\b", "spinouts", r.group(1).strip().lower()) if r else ""
    return place, reason


def _hwy_closures(d: dict, hwy: str, mi: float | None = None, radius: float = CLOSURE_RADIUS_MI, keywords=()) -> list[dict]:
    """Full closures on one highway from every official source in a conditions snapshot, newest-first by source:
    Caltrans highway text report (CLOSED items), chain-control checkpoints reporting 'RC' (closed to traffic; only the
    newest record per checkpoint and direction counts), and CWWP2 full lane closures in place now.
    Each: {dir: 'eastbound'|...|'both'|None, place, reason, mi, source, text}. mi=None = whole route (no radius)."""
    import conditions as cmod
    n = _hwy_num(hwy)
    near = (lambda x: x.get("mi") is not None and abs(x["mi"] - mi) <= radius) if mi is not None else (lambda x: True)  # noqa: E731
    cps = [x for x in d.get("chain_controls", []) if x.get("mi") is not None and _on_hwy(x, hwy)]
    out = []
    kw = [k.lower() for k in keywords]
    for it in (d.get("caltrans_items") or {}).get(n, []) if n else []:
        if it.get("kind") != "CLOSED":
            continue
        txt = it.get("text") or ""
        if mi is not None and kw and not it.get("mountain") and not any(k in txt.lower() for k in kw):
            continue  # a pass: only closures in the mountain region or naming a place on this pass
        place, reason = _closure_place(txt)
        name = re.sub(r"^(at|in|from|near|between|on)\s+(the\s+)?", "", place, flags=re.I).split(" to ")[0]
        hit = [x for x in cps if name and (_cmp(name) in _cmp(x.get("where")) or ("stateline" in _cmp(name) and "stateline" in _cmp(x.get("where"))))]
        out.append({"dir": _dir1(it.get("dir")) or _dir1((re.search(r"(north|south|east|west)bound", txt, re.I) or [None])[0]),
                    "place": place, "reason": reason, "mi": hit[0]["mi"] if hit else None, "source": "Caltrans highway report",
                    "text": txt, "fresh_min": it.get("fresh_min"), "mountain": bool(it.get("mountain"))})
    newest: dict = {}
    for x in cps:
        k = (_cmp(x.get("where")), _dir1(x.get("dir")))
        if k not in newest or str(x.get("since") or "") > str(newest[k].get("since") or ""):
            newest[k] = x
    for x in newest.values():
        if x.get("status") not in ("RC", "CLOSED") or not near(x):
            continue
        dr, w = _dir1(x.get("dir")), _cmp(x.get("where"))
        dup = next((o for o in out if o["source"] == "Caltrans highway report" and o["dir"] in (dr, "both", None) and
                    ((o["mi"] is not None and abs(o["mi"] - x["mi"]) <= 1) or
                     ("stateline" in w and "stateline" in _cmp(o["place"])))), None)
        if dup:
            dup["mi"] = dup["mi"] if dup["mi"] is not None else x["mi"]
            continue
        out.append({"dir": dr, "place": f'at {(x.get("where") or "?").strip()}', "reason": "", "mi": x["mi"],
                    "source": "chain-control checkpoint", "text": x.get("desc") or "Closed to traffic.", "since": x.get("since")})
    for x in d.get("closures", []):
        if x.get("type") == "FEED_DOWN" or not x.get("active_now") or "full" not in str(x.get("type", "")).lower():
            continue
        if not _on_hwy(x, hwy) or not near(x):
            continue
        out.append({"dir": _dir1(x.get("dir")), "place": f'at {(x.get("where") or "?").strip(" to")}', "reason": x.get("work") or "",
                    "mi": x.get("mi"), "source": "Caltrans lane-closure system", "text": f'{x.get("type")} closure {x.get("where", "")}'})
    if mi is not None:
        out = [o for o in out if o["mi"] is None or abs(o["mi"] - mi) <= radius]
    return out


def _closure_phrase(cl: list[dict], hwy: str, mi: float | None = None, ref: str = "the summit") -> str:
    """'CLOSED in both directions: eastbound at Colfax (40 mi from the summit, spinouts), westbound in Truckee ...' /
    'CLOSED eastbound at Colfax (...); no westbound closure reported'. Unknown directions are said as unclear."""
    if not cl:
        return ""
    seen_dirs = {o["dir"] for o in cl}
    axis = _hwy_axis(hwy) or (("northbound", "southbound") if seen_dirs & {"northbound", "southbound"} and
                              not seen_dirs & {"eastbound", "westbound"} else ("eastbound", "westbound"))

    def where(o):
        extra = []
        if o.get("mi") is not None and mi is not None:
            dist = abs(o["mi"] - mi)
            extra.append("near " + ref if dist < 3 else f"{round(dist)} mi from {ref}")
        elif o.get("mi") is not None:
            extra.append(f'route mile {round(o["mi"])}')
        if o.get("reason"):
            extra.append(o["reason"])
        return o["place"] + (f' ({", ".join(extra)})' if extra else "")

    by: dict = {}
    for o in cl:
        dr = o["dir"]
        if dr == "both":
            for a in axis:
                by.setdefault(a, []).append(o)
        elif dr in axis:
            by.setdefault(dr, []).append(o)
        else:
            by.setdefault(None, []).append(o)  # blank, or a cardinal off this highway's axis: unclear, never dropped

    def places(xs):
        seen, out = set(), []
        for o in xs:
            if _cmp(o["place"]) not in seen:
                seen.add(_cmp(o["place"]))
                out.append(where(o) if not out else o["place"])  # distance and reason for the first place only
        return " and ".join(out[:2]) + (f" and {len(out) - 2} more" if len(out) > 2 else "")

    segs = [f"{a} {places(by[a])}" for a in axis if a in by]
    if len(segs) == 2 and places(by[axis[0]]) == places(by[axis[1]]):
        s = "CLOSED in both directions " + places(by[axis[0]])
    elif len(segs) == 2:
        s = "CLOSED in both directions: " + ", ".join(segs)
    elif segs:
        other = next(a for a in axis if a not in by)
        s = "CLOSED " + segs[0] + f"; no {other} closure reported"
    else:
        s = ""
    if None in by:
        u = f"closed (direction unclear) {places(by[None])}; check QuickMap"
        s = f"{s}; also {u}" if s else "CLOSED (direction unclear) " + places(by[None]) + "; check QuickMap"
    return s


def _pass_weather(c, key, mi):
    """Current-hour weather at the forecast point nearest the summit, and next-12 h snow."""
    w = c.execute("SELECT * FROM weather WHERE route=? AND ts=(SELECT MAX(ts) FROM weather WHERE route=?) ORDER BY ABS(mi-?) LIMIT 1",
                  (key, key, mi)).fetchone()
    if not w:
        return None
    _stored(c, "weather", key, f"route weather forecast {key}", w["ts"])
    h = json.loads(w["data"])
    now_h = time.strftime("%Y-%m-%dT%H:00", time.gmtime())
    idx = [i for i, t in enumerate(h.get("time", [])) if t >= now_h]
    if not idx:
        return None
    i = idx[0]
    val = lambda name, j: ((h.get(name) or [None] * (j + 1))[j] if j < len(h.get(name) or []) else None)  # noqa: E731
    snow = val("snowfall", i) or 0
    precip = val("precipitation", i) or 0
    code = val("weather_code", i)
    temp = val("temperature_2m", i)
    snow12 = sum((val("snowfall", j) or 0) for j in idx[:12])
    gust = max([(val("wind_gusts_10m", j) or 0) for j in idx[:12]] or [0])
    if snow >= 0.01 or (code is not None and 71 <= code <= 77) or code in (85, 86):
        sky = "snowing"
    elif code in (56, 57, 66, 67):
        sky = "freezing rain"
    elif precip >= 0.01 or (code is not None and 51 <= code <= 67) or code in (80, 81, 82):
        sky = "raining"
    else:
        sky = None
    return {"now": sky, "temp_f": None if temp is None else round(temp), "snow_next_12h_in": round(snow12, 1),
            "max_gust_next_12h_mph": round(gust), "elev_ft": w["elev_ft"], "forecast_checked": ago(w["ts"])}


def _pass_report(c, pkey, p) -> dict:
    name, hwy = p["name"], p.get("hwy", "")
    label = f"{name} ({hwy})" if hwy else name
    month = time.localtime().tm_mon
    seasonal_closed = bool(p.get("seasonal")) and (month >= 11 or month <= 5)
    routes = _pass_routes(c, p)
    rep = {"pass": pkey, "name": name, "highway": hwy, "region": p.get("region"), "covered": bool(routes)}
    if not routes:
        if seasonal_closed:
            s = f"{label} is normally closed for the winter (seasonal closure, usually November to late May); {BRAND} does not track it."
        else:
            s = f"{label} is not covered by {BRAND} yet, so I have no conditions for it."
        rep.update(speakable=s, details=[f"Covered passes right now: {', '.join(covered_passes(c)) or 'none'}.",
                                         "Coverage grows as routes are added; ask the owner to add this one."])
        return rep
    key, mi, off = routes[0]
    rep.update(route=key, route_mile=round(mi), other_routes=[r[0] for r in routes[1:]])
    import conditions as cmod
    cond = c.execute("SELECT ts, data FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
    parts, details = [], []
    if seasonal_closed:
        parts.append("normally closed for the winter")
    cc_near, closures, incidents, alerts, feed_down, hwy_closed, held = [], [], [], [], False, [], []
    age_min = None
    if cond:
        _stored(c, "conditions", key, f"conditions snapshot {key}", cond["ts"])
        d = json.loads(cond["data"])
        age_min = round((time.time() - cond["ts"]) / 60)
        near = lambda x, r=PASS_RADIUS_MI: x.get("mi") is not None and abs(x["mi"] - mi) <= r  # noqa: E731
        feed_down = any(x.get("status") == "FEED_DOWN" for x in d.get("chain_controls", []))
        # only this highway's mainline: SR-89 / SR-267 checkpoints at Truckee are not I-80 (they leaked N/S directions)
        cc_near = [x for x in d.get("chain_controls", []) if x.get("status") in cmod.CAR_RELEVANT and near(x) and _on_hwy(x, hwy)]
        closures = [x for x in d.get("closures", []) if x.get("type") != "FEED_DOWN" and x.get("active_now") and near(x)]
        incidents = [x for x in d.get("incidents", []) if near(x)]
        alerts = [a for a in d.get("nws_alerts", []) if (a.get("from_mi") or 0) - 5 <= mi <= (a.get("to_mi") or 0) + 5]
        kw = [k.lower() for k in p.get("keywords", [])]
        hwy_closed = _hwy_closures(d, hwy, mi, keywords=kw or [re.sub(r"\s*\(.*|\b(pass|summit|grade)\b", "", name.lower()).strip() or name.lower()])
        hnum = _hwy_num(hwy)
        held = [it for it in (d.get("caltrans_items") or {}).get(hnum, []) if hnum and it.get("kind") == "HT"
                and (it.get("mountain") or any(k in (it.get("text") or "").lower() for k in kw))]
    else:
        details.append(f"No collected conditions for route {key} yet.")
    # Stale official data must never produce a confident "no chain controls" / "open" sentence (a voice assistant
    # reads the first line aloud). Past PASS_STALE_MIN the status is reported as unknown.
    stale = age_min is not None and age_min > PASS_STALE_MIN
    full = hwy_closed  # every official full closure (text report, RC checkpoints, LCS), with direction and place
    full_lcs = [x for x in closures if "full" in str(x.get("type", "")).lower()]
    if full:
        parts.append(_closure_phrase(full, hwy, mi))
    for it in held[:2]:
        pl, _ = _closure_place((it.get("text") or "").replace("held", "closed", 1))
        parts.append("traffic held" + (f' {_dir1(it.get("dir"))}' if _dir1(it.get("dir")) else "") + (f" {pl}" if pl else ""))
    if cc_near:
        worst = max(cc_near, key=lambda x: CC_RANK.get(x["status"], 0))
        dr = _axis_dirs([x for x in cc_near if x["status"] == worst["status"]], hwy)
        parts.append(SHORT_CC.get(worst["status"], worst["status"]) + (f" {dr}" if dr else ""))
    elif feed_down:
        parts.append("chain-control status unknown (Caltrans feed down)")
    elif stale:
        pass
    elif cond and re.search(r"\bCA\b|California", p.get("region") or ""):
        parts.append("no chain controls")
    wx = _pass_weather(c, key, mi)
    if wx:
        bits = [b for b in (wx["now"], f'{wx["temp_f"]}°F' if wx["temp_f"] is not None else None) if b]
        if bits:
            parts.append(", ".join(bits))
    n_cl = len(closures) - len(full_lcs)
    if n_cl:
        parts.append(f"{n_cl} lane closure{'s' if n_cl > 1 else ''}")
    if alerts:
        ev = sorted({a.get("event", "") for a in alerts if a.get("event")})
        if ev:
            parts.append(ev[0] if len(ev) == 1 else f"{ev[0]} and {len(ev) - 1} more alert{'s' if len(ev) > 2 else ''}")
    if not cond and not wx:
        parts = (["normally closed for the winter"] if seasonal_closed else []) + \
            [f"{BRAND} has no current data for it yet (collection may have just started), so check again shortly"]
    elif not parts and not stale:
        parts.append("no closures or chain controls reported")
    if stale:
        old = f"{age_min // 60} hours" if age_min >= 120 else f"{age_min} minutes"
        last = ("; ".join(parts)) if (full or cc_near or held) else ""
        s = (f"{label}: current chain controls and closures are unknown: {BRAND}'s official road data is {old} old. "
             f"Check Caltrans QuickMap or 511 before you go." + (f" Last report ({old} ago): {last}." if last else ""))
        rep["stale"] = True
    else:
        s = f"{label}: " + "; ".join(parts) + "."
        if age_min is not None and age_min > 30:
            s += f" (data {age_min} min old)"
    rep["speakable"] = s
    # compact details
    if cond:
        details.append(f"Official data checked {ago(cond['ts'])} (route {key}, summit near mile {round(mi)}).")
    for x in cc_near:
        details.append(f'Chain control: {cmod.CC.get(x["status"], x["status"])} at {x.get("where", "?")} {x.get("dir") or ""} (mi {x["mi"]}).')
    for x in hwy_closed:
        details.append(f'Closed {x.get("dir") or "(direction unclear)"} {x["place"]}' + (f' (mi {x["mi"]})' if x.get("mi") is not None else "")
                       + f' [{x["source"]}]: {(x.get("text") or "")[:200]}')
    for x in held:
        details.append(f'Caltrans: traffic held {x.get("dir") or ""}: {(x.get("text") or "")[:200]}')
    for x in closures[:6]:
        details.append(f'Closure: {x.get("type")} {x.get("dir") or ""} {x.get("where", "")} (mi {x.get("mi")}).')
    for x in incidents[:4]:
        details.append(f'Incident mi {x.get("mi")}: {x.get("type", "")} {(x.get("desc") or "")[:140]}')
    for a in alerts[:3]:
        details.append(f'NWS: {a.get("event")} until {a.get("ends")}.')
    if wx:
        details.append(f'Forecast near the summit ({wx["elev_ft"]:.0f} ft): next 12 h snow {wx["snow_next_12h_in"]}", '
                       f'gusts to {wx["max_gust_next_12h_mph"]} mph (checked {wx["forecast_checked"]}).' if wx["elev_ft"] is not None else
                       f'Forecast: next 12 h snow {wx["snow_next_12h_in"]}", gusts to {wx["max_gust_next_12h_mph"]} mph.')
    cams = c.execute("""SELECT cam.id, cam.name, rc.mi, f.ts, f.usable, f.surface,
                          (SELECT path FROM frames g WHERE g.cam_id=cam.id AND g.usable=1 AND g.path IS NOT NULL ORDER BY ts DESC LIMIT 1) path
                        FROM route_cameras rc JOIN cameras cam ON cam.id=rc.cam_id
                        JOIN frames f ON f.id = (SELECT id FROM frames WHERE cam_id=rc.cam_id ORDER BY ts DESC LIMIT 1)
                        WHERE rc.route=? AND rc.off_mi<=0.5 AND rc.mi BETWEEN ? AND ?
                        ORDER BY COALESCE(rc.kind, 'route')='nearby', ABS(rc.mi-?) LIMIT 4""",
                     (key, mi - 8, mi + 8, mi)).fetchall()
    rep["cameras"] = []
    for x in cams:
        cam = {"id": x["id"], "name": clean_name(x["name"]), "polled": ago(x["ts"]), "usable": bool(x["usable"]), "surface": x["surface"],
               "image": frame_url(x["path"])}
        rep["cameras"].append(cam)
    if cams:
        lib.prov_stored("camera frames (DOT CCTV, polled by Scout)", max(x["ts"] for x in cams))
        details.append("Cameras: " + "; ".join(f'{clean_name(x["name"])[:40]} ({ago(x["ts"])}' + (f', looks {x["surface"]}' if x["surface"] else "") + ")"
                                               for x in cams) + ". Images never override official controls.")
    rep.update(chain_controls=[{"status": x["status"], "where": x.get("where"), "dir": x.get("dir"), "mi": x.get("mi")} for x in cc_near],
               closures=len(closures) - len(full_lcs) + len(hwy_closed), incidents=len(incidents),
               closed=[{k: x.get(k) for k in ("dir", "place", "reason", "mi", "source")} for x in hwy_closed], nws_alerts=[a.get("event") for a in alerts],
               weather=wx, data_age_min=age_min, details=details)
    return rep


def covered_passes(c) -> list[str]:
    return [p["name"] for k, p in _passes().items() if _pass_routes(c, p)]


@mcp.tool(public=True, structured_output=False)
def pass_status(pass_name: str = "") -> CallToolResult:
    """ONE call for 'how is <pass> right now?' (made for voice, e.g. a driver asking Grok from the car). The first line
    is a short speakable sentence (chain controls / closures, weather, temperature); compact details follow, and
    structured data is attached. pass_name: a pass or road as people say it: donner, echo summit / us50, mt rose /
    nv431, carson / ca88, spooner, kingsbury, tioga (seasonal), grapevine, cajon, parleys, sherman (I-80 Wyoming),
    vail, eisenhower, snoqualmie, stevens, white pass, ... Says clearly when a pass is not covered yet. pass_name is
    required (there is no default pass)."""
    if not (pass_name or "").strip():
        return CallToolResult(content=[TextContent(type="text", text=lib.ASK_ROUTE)], isError=True,
                              structuredContent={"speakable": lib.ASK_ROUTE, "covered": False})
    key, p = resolve_pass(pass_name)
    if not p:
        with contextlib.closing(ro_db()) as c:
            cov = covered_passes(c)
        msg = f"I don't know a pass called {pass_name!r}. Covered passes: {', '.join(cov) or 'none'}."
        return CallToolResult(content=[TextContent(type="text", text=msg)],
                              structuredContent={"speakable": msg, "covered": False, "known_covered": cov})
    with contextlib.closing(ro_db()) as c:
        rep = _pass_report(c, key, p)
    CACHE_HIT.set(True)
    text = rep["speakable"] + ("\n" + "\n".join(f"- {d}" for d in rep.get("details", [])) if rep.get("details") else "")
    return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=rep)


@mcp.tool(public=True)
def camera_frames(route: str = "", from_mi: float = 0, to_mi: float = 1e9, camera_ids: str = "", max_images: int = 9,
                  include_images: bool = True) -> list:
    """Latest stored frame for watched cameras on a route section (or a comma list of camera_ids), with quality flags
    and a signed URL per frame. Give route (key from list_routes) or camera_ids; there is no default route. Look at each image and judge the lane surface yourself. Frames flagged unusable
    (placeholder, frozen_feed, blank) are listed but never shown. max_images caps attached images (default 9).
    To SHOW the driver a live page, or to build your own HTML camera page, use camera_page instead."""
    if is_public():
        max_images = max(0, min(max_images, 4))
    with contextlib.closing(db()) as c:
        if camera_ids:
            ids = [x.strip() for x in camera_ids.split(",") if x.strip()][:50]  # bounded (public callers too)
            q = ",".join("?" * len(ids))
            cams = store.rows(c.execute(f"SELECT NULL mi, * FROM cameras WHERE id IN ({q})", ids))
        else:
            key = _route_key(route)
            cams = [x for x in catalog.route_cameras(c, key, 0.5, kinds=("route",)) if from_mi <= x["mi"] <= to_mi]
        lines, imgs = [], []
        for cam in cams:
            f = c.execute("SELECT * FROM frames WHERE cam_id=? ORDER BY ts DESC LIMIT 1", (cam["id"],)).fetchone()
            if f:
                lib.prov_stored("camera frames (DOT CCTV, polled by Scout)", f["ts"])
            if not f:
                continue
            good = c.execute("SELECT path, ts FROM frames WHERE cam_id=? AND usable=1 AND path IS NOT NULL ORDER BY ts DESC LIMIT 1",
                             (cam["id"],)).fetchone()
            mi = f'mi {cam["mi"]:.0f} ' if cam.get("mi") is not None else ""
            flags = f["flags"] or "ok"
            line = f'{mi}[{cam["id"]}] {clean_name(cam["name"])}: polled {ago(f["ts"])}, {"usable" if f["usable"] else "UNUSABLE"} ({flags})'
            rkey = cam.get("route") or route
            if cam.get("mi") is not None and rkey:
                scope = _cam_scope(rkey, cam["name"], cam["mi"], cam.get("off_mi"))
                if scope:
                    line += f'; NOT clearance for your lanes: {"; ".join(scope)}'
            if good:
                line += f'; last good image {ago(good["ts"])}: {frame_url(good["path"])}'
            if f["surface"]:
                line += f'; server classifier: {f["surface"]}'
            line += official_near(c, (cam.get("route") or route) if cam.get("mi") is not None else None, cam.get("mi"))
            lines.append(line)
            if include_images and good and len(imgs) < max_images and f["usable"]:
                try:
                    imgs.append(Image(data=open(os.path.join(store.FRAMES, good["path"]), "rb").read(), format="jpeg"))
                    lines[-1] += f"  <- image #{len(imgs)}"
                except OSError:
                    pass
        if not lines:
            lines = ["No stored frames for that selection. Add a watch (watch_route / watch_camera); the collector polls within a minute."]
        return ["\n".join(lines), *imgs]


@mcp.tool()
def camera_snapshot(camera_ids: str = "", route: str = "", from_mi: float = 0, to_mi: float = 1e9, every_mi: float = 0,
                    max_cameras: int = 6, include_unusable: bool = False) -> list:
    """Grab the LATEST RAW image straight from each camera right now (live fetch from the DOT server, full resolution,
    original bytes), run the quality gates, store it, and return the images. Pick cameras by comma-separated
    camera_ids (from search_cameras / camera_frames) or by route + from_mi/to_mi (every_mi thins them). Max 12.
    Frames failing the gates (placeholder card, blank, frozen) are reported but not attached unless include_unusable."""
    import concurrent.futures as cf
    import collector
    max_cameras = max(1, min(12, max_cameras))
    with contextlib.closing(db()) as c:
        if camera_ids:
            ids = [x.strip() for x in camera_ids.split(",") if x.strip()]
            cams = store.rows(c.execute(f"SELECT NULL mi, * FROM cameras WHERE id IN ({','.join('?' * len(ids))})", ids))
        else:
            key = _route_key(route)
            cams, last = [], -1e9
            for x in catalog.route_cameras(c, key, 0.5, kinds=("route",)):
                if from_mi <= x["mi"] <= to_mi and x["mi"] - last >= (every_mi or 0):
                    cams.append(x)
                    last = x["mi"]
        cams = cams[:max_cameras]
        if not cams:
            return ["No cameras matched. Use search_cameras to find ids, or widen from_mi/to_mi."]

        recent = {r["cam_id"]: r for r in c.execute(
            f"SELECT cam_id, MAX(ts) ts, path FROM frames WHERE ts > ? AND path IS NOT NULL AND cam_id IN ({','.join('?' * len(cams))}) GROUP BY cam_id",
            [time.time() - SNAPSHOT_MIN_S, *[x["id"] for x in cams]])}

        def grab(cam):
            if cam["id"] in recent:  # fetched < SNAPSHOT_MIN_S ago: reuse instead of hitting the DOT server again
                try:
                    return cam, open(os.path.join(store.FRAMES, recent[cam["id"]]["path"]), "rb").read(), "reused"
                except OSError:
                    pass
            try:
                b = lib.get(cam["url"] + ("&" if "?" in cam["url"] else "?") + f"t={int(time.time())}", timeout=20, raw=True, retries=1, ttl=0)
                return cam, b, None
            except Exception as e:  # noqa: BLE001
                return cam, None, str(e)[:120]

        ctx = contextvars.copy_context()  # worker threads record provenance into this call's list
        with cf.ThreadPoolExecutor(6) as ex:
            got = list(ex.map(lambda cam: ctx.copy().run(grab, cam), cams))
        lines, imgs = [], []
        for cam, b, err in got:
            if err == "reused":
                r0 = recent[cam["id"]]
                lib.prov_stored("camera frames (DOT CCTV, polled by Scout)", r0["ts"])
                rec = {"usable": True, "flags": [f"reused frame from {ago(r0['ts'])} (min interval {SNAPSHOT_MIN_S}s)"], "path": r0["path"]}
                err = None
            else:
                rec = collector.record_frame(c, cam, b, err, force_save=True)
            mi = f'mi {cam["mi"]:.0f} ' if cam.get("mi") is not None else ""
            fmt = "png" if b and b[:4] == b"\x89PNG" else "jpeg"
            size = ""
            if b:
                try:
                    import io
                    from PIL import Image as PILImage
                    w, h = PILImage.open(io.BytesIO(b)).size
                    size = f"{w}x{h}, {len(b) // 1024} KB"
                except Exception:  # noqa: BLE001
                    size = f"{len(b) // 1024} KB (not decodable)"
            status = "usable" if rec["usable"] else "UNUSABLE"
            line = f'{mi}[{cam["id"]}] {clean_name(cam["name"])}: {status} ({",".join(rec["flags"]) or "ok"}) {size}'
            if err:
                line += f" fetch error: {err}"
            if rec["path"]:
                line += f' {frame_url(rec["path"])}'
            line += f' source: {cam["url"]}'
            if cam.get("mi") is not None:
                scope = _cam_scope(route, cam["name"], cam["mi"], cam.get("off_mi"))
                if scope:
                    line += f' | NOT clearance for your lanes: {"; ".join(scope)}'
                line += official_near(c, route, cam["mi"])
            if b and (rec["usable"] or include_unusable):
                imgs.append(Image(data=b, format=fmt))
                line += f"  <- image #{len(imgs)}"
            lines.append(line)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    return [f"Live snapshots fetched {stamp}:\n" + "\n".join(lines), *imgs]


@mcp.tool(public=True)
def conditions_history(route: str = "", hours: float = 24) -> str:
    """How chain controls and alerts on a route changed over the last N hours (trend: improving or worsening).
    route is required (key from list_routes, e.g. i70co, i90wa); there is no default route."""
    key = _route_key(route)
    hours = min(hours, 168) if is_public() else hours
    with contextlib.closing(db()) as c:
        rs = c.execute("SELECT ts, worst, n_r1, n_r2, n_r3, n_held, n_alerts FROM conditions WHERE route=? AND ts>? ORDER BY ts",
                       (key, time.time() - hours * 3600)).fetchall()
    if not rs:
        return "no history yet (watch_route first)"
    lib.prov_stored(f"conditions history {key} (collector snapshots)", rs[-1]["ts"], oldest=rs[0]["ts"])
    return "\n".join(f'{time.strftime("%a %H:%M", time.localtime(r["ts"]))}  worst={r["worst"]:5} R1={r["n_r1"]} R2={r["n_r2"]} '
                     f'R3={r["n_r3"]} held={r["n_held"]} alerts={r["n_alerts"]}' for r in rs)


@mcp.tool(public=True)
def recent_alerts(hours: float = 24, route: str = "") -> str:
    """History of every alert in the last `hours` with severity (3 = dangerous), newest first: chain controls,
    NWS advisories, forecast changes, camera surface, rain, service problems. hours max 72 on the public connection."""
    if is_public():
        hours = max(0.1, min(hours, 72))
    with contextlib.closing(ro_db()) as c:
        q, a = "SELECT * FROM cond_events WHERE ts > ?", [time.time() - hours * 3600]
        if route:
            q += " AND (route = ? OR route IS NULL)"
            a.append(route)
        rs = c.execute(q + " ORDER BY id DESC LIMIT 150", a).fetchall()
    _alert_prov(rs)
    lines = [f'{"!!! " if (r["severity"] or 0) >= 3 else ""}{time.strftime("%a %H:%M", time.localtime(r["ts"]))} '
             f'[{r["kind"]} sev {r["severity"]}] {r["route"] or ""} {r["msg"]}' for r in rs]
    return ("\n".join(lines) if lines else "no alerts") + ("" if is_public() else "\n(tip: get_alerts returns only what's new for you, most severe first)")


@mcp.tool(public=True)
def read_skill(name: str = "route-safety-briefing", file: str = "SKILL.md") -> str:
    """Read a Scout skill (procedure) for clients that can't open skill:// resources. name: route-safety-briefing
    | winter-chain-controls | condition-alerts (or '' to list). file: SKILL.md or a supporting file such as
    references/decision-rules.md. ALWAYS read route-safety-briefing (and its decision rules) before go/no-go advice."""
    import mcp_skills
    sk = {sp: (d, fl) for sp, d, fm, fl in mcp_skills.skills()}
    if not name or name not in sk:
        return "skills: " + ", ".join(f"{k} (files: {', '.join(r for r, _ in v[1])})" for k, v in sk.items())
    files = dict(sk[name][1])
    if file not in files:
        return f"{name} files: {', '.join(files)}"
    txt = open(files[file], encoding="utf-8").read()
    if file == "SKILL.md" and len(files) > 1:
        txt += "\n\n(other files: " + ", ".join(f for f in files if f != "SKILL.md") + " - read them with read_skill(name, file))"
    return txt


@mcp.tool()
def query_database(sql: str) -> str:
    """Read-only SQL (SQLite) over the Scout database. Tables: cameras, route_cameras, watches, frames, conditions,
    chain_controls, weather, machine, events, kv. Max 200 rows. Example: SELECT route, worst, datetime(ts,'unixepoch')
    FROM conditions ORDER BY ts DESC LIMIT 10"""
    if not sql.lstrip().lower().startswith(("select", "with", "pragma table_info")):
        return "read-only: SELECT / WITH only"
    with contextlib.closing(ro_db()) as c:
        try:
            cur = c.execute(sql)
            rows = cur.fetchmany(200)
        except sqlite3.Error as e:
            return f"SQL error: {e}"
        cols = [d[0] for d in cur.description or []]
        return json.dumps([{k: (v if not isinstance(v, bytes) else f"<{len(v)} bytes>") for k, v in zip(cols, r)} for r in rows], indent=1, default=str)


# =============================== watches & catalog ===============================

@mcp.tool(public=True)
def search_cameras(text: str = "", state: str = "", near: str = "", radius_mi: float = 15, limit: int = 30) -> str:
    """Search the camera catalog (every camera of each enabled state DOT provider + custom ones). text matches name/road (e.g. 'donner',
    'I-80 Pequop'); state = two-letter code; near = 'Town, ST' or 'lat,lon' with radius_mi."""
    if is_public():
        limit, radius_mi = max(1, min(limit, 50)), min(radius_mi, 100)
    pt = None
    if near:
        if "," in near and all(p.strip().replace(".", "", 1).lstrip("-").isdigit() for p in near.split(",")):
            la, lo = map(float, near.split(","))
            pt = (lo, la)
        else:
            g = lib.get("https://geocoding-api.open-meteo.com/v1/search?count=1&country=US&name=" + near.split(",")[0].strip().replace(" ", "+"))
            if not g.get("results"):
                return f"could not geocode {near!r}"
            pt = (g["results"][0]["longitude"], g["results"][0]["latitude"])
    with contextlib.closing(db()) as c:
        res = catalog.search(c, text, state, pt, radius_mi, limit)
        n = c.execute("SELECT state, COUNT(*) n FROM cameras WHERE active=1 GROUP BY state").fetchall()
    head = "catalog: " + ", ".join(f'{r["state"]}={r["n"]}' for r in n)
    return head + "\n" + "\n".join(f'[{x["id"]}] {x["name"]} ({x["lat"]:.3f},{x["lon"]:.3f})' + (f' {x["dist_mi"]} mi' if "dist_mi" in x else "") for x in res)


@mcp.tool()
def watch_route(route: str, from_mi: float | None = None, to_mi: float | None = None, max_off_mi: float = 0.5,
                every_mi: float = 0, interval_min: float = 10, hours: float = 24, sticky: bool = False, note: str = "") -> str:
    """Start polling every camera along a route section (and collecting chain controls, alerts and weather for it).
    every_mi thins cameras (e.g. 10 = at most one per 10 miles). hours = auto-expire; sticky=True never expires.
    Returns the watch id and how many cameras it covers."""
    lib.Route(route)  # validates
    with contextlib.closing(db()) as c:
        cur = c.execute("""INSERT INTO watches (kind,target,from_mi,to_mi,max_off_mi,every_mi,interval_min,sticky,expires_at,note,created)
                           VALUES ('route',?,?,?,?,?,?,?,?,?,?)""",
                        (route, from_mi, to_mi, max_off_mi, every_mi, max(2, interval_min), int(sticky),
                         None if sticky else time.time() + hours * 3600, note, time.time()))
        c.commit()
        cams, last = [], -1e9
        for x in catalog.route_cameras(c, route, max_off_mi):
            if (from_mi is None or x["mi"] >= from_mi) and (to_mi is None or x["mi"] <= to_mi) and x["mi"] - last >= (every_mi or 0):
                cams.append(x)
                last = x["mi"]
    return f"watch #{cur.lastrowid}: {route} mi {from_mi or 0}-{to_mi or 'end'}, ~{len(cams)} cameras, every {interval_min} min, " + \
        ("sticky" if sticky else f"expires in {hours} h")


@mcp.tool()
def watch_camera(camera_ids: str, interval_min: float = 10, hours: float = 24, sticky: bool = False, note: str = "") -> str:
    """Poll specific cameras (comma-separated ids from search_cameras). sticky=True keeps them until unwatch."""
    ids = [x.strip() for x in camera_ids.split(",") if x.strip()]
    with contextlib.closing(db()) as c:
        known = {r["id"] for r in c.execute(f"SELECT id FROM cameras WHERE id IN ({','.join('?' * len(ids))})", ids)}
        for i in known:
            c.execute("""INSERT INTO watches (kind,target,interval_min,sticky,expires_at,note,created) VALUES ('camera',?,?,?,?,?,?)""",
                      (i, max(2, interval_min), int(sticky), None if sticky else time.time() + hours * 3600, note, time.time()))
        c.commit()
    miss = set(ids) - known
    return f"watching {len(known)} cameras" + (f"; unknown ids: {', '.join(miss)}" if miss else "")


@mcp.tool()
def list_watches() -> str:
    """Active watches (what the server is polling), with expiry and how many cameras each covers."""
    with contextlib.closing(db()) as c:
        ws = store.rows(c.execute("SELECT * FROM watches ORDER BY sticky DESC, created"))
        hb = store.kv_get(c, "job:cameras", {})
    out = [f'#{w["id"]} {w["kind"]} {w["target"]}' + (f' mi {w["from_mi"] or 0}-{w["to_mi"] or "end"}' if w["kind"] == "route" else "") +
           f' every {w["interval_min"]} min, ' + ("STICKY" if w["sticky"] else f'expires {time.strftime("%a %H:%M", time.localtime(w["expires_at"]))}') +
           (f' ({w["note"]})' if w["note"] else "") for w in ws]
    return "\n".join(out or ["no watches"]) + f"\nlast camera job: {hb.get('result')}"


@mcp.tool()
def unwatch(watch_id: int = 0, all_non_sticky: bool = False) -> str:
    """Remove a watch by id, or every non-sticky watch."""
    with contextlib.closing(db()) as c:
        if all_non_sticky:
            n = c.execute("DELETE FROM watches WHERE sticky=0").rowcount
        else:
            n = c.execute("DELETE FROM watches WHERE id=?", (watch_id,)).rowcount
        c.commit()
    return f"removed {n} watch(es)"


@mcp.tool()
def refresh_camera_catalog() -> str:
    """Re-download every provider's camera list now (normally daily)."""
    with contextlib.closing(db()) as c:
        return json.dumps(catalog.refresh(c))


# =============================== config: routes, providers, cameras ===============================

@mcp.tool(public=True)
def list_routes(detail: bool = False, kind: str = "") -> str:
    """Configured routes: trip routes (planning candidates) and tracked routes (kind=corridor: every interstate in the
    region plus any you add with upsert_route track=true). detail=true returns the full config JSON (waypoints,
    highways, districts); kind='trip' or 'corridor' filters."""
    cfg = lib._cfg("routes.json")
    rs = {k: v for k, v in cfg["routes"].items() if not kind or (v.get("kind") == "corridor") == (kind == "corridor")}
    if detail:
        return json.dumps({"routes": rs}, indent=1)
    with contextlib.closing(ro_db()) as c:
        watched = {r["target"] for r in c.execute("SELECT target FROM watches WHERE kind='route'")}
    L = []
    for k, v in rs.items():
        tag = "tracked" if v.get("kind") == "corridor" else "trip"
        L.append(f'{k:<8} [{tag}{", watched" if k in watched else ""}] {v["name"]} ({"/".join(v.get("states", []))})')
    return "\n".join(L)


@mcp.tool()
def upsert_route(key: str, name: str, start_lonlat: str, end_lonlat: str, via_lonlats: str = "", states: str = "",
                 highways_json: str = "{}", caltrans_districts: str = "", start_label: str = "", end_label: str = "",
                 radar_stations: str = "", make_default: bool = False, chain_control_districts: str = "",
                 track: bool | None = None, color: str = "") -> str:
    """Add or replace a route. track=true makes it a standing TRACKED route (like the interstates): conditions, NWS
    advisories, weather/rain and a camera every 15 mi every 30 min, with changes queued in get_alerts; track=false
    stops that; omitted keeps the current setting. Coordinates are 'lon,lat'; via_lonlats is 'lon,lat;lon,lat;...' (waypoints that force
    the path, e.g. a pass). states = 'UT,NV,CA' (must exist in providers); empty = derived from the route's geometry
    (Census state boundaries, sampled every ~5 mi), and a list that misses a crossed state gets a warning. highways_json = {"CA":["80"],"NV":["I-80"]}
    as each DOT spells them. caltrans_districts = '3,4' (CA only). chain_control_districts = the subset with mountain
    chain-control checkpoints (an outage there reports UNKNOWN); defaults to all caltrans_districts.
    make_default is DEPRECATED and ignored: Scout has no default route (every tool call names its road or trip)."""
    ll = lambda s: [float(x) for x in s.split(",")]  # noqa: E731
    cfg = lib._cfg("routes.json")
    pv = lib.providers()
    st = [s.strip().upper() for s in states.split(",") if s.strip()]
    route = {"name": name, "start": {"label": start_label or "start", "lonlat": ll(start_lonlat)},
             "end": {"label": end_label or "end", "lonlat": ll(end_lonlat)},
             "via": [ll(p) for p in via_lonlats.split(";") if p.strip()], "states": st,
             "caltrans_districts": [int(x) for x in caltrans_districts.split(",") if x.strip()],
             "highways": json.loads(highways_json or "{}"), "radar_stations": [x.strip() for x in radar_stations.split(",") if x.strip()]}
    if chain_control_districts:
        route["chain_control_districts"] = [int(x) for x in chain_control_districts.split(",") if x.strip()]
    old = cfg["routes"].get(key, {})
    if track is None and old.get("kind"):
        route["kind"] = old["kind"]
        if old.get("track") is False:
            route["track"] = False  # stays configured-but-untracked
    elif track:
        route["kind"] = "corridor"
    if color or old.get("color"):
        route["color"] = color or old["color"]
    r = lib.Route(key, route)  # geometry check before saving
    crossed = lib.route_states(r)
    if not st:
        route["states"] = st = crossed
    missing = [x for x in crossed if x not in st]
    unknown = [x for x in st if x not in pv]
    cfg["routes"][key] = route
    lib._save_cfg("routes.json", cfg)
    with contextlib.closing(db()) as c:
        store.ensure_corridor_watches(c, lib.load_routes())
    return (f"saved route {key}: {r.miles:.0f} mi, {r.hours:.1f} h" + (" - TRACKED (standing watch created)" if route.get("kind") == "corridor" else "")
            + f"; states {','.join(st) or 'none'}"
            + (f"; WARNING the route also crosses {missing} (add them to states)" if missing else "")
            + (f"; WARNING no provider for {unknown} (add_provider)" if unknown else ""))


@mcp.tool()
def set_route_tracking(key: str, track: bool = True) -> str:
    """Start (track=true) or stop (track=false) standing tracking of an existing route: conditions, NWS advisories,
    weather/rain, a camera every 15 mi every 30 min; changes are queued in get_alerts. For a temporary, denser watch on
    part of a route use watch_route instead."""
    cfg = lib._cfg("routes.json")
    if key not in cfg["routes"]:
        return f"unknown route {key!r}; see list_routes"
    if track:
        cfg["routes"][key]["kind"] = "corridor"
        cfg["routes"][key].pop("track", None)
    else:
        cfg["routes"][key].pop("kind", None)
    lib._save_cfg("routes.json", cfg)
    with contextlib.closing(db()) as c:
        n = store.ensure_corridor_watches(c, lib.load_routes())
    return f"{key} {'tracked' if track else 'no longer tracked'} ({n} tracked routes)"


@mcp.tool()
def delete_route(key: str) -> str:
    """Remove a route from config (watches on it are removed too)."""
    cfg = lib._cfg("routes.json")
    if key not in cfg["routes"]:
        return "no such route"
    del cfg["routes"][key]
    lib._save_cfg("routes.json", cfg)
    with contextlib.closing(db()) as c:
        c.execute("DELETE FROM watches WHERE kind='route' AND target=?", (key,))
        c.execute("DELETE FROM route_cameras WHERE route=?", (key,))
        c.commit()
    return f"deleted {key}"


@mcp.tool()
def add_provider(state: str, type: str, base_url: str = "", label: str = "") -> str:
    """Register a state's DOT data provider (cameras + 511 road conditions + incidents). Types: tools/providers TYPES
    (caltrans, wsdot, tripcheck, cars511x, atis, wydot, nmroads, ibi_api, ...); data_sources / list_routes show what is
    live. Iteris 511 sites use type='ibi_api' (keyed developer API, /api/v2/get/<layer>?key=): add needs_key/key_env in
    providers.json (the key lives in the server env). The keyless type 'ibi' (/List/GetData) is refused: every Iteris
    511 robots.txt disallows it. Saving makes no request; refresh the catalog afterwards (refresh_camera_catalog)."""
    if type == "ibi":
        return ("refused: keyless Iteris List/GetData is disallowed by robots.txt. Add the site as type 'ibi_api' with "
                "needs_key/key_env in config/providers.json and its key in the server env.")
    cfg = lib._cfg("providers.json")
    cfg["providers"][state.upper()] = {"type": type, "base": base_url.rstrip("/"), "label": label or state.upper()}
    lib._save_cfg("providers.json", cfg)
    return f"saved {state}"


@mcp.tool()
def add_camera(name: str, url: str, lat: float, lon: float, road: str = "", camera_id: str = "") -> str:
    """Add a custom camera (any still-image URL, e.g. a ski resort or private webcam). It joins the catalog immediately."""
    cfg = lib._cfg("cameras.json")
    cam = {"name": name, "url": url, "lonlat": [lon, lat], "road": road}
    if camera_id:
        cam["id"] = camera_id
    cfg["cameras"] = [c for c in cfg["cameras"] if c["url"] != url] + [cam]
    lib._save_cfg("cameras.json", cfg)
    with contextlib.closing(db()) as c:
        catalog.refresh(c)
        cid = c.execute("SELECT id FROM cameras WHERE url=?", (url,)).fetchone()
    return f"added {name} as {cid['id'] if cid else '?'}"


@mcp.tool()
def remove_camera(url_or_id: str) -> str:
    """Remove a custom camera added with add_camera."""
    cfg = lib._cfg("cameras.json")
    before = len(cfg["cameras"])
    cfg["cameras"] = [c for c in cfg["cameras"] if url_or_id not in (c["url"], c.get("id"))]
    lib._save_cfg("cameras.json", cfg)
    with contextlib.closing(db()) as c:
        c.execute("UPDATE cameras SET active=0 WHERE url=? OR id=?", (url_or_id, url_or_id))
        c.commit()
    return f"removed {before - len(cfg['cameras'])}"


# =============================== planning tools (same scripts as the CLI) ===============================

@mcp.tool(public=True)
def road_conditions(route: str = "", live: bool = False) -> str:
    """Official conditions: chain controls per checkpoint, Caltrans highway report (closures/holds/chains parsed), 511
    conditions/incidents, NWS alerts, lane closures. Answers instantly from the collector's last check when it is < 12 min
    old (watched routes refresh every 10 min); live=true forces a fresh fetch (20-50 s; admin connection only: the
    public connection always answers from the collector's latest check). route is required (key from list_routes,
    e.g. i80, i70co, i90wa); there is no default route."""
    import conditions
    key = _route_key(route)
    if is_public():
        live = False
    if not live:
        with contextlib.closing(ro_db()) as c:
            r = c.execute("SELECT ts, data FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
        fresh = r and r["data"] and time.time() - r["ts"] < 12 * 60
        if fresh or (is_public() and r and r["data"]):
            CACHE_HIT.set(True)
            age = round((time.time() - r["ts"]) / 60)
            with contextlib.closing(ro_db()) as c2:
                _stored(c2, "conditions", key, f"conditions snapshot {key}", r["ts"])
            note = "live=true for a fresh fetch" if not is_public() else (
                "refreshed every ~10 min" if fresh else "OLDER than usual: the collector may be behind; treat as possibly stale")
            return f"(collector check {age} min ago; {note})\n" + conditions.render(json.loads(r["data"]))
        if is_public():
            CACHE_HIT.set(False)
            return f"No collected conditions for {key} yet. {BRAND} checks configured routes every ~10 min; try again shortly."
    CACHE_HIT.set(False)
    return _run("conditions.py", "--route", key)


@mcp.tool()
def compare_routes(date: str, routes: str = "") -> str:
    """Compare routes for a date (YYYY-MM-DD): miles, hours, highest point, miles above 6000 ft, Supercharger gaps, forecast."""
    return _run("routes.py", "--date", date, *(["--routes", *routes.replace(",", " ").split()] if routes else []))


@mcp.tool()
def model_agreement(start: str, end: str, include_forecaster_discussion: bool = True) -> str:
    """GFS / ECMWF / ICON / GEM / JMA snow, gusts, lows at each pass for start..end (YYYY-MM-DD). One model alone = low confidence."""
    return _run("models.py", "--start", start, "--end", end, *([] if include_forecaster_discussion else ["--no-afd"]))


@mcp.tool(public=True)
def ev_charge_plan(straight_date: str = "", via: str = "", speed_mph: float = 75, charge_target_pct: float = 90,
                   reserve_pct: float = 20, start_pct: float | None = None, route: str = "", date: str = "",
                   vehicle: str = "model3_rwd") -> str:
    """Tesla Supercharger plan on any configured route (route key from list_routes, e.g. i80, i70co, i90wa; required, no default): which
    Superchargers to stop at, battery % on arrival, how far to charge, minutes charging per stop and in total, and
    drive + charge hours, adjusted for the forecast cold, climbing and speed. vehicle: model3_rwd (default) | model3_lr |
    modely_rwd | modely_lr | modely_performance | cybertruck_awd | models_lr | modelx_lr. reserve_pct = minimum % on
    arrival anywhere (cold-weather reserve). A gap the car cannot cover is NOT FEASIBLE."""
    vehicle = (vehicle or "model3_rwd").strip().lower()
    if vehicle not in EV_VEHICLES:
        return f"unknown vehicle {vehicle!r}; one of: {', '.join(EV_VEHICLES)}"
    args = ["--route", _route_key(route or via), "--speed", _num(speed_mph),
            "--target", _num(charge_target_pct), "--reserve", _num(reserve_pct), "--vehicle", vehicle]
    if date or straight_date:
        args += ["--date", date or straight_date]
    if start_pct is not None:
        args += ["--start", _num(start_pct)]
    return _run("ev.py", *args)


EV_VEHICLES = ("model3_rwd", "model3_lr", "modely_rwd", "modely_lr", "modely_performance", "cybertruck_awd", "models_lr", "modelx_lr")


def _num(x) -> str:
    """65.0 -> '65', 65.5 -> '65.5' (agents send JSON numbers; scripts get a clean string either way)."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return str(x)
    return str(int(f)) if f.is_integer() else f"{f:g}"


WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


@mcp.tool(public=True)
def find_superchargers(route: str = "", near: str = "", radius_mi: float = 50, max_off_route_mi: float = 1.5) -> str:
    """Tesla Superchargers along a route (with gaps between them) or near a place ('Vail, CO' or 'lat,lon').
    Give route (key from list_routes) or near; there is no default route."""
    if is_public():
        radius_mi, max_off_route_mi = min(radius_mi, 100), min(max_off_route_mi, 10)
    if near:
        out = _run("superchargers.py", "--near", near[:80], "--radius", radius_mi)
    else:
        out = _run("superchargers.py", "--route", _route_key(route), "--max-off", max_off_route_mi)
    return out + _report_lines(re.findall(r"\[(sc:\d+)\]", out), out)


def _report_lines(ids, text: str = "") -> str:
    """Active drivers' reports for the stations in an answer, as an appended section (empty when there are none)."""
    if not ids:
        return ""
    try:
        with contextlib.closing(ro_db()) as c:
            act = stations.active(c, set(ids))
    except sqlite3.Error:
        return ""
    if not act:
        return ""
    now = time.time()
    lines = [f"- {a['name']} [{sid}]: {stations.phrase(a, now)}" + (f" ({a['note']})" if a["note"] else "") +
             f" · {PUBLIC_URL}/s/{a['id']}" for sid, a in sorted(act.items(), key=lambda kv: -kv[1]["newest_ts"])]
    return ("\n\nDrivers' reports (unverified, they expire on their own; official data and the station itself win):\n"
            + "\n".join(lines))


@mcp.tool(public=True)
def find_gas_stations(route: str = "", near: str = "", radius_mi: float = 10, max_off_route_mi: float = 1.0,
                      open_now: bool = False) -> str:
    """Gas stations along a route (by route mile, with the gap to the next one) or near a place ('Truckee, CA' or
    'lat,lon'), with whether each is open now (from its posted hours, in local time; 'hours unknown' when none are
    published, never assumed open) and drivers' recent reports: closed, out of fuel, out of diesel. Give route (key
    from list_routes) or near. open_now=true leaves out stations known to be closed or reported closed or out of
    fuel. Each station has an id like osm:n123 for report_station. Data: OpenStreetMap."""
    if is_public():
        radius_mi, max_off_route_mi = min(radius_mi, 30), min(max_off_route_mi, 5)
    if near:
        raw = _run("fuel.py", "--near", near[:80], "--radius", radius_mi, timeout=180)
    else:
        raw = _run("fuel.py", "--route", _route_key(route), "--max-off", max_off_route_mi, timeout=300)
    try:
        d = json.loads(raw.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return raw
    if d.get("error"):
        return d["error"]
    sts, now = d["stations"], time.time()
    try:
        with contextlib.closing(ro_db()) as c:
            act = stations.active(c, {s["id"] for s in sts})
    except sqlite3.Error:
        act = {}
    bad = {"closed", "no_fuel"}
    if open_now:
        sts = [s for s in sts if s["open"] != "closed" and act.get(s["id"], {}).get("status") not in bad]

    def line(s):
        where = f'mi {s["mi"]:.0f}, {s["off_mi"]} mi off' if "mi" in s else f'{s["dist_mi"]} mi away'
        name = s["name"] + (f' ({s["brand"]})' if s["brand"] else "")
        bits = [s["open_detail"]] + (["diesel"] if s.get("diesel") else [])
        a = act.get(s["id"])
        rep = f' · {stations.phrase(a, now).upper() if a["status"] in bad else stations.phrase(a, now)}' if a else ""
        addr = f' · {s["address"]}' if s["address"] else ""
        return f'- {where}: {name} [{s["id"]}] · {", ".join(bits)}{rep}{addr}'

    known_open = sum(1 for s in sts if s["open"] == "open")
    head = (f'{d["name"]}: {len(sts)} gas stations within {d["max_off_mi"]:g} mi of the route'
            if route and not near else f'{len(sts)} gas stations within {d["radius_mi"]:g} mi of {d["near"]}')
    head += f"; {known_open} posted as open now" + (", the rest don't publish hours" if known_open < len(sts) else "") + "."
    if "gap_to_next" in (sts[0] if sts else {}):
        big = max(sts, key=lambda s: s["gap_to_next"])
        head += f' Longest gap: {big["gap_to_next"]:.0f} mi after mile {big["mi"]:.0f}.'
    reported = [s for s in sts if s["id"] in act and act[s["id"]]["status"] in bad]
    if reported:
        head += f" {len(reported)} reported closed or out of fuel by drivers."
    body = "\n".join(line(s) for s in sts[:60]) + (f"\n- … {len(sts) - 60} more" if len(sts) > 60 else "")
    return (f"{head}\n\n{body}\n\n{d['attribution']} Drivers' reports are unverified and expire on their own. "
            "Ask the driver before reporting; never guess a station's status.")


def _station_for(station_id: str) -> dict | None:
    kind = stations.kind_of(station_id)
    if kind == "ev":
        sid = int(station_id[3:])
        s = next((x for x in lib.superchargers() if x.get("id") == sid), None)
        if not s:
            return None
        a = s.get("address") or {}
        return {"id": station_id, "name": f"{s['name']} Supercharger", "lat": s["gps"]["latitude"],
                "lon": s["gps"]["longitude"], "address": ", ".join(x for x in (a.get("street"), a.get("city"), a.get("state")) if x)}
    if kind == "gas":
        try:
            return json.loads(_run("fuel.py", "--lookup", station_id, timeout=120).strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None
    return None


@mcp.tool(public=True, annotations=WRITE)
def report_station(station_id: str, status: str, note: str = "") -> str:
    """Share what the driver sees at a fuel or charging station, for other drivers: a temporary report that shows up
    in find_gas_stations / find_superchargers and has its own shareable link. Only report what the driver says they
    saw; never infer it. station_id: from find_gas_stations (osm:n123) or find_superchargers (sc:1234).
    status for gas stations: closed | no_fuel | no_diesel | open (open clears earlier problem reports).
    status for Superchargers: offline | partly_down | full | working (working clears earlier reports).
    note: optional, up to 200 chars (e.g. 'power out on the whole block'); no personal info.
    Reports expire on their own (full after 90 min, closed or out of fuel after 6 to 8 h, offline after 12 h)."""
    station = _station_for(station_id.strip())
    if not station:
        return (f"Couldn't find station {station_id!r}. Use an id from find_gas_stations (osm:n123) or "
                "find_superchargers (sc:1234).")
    anon = "admin" if CLIENT.get() in ("admin", "local") and not is_public() else (ANON.get() or "anon")
    try:
        with contextlib.closing(db()) as c:
            r = stations.submit(c, station, status.strip().lower(), note, anon)
    except stations.ReportError as e:
        return str(e)
    hours = max(1, round((r["expires"] - r["ts"]) / 3600)) if r["expires"] - r["ts"] >= 3600 else None
    life = f"{hours} hour{'s' if hours != 1 else ''}" if hours else f"{round((r['expires'] - r['ts']) / 60)} minutes"
    told = "You'd already reported that; it still stands." if r.get("duplicate") else "Thanks, other drivers will see it."
    return (f"{told} {station['name']} marked {stations.label(r['status'])} for the next {life}. "
            f"Share it: {PUBLIC_URL}/s/{r['id']}")


def _tz_args(tz: str, end_tz: str) -> list[str]:
    """timeline.py derives each route's start/end timezone from its coordinates; pass only explicit overrides."""
    return [*(["--tz", tz] if tz else []), *(["--end-tz", end_tz] if end_tz else [])]


@mcp.tool(public=True)
def drive_timeline(depart_local: str, route: str = "", tz: str = "", end_tz: str = "",
                   slow_factor: float = 1.1, stop_every_mi: float = 150, stop_min: float = 25) -> str:
    """What the road will be like WHEN you get there: for a departure 'YYYY-MM-DD HH:MM' (in tz), ETA at points every
    ~25 mi with the forecast for that hour (snow, prior 6 h snow, gusts, temp, visibility), elevation, darkness, and
    current chain controls. Hazard tags + score per point. Forecast reaches ~16 days out. route is required (key from
    list_routes); there is no default route. tz / end_tz default to the route's own start / end timezone (IANA name
    to override, e.g. America/Phoenix); each ETA is shown in the local time where that point is."""
    return _run("timeline.py", "--route", _route_key(route), "--depart", depart_local,
                *_tz_args(tz, end_tz), "--slow", slow_factor, "--stop-every-mi", stop_every_mi, "--stop-min", stop_min)


@mcp.tool(public=True)
def best_departure(window_start_local: str, window_end_local: str, route: str = "", arrive_by_local: str = "",
                   step_min: int = 60, tz: str = "", end_tz: str = "") -> str:
    """Rank every departure time in a window ('YYYY-MM-DD HH:MM', tz) by hazard score along the route (snow, ice,
    wind, visibility, darkness in the mountains, chain controls). arrive_by_local (end_tz) drops departures that
    arrive too late. Use it to pick the safest time to leave; compare routes by calling it per route. route is
    required (key from list_routes); there is no default route. tz / end_tz default to the route's start / end timezone."""
    if is_public():
        step_min = max(30, int(step_min))
    args = ["--route", _route_key(route), "--best", "--window-start", window_start_local,
            "--window-end", window_end_local, "--step-min", step_min, *_tz_args(tz, end_tz)]
    if arrive_by_local:
        args += ["--arrive-by", arrive_by_local]
    return _run("timeline.py", *args)


@mcp.tool()
def plan_two_day(day1_start_local: str, day1_end_local: str, day2_start_local: str, day2_end_local: str, route: str = "",
                 arrive_by_local: str = "", daylight_only: bool = True, max_day_hours: float = 11.0, step_min: int = 60,
                 tz: str = "", end_tz: str = "") -> str:
    """Plan a two-day drive with an overnight stop. Tries every day-1 departure in [day1_start, day1_end] (tz), every
    overnight town on the route (config/overnight.json; add more with add_overnight_town), and every day-2 departure in
    [day2_start, day2_end] (end_tz), needing 8 h rest and <= max_day_hours per leg. daylight_only drops plans that drive
    in darkness. Ranked by forecast hazard (snow, ice, wind, visibility, closures at ETA). Use when no single-day
    departure is safe or daylight-only. Call per route to compare routes. tz / end_tz default to the route's start /
    end timezone."""
    args = ["--route", _route_key(route), "--two-day", "--window-start", day1_start_local,
            "--window-end", day1_end_local, "--day2-start", day2_start_local, "--day2-end", day2_end_local, "--step-min", step_min,
            *_tz_args(tz, end_tz), "--max-day-hours", max_day_hours]
    if arrive_by_local:
        args += ["--arrive-by", arrive_by_local]
    if not daylight_only:
        args.append("--allow-dark")
    return _run("timeline.py", *args, timeout=900)


@mcp.tool()
def plan_route(route: str = "", origin: str = "", destination: str = "", via: str = "", overnight_stops: str = "",
               extra_overnight_candidates: str = "", midway_stops: str = "", start_date: str = "", depart_window: str = "07:00-11:00",
               days: int = 0, day_windows: str = "", arrive_by_local: str = "", daylight_only: bool = True,
               max_day_hours: float = 11.0, min_rest_hours: float = 8.0, step_min: int = 60, save_candidates: bool = False,
               top: int = 6, vehicle: str = "rwd_no_chains", max_days: int = 4, detail: str = "full", alternatives: str = "") -> str:
    """FLEXIBLE multi-day trip planner (any number of days, any stops). Ranks complete plans by forecast hazard at each
    point's ETA (snow, ice, freezing rain, wind, visibility, darkness in the mountains, chain controls, closures).
    - Path: a configured `route` key, OR `origin` + `destination` (place names like 'Elko, NV' or 'lat,lon') with
      optional `via` pass-through places ('Reno, NV; Susanville, CA') that force the road taken.
    - Nights: `overnight_stops` = fixed cities in order (sets the number of days), OR let it choose from saved towns +
      `extra_overnight_candidates` ('Battle Mountain, NV; Fernley, NV'; save_candidates=true keeps them).
    - `midway_stops` = non-overnight stops with dwell minutes ('Elko, NV:40; Reno, NV:30'), added into every ETA.
    - Timing: `start_date` + `depart_window` ('07:00-11:00', local to each day's start) for consecutive days, or
      `day_windows` per day ('2026-12-10 08:00-11:00; 2026-12-12 07:00-10:00') for rest days / custom dates.
      days=0 = auto (fewest days that fit max_day_hours, plus one more for comparison).
    - `arrive_by_local` ('YYYY-MM-DD HH:MM', destination time). daylight_only drops plans with any dark miles.
    - Overnight towns: saved towns plus every town with a Supercharger along the route are tried automatically.
    - `vehicle`: rwd_no_chains (default) | carries_chains | awd_snow_tires | awd_snow_tires_chains. Changes which hazards
      are vetoes (e.g. R-2 chain control is a NO-GO for an RWD car but CAUTION for AWD with snow tires). Closures, R-3,
      freezing rain and ice stay vetoes for everyone. Try several to see what a rental / chains would buy you.
    - `max_days` (1-10): longest plan considered (wait out a storm by adding days, or use day_windows with rest days).
    - `detail`: full (HRRR, NBM, UDOT road forecasts, WSSI-P, near-term radar, verdict) | fast (forecast only, for
      sketching many options quickly; verdicts stop at TENTATIVE).
    - `alternatives`: compare several paths in ONE call, separated by '|'. Each item is a via list ('Reno, NV;
      Susanville, CA'), or 'route:<key>' for a configured route (e.g. 'route:i80 | route:us50 | Ely, NV; Tonopah, NV').
      Uses origin/destination for via items; returns a ranked comparison (verdict, score, days, nights) and the full
      plan of the best one.
    Each plan gets a VERDICT (NO-GO / UNKNOWN / CAUTION / TENTATIVE / VERIFIED OPENING) and, for the best, +1/+2/+3 h
    delay sensitivity. Forecast-based; re-run the night before; official chain controls override the ranking."""
    import planner
    import timeline as tl
    if vehicle not in tl.VEHICLES:
        return f"cannot plan: vehicle must be one of {', '.join(tl.VEHICLES)}"
    hires = detail != "fast"
    args = dict(overnight=overnight_stops, candidates=extra_overnight_candidates, stops=midway_stops, start_date=start_date,
                window=depart_window, days=days, day_windows=day_windows, arrive_by_local=arrive_by_local, daylight_only=daylight_only,
                max_day_hours=max_day_hours, min_rest_h=min_rest_hours, step_min=max(15, step_min), max_days=max(1, min(max_days, 10)),
                top=max(1, min(top, 15)), save_candidates=save_candidates, hires=hires, vehicle=vehicle)
    if alternatives.strip():
        alts = [a.strip() for a in alternatives.split("|") if a.strip()][:5]
        rows, outs = [], []
        for a in alts:
            try:
                if a.startswith("route:"):
                    out = planner.run(route=a[6:].strip(), **args)
                else:
                    if not (origin and destination):
                        return "cannot plan: via alternatives need origin and destination"
                    out = planner.run(origin=origin, destination=destination, via=a, **args)
            except (ValueError, KeyError, SystemExit) as e:
                rows.append((9, 1e9, f"- {a}: cannot plan: {e}"))
                continue
            p = planner.best_plan(out)
            rank = {"VERIFIED OPENING": 0, "TENTATIVE": 1, "CAUTION": 2, "UNKNOWN": 3, "NO-GO": 4}
            if p is None:
                rows.append((8, 1e9, f'- {a}: {out["route"].meta["name"]} ({out["route"].miles:.0f} mi): no plan fits'))
                continue
            v = p.get("verdict") or {"verdict": "?"}
            rows.append((rank.get(v["verdict"], 5), p["score"], f'- {a}: {out["route"].meta["name"]} ({out["route"].miles:.0f} mi) -> **{v["verdict"]}**, '
                         f'score {p["score"]}, {len(p["legs"])} day(s)' + (f', nights {", ".join(p["nights"])}' if p["nights"] else "")
                         + (f'; vetoes: {"; ".join(v["veto"][:3])}' if v.get("veto") else "")))
            outs.append((rank.get(v["verdict"], 5), p["score"], out))
        rows.sort(key=lambda x: (x[0], x[1]))
        L = [f"# {len(alts)} alternatives compared (best first; vehicle {vehicle}, detail {detail})"] + [r[2] for r in rows]
        if outs:
            L += ["", "## Best alternative in full", planner.render(min(outs, key=lambda x: (x[0], x[1]))[2])]
        return "\n".join(L)
    try:
        out = planner.run(route, origin, destination, via, **args)
    except (ValueError, KeyError, SystemExit) as e:
        return f"cannot plan: {e}"
    return planner.render(out)


REFRESH_KINDS = {"conditions": "conditions", "weather": "weather", "hazards": "hazards", "roadwx": "roadwx"}


@mcp.tool()
def refresh_now(route: str = "", what: str = "conditions,weather,hazards,roadwx", zips: str = "", wait_s: int = 50) -> str:
    """Force fresh data NOW instead of waiting for the schedule (conditions every 10 min, road layers 10, hazards 30,
    trip weather 60 (models update hourly), ZIPs 60).
    Use before a go/no-go call. Weather refresh pulls the hourly forecast 7 days ahead for trip routes (ZIPs: hourly +
    10-day daily), so future-trip planning uses the newest model run; plan_route/best_departure fetch up to 16 days live. what: any of conditions, weather, hazards, roadwx (plows / UDOT road forecast / CHP) (comma list). zips: ZIPs to refresh, or 'all'
    tracked. Waits up to wait_s (max 85: the Cloudflare proxy drops requests after ~100 s) for the collector to finish, then reports how old each layer is; if a layer
    is still running, call again (it keeps going). A route can be forced at most once every 2 minutes."""
    key = _route_key(route)
    kinds = [k.strip() for k in what.split(",") if k.strip() in REFRESH_KINDS]
    now, notes = time.time(), []
    with contextlib.closing(db()) as c:
        if key not in lib.load_routes():
            return f"unknown route {key!r}; list_routes shows them"
        touch_demand("route", key)  # asking for a refresh is demand: the collector polls warm routes only
        last = float(store.kv_get(c, f"force_req:{key}", 0) or 0)
        if now - last < 120:
            notes.append(f"already refreshed {round(now - last)} s ago - not re-fetching (rate limit 2 min); reporting freshness")
        else:
            store.kv_set(c, f"force_req:{key}", now)
            for k in kinds:
                store.kv_set(c, f"force:{k}:{key}", now)
                store.kv_set(c, f"kick:{REFRESH_KINDS[k]}", now)
        zl = []
        if zips:
            zl = [r["zip"] for r in c.execute("SELECT zip FROM places")] if zips.strip() == "all" else re.findall(r"\d{5}", zips)
            for z in zl:
                store.kv_set(c, f"force:places:{z}", now)
            if zl:
                store.kv_set(c, "kick:places", now)
        store.kv_set(c, "kick:any", now)
    pending = [(k, key) for k in kinds] + [("places", z) for z in zl]
    t_end = now + max(5, min(wait_s, 85))
    while pending and time.time() < t_end:
        time.sleep(3)
        with contextlib.closing(ro_db()) as c:
            pending = [(k, x) for k, x in pending if float(store.kv_get(c, f"forced_done:{k}:{x}", 0) or 0) < float(store.kv_get(c, f"force:{k}:{x}", 0) or 0)]
    with contextlib.closing(ro_db()) as c:
        ages = {}
        r = c.execute("SELECT MAX(ts) t FROM conditions WHERE route=?", (key,)).fetchone()["t"]
        ages["conditions"] = r
        ages["weather"] = c.execute("SELECT MAX(ts) t FROM weather WHERE route=?", (key,)).fetchone()["t"]
        horizon = None
        if ages["weather"]:
            wr = c.execute("SELECT data FROM weather WHERE route=? AND ts=? LIMIT 1", (key, ages["weather"])).fetchone()
            try:
                horizon = (json.loads(wr["data"]).get("time") or [None])[-1]
            except Exception:  # noqa: BLE001
                horizon = None
        ages["hazards"] = float(store.kv_get(c, f"hazts:{key}", 0) or 0) or None
        ages["roadwx"] = float(store.kv_get(c, f"rwxts:{key}", 0) or 0) or None
        zages = {z: (c.execute("SELECT ts FROM place_forecasts WHERE zip=?", (z,)).fetchone() or {"ts": None})["ts"] for z in zl}
    with contextlib.closing(ro_db()) as c:
        for kind, label in (("conditions", "conditions snapshot"), ("weather", "route weather forecast"), ("hazards", "hazard layers"),
                            ("roadwx", "plows / UDOT road forecast / CHP incidents")):
            if ages.get(kind):
                _stored(c, kind, key, f"{label} {key}", ages[kind])
        for z, t in zages.items():
            if t:
                _stored(c, "places", "all", f"ZIP forecast {z}", t)
    fmt = lambda t: "never" if not t else f"{round((time.time() - t) / 60, 1)} min old"  # noqa: E731
    lines = [f"refresh {key}: " + ("DONE" if not pending else f"still running: {', '.join(k + ':' + x for k, x in pending)} - call refresh_now again shortly")]
    lines += [f"  conditions: {fmt(ages['conditions'])}",
              f"  weather: {fmt(ages['weather'])}" + (f", hourly forecast through {horizon[:13]}:00 UTC" if horizon else ""),
              f"  hazards (WSSI days 1-3, avalanche, road sensors): {fmt(ages['hazards'])}",
              f"  road layers (plows, UDOT 3-h road forecast, CHP incidents): {fmt(ages['roadwx'])}"
              + ("" if ages["roadwx"] else " (collected for trip routes only; use road_weather for a live read)")]
    lines += [f"  zip {z}: {fmt(t)}" for z, t in zages.items()]
    return "\n".join(lines + [f"note: {n}" for n in notes])


@mcp.tool()
def road_hazards(route: str = "", only: str = "") -> str:
    """Free official hazard layers along a route, all keyless:
    - WSSI: NOAA Winter Storm Severity Index (impact-based: Limited/Minor/Moderate/Major/Extreme) for days 1-3, by route mile.
    - avalanche: avalanche-center danger where the route crosses a forecast zone (High/Extreme often = highway avalanche control/holds).
    - sensors: roadside weather stations measured NOW (UDOT, NDOT 511, Caltrans RWIS): air/surface temp, surface status
      (ice/snow/wet), precipitation, gusts; stations silent > 3 h are dropped.
    only: '' (all) | wssi | avalanche | sensors. WSSI also feeds plan_route scoring; the collector alerts on changes for trip routes.
    COMPATIBILITY for clients whose tool list predates newer tools (refresh the connector to see them directly):
    only=road_weather (UDOT road forecasts, plows, CHP, Caltrans signs, HRRR/NBM) | pavement (pavement_history, 24 h) |
    refresh (refresh_now) | changelog (recent changes)."""
    key = _route_key(route)
    if only == "road_weather":
        return road_weather(key)
    if only == "pavement":
        return pavement_history(key)
    if only == "refresh":
        return refresh_now(key)
    if only == "changelog":
        return changelog(since="2")
    ck = f"hz:{key}:{only}"
    with contextlib.closing(db()) as c:
        hit = store.kv_get(c, ck)
        if hit and time.time() - hit["ts"] < 600:
            lib.prov_stored(f"hazard report {key} (cached)", hit["ts"], upstream=hit.get("prov"))
            return f'(cached {round((time.time() - hit["ts"]) / 60)} min ago)\n' + hit["text"]
    out = _run("hazards.py", key, *(["--only", only] if only else []), timeout=420)
    if "UNAVAILABLE" not in out and "[exit" not in out:
        with contextlib.closing(db()) as c:
            store.kv_set(c, ck, {"ts": time.time(), "text": out, "prov": lib.prov_summary(lib.PROV.get() or [])})
    return out


@mcp.tool()
def road_weather(route: str = "", only: str = "", depart_local: str = "") -> str:
    """Road-specific official + high-resolution layers along a route (all keyless):
    - forecast: UDOT Forecasted Road Weather Conditions: road-surface forecast per segment in 3-hour windows for the
      next ~24 h (Wet / Slushy / Areas of road snow-ice / Snow covered). 'Unknown' = beyond UDOT's issuance: NOT clear.
    - plows: snowplow GPS breadcrumbs on the route (UDOT + NDOT, last ~30 min live; history kept by the collector).
      Supporting evidence only: a recent plow pass is not proof of bare pavement.
    - chp: CHP CAD live incidents near CA routes (closures, spinouts, chain control) with lat/lon and dispatcher log;
      ramp/connector closures are labelled as such (not a mainline closure).
    - models: NOAA HRRR (3 km, ~48 h) + National Blend of Models probabilities (P(snow), P(freezing rain), P(ice
      pellets)), sampled every 10 mi and every 3 mi above 5000 ft. With depart_local ('YYYY-MM-DD HH:MM' at the route
      start) it evaluates each point at YOUR ETA.
    - signs: Caltrans changeable message signs on the route (what drivers are being told right now).
    The forecast part also carries the UDOT Road Weather Alert (forecaster narrative + affected routes).
    only: '' (all) | forecast | plows | chp | signs | models."""
    key = _route_key(route)
    stored_chp = _stored_chp(key) if only in ("", "chp") else None
    jobs = [("roadwx.py", [key, "--only", o]) for o in ("forecast", "plows", "chp", "signs")
            if only in ("", o) and not (o == "chp" and stored_chp is not None)]
    if only in ("", "models"):
        jobs.append(("shortrange.py", [key, *(["--depart", depart_local] if depart_local else [])]))
    parts = _run_budget(jobs)
    if stored_chp is not None:
        parts.append(stored_chp)
    return "\n\n".join(parts)


CHP_STORED_MAX_AGE_S = 20 * 60


def _stored_chp(key: str) -> str | None:
    """CHP incidents from the collector's last poll (every 10 min for tracked CA routes) instead of ~2 min of CAD
    postbacks per call. None when there is no fresh poll for this route (the caller then fetches live)."""
    import roadwx
    with contextlib.closing(db()) as c:
        p = store.kv_get(c, f"chpts:{key}") or {}
        if not p.get("ts") or time.time() - p["ts"] > CHP_STORED_MAX_AGE_S:
            return None
        rows = c.execute("SELECT * FROM chp_incidents WHERE route=? AND last_seen>=? ORDER BY mi", (key, p["ts"])).fetchall()
    inc = [{**dict(r), "log": json.loads(r["log"] or "[]")} for r in rows]
    inc += [{"center": e.split(":")[0], "error": e.split(": ", 1)[-1]} for e in p.get("errors", [])]
    return "\n".join(roadwx.render_chp(inc, f"collector poll {lib._iso(p['ts'])}, {round((time.time() - p['ts']) / 60)} min ago")).strip()


@mcp.tool()
def pavement_history(route: str = "", hours: float = 24, from_mi: float = 0, to_mi: float = 0) -> str:
    """What the pavement has been doing (stored by the collector, never deleted): roadside-sensor surface status and
    temperatures over time, snowplow passes, and UDOT road-forecast issuances, per route mile. Use it to answer
    'when did it get wet / freeze, when did plows last pass, did precip continue after?'. to_mi=0 means the whole route."""
    key = _route_key(route)
    since = time.time() - hours * 3600
    hi = to_mi or 1e9
    L = [f"# Pavement history: {key}, last {hours:g} h, mi {from_mi:g}-{'end' if not to_mi else f'{to_mi:g}'}"]
    with contextlib.closing(db()) as c:
        L += _pavement_coverage(c, key, since, from_mi, to_mi or 1e9)
        rows = c.execute("SELECT * FROM sensor_history WHERE route=? AND ts>=? AND mi BETWEEN ? AND ? ORDER BY station, ts",
                         (key, since, from_mi, hi)).fetchall()
        L.append(f"\n## Road sensors ({len(rows)} readings)")
        by = {}
        for r in rows:
            by.setdefault((r["mi"], r["station"]), []).append(r)
        for (mi, st), rs in sorted(by.items()):
            ch, last = [], None
            for r in rs:
                sig = (r["status"] or "", r["precip"] or "", None if r["surface_f"] is None else r["surface_f"] <= 32)
                if sig != last:
                    ch.append(f'{time.strftime("%m-%d %H:%MZ", time.gmtime(r["ts"]))} {r["status"] or "?"}'
                              + (f' sfc {r["surface_f"]:.0f}F' if r["surface_f"] is not None else "") + (f' precip {r["precip"]}' if r["precip"] else ""))
                    last = sig
            cur = rs[-1]
            L.append(f'- mi {mi:.0f} {st}: now {cur["status"] or "?"}' + (f', sfc {cur["surface_f"]:.0f}F' if cur["surface_f"] is not None else "")
                     + (f', air {cur["air_f"]:.0f}F' if cur["air_f"] is not None else "") + f'; changes: {" -> ".join(ch[-6:])}')
        if not rows:
            L.append("- none stored for this window (sensor history started 2026-12-04; only trip routes are recorded)")
        import synoptic
        L.append("- Synoptic/MesoWest series: " + ("included (src Synoptic)" if synoptic.token() else
                                                  "OFF (no SYNOPTIC_TOKEN): only DOT 511 / Caltrans sensors are recorded"))
        pl = c.execute("SELECT * FROM plow_passes WHERE route=? AND ts>=? AND mi BETWEEN ? AND ? ORDER BY ts", (key, since, from_mi, hi)).fetchall()
        L.append(f"\n## Plow passes ({len(pl)} breadcrumbs; supporting evidence, not proof of bare pavement)")
        blk = {}
        for p in pl:
            b = int(p["mi"] // 10) * 10
            blk.setdefault(b, []).append(p)
        for b, ps in sorted(blk.items()):
            veh = {}
            for p in ps:
                veh.setdefault(p["vehicle"], []).append(p["ts"])
            passes = sorted(max(v) for v in veh.values())
            L.append(f'- mi {b}-{b + 10}: {len(veh)} vehicle(s), last {round((time.time() - passes[-1]) / 60)} min ago; '
                     + ", ".join(time.strftime("%H:%MZ", time.gmtime(t)) for t in passes[-6:]))
        if not pl:
            L.append("- no plow breadcrumbs stored on this stretch in the window")
        fc = c.execute("SELECT issued, start, end_, from_mi, to_mi, roadway, forecast, rank FROM road_forecasts WHERE route=? AND fetched>=? "
                       "AND to_mi>=? AND from_mi<=? AND (rank IS NULL OR rank>=2) ORDER BY issued DESC, start LIMIT 40", (key, since, from_mi, hi)).fetchall()
        L.append("\n## UDOT road forecasts issued in the window (slush/snow/ice/unknown only)")
        for f in fc:
            L.append(f'- issued {f["issued"]}: {f["start"]}..{f["end_"]} mi {f["from_mi"]}-{f["to_mi"]} {f["roadway"]}: {f["forecast"]}')
        if not fc:
            L.append("- none (all stored issuances were Wet or better, or the route is outside Utah)")
        lib.prov_stored(f"pavement history {key}", time.time(), oldest=rows[0]["ts"] if rows else None)
    return "\n".join(L)


def _pavement_coverage(c, key, since, lo, hi) -> list[str]:
    """Readiness of each pavement layer for this route: polled at all, last good poll, recent errors, history span,
    station count. 'No rows' must never read as 'clear' or 'treated'."""
    routes = lib.load_routes()
    meta = routes.get(key, {})
    states = set(meta.get("states", []))
    L = ["", "## Coverage and data readiness (read this first: missing data is UNKNOWN, never clear or treated)"]
    tracked = c.execute("SELECT 1 FROM watches WHERE kind='route' AND target=? LIMIT 1", (key,)).fetchone() is not None
    if not tracked:
        L.append(f"- {key} is NOT tracked by the collector (no route watch): no history is being recorded; use road_weather for a live read")
    rwx = float(store.kv_get(c, f"rwxts:{key}", 0) or 0)
    hz = float(store.kv_get(c, f"hazts:{key}", 0) or 0)
    fmt = lambda t: "never" if not t else f"{lib._iso(t)} ({round((time.time() - t) / 60)} min ago)"  # noqa: E731
    L.append(f"- last road-layer poll (plows / UDOT forecast / CHP): {fmt(rwx)}; last sensor poll: {fmt(hz)}")
    errs = c.execute("SELECT source, COUNT(*) n, MAX(msg) m FROM events WHERE ts>=? AND source IN ('roadwx','hazards') AND level IN ('warn','error') "
                     "AND msg LIKE ? GROUP BY source", (time.time() - 6 * 3600, f"{key}%")).fetchall()
    for e in errs:
        L.append(f"- {e['n']} {e['source']} feed problem(s) in the last 6 h, latest: {e['m'][:140]}")
    for tbl, label, extra in (("sensor_history", "road-sensor readings", "COUNT(DISTINCT station)"),
                              ("plow_passes", "plow breadcrumbs", "COUNT(DISTINCT vehicle)")):
        r = c.execute(f"SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b, {extra} k FROM {tbl} WHERE route=? AND mi BETWEEN ? AND ?", (key, lo, hi)).fetchone()
        span = f"history {lib._iso(r['a'])} .. {lib._iso(r['b'])}" if r["n"] else "no history yet"
        L.append(f"- {label}: {r['n']} total ({r['k']} {'stations' if tbl == 'sensor_history' else 'vehicles'}), {span}")
    if not states & {"UT", "NV"}:
        L.append("- plows: no public plow GPS feed for this route's states (UDOT/NDOT only): plow activity UNKNOWN")
    else:
        L.append("- plows: 0 breadcrumbs means no plow GPS point within 0.35 mi of the route during the ~30 min each poll sees; "
                 "it does NOT mean the road was untreated, and a pass does NOT mean bare pavement")
    sh = store.kv_get(c, f"sensorhealth:{key}") or {}
    for name in sh.get("down", []):
        L.append(f"- {name} (as of {lib._iso(sh.get('ts'))}): pavement state there is UNKNOWN")
    L.append("- sensor 'status ?' = the station reports no surface status (air/precip only), not 'dry'")
    return L


TRIP_KEYS = {"route": "route", "origin": "origin", "destination": "destination", "via": "via", "overnight_stops": "overnight",
             "extra_overnight_candidates": "candidates", "midway_stops": "stops", "start_date": "start_date", "depart_window": "window",
             "days": "days", "day_windows": "day_windows", "arrive_by_local": "arrive_by_local", "daylight_only": "daylight_only",
             "max_day_hours": "max_day_hours", "min_rest_hours": "min_rest_h"}


@mcp.tool()
def save_trip(name: str, route: str = "", origin: str = "", destination: str = "", via: str = "", overnight_stops: str = "",
              extra_overnight_candidates: str = "", midway_stops: str = "", start_date: str = "", depart_window: str = "07:00-11:00",
              days: int = 0, day_windows: str = "", arrive_by_local: str = "", daylight_only: bool = True,
              max_day_hours: float = 11.0, min_rest_hours: float = 8.0) -> str:
    """Save a trip (same options as plan_route) so the server RE-PLANS it every 3 h and puts an alert in get_alerts when the
    best plan changes (different departure, overnight town, notably higher risk, or NO plan fits anymore). Its route also
    gets hazard alerts (WSSI, avalanche, road sensors). Re-saving a name replaces it. Stops automatically once the date passes."""
    import planner
    if not re.match(r"^[\w .-]{1,40}$", name or ""):
        return "name: 1-40 letters, digits, space, . _ -"
    loc = locals()
    params = {v: loc[k] for k, v in TRIP_KEYS.items() if loc[k] not in ("", None)}
    params["step_min"] = 60
    params["top"] = 3
    try:
        out = planner.run(**params)
    except (ValueError, KeyError, SystemExit) as e:
        return f"cannot plan: {e}"
    if not params.get("route"):
        params["route_label"] = out["route"].meta.get("name")
    sig, summ, text = planner.signature(out), planner.summary(out), planner.render(out)
    with contextlib.closing(db()) as c:
        c.execute("INSERT OR REPLACE INTO trips (name, params, created, last_run, last_sig, last_summary, last_text, active) VALUES (?,?,?,?,?,?,?,1)",
                  (name, json.dumps({k: v for k, v in params.items() if k != "route_label"}), time.time(), time.time(), sig, summ, text))
        c.commit()
    return f"saved trip '{name}' - re-planned every 3 h; changes arrive in get_alerts (kind 'plan').\nBest now: {summ}\n\n{text}"


@mcp.tool()
def list_trips() -> str:
    """Saved trips with their current best plan and when it was last re-planned."""
    with contextlib.closing(ro_db()) as c:
        rs = c.execute("SELECT * FROM trips ORDER BY active DESC, created DESC").fetchall()
    if not rs:
        return "no saved trips (save_trip to add one)"
    return "\n".join(f'{"" if r["active"] else "[inactive] "}{r["name"]}: {r["last_summary"]} (re-planned {round((time.time() - (r["last_run"] or 0)) / 60)} min ago)'
                     f'\n   {json.dumps(json.loads(r["params"]))}' for r in rs)


@mcp.tool()
def trip_status(name: str, refresh: bool = False) -> str:
    """Full ranked plans for a saved trip (from the last re-plan, or re-run now with refresh=true)."""
    import planner
    with contextlib.closing(db()) as c:
        r = c.execute("SELECT * FROM trips WHERE name=?", (name,)).fetchone()
        if not r:
            return f"no trip {name!r}; list_trips shows saved ones"
        if not refresh:
            _stored(c, "trip", name, f"saved trip plan {name}", r["last_run"])
            return f'{r["name"]} (re-planned {round((time.time() - (r["last_run"] or 0)) / 60)} min ago)\n\n{r["last_text"]}'
        out = planner.run(**json.loads(r["params"]))
        sig, summ, text = planner.signature(out), planner.summary(out), planner.render(out)
        c.execute("UPDATE trips SET last_run=?, last_sig=?, last_summary=?, last_text=? WHERE name=?", (time.time(), sig, summ, text, name))
        c.commit()
    return f"{name} (just re-planned)\n\n{text}"


@mcp.tool()
def delete_trip(name: str) -> str:
    """Stop re-planning a saved trip and remove it."""
    with contextlib.closing(db()) as c:
        n = c.execute("DELETE FROM trips WHERE name=?", (name,)).rowcount
        c.commit()
    return f"deleted {name}" if n else f"no trip {name!r}"


@mcp.tool()
def add_overnight_town(name: str, lon: float, lat: float) -> str:
    """Add (or move) an overnight-stop candidate town used by plan_two_day."""
    cfg = lib._cfg("overnight.json")
    cfg["towns"] = [t for t in cfg.get("towns", []) if t["name"] != name] + [{"name": name, "lonlat": [lon, lat]}]
    lib._save_cfg("overnight.json", cfg)
    return f"saved {name}; {len(cfg['towns'])} towns"


@mcp.tool()
def remove_overnight_town(name: str) -> str:
    """Remove an overnight-stop candidate town (see add_overnight_town; plan_two_day uses this list)."""
    cfg = lib._cfg("overnight.json")
    before = len(cfg.get("towns", []))
    cfg["towns"] = [t for t in cfg.get("towns", []) if t["name"].lower() != name.lower()]
    lib._save_cfg("overnight.json", cfg)
    return f"removed {before - len(cfg['towns'])}; {len(cfg['towns'])} towns left"


@mcp.tool()
def track_zips(zips: str, note: str = "") -> str:
    """Track ZIP codes you might drive through (comma/space separated). Each gets an hourly forecast (48 h), a daily
    forecast (10 days) and the official NWS forecast + active advisories, refreshed every hour by the collector.
    Material changes (snow appearing or growing, new ice risk, strong wind, new/extended/ended NWS watches, warnings
    and advisories) are queued in get_alerts. Use route_zips to find the ZIPs along a route."""
    import places
    done, bad = [], []
    with contextlib.closing(db()) as c:
        for z in re.findall(r"\d{5}", zips):
            try:
                p = places.zip_info(z)
            except Exception as e:  # noqa: BLE001
                bad.append(f"{z} ({type(e).__name__})")
                continue
            c.execute("INSERT OR REPLACE INTO places VALUES (?,?,?,?,?,?)", (p["zip"], p["label"], p["lat"], p["lon"], note, time.time()))
            done.append(f'{p["zip"]} {p["label"]}')
        c.commit()
    return (f"tracking {len(done)}: " + "; ".join(done) if done else "nothing tracked") + (f" | not found: {', '.join(bad)}" if bad else "") + \
        "\nFirst forecasts arrive within ~5 min (zip_forecast fetches live meanwhile)."


@mcp.tool()
def list_tracked_zips() -> str:
    """Tracked ZIP codes with when their forecast was last refreshed and how many NWS advisories are active there."""
    with contextlib.closing(ro_db()) as c:
        rs = c.execute("SELECT p.zip, p.label, p.note, f.ts, f.source, f.alerts FROM places p LEFT JOIN place_forecasts f ON f.zip=p.zip "
                       "ORDER BY p.created").fetchall()
    if not rs:
        return "no tracked ZIPs (track_zips / route_zips track=true)"
    return "\n".join(f'{r["zip"]} {r["label"]}: ' + (f'updated {(time.time() - r["ts"]) / 60:.0f} min ago ({r["source"]}), '
                                                       f'{len(json.loads(r["alerts"] or "[]"))} advisories' if r["ts"] else "first forecast pending")
                      + (f' - {r["note"]}' if r["note"] else "") for r in rs)


@mcp.tool()
def untrack_zips(zips: str) -> str:
    """Stop tracking ZIP codes."""
    zs = re.findall(r"\d{5}", zips)
    with contextlib.closing(db()) as c:
        n = sum(c.execute("DELETE FROM places WHERE zip=?", (z,)).rowcount for z in zs)
        for z in zs:
            c.execute("DELETE FROM place_forecasts WHERE zip=?", (z,))
        c.commit()
    return f"removed {n}"


@mcp.tool()
def zip_forecast(zips: str = "", hours: int = 24, days: int = 10, include_nws_text: bool = True) -> str:
    """Hourly (next `hours`, <=48) + daily (next `days`, <=10) forecast per ZIP, with snow/ice/wind/visibility flags,
    the official NWS forecast text and active NWS advisories. zips empty = every tracked ZIP. Tracked ZIPs use the
    collector's hourly-refreshed copy; others are fetched live. Falls back to the NWS forecast if Open-Meteo is down."""
    import places
    hours, days = max(0, min(hours, 48)), max(1, min(days, 10))
    with contextlib.closing(ro_db()) as c:
        tracked = {r["zip"]: dict(r) for r in c.execute("SELECT p.*, f.ts, f.tz, f.elev_ft, f.hourly, f.daily, f.nws, f.alerts, f.source "
                                                       "FROM places p LEFT JOIN place_forecasts f ON f.zip=p.zip")}
    want = re.findall(r"\d{5}", zips) or list(tracked)
    if not want:
        return "no ZIPs given and none tracked: pass zips='96161 89501' or call track_zips / route_zips"
    out, live = [], []
    for z in want:
        t = tracked.get(z)
        if t and t.get("ts") and time.time() - t["ts"] < 3 * 3600 and t["source"] == "open-meteo":
            f = {"zip": z, "label": t["label"], "lat": t["lat"], "lon": t["lon"], "tz": t["tz"], "elev_ft": t["elev_ft"] or 0,
                 "hourly": json.loads(t["hourly"]), "daily": {}}
            body = places.render({**f, "daily": {}}, hours, 0, None).split("\n")
            dl = json.loads(t["daily"])[:days]
            with contextlib.closing(ro_db()) as c2:
                _stored(c2, "places", "all", f"ZIP forecast {z} ({t['source']})", t["ts"])
            lines = [body[0], f'(updated {time.strftime("%H:%M", time.localtime(t["ts"]))}) Daily:']
            lines += [f'  {r["date"]}: {r["wx"]:<18} {r["lo"]:.0f}-{r["hi"]:.0f}F precip {r["pop"]}% snow {r["snow"]:.1f}" '
                      f'rain {r["rain"]:.2f}" gust {r["gust"]:.0f} mph {places.flags_daily(r)}' for r in dl]
            lines += body[2:]
            al = json.loads(t["alerts"] or "[]")
            nws = json.loads(t["nws"] or "[]") if include_nws_text else []
            out.append("\n".join(lines + _adv_lines(al) + ([f'NWS: {p["name"]}: {p["text"]}' for p in nws[:4]])))
        else:
            live.append(z)
    if live:
        infos = []
        for z in live:
            try:
                infos.append(places.zip_info(z))
            except Exception as e:  # noqa: BLE001
                out.append(f"## {z}: not found ({type(e).__name__})")
        try:
            for f in places.fetch(infos, days):
                al = places.alerts(f["lat"], f["lon"])
                out.append(places.render(f, hours, days, places.nws_text(f["lat"], f["lon"]) if include_nws_text else None)
                           + "\n" + "\n".join(_adv_lines(al)))
        except Exception as e:  # noqa: BLE001
            out += [places.render_fallback(p, hours, e) for p in infos]
    return "\n\n".join(out)


def _adv_lines(al):
    if not al:
        return ["NWS advisories: none active"]
    return ["NWS ADVISORIES:"] + [f'  !! {a["event"]} until {a.get("ends")}: {(a.get("what") or a.get("headline"))[:220]}' for a in al]


@mcp.tool()
def route_zips(route: str = "", every_mi: float = 25, track: bool = False) -> str:
    """ZIP codes along a route (OpenStreetMap reverse geocoding every `every_mi`, cached 30 days; first call for a
    route can take ~1 s per point). track=true also tracks them (hourly/daily forecasts + advisory alerts)."""
    import places
    zs = places.route_zips(_route_key(route), max(10.0, every_mi))
    txt = "\n".join(f'mi {z["mi"]:>4}  {z["zip"]}  {z["label"]}' for z in zs) or "no ZIPs found"
    if track and zs:
        txt += "\n" + track_zips(" ".join(z["zip"] for z in zs), note=f"along {route}")
    return txt


@mcp.tool(public=True)
def weather_advisories(route: str = "", zips: str = "") -> str:
    """Active NWS watches / warnings / advisories (winter storm, blizzard, wind, ice, fog, avalanche...) along a route
    (from the latest collector check) and/or at ZIP codes (live), with what they say. Changes to these are also queued
    in get_alerts automatically for watched routes and tracked ZIPs. (The public connection answers for routes only.)
    Give a route (key from list_routes) and/or zips; with neither it says how to ask."""
    import places
    out = []
    if is_public():
        if zips:
            out.append("(ZIP lookups are not available on the public connection; showing route advisories)")
        zips = ""
    if not route and not zips:
        return lib.ASK_ROUTE  # no default route (or default set of routes): the caller names one
    if route:
        keys = [_route_key(route)]
        with contextlib.closing(ro_db()) as c:
            for k in keys:
                r = c.execute("SELECT ts, data FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (k,)).fetchone()
                if not r:
                    out.append(f"{k}: not checked yet (no watch?)")
                    continue
                al = json.loads(r["data"]).get("nws_alerts", [])
                _stored(c, "conditions", k, f"conditions snapshot {k} (NWS alerts)", r["ts"])
                age = (time.time() - r["ts"]) / 60
                out.append(f"## {k} (checked {age:.0f} min ago)" + ("" if al else ": no active NWS alerts"))
                out += [f'  [{places.adv_severity(a["event"])}] {a["event"]} mi {a["from_mi"]}-{a["to_mi"]} until {a["ends"]}: {a.get("what", "")[:240]}'
                        for a in al]
    for z in re.findall(r"\d{5}", zips):
        try:
            p = places.zip_info(z)
            al = places.alerts(p["lat"], p["lon"])
            out.append(f'## {z} {p["label"]}' + ("" if al else ": no active NWS alerts"))
            out += [f'  [{places.adv_severity(a["event"])}] {a["event"]} until {a["ends"]}: {a["what"][:240]}'
                    + (f' | DO: {a["instruction"][:160]}' if a["instruction"] else "") for a in al]
        except Exception as e:  # noqa: BLE001
            out.append(f"## {z}: advisories UNKNOWN ({type(e).__name__})")
    return "\n".join(out)


@mcp.tool()
def live_radar(route: str = "", from_mi: float = -1, to_mi: float = -1, near: str = "", radius_mi: float = 40,
               loop_minutes: int = 0, site: str = "", width: int = 1400) -> list:
    """LIVE high-resolution radar (NOAA MRMS, ~1 km, updated every ~2 min) for a route segment or around a place, with
    PRECIPITATION TYPE (snow / rain / near-freezing rain / hail) and which route miles have it right now.
    Give a route or a place (no default route). Examples: route=i80 from_mi=500 to_mi=620 (Donner) | route=i70co |
    near="Snoqualmie Pass, WA" radius_mi=30 | loop_minutes=60 for an
    animated loop link | site=KRGX adds a single-radar 250 m super-resolution panel (auto for segments <= 200 mi).
    Radar shows precipitation aloft, not the road: official chain controls and cameras override it, and no echo is
    not proof of a dry road in the mountains."""
    import liveradar
    if not route and not near:
        return [lib.ASK_ROUTE]
    out = os.path.join(store.FRAMES, "radar", time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}-{threading.get_ident() % 10000}")
    try:
        sm = liveradar.build(route or None, None if from_mi < 0 else from_mi, None if to_mi < 0 else to_mi, near or None,
                             radius_mi, width, max(0, min(loop_minutes, 120)), site or None, out)
    except Exception as e:  # noqa: BLE001
        return [f"Radar UNAVAILABLE right now ({type(e).__name__}: {str(e)[:200]}). Treat precipitation as UNKNOWN, not clear; "
                "use road_conditions, camera_snapshot and drive_timeline instead."]
    rel = lambda p: os.path.relpath(p, store.FRAMES) if p else None  # noqa: E731
    links = f'\nFull-resolution PNG: {frame_url(rel(sm["png"]))}' + (f'\nAnimated loop: {frame_url(rel(sm["gif"]))}' if sm["gif"] else "")
    return [liveradar.describe(sm) + links, Image(path=sm["jpg"])]


@mcp.tool()
def weather_radar(routes: str = "") -> list:
    """Current radar mosaic with the routes drawn on it (image)."""
    out = _run("radar.py", *(["--routes", *routes.split()] if routes else []), "--no-loops")
    p = out.strip().splitlines()[-1]
    png = os.path.join(p, "composite_routes.png") if os.path.isdir(p) else None
    return [out] + ([Image(path=png)] if png and os.path.exists(png) else [])


# =============================== machine health ===============================

def _health(c) -> dict:
    m = c.execute("SELECT * FROM machine ORDER BY ts DESC LIMIT 1").fetchone()
    old = c.execute("SELECT * FROM machine WHERE ts < ? ORDER BY ts DESC LIMIT 1", (time.time() - 6 * 3600,)).fetchone()
    hb = store.kv_get(c, "heartbeat", 0)
    jobs = {}
    for r in c.execute("SELECT * FROM kv WHERE k LIKE 'job:%'"):
        v = json.loads(r["v"])
        if isinstance(v, dict) and "ts" in v:  # skip job:<name>:idle markers
            jobs[r["k"][4:]] = v
    errs = store.rows(c.execute("SELECT datetime(ts,'unixepoch') t, source, msg FROM events WHERE level IN ('error','warn') ORDER BY ts DESC LIMIT 15"))
    h = {"upstream_requests_last_hour": store.kv_get(c, "http_last_hour", {}), "collector_heartbeat": ago(hb), "collector_alive": time.time() - hb < 180, "latest": dict(m) if m else None,
         "jobs": {k: {"last_ok": ago(v["ts"]), "result": v["result"]} for k, v in jobs.items()}, "recent_errors_warnings": errs}
    if m and old and m["disk_free_gb"] < old["disk_free_gb"]:
        rate = (old["disk_free_gb"] - m["disk_free_gb"]) / ((m["ts"] - old["ts"]) / 86400)
        h["disk_days_until_full"] = round(m["disk_free_gb"] / rate, 1) if rate > 0 else None
    problems = []
    if not h["collector_alive"]:
        problems.append("collector heartbeat stale")
    if m and m["disk_used_pct"] > 80:
        problems.append(f'disk {m["disk_used_pct"]}%')
    if m and m["mem_used_pct"] and m["mem_used_pct"] > 90:
        problems.append(f'memory {m["mem_used_pct"]}%')
    if h.get("disk_days_until_full") and h["disk_days_until_full"] < 3:
        problems.append(f'disk full in ~{h["disk_days_until_full"]} days')
    h["status"] = "OK" if not problems else "PROBLEM: " + "; ".join(problems)
    return h


@mcp.tool()
def get_alerts(min_severity: int = 0, route: str = "", peek: bool = False, max_items: int = 100) -> str:
    """YOUR ALERT QUEUE - call this at the start of every conversation and before giving road advice.
    Returns every alert queued since you last called it: chain-control changes, camera lane-surface changes (snow,
    slush...), subscribed-camera feed changes, rain start/stop along routes, and service alerts (official feed down =
    UNKNOWN, job failures). Each client (Grok, ChatGPT, ...) has its own queue position; calling this marks the
    returned alerts as delivered (peek=true leaves them queued). severity 3 = dangerous; surface those first."""
    who = CLIENT.get()
    with contextlib.closing(db()) as c:
        cur = store.kv_get(c, f"alert_cursor:{who}", None)
        if cur is None:  # first contact: start with the last 24 h so nothing recent is missed
            row = c.execute("SELECT COALESCE(MAX(id), 0) m FROM cond_events WHERE ts < ?", (time.time() - 86400,)).fetchone()
            cur = row["m"]
        q, a = "SELECT * FROM cond_events WHERE id > ? AND severity >= ?", [cur, min_severity]
        if route:
            q += " AND (route = ? OR route IS NULL)"
            a.append(route)
        rows = c.execute(q + " ORDER BY id LIMIT ?", [*a, max(1, min(max_items, 500))]).fetchall()
        head = c.execute("SELECT COALESCE(MAX(id), 0) m FROM cond_events").fetchone()["m"]
        more = len(rows) == max_items
        if not peek:
            # filters skip non-matching rows for good only when unfiltered; with filters, advance just past what we showed
            new = (rows[-1]["id"] if rows else cur) if (more or min_severity or route) else head
            store.kv_set(c, f"alert_cursor:{who}", max(cur, new))
    if not rows:
        return "no new alerts" + (" (peek)" if peek else "")
    rows = sorted(rows, key=lambda r: (-(r["severity"] or 0), r["id"]))
    _alert_prov(rows)
    lines = [f'{"!!! " if (r["severity"] or 0) >= 3 else ""}{time.strftime("%a %H:%M", time.localtime(r["ts"]))} '
             f'[{r["kind"]} sev {r["severity"]}] {r["route"] or ""} {r["msg"]}' for r in rows]
    return f"{len(rows)} new alert(s), most severe first:\n" + "\n".join(lines) + ("\n(more queued: call again)" if more else "")


@mcp.tool()
def condition_events(since_minutes: float = 60, route: str = "", kinds: str = "", min_severity: int = 0, cursor: str = "") -> str:
    """Condition changes (chain controls, camera lane surface, rain start/stop, subscribed-camera feed status), newest last.
    Same feed as the MCP Events extension (events/poll 'route.conditions_changed'); use this tool if your client lacks
    events support. Pass the returned cursor next time to get only new events. kinds: comma list of
    chain_control,camera_surface,camera_feed,rain. severity 3 = dangerous."""
    params = {"name": "route.conditions_changed", "cursor": cursor or "0", "maxEvents": 200,
              "maxAgeMs": None if cursor else since_minutes * 60000,
              "arguments": {k: v for k, v in {"route": route, "kinds": [k for k in kinds.split(",") if k],
                                               "min_severity": min_severity}.items() if v}}
    r = mcp_events.poll(params, connect=ro_db)
    lines = [f'{e["timestamp"]} [{e["data"]["kind"]} sev {e["data"]["severity"]}] {e["data"]["route"] or ""} {e["data"]["message"]}' for e in r["events"]]
    return "\n".join(lines or ["no condition changes"]) + f'\n(cursor={r["cursor"]}{", more available" if r["hasMore"] else ""})'


@mcp.tool()
def subscribe_camera(cam_id: str, interval_min: float = 10, note: str = "") -> str:
    """Subscribe to one camera: it is polled every interval_min (even outside watched routes and beyond the camera cap),
    and you get a push + condition event whenever its lane surface (dry/wet/slush/snow) or feed status changes.
    Find ids with search_cameras or route_status."""
    with contextlib.closing(db()) as c:
        cam = c.execute("SELECT id, name FROM cameras WHERE id=?", (cam_id,)).fetchone()
        if not cam:
            return f"no camera {cam_id!r}; use search_cameras"
        c.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?,?,?)", (cam_id, max(2.0, interval_min), note, time.time()))
        c.commit()
    return f"subscribed to {cam['name']} ({cam_id}) every {max(2.0, interval_min):g} min"


@mcp.tool()
def unsubscribe_camera(cam_id: str) -> str:
    """Stop the subscription for one camera."""
    with contextlib.closing(db()) as c:
        n = c.execute("DELETE FROM subscriptions WHERE cam_id=?", (cam_id,)).rowcount
        c.commit()
    return f"removed {n} subscription(s)"


@mcp.tool()
def list_subscriptions() -> str:
    """Subscribed cameras with their latest lane surface and feed status."""
    with contextlib.closing(ro_db()) as c:
        rs = c.execute("""SELECT s.cam_id, s.interval_min, s.note, c.name,
                            (SELECT surface FROM frames f WHERE f.cam_id=s.cam_id AND surface IS NOT NULL ORDER BY ts DESC LIMIT 1) surface,
                            (SELECT usable FROM frames f WHERE f.cam_id=s.cam_id ORDER BY ts DESC LIMIT 1) usable
                          FROM subscriptions s LEFT JOIN cameras c ON c.id=s.cam_id ORDER BY s.created""").fetchall()
    return "\n".join(f'{r["cam_id"]} {r["name"]}: every {r["interval_min"]:g} min, surface {r["surface"] or "?"}, '
                      f'feed {"ok" if r["usable"] else "unusable" if r["usable"] == 0 else "?"}{" - " + r["note"] if r["note"] else ""}'
                      for r in rs) or "no subscriptions"


def _file_request(kind, title, details, why, url="", route="", priority="normal", client=None):
    title, details = (title or "").strip()[:200], (details or "").strip()[:4000]
    if len(title) < 5 or len(details) < 10:
        raise ValueError("title (>=5 chars) and details (>=10 chars) are required")
    priority = priority if priority in ("low", "normal", "high", "safety") else "normal"
    who = client or CLIENT.get()
    with contextlib.closing(db()) as c:
        dup = c.execute("SELECT id FROM requests WHERE kind=? AND lower(title)=lower(?) AND status IN ('open','planned','in_progress')",
                        (kind, title)).fetchone()
        if dup:
            return dup["id"], True
        cur = c.execute("INSERT INTO requests (ts, kind, title, details, why, url, route, priority, client) VALUES (?,?,?,?,?,?,?,?,?)",
                        (time.time(), kind, title, details, (why or "")[:1000], (url or "")[:500], route or None, priority, who))
        c.commit()
        rid = cur.lastrowid
    telemetry.capture("request_filed", {"kind": kind, "priority": priority, "client": who})
    _push(f"{BRAND} {kind.replace('_', ' ')} request #{rid} [{priority}] from {who}: {title}")
    return rid, False


@mcp.tool()
def request_feature(title: str, details: str, why: str = "", priority: str = "normal", route: str = "") -> str:
    """File a feature request with the service owner when Scout can't do something you need to answer safely
    (a missing tool, analysis, filter or output). Be specific: what you tried, what was missing, what you'd call.
    priority: low | normal | high | safety (safety = the gap could lead to unsafe advice). Duplicates of an open
    request are merged. The owner is notified; check status with list_requests."""
    try:
        rid, dup = _file_request("feature", title, details, why, route=route, priority=priority)
    except ValueError as e:
        return str(e)
    return f"{'already open as' if dup else 'filed'} feature request #{rid}"


@mcp.tool()
def request_data_source(title: str, details: str, url: str = "", why: str = "", priority: str = "normal", route: str = "") -> str:
    """Ask the owner to add a data source (another state's 511/DOT feed, a camera network, a weather/radar model, road
    sensors, a pass-status page...). Include the provider, coverage, URL/API docs if known, and which route or
    question it would help. priority: low | normal | high | safety. You cannot add live feeds yourself except via
    add_provider / add_camera; this asks a human to wire it in."""
    try:
        rid, dup = _file_request("data_source", title, details, why, url=url, route=route, priority=priority)
    except ValueError as e:
        return str(e)
    return f"{'already open as' if dup else 'filed'} data-source request #{rid}"


# =============================== feedback: issue reports, route + data requests (service/feedback.py) ===============
# Public write tools (the only ones on /mcp): annotated as non-destructive, non-idempotent writes. The Worker forwards
# the same three tools to POST /internal/feedback. Identical names and schemas in worker/src/mcp.ts.
FEEDBACK_TOOLS = ("report_issue", "request_route", "request_data")
from typing import Annotated, Literal  # noqa: E402

from pydantic import Field  # noqa: E402

# argument descriptions: keep identical to worker/src/mcp.ts (FEEDBACK_ARGS)
_FA = {
    "kind": "broken | wrong_data | missing_data | suggestion | other",
    "message": "What the driver saw vs what Scout said, and when (up to 1000 characters). No personal info.",
    "route": "Scout route key if known, e.g. i80",
    "pass_name": "Pass name if relevant, e.g. donner",
    "location": "Place in words, e.g. 'Truckee westbound'",
    "camera_id": "Camera id if the report is about one camera",
    "contact": "Only if the user asks to be contacted back; otherwise leave empty",
    "origin": "Starting town, e.g. 'Reno, NV'",
    "destination": "Destination town, e.g. 'Bend, OR'",
    "name": "Optional short label for the route",
    "why": "Optional reason, e.g. 'weekly ski trip'",
    "region_or_state": "State code or region, e.g. NV or Sierra",
    "what": "What is missing, e.g. 'cameras on US-395'",
}


def _fa(k: str):
    return Field(description=_FA[k])


def _feedback_submit(tool: str, args: dict, source: str = "mcp", anon: str | None = None) -> str:
    if anon is None:
        anon = "admin" if CLIENT.get() in ("admin", "local") and not is_public() else (ANON.get() or "anon")
    try:
        with contextlib.closing(db()) as c:
            return feedback.submit(c, tool, args, anon, source, touch=touch_demand)["text"]
    except feedback.FeedbackError as e:
        return str(e)


@mcp.tool(public=True, annotations=WRITE)
def report_issue(kind: Annotated[Literal["broken", "wrong_data", "missing_data", "suggestion", "other"], _fa("kind")],
                 message: Annotated[str, _fa("message")], route: Annotated[str, _fa("route")] = "",
                 pass_name: Annotated[str, _fa("pass_name")] = "", location: Annotated[str, _fa("location")] = "",
                 camera_id: Annotated[str, _fa("camera_id")] = "", contact: Annotated[str, _fa("contact")] = "") -> str:
    """Report a problem with Scout: something broken, wrong or missing data, or a suggestion. Use it when the driver
    says Scout is wrong, or when Scout's data looks wrong or is missing. kind: broken | wrong_data | missing_data |
    suggestion | other. message (up to 1000 chars): what the driver saw vs what Scout said, and when. Never include
    personal info (names, phone, email, plates, exact home address). route / pass_name / location / camera_id: where,
    if known. contact: only if the user asks to be contacted. Returns a short spoken confirmation with a reference
    number."""
    return _feedback_submit("report_issue", {"kind": kind, "message": message, "route": route, "pass_name": pass_name,
                                             "location": location, "camera_id": camera_id, "contact": contact})


@mcp.tool(public=True, annotations=WRITE)
def request_route(origin: Annotated[str, _fa("origin")], destination: Annotated[str, _fa("destination")],
                  name: Annotated[str, _fa("name")] = "", why: Annotated[str, _fa("why")] = "") -> str:
    """Ask Scout to cover a drive it doesn't track yet (origin and destination as towns, e.g. 'Reno, NV' to
    'Bend, OR'). If Scout already covers it, says which route to ask about and refreshes it. Doesn't add routes
    automatically: the Scout team reviews requests. name: optional label; why: optional reason (e.g. weekly ski trip).
    No personal info."""
    return _feedback_submit("request_route", {"origin": origin, "destination": destination, "name": name, "why": why})


@mcp.tool(public=True, annotations=WRITE)
def request_cameras(where: Annotated[str, Field(description="Road and place, e.g. 'US-395 between Bridgeport and Lee Vining, CA' or 'SR-431 Mt Rose summit, NV'")],
                    why: Annotated[str, _fa("why")] = "") -> str:
    """Ask Scout to add traffic cameras for a road or pass it shows none for (or too few). Scout adds only official
    DOT cameras whose agency allows it; the Scout team reviews every request. No personal info. Returns a short
    spoken confirmation with a reference number. For a whole new drive use request_route."""
    state = next((st for st in re.findall(r"\b([A-Z]{2})\b", where or "") if st in lib.STATE_NAMES), "")
    return _feedback_submit("request_data", {"region_or_state": state or (where or "")[:80],
                                             "what": f"traffic cameras: {where}", "why": why})


@mcp.tool(public=True, annotations=WRITE)
def request_data(region_or_state: Annotated[str, _fa("region_or_state")], what: Annotated[str, _fa("what")],
                 why: Annotated[str, _fa("why")] = "") -> str:
    """Ask Scout to add missing data or coverage, e.g. region_or_state='NV', what='chain controls for Mt Rose NV-431'
    or 'cameras on US-395'. why: optional reason. No personal info. Returns a short spoken confirmation."""
    return _feedback_submit("request_data", {"region_or_state": region_or_state, "what": what, "why": why})


@mcp.tool()
def list_feedback(status: str = "open", kind: str = "", limit: int = 50) -> str:
    """Reports from users and models (report_issue / request_route / request_data, via /mcp or the Worker), newest
    first, with counts per status. status: open | investigating | resolved | wont_fix | all. kind: broken |
    wrong_data | missing_data | suggestion | other. Includes the optional contact field: keep it private."""
    try:
        with contextlib.closing(db()) as c:
            return json.dumps(feedback.list_items(c, status, kind, limit), indent=1, default=str)
    except feedback.FeedbackError as e:
        return str(e)


@mcp.tool()
def update_feedback(id: int, status: str, note: str = "") -> str:
    """Triage a feedback item: status open | investigating | resolved | wont_fix, plus an optional note (what was
    done / why). An empty note keeps the previous note."""
    try:
        with contextlib.closing(db()) as c:
            return json.dumps(feedback.update(c, id, status, note))
    except feedback.FeedbackError as e:
        return str(e)


CHANGELOG_PATH = os.path.join(ROOT, "docs", "CHANGELOG.json")
CHANGE_KINDS = ("feature", "fix", "data_source", "capability", "policy", "ops", "docs")
_changelog_mtime = [0.0]


def _load_changelog() -> list:
    try:
        d = json.load(open(CHANGELOG_PATH))
    except (OSError, ValueError):
        return []
    out = []
    for e in d.get("entries", d) if isinstance(d, dict) else d:
        try:
            ts = time.mktime(time.strptime(e["ts"][:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone if "T" in e["ts"] else float(e["ts"])
        except (KeyError, ValueError, TypeError):
            continue
        out.append({**e, "_ts": ts})
    return sorted(out, key=lambda e: e["_ts"])


def sync_changelog(c, force=False) -> int:
    """Load docs/CHANGELOG.json into the changelog table and mark every request it `resolves` as resolved. Idempotent."""
    try:
        m = os.path.getmtime(CHANGELOG_PATH)
    except OSError:
        return 0
    if not force and m == _changelog_mtime[0] and c.execute("SELECT 1 FROM changelog LIMIT 1").fetchone():
        return 0
    n = 0
    for e in _load_changelog():
        c.execute("INSERT OR REPLACE INTO changelog VALUES (?,?,?,?,?,?,?)",
                  (e["id"], e["_ts"], e.get("kind"), e.get("title"), e.get("details", ""), json.dumps(e.get("resolves", [])), e.get("ref", "")))
        for rid in e.get("resolves", []):
            n += c.execute("""UPDATE requests SET status='resolved', resolved_ts=?, resolved_by=?, updated_ts=?,
                              response=COALESCE(response || ' | ', '') || ? WHERE id=? AND status NOT IN ('resolved', 'declined')
                              AND ts <= ?""",  # ids restart on a fresh DB: never resolve a request filed after the entry
                           (e["_ts"], e["id"], time.time(), f'resolved by {e["id"]}: {e.get("title", "")}'[:500], rid, e["_ts"])).rowcount
    c.commit()
    _changelog_mtime[0] = m
    return n


def _changelog_rows(since="", kind="", request_id=0, limit=100):
    with contextlib.closing(db()) as c:
        sync_changelog(c)
    q, a = "SELECT * FROM changelog WHERE 1=1", []
    if since:
        try:
            t = time.time() - float(since) * 86400 if re.fullmatch(r"\d+(\.\d+)?", since) else \
                time.mktime(time.strptime(since[:10], "%Y-%m-%d")) - time.timezone
            q += " AND ts >= ?"
            a.append(t)
        except ValueError:
            pass
    if kind:
        q += " AND kind = ?"
        a.append(kind)
    if request_id:
        q += " AND EXISTS (SELECT 1 FROM json_each(changelog.resolves) WHERE value = ?)"
        a.append(int(request_id))
    with contextlib.closing(ro_db()) as c:
        rs = c.execute(q + " ORDER BY ts DESC LIMIT ?", [*a, max(1, min(limit, 500))]).fetchall()
    return [{"id": r["id"], "ts": lib._iso(r["ts"]), "kind": r["kind"], "title": r["title"], "details": r["details"],
             "resolves": json.loads(r["resolves"] or "[]"), "ref": r["ref"]} for r in rs]


@mcp.tool(public=True)
def changelog(since: str = "", kind: str = "", request_id: int = 0, limit: int = 60, format: str = "text") -> str:
    """What changed in Scout, newest first, timestamped (UTC): new capabilities/tools, fixes, data-source
    additions, policy and ops changes. since: 'YYYY-MM-DD' or a number of days. kind: feature | fix | data_source |
    capability | policy | ops | docs. request_id: the change(s) that resolved that request. format: text | json.
    Check this after a connector refresh to learn new tools, and before re-filing a request."""
    rows = _changelog_rows(since, kind, request_id, limit)
    if format == "json":
        return json.dumps(rows, indent=1)
    if not rows:
        return "no changelog entries match"
    out = []
    for e in rows:
        out.append(f'{e["ts"]} [{e["kind"]}] {e["title"]}' + (f'  (resolves request {", ".join("#" + str(x) for x in e["resolves"])})' if e["resolves"] else ""))
        if e["details"]:
            out.append("    " + e["details"].replace("\n", "\n    "))
    return "\n".join(out)


REQ_ACTIVE = ("open", "planned", "in_progress")
REQ_STATUSES = REQ_ACTIVE + ("resolved", "declined")


def _req_line(r):
    t = f'#{r["id"]} [{r["kind"]}, {r["priority"]}, {r["status"]}] {r["title"]} (by {r["client"]}, {time.strftime("%b %d %H:%M", time.localtime(r["ts"]))})'
    if r["status"] == "resolved" and r["resolved_ts"]:
        t += f' RESOLVED {lib._iso(r["resolved_ts"])}' + (f' by changelog {r["resolved_by"]}' if r["resolved_by"] else "")
    return t + (f' -> {r["response"]}' if r["response"] else "")


@mcp.tool()
def list_requests(status: str = "active", kind: str = "") -> str:
    """Feature / data-source requests. status: active (open + planned + in_progress, default) | open | planned |
    in_progress | resolved | declined | all. Implemented requests are marked RESOLVED automatically when a changelog
    entry names them (see changelog(request_id=N) for what was built)."""
    with contextlib.closing(db()) as c:
        sync_changelog(c)
    q, a = "SELECT * FROM requests WHERE 1=1", []
    if status == "active":
        q += f" AND status IN ({','.join('?' * len(REQ_ACTIVE))})"
        a += list(REQ_ACTIVE)
    elif status != "all":
        q += " AND status=?"
        a.append("resolved" if status == "done" else status)
    if kind:
        q += " AND kind=?"
        a.append(kind)
    with contextlib.closing(ro_db()) as c:
        rs = c.execute(q + " ORDER BY ts DESC LIMIT 100", a).fetchall()
        counts = dict(c.execute("SELECT status, COUNT(*) FROM requests GROUP BY status").fetchall())
    head = "requests by status: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    return head + "\n" + ("\n".join(_req_line(r) for r in rs) or f"no {status} requests")


@mcp.tool()
def update_request(request_id: int, status: str, response: str = "") -> str:
    """Owner/admin only: set a request's status (open | planned | in_progress | resolved | declined) and a response.
    Normally not needed: a changelog entry that lists the request in `resolves` marks it resolved automatically."""
    if CLIENT.get() not in ("admin", "local"):
        return "only the owner's admin connection can change a request's status; add details with request_feature / request_data_source"
    status = "resolved" if status == "done" else status
    if status not in REQ_STATUSES:
        return "status must be " + " | ".join(REQ_STATUSES)
    with contextlib.closing(db()) as c:
        n = c.execute("UPDATE requests SET status=?, response=COALESCE(?, response), updated_ts=?, resolved_ts=? WHERE id=?",
                      (status, response[:1000] or None, time.time(), time.time() if status == "resolved" else None, request_id)).rowcount
        c.commit()
    return f"updated {n} request(s)"


@mcp.tool()
def mcp_activity(hours: float = 24, limit: int = 50, client: str = "", changes_only: bool = False, name: str = "",
                 include_protocol: bool = False, detail: bool = False) -> str:
    """Log of client requests and changes, newest first (kept 90 days): every tool call with full arguments, ok/error,
    duration and a result preview; changes (mutating tools) keep what they changed. client: grok | an email | token |
    local. changes_only: only mutating calls. include_protocol: also connects, tool lists, skill/resource reads, polls.
    detail: show full args and results."""
    q, a = "SELECT * FROM client_log WHERE ts > ?", [time.time() - hours * 3600]
    if client:
        q += " AND client = ?"
        a.append(client)
    if changes_only:
        q += " AND mutating = 1"
    if name:
        q += " AND name = ?"
        a.append(name)
    if not include_protocol:
        q += " AND kind = 'tool'"
    with contextlib.closing(ro_db()) as c:
        rs = c.execute(q + " ORDER BY id DESC LIMIT ?", a + [max(1, min(limit, 500))]).fetchall()
    out = []
    for r in rs:
        args = json.loads(r["args"] or "{}")
        argstr = ", ".join(f"{k}={v if detail else str(v)[:50]}" for k, v in args.items() if v not in (None, "", [], {}, "null"))
        head = (f'{time.strftime("%a %m-%d %H:%M:%S", time.localtime(r["ts"]))} {r["client"]} {"CHANGE " if r["mutating"] else ""}'
                f'{r["name"]}({argstr if detail else argstr[:220]}) {"ok" if r["ok"] else "ERROR " + (r["error"] or "")} {r["duration_s"]}s')
        out.append(head)
        if r["result"] and (detail or r["mutating"]):
            out.append("   -> " + (r["result"] if detail else r["result"][:300]).replace("\n", "\n      "))
    return "\n".join(out) or "no client activity in that window"


def _source_status(c) -> dict:
    """Live status per catalog source: collector request counts (last hour), newest successful fetch and recent errors
    seen in stored provenance, and this server process's own counts since start."""
    by_host = {}
    for src in lib.SOURCES:  # a host shared by several catalog entries counts toward the first (primary) one
        for h in src["hosts"]:
            by_host.setdefault(h, src["id"])
    by_name = {src["name"]: src["id"] for src in lib.SOURCES}
    st = {src["id"]: {"collector_last_hour": {}, "server_since_start": {}, "last_fetched_at": None, "errors": []} for src in lib.SOURCES}

    def note(name, fetched, errs):
        sid = by_name.get(name) or by_host.get(name)
        if not sid:
            return
        if fetched and fetched != "unknown" and (not st[sid]["last_fetched_at"] or fetched > st[sid]["last_fetched_at"]):
            st[sid]["last_fetched_at"] = fetched
        for e in errs or []:
            if e not in st[sid]["errors"] and len(st[sid]["errors"]) < 3:
                st[sid]["errors"].append(e)
    for k, v in (store.kv_get(c, "http_last_hour", {}) or {}).items():
        host, _, kind = k.rpartition(" ")
        if host in by_host:
            d = st[by_host[host]]["collector_last_hour"]
            d[kind] = d.get(kind, 0) + v
    for k, v in dict(lib.STATS).items():
        host, _, kind = k.rpartition(" ")
        if host in by_host:
            d = st[by_host[host]]["server_since_start"]
            d[kind] = d.get(kind, 0) + v
    for r in c.execute("SELECT v FROM kv WHERE k LIKE 'prov:%' OR k LIKE 'hz:%'"):
        try:
            v = json.loads(r["v"])
        except ValueError:
            continue
        summ = v.get("prov") if isinstance(v, dict) else v
        for d in summ or []:
            if not isinstance(d, dict):
                continue
            ok = d.get("via") not in ("error",)
            note(d.get("source"), d.get("fetched_at") if ok else None, d.get("errors"))
            for u in d.get("upstream") or []:
                note(u.get("source"), u.get("fetched_at"), u.get("errors"))
    return st


@mcp.tool(public=True)
def data_sources(format: str = "text", include_status: bool = True) -> str:
    """Publish the full list of upstream data sources Scout uses: who publishes each one, what it provides,
    which tools use it, how often it is refreshed, access terms and documentation link, plus LIVE status (newest
    successful fetch, request/error counts in the last hour, recent errors) and the camera networks by state.
    format: text | json. Every other tool's answer ends with a provenance block naming the exact sources and fetch times."""
    with contextlib.closing(ro_db()) as c:
        status = _source_status(c) if include_status else {}
        cams = [dict(r) for r in c.execute(
            """SELECT cam.state, COUNT(DISTINCT cam.id) n, MAX(f.ts) newest FROM cameras cam LEFT JOIN frames f ON f.cam_id = cam.id
               WHERE cam.active = 1 GROUP BY cam.state ORDER BY cam.state""")]
    classifier = os.environ.get("RW_CLASSIFIER") or "off (agents judge camera images themselves)"
    rows = []
    for src in lib.SOURCES:
        d = {k: src[k] for k in ("id", "name", "hosts", "provides", "used_by", "refresh", "access", "home")}
        if include_status:
            s_ = status[src["id"]]
            h = s_["collector_last_hour"]
            health = ("ERRORS" if h.get("err") and not h.get("net") else "degraded" if h.get("err") else
                      "ok" if (h.get("net") or h.get("cache") or s_["last_fetched_at"]) else "idle (used on demand)")
            d["status"] = {"health": health, **s_}
        rows.append(d)
    camera_net = [{"state": x["state"], "active_cameras": x["n"], "newest_frame_at": lib._iso(x["newest"]) if x["newest"] else None} for x in cams]
    out = {"generated_at": lib._iso(time.time()), "sources": rows, "camera_networks": camera_net,
           "derived": {"Scout collector": "stores snapshots of the sources above; stored answers name the snapshot time AND its upstream fetch times",
                       "camera surface classifier": classifier,
                       "planner scoring": "Scout's own weights over the forecast + official layers (tools/timeline.py WEIGHTS)"}}
    if format == "json":
        return json.dumps(out, indent=1)
    L = [f"# Scout data sources ({len(rows)} upstream; generated {out['generated_at']})", ""]
    for d in rows:
        L.append(f"## {d['name']}")
        L.append(f"- provides: {d['provides']}")
        L.append(f"- used by: {d['used_by']}")
        L.append(f"- refresh: {d['refresh']}; access: {d['access']}; hosts: {', '.join(d['hosts'])}; docs: {d['home']}")
        if include_status:
            s_ = d["status"]
            h = s_["collector_last_hour"]
            L.append(f"- status: {s_['health']}; last fetched {s_['last_fetched_at'] or 'n/a'}"
                     + (f" ({lib._age(s_['last_fetched_at'])})" if s_["last_fetched_at"] else "")
                     + (f"; collector last hour: {h.get('net', 0)} network, {h.get('cache', 0)} cache, {h.get('err', 0)} errors" if h else ""))
            if s_["errors"]:
                L.append(f"- recent errors: {'; '.join(s_['errors'])}")
        L.append("")
    L.append("## Camera networks (DOT CCTV)")
    L += [f"- {x['state']}: {x['active_cameras']} active cameras, newest frame {x['newest_frame_at'] or 'none yet'}" for x in camera_net]
    L += ["", "## Derived by Scout", *[f"- {k}: {v}" for k, v in out["derived"].items()]]
    return "\n".join(L)


@mcp.tool()
def machine_health() -> str:
    """Health of the Scout server: disk/memory/swap/load, DB and frame storage size, days until the disk fills,
    collector heartbeat, last result of each job, recent errors."""
    with contextlib.closing(db()) as c:
        h = _health(c)
    h["upstream_usage"] = _usage() or "usage_report not available (tools/lib.py)"
    return json.dumps(h, indent=1, default=str)


@mcp.tool()
def usage_report() -> str:
    """Upstream usage and throttling ledger: per host, requests made / served from cache / errors, back-off state and
    spacing, and budgets (e.g. Open-Meteo daily calls). Use it to check Scout is being polite to every upstream site."""
    u = _usage()
    return json.dumps(u, indent=1, default=str) if u is not None else "usage_report is not available yet (tools/lib.py has no usage_report())"


# =============================== HTTP: auth, dashboard, API ===============================

PUBLIC_API = {"/api/state", "/api/search", "/api/chain-controls", "/api/changelog", "/api/coverage"}
NO_LIMIT = ("/health", "/favicon.ico", "/", "/map")  # static / probe paths (frames /f/ are exempt too)
RATE_PUBLIC_PER_MIN = float(os.environ.get("RW_RATE_PUBLIC_PER_MIN", "30"))
RATE_ADMIN_PER_MIN = float(os.environ.get("RW_RATE_ADMIN_PER_MIN", "600"))
RATE_GLOBAL_PER_MIN = float(os.environ.get("RW_RATE_GLOBAL_PER_MIN", "600"))  # all anonymous traffic together


class TokenBucket:
    """Per-key token buckets (capacity = per-minute rate, refilled continuously). Bounded memory."""

    def __init__(self, per_min: float):
        self.cap, self.rate = max(1.0, per_min), max(1.0, per_min) / 60.0
        self.b: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def take(self, key: str, now: float | None = None) -> float:
        """0 when allowed (one token taken), else seconds until a token is available."""
        now = time.monotonic() if now is None else now
        with self.lock:
            tok, t = self.b.get(key, (self.cap, now))
            tok = min(self.cap, tok + (now - t) * self.rate)
            if tok >= 1:
                self.b[key] = (tok - 1, now)
                return 0.0
            self.b[key] = (tok, now)
            if len(self.b) > 20000:  # drop full (idle) buckets
                self.b = {k: v for k, v in self.b.items() if v[0] < self.cap - 1}
            return (1 - tok) / self.rate


_buckets = {"public": TokenBucket(RATE_PUBLIC_PER_MIN), "admin": TokenBucket(RATE_ADMIN_PER_MIN),
            "global": TokenBucket(RATE_GLOBAL_PER_MIN)}


def _client_ip(request) -> str:
    h = request.headers
    ip = h.get("cf-connecting-ip") or (h.get("x-forwarded-for") or "").split(",")[0]
    return ip.strip() or (request.client.host if request.client else "")


def anon_id(request) -> str:
    """Anonymous client id (telemetry.anon_id when available: salted, daily-rotating hash; never the raw IP/UA)."""
    f = getattr(telemetry, "anon_id", None)
    if f:
        try:
            return f(request)
        except Exception:  # noqa: BLE001
            pass
    raw = f"{FRAME_SECRET}|{_client_ip(request)}|{request.headers.get('user-agent', '')}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _rate_key(request) -> str:
    """Rate-limit key: the client IP only (hashed), so rotating the User-Agent cannot buy a fresh bucket."""
    return hashlib.sha256(f"{FRAME_SECRET}|{_client_ip(request)}".encode()).hexdigest()[:16]


def is_admin_request(request) -> bool:
    a = request.headers.get("authorization", "")
    if not a.lower().startswith("bearer ") or not ADMIN_TOKENS:
        return False
    got = a[7:].strip()
    return any(hmac.compare_digest(got, t) for t in ADMIN_TOKENS)


def needs_admin(path: str, method: str) -> bool:
    if path == "/admin" or path.startswith("/admin/"):
        return True
    if path == "/api/v1" or path.startswith("/api/v1/"):  # public REST API (service/rest_api.py); feedback POSTs included
        return False
    if path.startswith("/api/"):
        return path not in PUBLIC_API or method not in ("GET", "HEAD")
    return False


def _too_many(path: str, wait: float, scope: str):
    retry = max(1, int(wait + 0.999))
    msg = f"{BRAND} rate limit reached ({scope}). Please wait {retry} s and try again."
    hdr = {"Retry-After": str(retry)}
    if path.rstrip("/").endswith("/mcp"):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": msg}}, 429, headers=hdr)
    return JSONResponse({"error": msg}, 429, headers=hdr)


class Gate(BaseHTTPMiddleware):
    """Auth + abuse limits. Public paths need no auth; /admin/* and every mutating or non-public /api route need
    'Authorization: Bearer $RW_ADMIN_TOKEN' (RW_TOKEN accepted too). Anonymous callers get per-IP and global token
    buckets; admin gets a generous one."""

    async def dispatch(self, request, call_next):
        p = request.url.path
        if request.method in ("GET", "HEAD"):
            canonical = campage.canonical_url(p, request.url.query)
            if canonical:
                return RedirectResponse(canonical, status_code=301)
        if p.startswith("/internal/"):  # Worker origin API: the origin key or a plain 404; no rate limits (edge-cached)
            if not origin_ok(request):
                return Response("not found", 404)
            CLIENT.set("worker")
            return await call_next(request)
        admin = is_admin_request(request)
        if needs_admin(p, request.method) and not admin:
            return JSONResponse({"error": "unauthorized: this endpoint needs the admin bearer token"}, 401,
                                headers={"WWW-Authenticate": f'Bearer realm="{BRAND}"'})
        aid = "admin" if admin else anon_id(request)
        if not (p in NO_LIMIT or p.startswith("/f/") or p.startswith("/cam/")):
            if admin:
                wait, scope = _buckets["admin"].take("admin"), "admin"
            else:
                wait, scope = _buckets["public"].take(_rate_key(request)), "per client"
                if not wait:
                    wait, scope = _buckets["global"].take("all"), "service busy"
            if wait:
                # analytics: AnalyticsMiddleware records rate_limited from the 429 (sampled), no extra event here
                return _too_many(p, wait, scope)
        CLIENT.set("admin" if admin else f"anon:{aid}")
        ANON.set(aid)
        return await call_next(request)


async def health(request):
    try:
        with contextlib.closing(ro_db()) as c:
            hb = c.execute("SELECT v FROM kv WHERE k='heartbeat'").fetchone()
        age = time.time() - json.loads(hb[0]) if hb else None
        return JSONResponse({"ok": True, "collector_heartbeat_age_s": age and round(age)})
    except Exception as e:  # noqa: BLE001
        print(f"health check failed: {e!r}", file=sys.stderr)
        return JSONResponse({"ok": False, "error": "health check failed"}, 500)


async def frame(request):
    """Public /f/<sig>/<path>[?w=&format=]: a stored frame, or a re-encoded variant at native resolution (made once, cached; ?w= is ignored)."""
    sig, path = request.path_params["sig"], request.path_params["path"]
    ref = campage.parse_frame_path(path)
    if not ref or not (hmac.compare_digest(sig, sign(ref[0])) or hmac.compare_digest(sig, sign(path))):
        return Response("not found", 404)
    return await _frame_response(request, ref)


VARIANTS = os.path.join(os.path.dirname(store.FRAMES), "variants")


async def _frame_response(request, ref, immutable_headers: dict | None = None):
    orig, w, fmt = ref
    qf = request.query_params.get("format")
    negotiated = fmt is None and not qf
    fmt = fmt or campage.pick_format(qf, request.headers.get("accept"))
    w = w or campage.snap_width(request.query_params.get("w"))
    vpath = campage.variant_path(orig, w, fmt)
    negotiated = negotiated or request.query_params.get("negotiated") == "1"  # the Worker negotiated it
    try:
        full = await anyio.to_thread.run_sync(campage.make_variant, store.FRAMES, VARIANTS, vpath, negotiated)
    except Exception as e:  # noqa: BLE001  (a bad source image: serve the original)
        print(f"variant {vpath} failed: {e}", file=sys.stderr)
        full = await anyio.to_thread.run_sync(campage.make_variant, store.FRAMES, VARIANTS, orig)
    if not full:
        return Response("expired", 404, headers={"Cache-Control": "public, max-age=60", "Access-Control-Allow-Origin": "*"})
    hdr = {"Cache-Control": "public, max-age=31536000, immutable", "Access-Control-Allow-Origin": "*", "X-Content-Type-Options": "nosniff"}
    return FileResponse(full, media_type=campage.MIME.get(full.rsplit(".", 1)[-1].lower(), "image/jpeg"), headers=hdr)


async def api_search(request):
    import regions
    q = " ".join(request.query_params.get("q", "").replace("_", " ").split()).casefold()
    if not 2 <= len(q) <= 80:
        return JSONResponse([], 400)

    def search():
        with contextlib.closing(ro_db()) as c:
            return mapdata.search(c, q, lib.load_routes(), _passes(), regions.load_regions())

    try:
        return JSONResponse(await anyio.to_thread.run_sync(search), headers={"Cache-Control": "public, max-age=600"})
    except Exception:  # keep upstream error detail private
        return JSONResponse([], 503, headers={"Retry-After": "60"})


async def api_state(request):
    with contextlib.closing(db()) as c:
        routes = {}
        for k, m in lib.load_routes().items():
            try:
                r = lib.Route(k)
                routes[k] = {"name": m["name"], "color": m.get("color", "#ff2d2d"),
                             "line": [[p[1], p[0]] for p in r.pts[:: max(1, len(r.pts) // 400)]]}
                routes[k]["reports"] = mapdata.route_reports(c, k, r, time.time(), PASS_STALE_MIN * 60, _hwy_closures)
            except Exception:  # noqa: BLE001
                pass
        watched = {w["target"] for w in c.execute("SELECT target FROM watches WHERE kind='route'")}
        cams = store.rows(c.execute("""
            SELECT cam.id, cam.name, cam.lat, cam.lon, f.ts, f.usable, f.confidence, f.flags, f.surface,
                   g.path, g.ts AS image_ts
            FROM cameras cam JOIN frames f ON f.id = (SELECT id FROM frames WHERE cam_id=cam.id ORDER BY ts DESC LIMIT 1)
            LEFT JOIN frames g ON g.id = (SELECT id FROM frames WHERE cam_id=cam.id AND usable=1 AND path IS NOT NULL ORDER BY ts DESC LIMIT 1)
            WHERE f.ts > ?""", (time.time() - 6 * 3600,)))
        for x in cams:
            x["img"] = frame_url(x.pop("path"))
            x["name"] = clean_name(x["name"])
        cc = []
        for k in watched:
            cond = c.execute("SELECT data, ts FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (k,)).fetchone()
            if not cond:
                continue
            for x in json.loads(cond["data"])["chain_controls"]:
                cc.append(x)
        watches = store.rows(c.execute("SELECT * FROM watches ORDER BY sticky DESC, created"))
        health_ = _health(c)
        n_cat = store.rows(c.execute("SELECT state, COUNT(*) n FROM cameras WHERE active=1 GROUP BY state"))
        newest = c.execute("SELECT MAX(ts) FROM conditions").fetchone()[0]
    import conditions as cmod
    ccpts = []
    for x in cc:
        if x["status"] in cmod.CAR_RELEVANT or x["status"] == "R-0":
            ccpts.append({"where": f'{x["route"]} {x["where"]} {x["dir"]}', "status": x["status"],
                          "label": cmod.CC.get(x["status"], x["status"]), "since": x["since"]})
    # chain-control coordinates come from the feed snapshot; re-read them from the cached district files
    out = {"routes": routes, "watched_routes": sorted(watched), "cameras": cams, "chain_controls": ccpts, "catalog": n_cat,
           "official": mapdata.official_freshness(newest, time.time())}
    if is_admin_request(request):
        out.update(watches=watches, health=health_)
    else:  # anonymous: no host/machine details or watch internals, just whether the data is flowing
        out.update(watches=[], health={"status": "OK" if health_.get("collector_alive") else "DELAYED",
                                       "collector_alive": health_.get("collector_alive"), "collector_heartbeat": health_.get("collector_heartbeat")})
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


async def api_cc_points(request):
    """Chain-control checkpoints with coordinates for watched routes (live from the cached Caltrans feed)."""
    import conditions as cmod
    out = []
    with contextlib.closing(db()) as c:
        watched = sorted({w["target"] for w in c.execute("SELECT target FROM watches WHERE kind='route'")})
    seen = set()
    for k in watched:
        meta = lib.load_routes().get(k, {})
        if "CA" not in meta.get("states", []):
            continue
        for d in meta.get("caltrans_districts", []):
            try:
                recs = lib.caltrans("cc", d)
            except Exception:  # noqa: BLE001
                continue
            for r in recs:
                L, s = r["location"], r.get("statusData", {})
                key = (L["locationName"], L.get("direction"))
                if key in seen:
                    continue
                seen.add(key)
                try:  # Caltrans sends 'Not Reported' for some checkpoints' coordinates: skip those, don't 500
                    lat, lon = float(L["latitude"]), float(L["longitude"])
                except (KeyError, TypeError, ValueError):
                    continue
                out.append({"lat": lat, "lon": lon, "status": s.get("status"),
                            "label": cmod.CC.get(s.get("status"), s.get("status")), "where": f'{L["route"]} {L["locationName"]} {L.get("direction", "")}'})
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


async def api_requests(request):
    """GET: list requests (JSON). POST {kind: feature|data_source, title, details, why?, url?, route?, priority?}: file one.
    Admin only (bearer token)."""
    if request.method == "GET":
        with contextlib.closing(db()) as c:
            sync_changelog(c)
            rs = [dict(r) for r in c.execute("SELECT * FROM requests ORDER BY ts DESC LIMIT 200")]
        return JSONResponse(rs)
    try:
        b = await request.json()
        if b.get("kind") not in ("feature", "data_source"):
            return JSONResponse({"error": "kind must be feature or data_source"}, 400)
        rid, dup = _file_request(b["kind"], b.get("title"), b.get("details"), b.get("why"), b.get("url", ""), b.get("route", ""),
                                 b.get("priority", "normal"), client=CLIENT.get() if CLIENT.get() != "local" else "api")
        return JSONResponse({"id": rid, "duplicate": dup}, 200 if dup else 201)
    except (ValueError, KeyError, TypeError) as e:
        return JSONResponse({"error": str(e)}, 400)


async def api_changelog(request):
    """GET ?since=YYYY-MM-DD|days&kind=&request_id=&limit= -> changelog entries (JSON), newest first."""
    q = request.query_params
    rows = await anyio.to_thread.run_sync(lambda: _changelog_rows(q.get("since", ""), q.get("kind", ""),
                                                                  int(q.get("request_id") or 0), int(q.get("limit") or 200)))
    return JSONResponse(rows)


# =============================== demand (lazy: service/demand.py may not exist yet) ===============================

_demand_mod = {"mod": None, "checked": 0.0}
DEMAND_KINDS = ("route", "region", "pass", "camera")  # camera: someone opened it (Worker /cam/<id>/latest)


def _demand():
    """service/demand.py if present (re-checked at most once a minute), else None."""
    if _demand_mod["mod"] is None and time.time() - _demand_mod["checked"] > 60:
        _demand_mod["checked"] = time.time()
        try:
            import demand  # noqa: PLC0415
            _demand_mod["mod"] = demand
        except ImportError:
            pass
    return _demand_mod["mod"]


def touch_demand(kind: str, key: str) -> bool:
    """Record that someone asked about a route/region/pass (demand.touch). Never raises; False when not recorded."""
    m = _demand()
    f = getattr(m, "touch", None) if m else None
    if not f or not key:
        return False
    try:
        f(kind, key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"demand.touch({kind}, {key}) failed: {e}", file=sys.stderr)
        return False


def _demand_targets(args: dict) -> list[tuple[str, str]]:
    """(kind, key) pairs named by a public tool call's arguments: configured routes, known passes, regions."""
    out = []
    routes = lib.load_routes()
    for name in ("route", "routes"):
        for k in str(args.get(name) or "").split(","):
            if k.strip() in routes:
                out.append(("route", k.strip()))
    if args.get("pass_name"):
        pk, _ = resolve_pass(str(args["pass_name"]))
        if pk:
            out.append(("pass", pk))
    if args.get("region"):
        try:
            import regions as regmod  # noqa: PLC0415
            if any(r["key"] == args["region"] for r in regmod.load_regions()):
                out.append(("region", str(args["region"])))
        except Exception:  # noqa: BLE001
            pass
    return out


def _touch_from_args(args: dict) -> None:
    try:
        for kind, key in _demand_targets(args):
            touch_demand(kind, key)
    except Exception as e:  # noqa: BLE001  (demand bookkeeping must never break a tool call)
        print(f"demand from tool args failed: {e}", file=sys.stderr)


# =============================== origin API for the Cloudflare Worker ===============================
# Every /internal/* path needs 'X-Scout-Origin-Key: $RW_ORIGIN_KEY' (constant-time compare). Anything else, including
# an unset RW_ORIGIN_KEY, gets a plain 404 so the endpoints are not advertised. Contract: docs/ORIGIN_API.md.

SNAPSHOT_CACHE_S = float(os.environ.get("RW_SNAPSHOT_CACHE_S", "30"))
WARM_CONDITIONS_S = 3 * 3600   # a route whose official conditions were collected this recently is warm
STORM_CONDITIONS_S = 6 * 3600  # chain controls / closures / NWS alerts in a snapshot this recent put a route in the storm set
SNAP_CAMERA_MAX_AGE_S = 6 * 3600
FRAME_PATH_RE = re.compile(r"^\d{8}/[A-Za-z0-9._~@:+-]{1,120}\.(?:jpe?g|png)$")
_snapshot_cache = {"ts": 0.0, "body": b"", "gz": b"", "lock": threading.Lock()}
_snap_geo_memo: dict = {}


def origin_ok(request) -> bool:
    want = os.environ.get("RW_ORIGIN_KEY", "")
    got = request.headers.get("x-scout-origin-key", "")
    return bool(want) and hmac.compare_digest(got.encode(), want.encode())


def _iso(ts) -> str | None:
    if ts in (None, "", 0):
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))
    except (TypeError, ValueError):
        return str(ts)


def _geom_fresh(key: str, meta: dict) -> bool:
    """True when the route's geometry is in the local cache and fresh, so building it makes no OSRM call."""
    try:
        wps = lib.route_waypoints(meta, key)
        tag = hashlib.sha1(";".join(f"{x:.5f},{y:.5f}" for x, y in wps).encode()).hexdigest()[:8]
        p = os.path.join(lib.CACHE, f"route_{key}_{tag}.json")
        return os.path.exists(p) and time.time() - os.path.getmtime(p) < 7 * 86400 - 3600
    except Exception:  # noqa: BLE001
        return False


def _fresh_routes() -> dict:
    """{key: lib.Route} for configured routes whose geometry is cached (never fetches)."""
    out = {}
    for k, m in lib.load_routes().items():
        if _geom_fresh(k, m):
            try:
                out[k] = _route_obj(k)
            except Exception:  # noqa: BLE001
                pass
    return out


def _snap_passes(fresh: dict) -> list[dict]:
    """PassInfo list: every known pass with the configured routes over it (cached geometry only, memoised)."""
    mk = tuple(sorted(fresh))
    if _snap_geo_memo.get("k") == mk:
        return _snap_geo_memo["v"]
    out = []
    for pk, p in _passes().items():
        ll = p.get("ll")
        if not ll:
            continue
        rs = []
        for k, r in fresh.items():
            try:
                off, mi = r.locate((ll[1], ll[0]))
            except Exception:  # noqa: BLE001
                continue
            if off <= p.get("max_off_mi", PASS_MAX_OFF_MI):
                rs.append({"route": k, "mi": round(mi, 1), "off_mi": round(off, 2)})
        rs.sort(key=lambda x: x["off_mi"])
        out.append({"key": pk, "name": p.get("name", pk), "hwy": p.get("hwy"), "region": p.get("region"), "lat": ll[0], "lon": ll[1],
                    "seasonal": bool(p.get("seasonal")), "aliases": p.get("aliases", []), "keywords": p.get("keywords", []), "routes": rs})
    _snap_geo_memo.update(k=mk, v=out)
    return out


def _wx_point(row, now_h: str) -> dict | None:
    h = json.loads(row["data"])
    idx = [i for i, t in enumerate(h.get("time", [])) if t >= now_h]
    if not idx:
        return None

    def v(name, i):
        a = h.get(name) or []
        return a[i] if i < len(a) else None
    i0 = idx[0]
    code, snow, precip, temp = v("weather_code", i0), v("snowfall", i0) or 0, v("precipitation", i0) or 0, v("temperature_2m", i0)
    if snow >= 0.01 or (code is not None and (71 <= code <= 77 or code in (85, 86))):
        sky = "snowing"
    elif code in (56, 57, 66, 67):
        sky = "freezing rain"
    elif precip >= 0.01 or (code is not None and (51 <= code <= 67 or code in (80, 81, 82))):
        sky = "raining"
    else:
        sky = None
    vis = [x for x in (_vis_m(h, i) for i in idx[:12]) if x is not None]
    return {"mi": round(row["mi"], 1), "elev_ft": None if row["elev_ft"] is None else round(row["elev_ft"]),
            "lat": row["lat"], "lon": row["lon"], "now": sky, "temp_f": None if temp is None else round(temp),
            "snow_next_12h_in": round(sum((v("snowfall", i) or 0) for i in idx[:12]), 1),
            "snow_next_24h_in": round(sum((v("snowfall", i) or 0) for i in idx[:24]), 1),
            "max_gust_next_12h_mph": round(max([(v("wind_gusts_10m", i) or 0) for i in idx[:12]] or [0])),
            "min_visibility_mi": round(min(vis) / 1609.34, 1) if vis else None}


def _snap_weather(c, key: str, pass_pts: list[tuple[str, float]]) -> dict | None:
    """Forecast at the points nearest each pass on the route, plus hazard points (snow/gusts/low visibility), max 20."""
    rows = c.execute("SELECT * FROM weather WHERE route=? AND ts=(SELECT MAX(ts) FROM weather WHERE route=?) ORDER BY mi", (key, key)).fetchall()
    if not rows:
        return None
    now_h = time.strftime("%Y-%m-%dT%H:00", time.gmtime())
    pts, named = {}, {}
    for name, mi in pass_pts:
        best = min(rows, key=lambda r: abs(r["mi"] - mi))
        if abs(best["mi"] - mi) <= 15:
            named.setdefault(best["mi"], name)
    for r in rows:
        p = _wx_point(r, now_h)
        if not p:
            continue
        hazard = (p["snow_next_24h_in"] or 0) >= 0.5 or (p["max_gust_next_12h_mph"] or 0) >= 40 or (
            p["min_visibility_mi"] is not None and p["min_visibility_mi"] < 1) or p["now"]
        if r["mi"] in named:
            pts[r["mi"]] = {**p, "name": named[r["mi"]]}
        elif hazard:
            pts[r["mi"]] = p
    if not pts:  # nothing notable: the three highest points so the page still shows something
        for r in sorted(rows, key=lambda r: -(r["elev_ft"] or 0))[:3]:
            p = _wx_point(r, now_h)
            if p:
                pts[r["mi"]] = p
    keep = sorted(pts.values(), key=lambda p: ("name" not in p, -(p["snow_next_24h_in"] or 0)))[:20]
    return {"checked_ts": rows[0]["ts"], "points": sorted(keep, key=lambda p: p["mi"])}


def _snap_frame(r, pre: str = "") -> dict | None:
    if r[pre + "ts"] is None:
        return None
    return {"path": r[pre + "path"], "ts": r[pre + "ts"], "usable": bool(r[pre + "usable"]), "confidence": r[pre + "confidence"] or "normal",
            "flags": [f for f in (r[pre + "flags"] or "").split(",") if f], "surface": r[pre + "surface"], "bytes": r[pre + "bytes"]}


def _snap_cameras(c, key: str, now: float) -> list[dict]:
    rows = c.execute("""
        SELECT rc.cam_id, rc.mi, rc.off_mi, COALESCE(rc.kind, 'route') kind, cam.name, cam.road, cam.state, cam.lat, cam.lon,
               f.path, f.ts, f.usable, f.confidence, f.flags, f.surface, f.bytes,
               g.path g_path, g.ts g_ts, g.usable g_usable, g.confidence g_confidence, g.flags g_flags, g.surface g_surface, g.bytes g_bytes
        FROM route_cameras rc JOIN cameras cam ON cam.id = rc.cam_id
        JOIN frames f ON f.id = (SELECT id FROM frames WHERE cam_id = rc.cam_id ORDER BY ts DESC LIMIT 1)
        LEFT JOIN frames g ON g.id = (SELECT id FROM frames WHERE cam_id = rc.cam_id AND usable = 1 AND path IS NOT NULL ORDER BY ts DESC LIMIT 1)
        WHERE rc.route = ? AND rc.off_mi <= 1.0 AND f.ts > ? ORDER BY rc.mi, COALESCE(rc.kind, 'route') = 'nearby'""",
        (key, now - SNAP_CAMERA_MAX_AGE_S)).fetchall()
    out = []
    for r in rows:
        latest = _snap_frame(r)
        if latest and not latest["path"]:
            latest["path"] = None
        out.append({"id": r["cam_id"], "name": clean_name(r["name"]), "road": r["road"] or "", "state": r["state"],
                    "route_mile": None if r["mi"] is None else round(r["mi"], 1), "off_mi": None if r["off_mi"] is None else round(r["off_mi"], 2),
                    "lat": r["lat"], "lon": r["lon"], "latest_frame": latest, "last_good_frame": _snap_frame(r, "g_"),
                    # nearby = a town street camera near the route, not on its highway (service/routematch.py): show it
                    # after the on-route cameras and never use it as the route's evidence
                    "kind": r["kind"], "on_route": r["kind"] == "route"})
        if r["kind"] == "nearby":
            out[-1]["caption"] = routematch.nearby_caption(r["name"], clean_name, r["road"])
    return out


def _route_sets(c, now: float) -> tuple[set, set]:
    """(warm, storm) route keys. warm: watched, recently collected, or warm per service/demand.py.
    storm: the latest recent snapshot has car-relevant chain controls, an active closure or an NWS alert."""
    m = _demand()
    auto = tuple(getattr(m, "AUTO_WATCH_NOTES", ())) if m else ()
    # Standing corridor:/trip: watches from config/routes.json do not make a route warm (demand.py decides that).
    warm = {w["target"] for w in c.execute("SELECT target, note FROM watches WHERE kind='route' AND (expires_at IS NULL OR expires_at > ?)", (now,))
            if not (auto and str(w["note"] or "").startswith(auto))}
    warm |= {r["route"] for r in c.execute("SELECT DISTINCT route FROM conditions WHERE ts > ?", (now - WARM_CONDITIONS_S,))}
    f = getattr(m, "warm_routes", None) if m else None
    if f:
        try:
            warm |= {k for k in (f(c, now) or {}) if isinstance(k, str)}  # demand.warm_routes(c, now) -> {route: why}
        except Exception as e:  # noqa: BLE001
            print(f"demand.warm_routes failed: {e}", file=sys.stderr)
    storm = set()
    for r in c.execute("""SELECT route, worst, n_alerts FROM conditions c1 WHERE ts > ?
                          AND ts = (SELECT MAX(ts) FROM conditions c2 WHERE c2.route = c1.route)""", (now - STORM_CONDITIONS_S,)):
        if (r["worst"] and str(r["worst"]).lower() not in ("none", "r-0", "")) or (r["n_alerts"] or 0) > 0:
            storm.add(r["route"])
    return warm, storm


def _status_norm(s) -> str | None:
    if s is None:
        return None
    s = str(s).strip()
    if s.upper().startswith("CLOSED"):
        return "CLOSED"
    return s if s in ("R-1", "R-2", "R-3", "HT") else "none"


def _snap_route(c, key: str, meta: dict, route_obj, pass_pts, now: float) -> dict:
    cond = c.execute("SELECT * FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
    d = json.loads(cond["data"]) if cond else {}
    # a checkpoint's newest record 'RC' (closed to traffic) is a CLOSED checkpoint for the Worker; superseded records stay as is
    newest: dict = {}
    for i, x in enumerate(d.get("chain_controls", [])):
        k = (_hwy_num(x.get("route")), _cmp(x.get("where")), _dir1(x.get("dir")))
        if k not in newest or str(x.get("since") or "") > str(d["chain_controls"][newest[k]].get("since") or ""):
            newest[k] = i
    cc = [{"status": "CLOSED" if x.get("status") == "RC" and i in newest.values() else (x.get("status") or "R-0"), "mi": x.get("mi"),
           "road": str(x.get("route") or ""), "location": x.get("where") or "",
           "dir": x.get("dir") or "", "since": (x.get("since") or "").strip() or None, "lat": x.get("lat"), "lon": x.get("lon")}
          for i, x in enumerate(d.get("chain_controls", []))]
    # Caltrans highway text report closures (direction + place), so the Worker can say where and which way it is closed
    hw_names = {_hwy_num(x.get("route")): str(x.get("route")) for x in d.get("chain_controls", []) if _hwy_num(x.get("route"))}
    closures = []
    for n, items in (d.get("caltrans_items") or {}).items():
        hwy = hw_names.get(n, n)
        for o in _hwy_closures({"chain_controls": d.get("chain_controls", []), "caltrans_items": {n: items}}, hwy):
            if o["source"] != "Caltrans highway report":
                continue
            closures.append({"type": "CLOSED", "full": True, "active_now": True, "mi": o["mi"], "road": hwy,
                             "location": re.sub(r"^(at|in|from|near|between|on)\s+(the\s+)?", "", o["place"], flags=re.I),
                             "place": o["place"], "reason": o["reason"], "dir": o["dir"] or "", "source": o["source"],
                             "mountain": bool(o.get("mountain")), "start": None, "end": None, "text": o["text"][:300]})
    for x in d.get("closures", []):
        typ = str(x.get("type") or "")
        if not (typ == "FEED_DOWN" or x.get("active_now") or ((x.get("start") or 0) < now + 36 * 3600 and (x.get("end") or 1e12) > now)):
            continue
        full = typ.lower().startswith("full") or (bool(x.get("lanes")) and str(x.get("lanes")) == str(x.get("of_lanes")))
        closures.append({"type": typ, "full": full, "active_now": bool(x.get("active_now")), "mi": x.get("mi"), "road": str(x.get("route") or ""),
                         "location": x.get("where") or "", "dir": x.get("dir") or "", "start": _iso(x.get("start")), "end": _iso(x.get("end")),
                         "text": " ".join(str(t) for t in (x.get("work"), x.get("delay") and f"delay {x['delay']}") if t)})
    alerts = [{"event": a.get("event", ""), "headline": a.get("headline", ""), "severity": a.get("severity"),
               "from_mi": a.get("from_mi"), "to_mi": a.get("to_mi"), "ends": a.get("ends")} for a in d.get("nws_alerts", [])]
    feed_down = any(x["status"] == "FEED_DOWN" for x in cc) or any(x["type"] == "FEED_DOWN" for x in closures)
    try:
        sources = store.kv_get(c, f"prov:conditions:{key}") or []
    except Exception:  # noqa: BLE001
        sources = []
    src_status = [{"source": s.get("source"), "fetched_at": s.get("fetched_at"), "via": s.get("via"), "errors": (s.get("errors") or [])[:3]}
                  for s in sources if isinstance(s, dict)]
    return {"key": key, "label": meta.get("name", key), "kind": meta.get("kind"), "states": meta.get("states", []),
            "miles": round(route_obj.miles) if route_obj else None,
            "official": bool(cond) and not (cc and all(x["status"] == "FEED_DOWN" for x in cc)),
            "checked_ts": cond["ts"] if cond else None, "worst": _status_norm(cond["worst"]) if cond else None,
            "worst_reason": d.get("worst_reason"), "feed_down": feed_down,
            "chain_controls": cc, "closures": closures, "alerts": alerts,
            "incidents": [{"mi": i.get("mi"), "type": i.get("type", ""), "road": i.get("road", ""), "desc": (i.get("desc") or "")[:240]}
                          for i in d.get("incidents", [])][:15],
            "weather": _snap_weather(c, key, pass_pts), "cameras": _snap_cameras(c, key, now), "sources": src_status}


def build_snapshot() -> dict:
    """The Worker's whole view of Scout, from the DB and local caches only (never calls an upstream)."""
    now = time.time()
    routes_cfg = lib.load_routes()
    fresh = _fresh_routes()
    passes = _snap_passes(fresh)
    pass_pts: dict[str, list] = {}
    for p in passes:
        for r in p["routes"]:
            pass_pts.setdefault(r["route"], []).append((p["name"], r["mi"]))
    try:
        import regions as regmod  # noqa: PLC0415
        regions_ = regmod.load_regions()
    except Exception:  # noqa: BLE001
        regions_ = []
    with contextlib.closing(ro_db()) as c:
        warm, storm = _route_sets(c, now)
        hot = [k for k in routes_cfg if k in warm or k in storm]
        routes = []
        for k in hot:
            try:
                routes.append(_snap_route(c, k, routes_cfg[k], fresh.get(k), pass_pts.get(k, []), now))
            except Exception as e:  # noqa: BLE001  (one bad snapshot row must not take the whole feed down)
                print(f"snapshot: route {k} failed: {e}", file=sys.stderr)
        hb = store.kv_get(c, "heartbeat", None)
    names = [s["name"] for s in lib.SOURCES]
    return {"schema_version": 1, "generated_at": _iso(now), "generated_ts": round(now), "collector_heartbeat_ts": hb,
            "routes": routes,
            "cold": [{"key": k, "label": m.get("name", k), "states": m.get("states", [])} for k, m in routes_cfg.items() if k not in hot],
            "storm": sorted(storm), "regions": regions_, "passes": passes,
            "data_sources": [{"name": s["name"], "what": s.get("provides", ""), "url": s.get("home")} for s in lib.SOURCES],
            "attribution": ("Official road conditions, chain controls, closures and camera images come from the state DOTs; "
                            "alerts from the National Weather Service; forecasts from NWS and Open-Meteo. Scout summarises them and "
                            "is not an official source. Sources: " + "; ".join(names))}


def snapshot_bytes() -> tuple[bytes, bytes]:
    """(json, gzipped json), rebuilt at most every SNAPSHOT_CACHE_S; concurrent callers share one build."""
    import gzip  # noqa: PLC0415
    sc = _snapshot_cache
    with sc["lock"]:
        if sc["body"] and time.time() - sc["ts"] < SNAPSHOT_CACHE_S:
            return sc["body"], sc["gz"]
        body = json.dumps(build_snapshot(), separators=(",", ":"), default=str).encode()
        sc.update(ts=time.time(), body=body, gz=gzip.compress(body, 6))
        return body, sc["gz"]


async def internal_snapshot(request):
    body, gz = await anyio.to_thread.run_sync(snapshot_bytes)
    hdr = {"Cache-Control": f"public, max-age={int(SNAPSHOT_CACHE_S)}", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(gz, media_type="application/json", headers={**hdr, "Content-Encoding": "gzip"})
    return Response(body, media_type="application/json", headers=hdr)


def _camera_known(cam_id: str) -> bool:
    with contextlib.closing(ro_db()) as c:
        return c.execute("SELECT 1 FROM cameras WHERE id=? AND active=1", (cam_id,)).fetchone() is not None


async def internal_demand(request):
    try:
        b = await request.json()
        kind, key = str(b.get("kind", "")), str(b.get("key", ""))
    except (ValueError, AttributeError):
        return JSONResponse({"error": "body must be JSON {kind, key}"}, 400)
    if kind not in DEMAND_KINDS:
        return JSONResponse({"error": f"kind must be one of {', '.join(DEMAND_KINDS)}"}, 400)
    known = {"route": lambda: key in lib.load_routes(), "pass": lambda: key in _passes(),
             "region": lambda: any(r["key"] == key for r in __import__("regions").load_regions()),
             "camera": lambda: _camera_known(key)}[kind]
    try:
        ok = known()
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return JSONResponse({"error": f"unknown {kind} {key!r}"}, 404)
    recorded = await anyio.to_thread.run_sync(touch_demand, kind, key)
    return JSONResponse({"ok": True, "kind": kind, "key": key, "recorded": recorded}, 202)


async def internal_resolve(request):
    """POST {origin, destination} -> an ad-hoc drive for the Worker's watch_route (service/resolve.py)."""
    try:
        b = await request.json()
        o, d = str(b.get("origin", "")), str(b.get("destination", ""))
    except (ValueError, AttributeError):
        return JSONResponse({"error": "body must be JSON {origin, destination}"}, 400)
    import resolve as _resolve  # noqa: PLC0415
    try:
        return JSONResponse(await anyio.to_thread.run_sync(_resolve.resolve, o, d))
    except ValueError as e:
        return JSONResponse({"error": str(e)[:300]}, 404)
    except Exception:  # noqa: BLE001  (router or geocoder down)
        return JSONResponse({"error": "Scout couldn't route that drive right now."}, 503)


async def internal_frame(request):
    """Worker origin: /internal/frame/<path> where path is a stored frame or a variant path (<stem>.w320.webp)."""
    path = request.path_params["path"]
    ref = campage.parse_frame_path(path)
    if not ref:
        return Response("not found", 404)
    return await _frame_response(request, ref)


def _usage() -> dict | None:
    f = getattr(lib, "usage_report", None)
    if not f:
        return None
    try:
        u = f()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    try:  # camera fetch scheduler: queue depth, waits, per-host rate / errors / breakers (service/camqueue.py)
        import camqueue
        with contextlib.closing(ro_db()) as c:
            u["camera_queue"] = camqueue.read_metrics(c)
    except Exception as e:  # noqa: BLE001
        u["camera_queue"] = {"error": str(e)[:200]}
    return u


async def internal_usage(request):
    u = await anyio.to_thread.run_sync(_usage)
    return JSONResponse(u if u is not None else {"error": "usage_report not available (tools/lib.py)"}, headers={"Cache-Control": "no-store"})


FEEDBACK_ARG_KEYS = ("kind", "message", "route", "pass_name", "location", "camera_id", "contact", "origin", "destination",
                     "name", "why", "region_or_state", "what")


async def internal_feedback(request):
    """POST {tool, anon_id, ...tool args} from the Worker's report_issue / request_route / request_data. anon_id is the
    Worker's daily-rotating salted hash (never an IP). 201 {ok, id, text, matched_routes} | 400/429 {error}."""
    try:
        b = await request.json()
        if not isinstance(b, dict):
            raise ValueError
    except ValueError:
        return JSONResponse({"error": "body must be a JSON object"}, 400)
    tool = str(b.get("tool", ""))
    args = {k: b[k] for k in FEEDBACK_ARG_KEYS if isinstance(b.get(k), (str, int, float))}
    anon = "w:" + feedback.clean(b.get("anon_id"), 32) if b.get("anon_id") else "w:anon"

    def go():
        with contextlib.closing(db()) as c:
            return feedback.submit(c, tool, args, anon, "worker", touch=touch_demand)
    try:
        out = await anyio.to_thread.run_sync(go)
    except feedback.FeedbackError as e:
        return JSONResponse({"error": str(e)}, e.status, headers={"Cache-Control": "no-store"})
    return JSONResponse({"ok": True, **out}, 201, headers={"Cache-Control": "no-store"})


async def internal_feedback_summary(request):
    """GET: counts + the latest open items for the local ops dashboard (no contact, no anon ids)."""
    def go():
        with contextlib.closing(db()) as c:
            return feedback.list_items(c, "open", "", 20, include_private=False)
    return JSONResponse(await anyio.to_thread.run_sync(go), headers={"Cache-Control": "no-store"})


# =============================== region pages (fallback until the Worker serves them) ===============================

REGION_CACHE = {"Cache-Control": "public, max-age=120"}


STATE_NAMES = lib.STATE_NAMES


# Nationwide sources shown on the homepage, in display order, with plain-language "what it gives you".
NATIONWIDE = [
    ("nws", "National Weather Service (api.weather.gov)", "Winter storm watches, warnings and advisories; forecasts"),
    ("wssi", "NOAA Winter Storm Severity Index", "How severe a storm's impact will be, days 1 to 7"),
    ("hrrr_nbm", "NOAA HRRR and National Blend of Models", "Hourly snowfall, ice and visibility near passes"),
    ("open_meteo", "Open-Meteo", "Hourly forecasts along a route from GFS, ECMWF, ICON and GEM"),
    ("mrms_radar", "NOAA MRMS and NEXRAD radar", "Current precipitation and snow along a route"),
    ("synoptic", "Synoptic Data road weather stations", "Pavement and air temperature from roadside sensors"),
    ("avalanche", "avalanche.org", "Avalanche danger where a road crosses a forecast zone"),
    ("osrm", "OSRM on OpenStreetMap", "Route lines and drive times"),
    ("open_meteo_geo", "Open-Meteo geocoding (GeoNames)", "Place names to locations"),
    ("supercharge_info", "supercharge.info", "Tesla Supercharger locations"),
    ("census_states", "US Census Bureau state boundaries", "Which states a drive crosses"),
]


def nationwide_sources():
    """Exact nationwide sources, linked to their home pages. Keyed sources appear only when their key is set."""
    by_id = {s["id"]: s for s in lib.SOURCES}
    out = []
    for sid, name, what in NATIONWIDE:
        src = by_id.get(sid)
        if not src:
            continue
        if sid == "synoptic" and not os.environ.get("SYNOPTIC_TOKEN"):
            continue
        out.append({"id": sid, "name": name, "provides": what, "url": src.get("home", "")})
    out.append({"id": "openfreemap", "name": "OpenFreeMap", "provides": "Map tiles on the live map",
                "url": "https://openfreemap.org/"})
    out.append({"id": "osm_fuel", "name": "OpenStreetMap contributors (ODbL), via Overpass",
                "provides": "Gas station locations and posted hours", "url": "https://www.openstreetmap.org/copyright"})
    out.append({"id": "driver_reports", "name": "Scout drivers' reports",
                "provides": "Temporary, unverified reports of closed or out-of-fuel stations and offline or full chargers", "url": ""})
    return out


def coverage_report() -> dict:
    """Public coverage by state, straight from config/providers.json and key presence (never secrets):
    live = polled now; coming = official API needs a key Scout is waiting on; off = disabled.
    'key' (only when status is coming): 'key pending' = requested, not issued yet; 'needs key' = not requested, or
    approved but not installed on this server. 'reason' (only when off): why, from the config (e.g. robots.txt)."""
    import providers as pmod  # noqa: PLC0415  (tools/ is on sys.path)
    out = []
    for key, pv in sorted(lib.providers().items()):
        if key.startswith("_"):
            continue
        status = ("off" if pmod.skip_reason(pv) == "disabled" or pv.get("blocked_from_server")
                  else "coming" if pmod.missing_key(pv) else "live")
        extra = {}
        if status == "coming":
            extra["key"] = "key pending" if pv.get("key_status") == "pending" else "needs key"
        elif status == "off" and pv.get("disabled_reason"):
            extra["reason"] = pv["disabled_reason"]
        for st in pv.get("states") or [key]:
            out.append({"state": st, "name": STATE_NAMES.get(st, st), "source": pv.get("label", key),
                        "layers": [x.replace("_", " ") for x in pv.get("supplies", [])], "status": status, **extra})
    nationwide = nationwide_sources()
    return {"states": sorted(out, key=lambda r: r["name"]), "nationwide": nationwide, "generated_at": lib._iso(time.time())}


async def api_coverage(request):
    return JSONResponse(await anyio.to_thread.run_sync(coverage_report), headers={"Cache-Control": "public, max-age=300"})


async def region_page(request):
    import regions as regmod  # noqa: PLC0415
    key = request.path_params["key"]
    reg = next((r for r in regmod.load_regions() if campage.pub_key(r["key"]) == key), None)
    if not reg:
        return HTMLResponse(regmod.render_error(PUBLIC_URL), 404)
    page = await anyio.to_thread.run_sync(lambda: regmod.render_region(store.DB, reg, PUBLIC_URL, sign=frame_url))
    return HTMLResponse(page, headers=REGION_CACHE)


async def regions_index(request):
    return RedirectResponse("/routes", 301)


_og_lock = threading.Lock()


async def og_image(request):
    """Reuse the scheduled JPEG if present, generating cold cards once per refresh window."""
    import og
    import regions
    key = request.path_params.get("key")
    region = next((r for r in regions.load_regions() if campage.pub_key(r["key"]) == key), None)
    if key and not region:
        return Response(status_code=404)
    name = f"og-{region['key']}.jpg" if region else "og.jpg"
    path = os.path.join(store.DATA, "og", name)

    def ensure():
        with _og_lock:
            if not os.path.isfile(path) or time.time() - os.path.getmtime(path) > 300:
                og.generate_og(store.DB, store.FRAMES, path, region)

    await anyio.to_thread.run_sync(ensure)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=300"})


async def dashboard(request):
    import regions
    config = json.dumps(mapdata.map_regions(regions.load_regions())).replace("<", r"\u003c")
    with open(os.path.join(HERE, "dashboard.html")) as f:
        return HTMLResponse(re.sub(r"/\*REGIONS\*/.*?/\*ENDREGIONS\*/", lambda _: config,
                                   f.read().replace('<a href="/regions">Regions</a>', '<a href="/routes">Routes</a>'), flags=re.S))


LANDING_PLACEHOLDER = f"""<!doctype html><html><head><meta charset="utf-8"><title>{BRAND}</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head><body style="font-family:system-ui;max-width:40rem;margin:3rem auto;padding:0 1rem">
<h1>{BRAND}</h1><p>Live winter road and mountain-pass conditions for AI assistants.</p>
<p>Add this MCP connector URL to Grok, ChatGPT or Claude: <code>{{url}}/mcp</code> (no sign-in needed).</p>
<p><a href="/map">Live map</a></p></body></html>"""


async def landing(request):
    try:
        page = open(os.path.join(HERE, "landing.html"), encoding="utf-8").read()
        api = rest_api.Api(sys.modules[__name__])
        return HTMLResponse(page.replace("https://scout.danielsinclair.me", api.base)
                            .replace("<!--AGENTS-->", rest_api.mdhtml.md_to_html(api.agents_md())[0]))
    except OSError:
        return HTMLResponse(LANDING_PLACEHOLDER.replace("{url}", PUBLIC_URL))


async def favicon(request):
    return Response(status_code=204)


# =============================== camera pages: /cam/<id>/latest.jpg, /cams, /cams.json, camera_page ===============================

def frame_url_pub(orig: str) -> str:
    """Immutable public frame URL without underscores (campage.pub_path); the signature covers the stored path."""
    return f"{PUBLIC_URL}/f/{sign(orig)}/{campage.pub_path(orig)}"


def _snapshot_dict() -> dict:
    return json.loads(snapshot_bytes()[0])


_DRIVES: dict = {}
DRIVE_LOOKUPS_PER_MIN = float(os.environ.get("RW_DRIVE_LOOKUPS_PER_MIN", "20"))  # uncached from/to lookups (each geocodes)
_drive_bucket = TokenBucket(DRIVE_LOOKUPS_PER_MIN)
DRIVE_BUSY = "Too many new drive lookups right now; try again in a minute, or ask by route or pass name."


def _match_drive(origin: str, destination: str) -> dict:
    """Cached a day (errors 60 s); uncached lookups share one global bucket so the geocoder quota can't be drained."""
    k = (campage.norm(origin)[:80], campage.norm(destination)[:80])
    hit = _DRIVES.get(k)
    if hit and time.time() - hit[0] < (60 if "error" in hit[1] else 86400):
        return hit[1]
    if _drive_bucket.take("all"):
        return {"error": DRIVE_BUSY, "busy": True}
    out = campage.match_drive(origin[:80], destination[:80])
    if len(_DRIVES) > 500:
        _DRIVES.clear()
    _DRIVES[k] = (time.time(), out)
    return out



def camera_payload(q: dict, tool_max: int | None = None) -> dict:
    snap = _snapshot_dict()
    drive, err = None, None
    if q.get("from") and q.get("to") and not q.get("ids"):
        m = _match_drive(q["from"], q["to"])
        drive, err = (None, m["error"]) if "error" in m else (m, None)
    now = time.time()
    if err:
        sel = {"kind": "drive", "key": "", "title": f'{q["from"]} to {q["to"]}', "where": "", "picks": [], "center": None,
               "direction": None, "error": err}
    else:
        sel = campage.select_cameras(snap, q, now, _passes(), drive)
    if sel.get("warming"):
        try:
            touch_demand(sel["warming"]["kind"], sel["warming"]["key"])
        except Exception:  # noqa: BLE001
            pass
    return campage.build_payload(snap, sel, q, PUBLIC_URL, frame_url_pub, now, tool_max)


def _cam_query(qp) -> dict:
    g = lambda k, n=120: (qp.get(k) or "")[:n] or None  # noqa: E731
    return {"route": g("route"), "pass": g("pass"), "region": g("region"), "ids": g("ids", 2000),
            "from": g("from", 80), "to": g("to", 80), "dir": g("dir"), "max": qp.get("max")}


async def cam_latest(request):
    """GET /cam/<id>/latest[.jpg|.webp|.avif|.png][?w=&format=]: 302 to the newest usable frame (60 s), CORS-open."""
    cid, name = request.path_params["cid"], request.path_params["name"]
    m = re.fullmatch(r"latest(?:\.(jpe?g|webp|avif|png))?", name)
    hdr = {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=60"}
    if not m or not re.fullmatch(r"[A-Za-z0-9.~@:+-]{1,120}", cid):
        return Response("not found", 404, headers=hdr)
    ids = campage.internal_ids(cid)

    def q():
        with contextlib.closing(ro_db()) as c:
            return c.execute(f"""SELECT path FROM frames WHERE cam_id IN ({",".join("?" * len(ids))}) AND usable=1 AND path IS NOT NULL
                                 AND ts > ? ORDER BY ts DESC LIMIT 1""", (*ids, time.time() - campage.MAX_FRAME_AGE_S)).fetchone()
    row = await anyio.to_thread.run_sync(q)
    if not row:
        return Response("no recent usable image for this camera", 404, headers=hdr)
    params = {}
    w = campage.snap_width(request.query_params.get("w"))
    if w:
        params["w"] = w
    fmt = request.query_params.get("format") or (m[1] if m[1] and m[1] not in ("jpg", "jpeg") else "")
    if fmt:
        params["format"] = fmt
    loc = frame_url_pub(row[0]) + ("?" + urllib.parse.urlencode(params) if params else "")
    return Response(status_code=302, headers={**hdr, "Location": loc})


async def cams_page(request):
    return HTMLResponse(campage.page_html(), headers={"Cache-Control": "public, max-age=300"})


async def cams_json(request):
    p = await anyio.to_thread.run_sync(camera_payload, _cam_query(request.query_params))
    etag = campage.payload_etag(p)
    hdr = {"ETag": etag, "Cache-Control": "public, max-age=30", "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "ETag"}
    if etag in [x.strip() for x in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=hdr)
    return JSONResponse(p, headers=hdr)

async def internal_drive_match(request):
    o, d = (request.query_params.get("from") or "")[:80], (request.query_params.get("to") or "")[:80]
    if not o or not d:
        return JSONResponse({"error": "from and to are required"}, 400)
    out = await anyio.to_thread.run_sync(_match_drive, o, d)
    if out.get("busy"):
        return JSONResponse({"error": out["error"]}, 429, headers={"Retry-After": "60"})
    return JSONResponse(out, 404 if "error" in out else 200)


@mcp.tool(public=True, structured_output=False)
def camera_page(route: Annotated[str, Field(description="route key or highway, e.g. i80, us50tahoe, 'I-80'")] = "",
                pass_name: Annotated[str, Field(description="pass as spoken, e.g. donner, echo summit, snoqualmie")] = "",
                region: Annotated[str, Field(description="region key or name, e.g. sierra-tahoe, cascades")] = "",
                camera_ids: Annotated[str, Field(description="comma-separated camera ids from a previous answer")] = "",
                from_place: Annotated[str, Field(description="drive start town, e.g. 'Reno, NV' (with to_place)")] = "",
                to_place: Annotated[str, Field(description="drive end town, e.g. 'Sacramento, CA' (with from_place)")] = "",
                direction: Annotated[str, Field(description="east | west | north | south: order cameras in the direction of travel")] = "",
                max_cameras: Annotated[int, Field(ge=1, le=40)] = campage.TOOL_MAX,
                include_images: Annotated[bool, Field(description="attach up to 4 images at native resolution (default false: URLs only, saves bandwidth)")] = False,
                ) -> CallToolResult:
    """Live road-camera PAGE for the driver, or the links to build your own. Returns page_url (a ready-made drive view: big current image, thumbnails of every camera in route order below to tap through and see ahead, nearest OFFICIAL chain-control status and weather per camera, auto-refresh every 60 s, Tesla-screen friendly) plus a JSON list of cameras with stable latest_image_url (/cam/<id>/latest.jpg, CORS-open, always the newest usable image) and immutable latest_frame_url. To show the driver, open page_url in the browser. To build your own HTML page, put latest_image_url in <img> tags and refresh every 60 s. Images are always the camera's native resolution (never resized; ?w= is ignored); ?format=avif|webp|jpeg|png|original picks the encoding (default: Accept header; the original bytes when a re-encode isn't smaller). Pick ONE of: pass_name (centres on the pass), route, region, camera_ids (comma list), or from_place + to_place for any drive (matched to the nearest route Scout covers). direction: east|west|north|south orders the cameras in the direction of travel. Images are attached only when include_images is true (max 4, native resolution). Official chain controls override what images look like."""
    q = {"route": route or None, "pass": pass_name or None, "region": region or None, "ids": camera_ids or None,
         "from": from_place or None, "to": to_place or None, "dir": direction or None}
    p = camera_payload(q, max(1, min(40, int(max_cameras))))
    lib.prov_stored("camera frames (DOT CCTV, polled by Scout)", max([c["frame_ts"] for c in p["cameras"] if c["frame_ts"]] or [time.time()]))
    content: list = [TextContent(type="text", text=campage.tool_text(p))]
    if include_images:
        import base64  # noqa: PLC0415
        total = 0
        for c in [x for x in p["cameras"] if x["latest_frame_url"]][:4]:
            ref = campage.parse_frame_path(c["latest_frame_url"].split("/f/", 1)[1].split("/", 1)[1])
            full = ref and campage.make_variant(store.FRAMES, VARIANTS, ref[0])  # native resolution, original bytes
            if not full:
                continue
            data = open(full, "rb").read()
            if len(data) > 200_000 or total + len(data) > 900_000:
                continue
            total += len(data)
            content += [TextContent(type="text", text=f'Image: {c["name"]}'),
                        ImageContent(type="image", data=base64.b64encode(data).decode(), mimeType=campage.MIME.get(full.rsplit(".", 1)[-1].lower(), "image/jpeg"))]
    bad = p["count"] == 0 and (p["speakable"].startswith("I don't know") or p["speakable"] == lib.ASK_ROUTE)
    return CallToolResult(content=content, structuredContent=p, isError=bad)


import mcp_skills  # noqa: E402
import rest_api  # noqa: E402

mcp_skills.register_resources(mcp)
mcp_skills.register_resources(mcp_public)


def build_app():
    pub = mcp_public.streamable_http_app()  # /mcp        (public, read-only tools)
    adm = mcp.streamable_http_app()         # /admin/mcp  (everything)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with mcp_public.session_manager.run(), mcp.session_manager.run():
            yield
    rest_routes, rest = rest_api.routes(sys.modules[__name__])  # /api/v1, /docs, *.md, llms.txt (before /r/{key})
    routes = [*rest_routes, *pub.router.routes, *adm.router.routes,
              HttpRoute("/health", health), HttpRoute("/favicon.ico", favicon), HttpRoute("/", landing), HttpRoute("/map", dashboard),
              HttpRoute("/api/state", api_state), HttpRoute("/api/coverage", api_coverage), HttpRoute("/api/chain-controls", api_cc_points),
              HttpRoute("/api/search", api_search),
              HttpRoute("/api/requests", api_requests, methods=["GET", "POST"]),
              HttpRoute("/api/changelog", api_changelog), HttpRoute("/f/{sig}/{path:path}", frame),
              HttpRoute("/cam/{cid}/{name}", cam_latest), HttpRoute("/cams", cams_page), HttpRoute("/cams.json", cams_json),
              HttpRoute("/internal/drive-match", internal_drive_match),
              # gzip: the self-hosted MapLibre bundle is ~940 KB raw, ~250 KB compressed (the Worker's edge compresses too).
              Mount("/static", app=GZipMiddleware(StaticFiles(directory=os.path.join(HERE, "static")), minimum_size=2048)),
              HttpRoute("/og.jpg", og_image), HttpRoute("/og/{key}.jpg", og_image),
              HttpRoute("/regions", regions_index), HttpRoute("/regions/", regions_index), HttpRoute("/r/{key}", region_page),
              HttpRoute("/internal/snapshot.json", internal_snapshot), HttpRoute("/internal/demand", internal_demand, methods=["POST"]), HttpRoute("/internal/resolve", internal_resolve, methods=["POST"]),
              HttpRoute("/internal/frame/{path:path}", internal_frame), HttpRoute("/internal/usage", internal_usage),
              HttpRoute("/internal/feedback", internal_feedback, methods=["POST"]),
              HttpRoute("/internal/feedback-summary", internal_feedback_summary)]
    async def not_found(request, exc):
        """Unknown paths get the dark error shell (links home and to /map), like the Worker; API-style paths stay plain."""
        if request.url.path.startswith(("/api/", "/internal/", "/mcp", "/admin", "/f/", "/cam/", "/og")):
            return Response("not found", 404)
        import regions as regmod  # noqa: PLC0415
        return HTMLResponse(regmod.render_error(PUBLIC_URL), 404, headers={"Cache-Control": "public, max-age=60"})

    app = Starlette(routes=routes, lifespan=lifespan, exception_handlers={404: not_found})
    app.add_middleware(rest_api.MarkdownLinkMiddleware, api=rest)  # innermost: Accept: text/markdown + Link rel=alternate
    app.add_middleware(mcp_events.EventsMiddleware)  # inner: events/* + capability advertisement
    app.add_middleware(Gate)                         # outer: auth + rate limits first
    app.add_middleware(analytics.AnalyticsMiddleware)  # outermost: counts page views / REST / frames / 429s (no-op without RW_POSTHOG_KEY)
    return app


if __name__ == "__main__":
    import uvicorn
    store.connect().close()
    # timeout_graceful_shutdown: open MCP streams (Events polls) would otherwise hold a restart for systemd's full
    # 90 s stop timeout, i.e. ~90 s of downtime per deploy. In-flight tool calls get 8 s, clients reconnect.
    uvicorn.run(build_app(), host=os.environ.get("RW_HOST", "127.0.0.1"), port=PORT, log_level="warning", timeout_graceful_shutdown=8,
                timeout_keep_alive=30, limit_concurrency=50)

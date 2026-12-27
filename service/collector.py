# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow", "huey==3.5.5"]
# ///
"""route-watch collector: polls watched cameras, route conditions, weather and machine health into SQLite.

Orchestration: Huey (service/jobs.py: SqliteHuey at $RW_DATA/jobs.db, one consumer, a small thread pool, periodic
tasks, per-route locks, retries with back-off, priorities). Polling is CONSERVATIVE and demand-driven
(service/demand.py): only routes in an active region (the storm set) or requested recently are polled; RW_POLL_ALL=1
restores polling every standing watch. The legacy thread loop below stays as a fallback (--legacy) and for --once.

Designed to never get stuck:
  - every job runs in a worker thread with a hard deadline; a hung job is abandoned and logged, the loop goes on
  - all network calls have socket timeouts (lib.get + a global default)
  - a systemd watchdog heartbeat is sent only after a full loop iteration; if the loop itself wedges, systemd
    kills and restarts the process (WatchdogSec in deploy/route-watch-collector.service)
  - disk guard prunes frames oldest-first before the disk fills; DB is WAL + periodic VACUUM-free cleanup
  - every job failure is an `events` row, visible through the MCP machine_health tool

  uv run service/collector.py            # run forever (Huey consumer)
  uv run service/collector.py --legacy   # run forever on the old thread loop
  uv run service/collector.py --once     # one pass of every due job (used by tests)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import re
import shutil
import socket
import sys

import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import camquality  # noqa: E402
import camqueue  # noqa: E402
import catalog  # noqa: E402
import classify  # noqa: E402
import conditions  # noqa: E402
import demand  # noqa: E402
import lib  # noqa: E402
import store  # noqa: E402
import places  # noqa: E402
import hazards  # noqa: E402
import roadwx  # noqa: E402
import synoptic  # noqa: E402
import telemetry  # noqa: E402

socket.setdefaulttimeout(45)

CFG = {  # override with env RW_<NAME>
    "HAZARDS_EVERY_MIN": 30,
    "ROADWX_BUDGET_S": 300,        # per run; leftover routes roll to the next run (job deadline is 540 s)
    "ROADWX_EVERY_MIN": 10,       # plows, UDOT road forecast, CHP CAD, sensor history for trip routes      # trip routes
    "CORRIDOR_WEATHER_EVERY_MIN": 360,  # interstate corridors (free Open-Meteo budget)
    "TRIP_EVERY_MIN": 180,
    "LOOP_S": 30,                 # main loop tick
    "MAX_CAMS_PER_TICK": 40,      # fetch budget per tick (512 MB box)
    "MAX_WATCHED_CAMS": 650,      # hard cap across all watches
    "COND_EVERY_MIN": 10,
    "WEATHER_EVERY_MIN": 60,      # trip routes: the forecast models update at most hourly (HRRR; GFS 6-hourly), so
                                  # faster polling re-downloads the same run and burns the Open-Meteo free tier
                                  # (10k location-calls/day). refresh_now forces an immediate refresh.
    "TRIP_FORECAST_DAYS": 7,      # stored hourly forecast horizon for trip routes (corridors: 3)
    "PLACES_EVERY_MIN": 60,
    "CATALOG_EVERY_H": 24,
    "DISK_WARN_PCT": 70,          # log + alert as the disk fills (nothing is ever deleted)
    "DISK_STOP_PCT": 97,          # only to protect the database from a 100%-full disk: stop saving NEW images
    "SAVE_UNCHANGED": 0,          # 0 = don't store an image identical to the previous one
    "CAM_DEMAND_EVERY_MIN": 30,   # a camera someone looked at (demand kind=camera) stays fresh at this interval
    "ALERT_JOB_FAILS": 3,         # Slack (RW_SLACK_WEBHOOK) when a job fails this many times in a row
    "ALERT_DISK_PCT": 85,         # Slack when the disk passes this
    "INGEST_STALE_MIN": 30,       # Slack when a storm-set route has had no conditions snapshot for this long
}
for k in CFG:
    if os.environ.get(f"RW_{k}"):
        CFG[k] = type(CFG[k])(os.environ[f"RW_{k}"])

_last_beat = time.time()


def sd_notify(msg: str):
    """Minimal sd_notify (no dependency). No-op when not under systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


# ---------------- watches ----------------

def active_watches(c):
    now = time.time()
    c.execute("DELETE FROM watches WHERE sticky=0 AND expires_at IS NOT NULL AND expires_at < ?", (now,))
    c.commit()
    return store.rows(c.execute("SELECT * FROM watches ORDER BY sticky DESC, created"))


def warm(c) -> dict[str, str]:
    """{route: "storm" | "demand" | "all"}: the only routes the collector may poll (service/demand.py)."""
    try:
        return demand.warm_routes(c)
    except Exception as e:  # noqa: BLE001  (a bad config file must not stop collection; poll nothing new)
        store.event(c, "error", "demand", repr(e)[:200])
        return {}


def cam_warm(c) -> dict[str, str]:
    """{route: why} whose cameras may be fetched: asked-about or explicitly watched routes only (demand.camera_routes)."""
    try:
        return demand.camera_routes(c)
    except Exception as e:  # noqa: BLE001
        store.event(c, "error", "demand", repr(e)[:200])
        return {}


def is_auto_watch(w) -> bool:
    return str(w["note"] or "").startswith(demand.AUTO_WATCH_NOTES)


def polled_watches(c, w_routes=None) -> list[dict]:
    """Active watches the collector acts on: explicit MCP watches always; standing (auto) route watches from
    config/routes.json only for warm routes, demand-only ones at a slower interval; plus a default watch for warm
    routes that have none (e.g. a candidate route someone asked about)."""
    w_routes = warm(c) if w_routes is None else w_routes
    out, seen = [], set()
    for w in active_watches(c):
        if w["kind"] == "route":
            if is_auto_watch(w):
                if w["target"] not in w_routes:
                    continue
                w = {**w, "interval_min": w["interval_min"] * demand.interval_factor(w_routes[w["target"]])}
            seen.add(w["target"])
        out.append(w)
    for r, why in sorted(w_routes.items()):
        if r not in seen:
            out.append({"id": None, "kind": "route", "target": r, "max_off_mi": 0.5, "every_mi": 15, "from_mi": None, "to_mi": None,
                        "interval_min": 30 * demand.interval_factor(why), "sticky": 0, "expires_at": None,
                        "note": f"demand:{r}", "created": time.time()})
    return out


def watched_cameras(c) -> dict[str, dict]:
    """cam_id -> {cam row + interval_min + sticky + mi + route}. Sticky watches win the budget."""
    out = {}
    hl, blocked = camqueue.health(c), camqueue.blocked_hosts(c)  # prefer working cameras inside each every_mi window
    for w in polled_watches(c, cam_warm(c)):
        if w["kind"] == "camera":
            cam = c.execute("SELECT * FROM cameras WHERE id=?", (w["target"],)).fetchone()
            if cam:
                out.setdefault(cam["id"], {**dict(cam), "interval_min": w["interval_min"], "sticky": w["sticky"], "route": None, "mi": None})
            continue
        try:
            cams = catalog.route_cameras(c, w["target"], 1.0)  # service/routematch.py: on-route + nearby street cams
        except Exception as e:  # noqa: BLE001
            store.event(c, "error", "watch", f"route {w['target']}: {e}")
            continue
        cams = [cam for cam in cams if (w["from_mi"] is None or cam["mi"] >= w["from_mi"])
                and (w["to_mi"] is None or cam["mi"] <= w["to_mi"])]
        # a route that is polled only because someone asked about it gets EVERY camera (burst on demand); explicit
        # MCP watches keep their every_mi sampling
        # nearby town street cameras (kind='nearby') come after the on-route ones, sampled and low priority
        nearby = [cam for cam in cams if cam.get("kind") == "nearby"]
        cams = [cam for cam in cams if cam.get("kind", "route") == "route" and (cam.get("off_mi") or 0) <= (w["max_off_mi"] or 0.5)]
        if w["every_mi"] and not (is_auto_watch(w) or str(w["note"] or "").startswith("demand:")):
            cams = camqueue.spaced_pick(cams, w["every_mi"], hl, blocked)
        near_ids = {cam["id"] for cam in camqueue.spaced_pick(nearby, w["every_mi"] or 5, hl, blocked)} if nearby else set()
        cams += [cam for cam in nearby if cam["id"] in near_ids]
        for cam in cams:
            prev = out.get(cam["id"])
            if not prev or w["interval_min"] < prev["interval_min"]:
                out[cam["id"]] = {**cam, "interval_min": w["interval_min"], "sticky": w["sticky"], "route": w["target"],
                                  "low_priority": cam["id"] in near_ids or (w["note"] or "").startswith(("corridor:", "demand:"))}
        if len(out) >= CFG["MAX_WATCHED_CAMS"]:
            store.event(c, "warn", "watch", f"camera cap {CFG['MAX_WATCHED_CAMS']} reached; later watches truncated")
            break
    subs = {}
    for sub in c.execute("""SELECT s.cam_id, s.interval_min, c.* FROM subscriptions s JOIN cameras c ON c.id=s.cam_id"""):
        cam = dict(sub)
        prev = out.get(cam["id"], {})
        subs[cam["id"]] = {**prev, **{k: cam[k] for k in ("id", "name", "lat", "lon", "url", "state")},
                           "interval_min": min(cam["interval_min"], prev.get("interval_min", 1e9)), "sticky": 1,
                           "route": prev.get("route"), "mi": prev.get("mi"), "subscribed": True}
    try:  # cameras someone looked at recently (demand kind=camera)
        for cid in demand.demanded_cameras(c) - set(out) - set(subs):
            cam = c.execute("SELECT * FROM cameras WHERE id=?", (cid,)).fetchone()
            if cam:
                out[cid] = {**dict(cam), "interval_min": CFG["CAM_DEMAND_EVERY_MIN"], "sticky": 0, "route": None, "mi": None}
    except Exception as e:  # noqa: BLE001
        store.event(c, "warn", "watch", f"camera demand: {e!r}"[:200])
    try:  # pinned demand (config/pinned_demand.json or $RW_DATA/pinned_demand.json): e.g. today's storm area
        for cid, every in demand.pinned_cameras(c).items():
            if cid in out:
                out[cid] = {**out[cid], "interval_min": min(out[cid]["interval_min"], every), "pinned": True}
            elif cid not in subs:
                cam = c.execute("SELECT * FROM cameras WHERE id=?", (cid,)).fetchone()
                if cam:
                    out[cid] = {**dict(cam), "interval_min": every, "sticky": 0, "route": None, "mi": None, "pinned": True}
    except Exception as e:  # noqa: BLE001
        store.event(c, "warn", "watch", f"pinned demand: {e!r}"[:200])
    capped = dict(list(out.items())[: CFG["MAX_WATCHED_CAMS"]])
    capped.update(subs)  # subscriptions are never dropped by the cap
    return capped


def due_cameras(c, cams: dict) -> list[dict]:
    now, due = time.time(), []
    last = {r["cam_id"]: r["ts"] for r in c.execute("SELECT cam_id, MAX(ts) ts FROM frames GROUP BY cam_id")}
    for cid, cam in cams.items():
        age = now - last.get(cid, 0)
        if age >= cam["interval_min"] * 60:
            due.append((age / (cam["interval_min"] * 60), cam))
    due.sort(key=lambda x: (-x[1]["sticky"], -x[0]))  # sticky first, then most overdue
    return [cam for _, cam in due[: CFG["MAX_CAMS_PER_TICK"]]]


# ---------------- jobs ----------------

def disk_pct():
    """(used %, free GB) of the fullest filesystem we write to: the data dir (DB) or the frames dir (may be a volume)."""
    worst = None
    for p in {store.DATA, store.FRAMES}:
        try:
            u = shutil.disk_usage(p)
        except OSError:
            continue
        cur = (u.used / u.total * 100, u.free / 1e9)
        if worst is None or cur[0] > worst[0]:
            worst = cur
    return worst or (0.0, 0.0)


def poll_camera(cam):
    """Network + image work only (thread-safe); DB writes happen on the main thread."""
    try:
        b = lib.get(cam["url"] + ("&" if "?" in cam["url"] else "?") + f"t={int(time.time())}", timeout=20, raw=True, retries=0, ttl=0)
    except Exception as e:  # noqa: BLE001
        return cam, None, str(e)
    return cam, b, None


def record_frame(c, cam, b, err=None, force_save=False) -> dict:
    """Quality-gate one fetched image, store it (if usable + changed, or force_save) and insert a frames row.
    Shared by the collector and the live-snapshot MCP tool."""
    prev = c.execute("SELECT sig, frozen_runs FROM frames WHERE cam_id=? ORDER BY ts DESC LIMIT 1", (cam["id"],)).fetchone()
    now = dt.datetime.now(dt.timezone.utc)
    q = camquality.assess(b, cam["lat"], cam["lon"], now, prev_sig=prev["sig"] if prev else None,
                          frozen_runs=prev["frozen_runs"] if prev else 0)
    if err:
        q["flags"] = ["fetch_error"]
        q["usable"] = False
    path = None
    changed = not prev or prev["sig"] is None or q.get("sig") is None or camquality.frame_diff(q["sig"], prev["sig"]) >= 0.8
    if b and q["usable"] and disk_pct()[0] < CFG["DISK_STOP_PCT"] and (changed or force_save or CFG["SAVE_UNCHANGED"]):
        day = now.strftime("%Y%m%d")
        os.makedirs(os.path.join(store.FRAMES, day), exist_ok=True)
        path = os.path.join(day, f'{cam["id"]}_{now.strftime("%H%M%S")}.jpg')
        with open(os.path.join(store.FRAMES, path), "wb") as f:
            f.write(b)
    surface = classify.classify(b, cam, low_priority=bool(cam.get("low_priority"))) if (b and q["usable"] and path) else None
    c.execute("""INSERT INTO frames (cam_id, ts, usable, confidence, flags, path, bytes, sig, frozen_runs,
                 surface, surface_conf, classifier, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (cam["id"], time.time(), int(q["usable"]), q["confidence"], ",".join(q["flags"]), path, len(b) if path else 0,
               q.get("sig"), q.get("frozen_runs", 0), *(surface or (None, None, None, None))))
    c.commit()
    try:
        camera_change(c, cam, q["usable"], surface[0] if surface else None)
    except Exception as e:  # noqa: BLE001  (change detection must never break collection)
        store.event(c, "warn", "camera_change", repr(e)[:200])
    return {"usable": q["usable"], "confidence": q["confidence"], "flags": q["flags"], "path": path, "sun_elev": q.get("sun_elev"),
            "error": err}


def air_temp_at(c, route, mi):
    """Forecast air temperature (F) now at the route's nearest weather sample point, or None."""
    if not route or mi is None:
        return None
    try:
        r = c.execute("SELECT data FROM weather WHERE route=? AND ts=(SELECT MAX(ts) FROM weather WHERE route=?) ORDER BY ABS(mi-?) LIMIT 1",
                      (route, route, mi)).fetchone()
        if not r:
            return None
        h = json.loads(r["data"])
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:00")
        if now in h.get("time", []):
            return h["temperature_2m"][h["time"].index(now)]
    except Exception:  # noqa: BLE001
        return None
    return None


def camera_change(c, cam, usable, surface):
    """Emit a condition event when a camera's classified surface changes (dry/wet/slush/snow), or, for subscribed
    cameras, when it goes usable<->unusable. Non-subscribed cameras only push when they get WORSE to slush/snow."""
    sub = c.execute("SELECT 1 FROM subscriptions WHERE cam_id=?", (cam["id"],)).fetchone() is not None
    st = store.kv_get(c, f"camstate:{cam['id']}", {})
    new_st = dict(st)
    if surface in SURF_RANK:
        old = st.get("surface")
        new_st["surface"] = surface
        if old in SURF_RANK and old != surface:
            worse = SURF_RANK[surface] > SURF_RANK[old]
            msg = f'{cam.get("name", cam["id"])}: lanes {old} -> {surface}' + (f' (mi {round(cam["mi"])})' if cam.get("mi") is not None else "")
            sev = SURF_RANK[surface] if worse else 0
            t = air_temp_at(c, cam.get("route"), cam.get("mi")) if surface in ("slush", "snow_covered") else None
            if t is not None and t > 40:  # snow on a 40F+ road is almost always a misread (glare, headlights, haze)
                sev = min(sev, 1)
                msg += f" - UNVERIFIED: forecast air {round(t)}F there; likely a misread, check the image"
            cond_event(c, "camera_surface", msg, route=cam.get("route"), cam_id=cam["id"], mi=cam.get("mi"), old=old, new=surface,
                       severity=sev, push_it=sub or (worse and sev >= 2))
    if sub and "usable" in st and bool(st["usable"]) != bool(usable):
        cond_event(c, "camera_feed", f'{cam.get("name", cam["id"])}: feed {"back" if usable else "unusable (placeholder/frozen/dark)"}',
                   route=cam.get("route"), cam_id=cam["id"], old=str(bool(st["usable"])), new=str(bool(usable)), severity=0)
    new_st["usable"] = bool(usable)
    if new_st != st:
        store.kv_set(c, f"camstate:{cam['id']}", new_st)


DIRECT = "_direct"  # camera group for cameras watched/subscribed by id (no route)


def job_cameras(c, route=None):
    """Poll due cameras; route=<key> only that route's cameras, route=DIRECT only cameras watched by id."""
    cams = watched_cameras(c)
    if route is not None:
        cams = {k: v for k, v in cams.items() if (v.get("route") or DIRECT) == route}
    due = due_cameras(c, cams)
    if not due:
        return {"watched": len(cams), "polled": 0}
    with cf.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(poll_camera, due))
    saved = bad = 0
    for cam, b, err in results:
        rec = record_frame(c, cam, b, err)
        saved += bool(rec["path"])
        bad += not rec["usable"]
    c.commit()
    telemetry.accumulate("cameras_polled", {"watched": len(cams), "polled": len(due), "saved": saved, "unusable": bad,
                                            "fetch_errors": sum(1 for *_, e in results if e)},
                         TELEMETRY_OPS_INTERVAL_S, gauges=("watched",))  # one event per 5 min, sums over the window
    return {"watched": len(cams), "polled": len(due), "saved": saved, "unusable": bad}


def watched_routes(c):
    """Routes polled for conditions/weather now: warm routes only (storm set + demand; all with RW_POLL_ALL=1)."""
    return sorted({w["target"] for w in polled_watches(c) if w["kind"] == "route"})


def route_factor(c, key, w_routes=None) -> float:
    w_routes = warm(c) if w_routes is None else w_routes
    return demand.interval_factor(w_routes.get(key))


RANK = {"none": 0, "unknown": 1, "R-1": 1, "R-2": 2, "R-3": 3, "HT": 4, "CLOSED": 5}


SURF_RANK = {"dry": 0, "wet": 1, "slush": 2, "snow_covered": 3}


def push(text):
    """Optional legacy webhook (RW_PUSH_URL). Unset by default: alerts are queued for agents over MCP (get_alerts /
    events/poll) instead."""
    url = os.environ.get("RW_PUSH_URL") or os.environ.get("RW_NTFY_URL")
    if not url:
        return
    try:
        import urllib.request
        urllib.request.urlopen(urllib.request.Request(url, data=text.encode(), headers={"Content-Type": "text/plain; charset=utf-8"}), timeout=10)
    except Exception as e:  # noqa: BLE001
        telemetry.capture("push_failed", {"error": str(e)[:120]})


def cond_event(c, kind, msg, route=None, cam_id=None, mi=None, old=None, new=None, severity=1, push_it=True):
    """One condition change: stored for the MCP condition_events feed, pushed (webhook) and sent to telemetry."""
    c.execute("INSERT INTO cond_events (ts, kind, route, cam_id, mi, old, new, severity, msg) VALUES (?,?,?,?,?,?,?,?,?)",
              (time.time(), kind, route, cam_id, mi, old, new, severity, msg))
    c.commit()
    telemetry.capture("condition_change", {"kind": kind, "route": route, "cam_id": cam_id, "old": old, "new": new, "severity": severity})
    if push_it:
        push(f"route-watch {route or cam_id or ''}: {msg}")


def notify(c, route, msg, level="alert"):
    """Record an alert event; also push it if RW_NTFY_URL is set (e.g. https://ntfy.sh/<secret-topic>)."""
    store.event(c, level, f"alert:{route}", msg)
    cond_event(c, "chain_control", msg, route=route, severity=3 if "WORSE" in msg else 1)


def diff_conditions(prev: dict | None, cur: dict, worst_prev: str | None, worst_cur: str) -> list[str]:
    """Human-readable changes worth alerting on (pure function, unit-tested)."""
    out = []
    if worst_prev is not None and worst_prev != worst_cur:
        verb = "WORSE" if RANK.get(worst_cur, 0) > RANK.get(worst_prev, 0) else "better"
        out.append(f"chain controls {verb}: {worst_prev} -> {worst_cur}")
    if prev is not None:
        old = {a["event"] + a["headline"] for a in prev.get("nws_alerts", [])}
        for a in cur.get("nws_alerts", []):
            if a["event"] + a["headline"] not in old and any(w in a["event"] for w in ("Warning", "Blizzard", "Avalanche", "Ice Storm", "Winter Storm", "High Wind")):
                out.append(f'new NWS {a["event"]} (mi {a["from_mi"]}-{a["to_mi"]}) until {a["ends"]}')
    return out


def text_alerts(c, key, items):
    """Alert on items appearing/clearing in the Caltrans highway text report (closures, holds, chains, fog, collisions)."""
    keep = {"CLOSED": ("chain_control", 3), "CLOSED_VEHICLE_CLASS": ("advisory", 1), "HT": ("chain_control", 3), "R-3": ("chain_control", 3), "R-2": ("chain_control", 3),
            "R-1": ("chain_control", 2), "screening": ("chain_control", 1), "fog": ("advisory", 1), "incident": ("incident", 1)}
    cur = {f'{i["hw"]}|{i["kind"]}|{i["dir"]}|{i["text"][:140]}': i for i in items if i["kind"] in keep}
    prev = set(store.kv_get(c, f"ctext:{key}", []) or [])
    if store.kv_get(c, f"ctext:{key}") is not None:
        for k in sorted(set(cur) - prev):
            i = cur[k]
            kind, sev = keep[i["kind"]]
            cond_event(c, kind, f'Caltrans {i["hw"]}: {i["kind"]} {(i["dir"] + "bound ") if i["dir"] else ""}{i["text"][:260]}',
                       route=key, new=i["kind"], severity=sev)
        for k in sorted(prev - set(cur)):
            hw, kd, dr, tx = (k.split("|", 3) + ["", "", "", ""])[:4]
            if kd in ("CLOSED", "HT", "R-1", "R-2", "R-3"):
                cond_event(c, "chain_control", f"Caltrans {hw}: no longer reported - {kd} {(dr + 'bound ') if dr else ''}{tx}", route=key, old=kd, severity=0)
    store.kv_set(c, f"ctext:{key}", sorted(cur))


def forced(c, kind, key) -> bool:
    """An agent asked for a refresh (MCP refresh_now) that this job hasn't served yet."""
    return float(store.kv_get(c, f"force:{kind}:{key}", 0) or 0) > float(store.kv_get(c, f"forced_done:{kind}:{key}", 0) or 0)


def served(c, kind, key):
    store.kv_set(c, f"forced_done:{kind}:{key}", time.time())


VEHICLE_LIMITED = re.compile(r"(?i)\b(double|triple)[- ]?trailers?\b|\btrucks?\b(?! and cars)|\bcommercial vehicles\b|\bvehicles over\b|\bhigh[- ]profile\b")


def travel_dir(key) -> str:
    """Overall compass direction of a route from its start to its end ('west', 'east', 'north', 'south')."""
    m = lib.load_routes().get(key, {})
    try:
        (x0, y0), (x1, y1) = m["start"]["lonlat"], m["end"]["lonlat"]
    except (KeyError, TypeError, ValueError):
        return ""
    dx, dy = (x1 - x0) * math.cos(math.radians((y0 + y1) / 2)), y1 - y0
    return ("east" if dx > 0 else "west") if abs(dx) >= abs(dy) else ("north" if dy > 0 else "south")


def pick_reason_item(items: list[dict], direction: str) -> dict:
    """Of several text items with the same worst status, quote the one that applies to this trip: its direction of
    travel first, then closures for all vehicles before truck/double-trailer-only ones."""
    if not items:
        return {}
    def score(i):
        d = str(i.get("dir") or "").lower()
        return (0 if (direction and d.startswith(direction[:4])) else 1 if not d else 2,
                1 if VEHICLE_LIMITED.search(i.get("text", "")) else 0)
    return min(items, key=score)


def job_conditions(c, keys=None):
    done = {}
    w_routes = warm(c)
    for key in (watched_routes(c) if keys is None else keys):
        if keys is not None and key not in w_routes and not forced(c, "conditions", key):
            continue  # queued earlier but cold now (and nobody asked for a refresh): never poll
        last = c.execute("SELECT MAX(ts) t FROM conditions WHERE route=?", (key,)).fetchone()["t"] or 0
        if time.time() - last < CFG["COND_EVERY_MIN"] * 60 * route_factor(c, key, w_routes) and not forced(c, "conditions", key):
            continue
        prov = lib.prov_start()
        try:
            d = conditions.report(key, as_json=True)
        except Exception as e:  # noqa: BLE001  (one route's bad record must not stop every other route's update)
            done[key] = f"error: {type(e).__name__}"
            store.event(c, "error", "conditions", f"{key}: {e!r}"[:200])
            continue
        store.kv_set(c, f"prov:conditions:{key}", lib.prov_summary(prov))
        cc = [x for x in d["chain_controls"] if x["status"] in conditions.CAR_RELEVANT]
        n = {s: sum(1 for x in cc if x["status"] == s) for s in ("R-1", "R-2", "R-3", "HT")}
        worst = "HT" if n["HT"] else "R-3" if n["R-3"] else "R-2" if n["R-2"] else "R-1" if n["R-1"] else "none"
        cp_worst = worst
        reason = f"checkpoint feed: {worst}" + (f" ({n[worst]} checkpoint(s))" if worst in n else "")
        items = [dict(i, hw=rt) for rt, its in d.get("caltrans_items", {}).items() for i in its]
        tdir = "" if (lib.load_routes().get(key) or {}).get("kind") == "corridor" else travel_dir(key)  # corridors: both ways
        tw = conditions.text_worst(items, tdir)  # direction of travel only; truck-class closures are not car closures
        if tw == "CLOSED" or conditions.TEXT_RANK.get(tw, 0) > conditions.TEXT_RANK.get(worst, 0):
            worst = tw  # the official text report can be ahead of (or cover for) the checkpoint feed
            it = pick_reason_item([i for i in items if i["kind"] == tw and conditions.dir_applies(i, tdir)], tdir)
            reason = (f'Caltrans highway information report ({it.get("hw", "")} {it.get("dir", "")}bound, {it.get("region", "").title()}): '
                      f'"{it.get("text", "")[:200]}"; the checkpoint feed shows {cp_worst} (the text report is often ahead of it)')
            others = sum(1 for i in items if i["kind"] == tw and conditions.dir_applies(i, tdir)) - 1
            if others > 0:
                reason += f"; {others} other {tw} item(s) on this route's highways (see road_conditions)"
        side = [i for i in items if i["kind"] in ("CLOSED", "CLOSED_VEHICLE_CLASS", "HT") and not (i["kind"] == tw and conditions.dir_applies(i, tdir))]
        if side:  # never hide them: say what was set aside and why
            reason += "; not applied to this trip: " + "; ".join(
                f'{i["kind"]} {(i["dir"] + "bound ") if i.get("dir") else ""}"{i["text"][:90]}"' + (" (truck/vehicle class only)" if i["kind"] == "CLOSED_VEHICLE_CLASS" else
                                                                             "" if conditions.dir_applies(i, tdir) else " (opposite direction)")
                for i in side[:3])
        if worst in ("none", "R-1") and any(x["status"] == "FEED_DOWN" for x in d["chain_controls"]):
            worst = "unknown"  # a dead feed is never reported as clear
            reason = "a chain-control feed covering this route is down: unknown, not clear"
        d["worst_reason"] = reason
        text_alerts(c, key, items)
        down = sorted({x["where"] for x in d["chain_controls"] if x["status"] in ("FEED_DOWN", "FEED_DOWN_NONCRITICAL")})
        prev_down = store.kv_get(c, f"feeddown:{key}", [])
        if down != prev_down:
            if down:
                cond_event(c, "service", f"official feed DOWN for {key}: {', '.join(down)[:200]} - chain controls there are UNKNOWN, not clear",
                           route=key, old=json.dumps(prev_down), new=json.dumps(down), severity=2)
            else:
                cond_event(c, "service", f"official feeds for {key} are back", route=key, old=json.dumps(prev_down), new="[]", severity=0)
            store.kv_set(c, f"feeddown:{key}", down)
        pr = c.execute("SELECT worst, data FROM conditions WHERE route=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
        prev = json.loads(pr["data"]) if pr and pr["data"] else None
        # chain controls via diff_conditions (alerts stripped: advisories have their own, richer diff below)
        for msg in diff_conditions({**prev, "nws_alerts": []} if prev else None, {**d, "nws_alerts": []}, pr["worst"] if pr else None, worst):
            notify(c, key, msg)
        if prev is not None:
            for sev, msg in places.advisory_changes(prev.get("nws_alerts", []), d.get("nws_alerts", [])):
                cond_event(c, "advisory", msg, route=key, severity=sev)
        cur = c.execute("""INSERT INTO conditions (route, ts, worst, n_r1, n_r2, n_r3, n_held, n_alerts, data)
                           VALUES (?,?,?,?,?,?,?,?,?)""", (key, time.time(), worst, n["R-1"], n["R-2"], n["R-3"], n["HT"],
                                                           len(d["nws_alerts"]), json.dumps(d)))
        for x in [x for x in d["chain_controls"] if x["mi"] is not None]:
            c.execute("INSERT INTO chain_controls VALUES (?,?,?,?,?,?,?,?,?)",
                      (cur.lastrowid, key, time.time(), x["mi"], x["route"], x["where"], x["dir"], x["status"], x["since"]))
        c.commit()
        served(c, "conditions", key)
        done[key] = worst
    return done


def job_weather(c, keys=None):
    done = {}
    w_routes = warm(c)
    for key in (watched_routes(c) if keys is None else keys):
        if keys is not None and key not in w_routes and not forced(c, "weather", key):
            continue
        try:
            r = lib.Route(key)
        except Exception as e:  # noqa: BLE001  (a geometry fetch failure must not stop the other routes)
            done[key] = f"error: route {type(e).__name__}"
            store.event(c, "warn", "weather", f"{key}: route geometry {e!r}"[:200])
            continue
        corridor = r.meta.get("kind") == "corridor"  # interstate tracking: coarser + less often, to stay in free API limits
        last = c.execute("SELECT MAX(ts) t FROM weather WHERE route=?", (key,)).fetchone()["t"] or 0
        every = CFG["CORRIDOR_WEATHER_EVERY_MIN" if corridor else "WEATHER_EVERY_MIN"] * 60 * route_factor(c, key, w_routes)
        if time.time() - last < every and not forced(c, "weather", key):
            continue
        prov = lib.prov_start()
        pts = r.sample(30)
        lats = ",".join(f"{p[1]:.4f}" for _, p in pts)
        lons = ",".join(f"{p[0]:.4f}" for _, p in pts)
        try:
            d = lib.get(timeout=40, retries=2, url="https://api.open-meteo.com/v1/forecast?latitude=" + lats + "&longitude=" + lons +
                        "&hourly=temperature_2m,precipitation,rain,showers,snowfall,wind_gusts_10m,visibility,weather_code"
                        f"&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch&forecast_days={3 if corridor else CFG['TRIP_FORECAST_DAYS']}&timezone=UTC")
        except Exception as e:  # noqa: BLE001  (one route's failure must not block the others; retried next cycle, 5 min)
            if corridor:
                done[key] = f"error: {type(e).__name__}"
                store.event(c, "warn", "weather", f"{key}: {e!r}"[:200])
                continue
            try:  # trip routes fall back to the official NWS gridded forecast (free, no key)
                d = [lib.nws_grid_hourly(p[1], p[0]) for _, p in pts]
                store.event(c, "warn", "weather", f"{key}: open-meteo failed ({type(e).__name__}); used NWS grid forecast")
            except Exception as e2:  # noqa: BLE001
                done[key] = f"error: {type(e).__name__} / nws {type(e2).__name__}"
                store.event(c, "warn", "weather", f"{key}: {e!r} / nws {e2!r}"[:200])
                continue
        d = d if isinstance(d, list) else [d]
        ts = time.time()
        for (mi, p), w in zip(pts, d):
            c.execute("INSERT OR REPLACE INTO weather VALUES (?,?,?,?,?,?,?)",
                      (key, ts, round(mi, 1), p[0], p[1], round((w.get("elevation") or 0) * 3.281), json.dumps(w.get("hourly", {}))))
        c.commit()
        served(c, "weather", key)
        store.kv_set(c, f"prov:weather:{key}", lib.prov_summary(prov))
        done[key] = len(pts)
        try:
            rain_check(c, key, pts, d)
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "rain_check", repr(e)[:200])
    if done and all(str(v).startswith("error") for v in done.values()):
        raise RuntimeError(f"weather fetch failed for every route: {done}")
    return done


RAIN_IN_HR = 0.02     # >= this (in/h) of liquid at the current hour counts as raining
HEAVY_RAIN_IN_HR = 0.25


def rain_now(hourly, now=None):
    """(rate_in_hr, temp_f) of liquid precip at the current UTC hour, or (0, None)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    key = now.strftime("%Y-%m-%dT%H:00")
    t = hourly.get("time", [])
    if key not in t:
        return 0.0, None
    i = t.index(key)
    g = lambda k: (hourly.get(k) or [None] * len(t))[i] or 0  # noqa: E731
    return round(g("rain") + g("showers"), 3), g("temperature_2m")


def rain_segments(pts, data, now=None):
    """Contiguous route stretches where it is raining now: [(from_mi, to_mi, max_rate, freezing)]."""
    segs, cur = [], None
    for (mi, _), w in zip(pts, data):
        rate, temp = rain_now(w.get("hourly", {}), now)
        if rate >= RAIN_IN_HR:
            frz = temp is not None and temp <= 33
            if cur:
                cur = (cur[0], mi, max(cur[2], rate), cur[3] or frz)
            else:
                cur = (mi, mi, rate, frz)
        elif cur:
            segs.append(cur)
            cur = None
    if cur:
        segs.append(cur)
    return [(round(a), round(b), r, f) for a, b, r, f in segs]


def rain_check(c, route, pts, data, now=None):
    segs = rain_segments(pts, data, now)
    prev = store.kv_get(c, f"rain:{route}", None)
    sig = [(a, b, r >= HEAVY_RAIN_IN_HR, f) for a, b, r, f in segs]
    if prev is not None and [tuple(x) for x in prev] != sig:
        if segs:
            desc = "; ".join(f'mi {a}-{b} {"HEAVY " if r >= HEAVY_RAIN_IN_HR else ""}rain {r:.2f} in/h'
                             + (" near freezing" if f else "") for a, b, r, f in segs)
            sev = 3 if any(f for *_, f in segs) else 2 if any(r >= HEAVY_RAIN_IN_HR for _, _, r, _ in segs) else 1
            cond_event(c, "rain", f"rain now: {desc}", route=route, old=json.dumps(prev), new=json.dumps(sig), severity=sev)
        else:
            cond_event(c, "rain", "rain has stopped along the route", route=route, old=json.dumps(prev), new="[]", severity=0)
    store.kv_set(c, f"rain:{route}", sig)
    return segs


def catalog_states(c) -> set[str]:
    """States worth a camera-catalog refresh: those crossed by a warm route, plus states of cameras watched by id."""
    if demand.poll_all():
        return set(lib.providers())
    states = demand.states_of(lib.load_routes(), warm(c))
    for w in active_watches(c):
        if w["kind"] == "camera":
            r = c.execute("SELECT state FROM cameras WHERE id=?", (w["target"],)).fetchone()
            if r:
                states.add(r["state"])
    return states


def job_catalog(c, now=None):
    """Refresh the camera catalog only for states with a warm route, each at most every CATALOG_EVERY_H (a state that
    failed is retried after an hour). Never on every start: the last refresh time per state is kept in kv."""
    now = now or time.time()
    legacy = float(store.kv_get(c, "catalog_refreshed", 0) or 0)  # pre-demand global stamp
    due = []
    for st in sorted(catalog_states(c)):
        last = float(store.kv_get(c, f"catalog_refreshed:{st}", legacy) or 0)
        tried = float(store.kv_get(c, f"catalog_try:{st}", 0) or 0)
        if now - last >= CFG["CATALOG_EVERY_H"] * 3600 and now - tried >= 3600:
            due.append(st)
    if not due:
        return None
    for st in due:
        store.kv_set(c, f"catalog_try:{st}", now)
    with lib.provider_scope(due):
        counts = catalog.refresh(c)
    for st in due:
        if (counts or {}).get(st):
            store.kv_set(c, f"catalog_refreshed:{st}", now)
    return {"states": due, "counts": counts}


def dir_mb(p):
    tot = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                tot += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return tot / 1e6


def job_prune(c):
    """Owner policy (2026-12-04): keep ALL data - no frame/image deletion, no retention limits. Only the throwaway HTTP
    response cache is cleaned. Instead of deleting, raise service alerts as the disk fills so the droplet can be resized."""
    lib.prune_http_cache()
    used, _ = disk_pct()
    if used >= CFG["ALERT_DISK_PCT"]:
        lib.slack_alert("disk", f"disk {used:.0f}% full on the droplet (data is never deleted): resize the droplet/volume", 6 * 3600)
    lib.prune_usage()
    level = 3 if used >= 90 else 2 if used >= 80 else 1 if used >= 70 else 0
    last = int(store.kv_get(c, "disk_alert_level", 0) or 0)
    if level > last:
        cond_event(c, "service", f"disk {used:.0f}% full on the route-watch droplet - data is never deleted, so resize the "
                   "droplet/volume soon", severity=level)
    if level != last:
        store.kv_set(c, "disk_alert_level", level)
    return {"disk_pct": round(used)}

def job_machine(c):
    used, free = disk_pct()
    mem = {}
    try:
        for ln in open("/proc/meminfo"):
            k, v = ln.split(":")
            mem[k] = int(v.split()[0])
        mem_pct = 100 * (1 - mem["MemAvailable"] / mem["MemTotal"])
        swap_pct = 100 * (1 - mem["SwapFree"] / mem["SwapTotal"]) if mem.get("SwapTotal") else 0
    except OSError:  # macOS dev box
        mem_pct = swap_pct = None
    load1 = os.getloadavg()[0]
    db_mb = sum(os.path.getsize(store.DB + s) for s in ("", "-wal") if os.path.exists(store.DB + s)) / 1e6
    n_frames = c.execute("SELECT COUNT(*) n FROM frames WHERE path IS NOT NULL").fetchone()["n"]
    errs = c.execute("SELECT COUNT(*) n FROM events WHERE level='error' AND ts > ?", (time.time() - 3600,)).fetchone()["n"]
    c.execute("INSERT OR REPLACE INTO machine VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (time.time(), round(used, 1), round(free, 2), mem_pct and round(mem_pct, 1), swap_pct and round(swap_pct, 1),
               round(load1, 2), round(db_mb, 1), round(dir_mb(store.FRAMES), 1), n_frames, round(time.time() - _last_beat, 1), errs))
    c.commit()
    if used > CFG["DISK_WARN_PCT"]:
        store.event(c, "warn", "machine", f"disk {used:.0f}% used, {free:.1f} GB free")
    # upstream request accounting (this process): per-host network fetches vs cache hits, last hour
    hist = store.kv_get(c, "http_hist", [])
    hist = [h for h in hist if h["ts"] > time.time() - 3700] + [{"ts": time.time(), "stats": dict(lib.STATS)}]
    store.kv_set(c, "http_hist", hist)
    store.kv_set(c, "http_last_hour", hour_counts(hist))
    om_alert(c)
    if telemetry.throttle("heartbeat", TELEMETRY_OPS_INTERVAL_S):  # the job runs every 60 s; telemetry every 5 min
        telemetry.capture("heartbeat", {"disk_used_pct": round(used, 1), "disk_free_gb": round(free, 2), "mem_used_pct": mem_pct and round(mem_pct, 1),
                                        "swap_used_pct": swap_pct and round(swap_pct, 1), "load1": round(load1, 2), "db_mb": round(db_mb, 1),
                                        "n_frames": n_frames, "errors_1h": errs, "collector_lag_s": round(time.time() - _last_beat, 1),
                                        "http_last_hour": store.kv_get(c, "http_last_hour", {}), "telemetry": dict(telemetry.STATS)})
    return {"disk_pct": round(used, 1), "free_gb": round(free, 2), "mem_pct": mem_pct and round(mem_pct, 1)}


def om_alert(c, now=None):
    """Service alert (once per state change per UTC day) when Open-Meteo is exhausted or cooling down: HRRR/NBM/forecast
    layers then come from NWS or a labelled stale cache, or are UNKNOWN, and agents must know that."""
    now = now or time.time()
    used = lib.om_budget()
    try:
        cool = float(json.load(open(os.path.join(lib.CACHE, "hosts", "api.open-meteo.com"))).get("cool", 0))
    except (OSError, ValueError):
        cool = 0
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    state = ("cooldown" if cool > now else "") or ("exhausted" if used >= 0.95 * lib.OM_DAILY_BUDGET else
                                                   "low" if used >= 0.8 * lib.OM_DAILY_BUDGET else "ok")
    prev = store.kv_get(c, "om_state", {}) or {}
    if prev.get("day") == day and prev.get("state") == state:
        return state
    store.kv_set(c, "om_state", {"day": day, "state": state})
    if state in ("cooldown", "exhausted"):
        why = (f"Open-Meteo asked us to back off until {time.strftime('%H:%M', time.gmtime(cool))}Z" if state == "cooldown"
               else f"Open-Meteo daily budget used ({used:.0f}/{lib.OM_DAILY_BUDGET}) until 00:00Z")
        cond_event(c, "service", f"{why}: HRRR/NBM short-range layers are stale (<3 h, labelled) or UNKNOWN; route forecasts use the "
                   "NWS grid. Treat missing layers as unknown, not clear.", old=prev.get("state"), new=state, severity=2, push_it=False)
        store.event(c, "warn", "open-meteo", f"{state}: used {used:.0f}/{lib.OM_DAILY_BUDGET}")
    elif prev.get("state") in ("cooldown", "exhausted"):
        cond_event(c, "service", "Open-Meteo available again (HRRR/NBM layers live)", old=prev.get("state"), new=state, severity=0, push_it=False)
    return state


def ensure_corridor_watches(c):
    routes = lib.load_routes()
    if store.drop_default_route_watches(c):  # the old sticky 'primary route' watch: no route is special
        store.event(c, "info", "collector", "removed the sticky 'primary route' watch (Scout has no default route)")
    if store.drop_trip_watches(c):  # trip routes are polled on demand / in a storm set now, like every route
        store.event(c, "info", "collector", "removed standing trip-route watches (polling is demand-driven)")
    return store.ensure_corridor_watches(c, routes)


def job_corridors(c):
    """Pick up routes tracked/untracked via MCP (upsert_route track=..., set_route_tracking) without a restart."""
    before = c.execute("SELECT COUNT(*) n FROM watches WHERE note LIKE 'corridor:%'").fetchone()["n"]
    n = ensure_corridor_watches(c)
    return {"corridors": n} if n != before else None


def job_places(c):
    """Hourly: refresh hourly + daily forecasts, NWS text and advisories for every tracked ZIP; queue alerts on
    material forecast changes (snow appearing/growing, new ice risk, strong wind) and advisory changes."""
    rows = store.rows(c.execute("SELECT * FROM places"))
    due = [r for r in rows if time.time() - (c.execute("SELECT ts FROM place_forecasts WHERE zip=?", (r["zip"],)).fetchone() or {"ts": 0})["ts"]
           >= CFG["PLACES_EVERY_MIN"] * 60 or forced(c, "places", r["zip"])]
    if not due:
        return None
    prov = lib.prov_start()
    try:
        fs, source = places.fetch(due, 10), "open-meteo"
    except Exception as e:  # noqa: BLE001
        store.event(c, "warn", "places", f"open-meteo: {e!r}"[:200])
        fs, source = [{**r, "hourly": {}, "daily": {}, "tz": "", "elev_ft": None} for r in due], "nws-only"
    for f in fs:
        old = c.execute("SELECT daily, alerts FROM place_forecasts WHERE zip=?", (f["zip"],)).fetchone()
        new_daily = places.daily_rows(f, 10) if f["daily"] else []
        try:
            al = places.alerts(f["lat"], f["lon"])
        except Exception:  # noqa: BLE001
            al = json.loads(old["alerts"]) if old else []
        nws = places.nws_text(f["lat"], f["lon"])
        hourly = f["hourly"] or ({"nws": places.nws_hourly(f["lat"], f["lon"])} if source == "nws-only" else {})
        if old:
            if new_daily and old["daily"]:
                for sev, msg in places.daily_changes(json.loads(old["daily"]), new_daily):
                    cond_event(c, "forecast", f'{f["zip"]} {f["label"]}: {msg}', severity=sev)
            for sev, msg in places.advisory_changes(json.loads(old["alerts"] or "[]"), al):
                cond_event(c, "advisory", f'{f["zip"]} {f["label"]}: {msg}', severity=sev)
        c.execute("INSERT OR REPLACE INTO place_forecasts VALUES (?,?,?,?,?,?,?,?,?)",
                  (f["zip"], time.time(), f["tz"], f["elev_ft"], json.dumps(hourly),
                   json.dumps(new_daily or (json.loads(old["daily"]) if old and old["daily"] else [])), json.dumps(nws), json.dumps(al), source))
        served(c, "places", f["zip"])
        c.commit()
    store.kv_set(c, "prov:places:all", lib.prov_summary(prov))
    return {"zips": len(fs), "source": source}


def hour_counts(hist):
    """Per-key request counts over the snapshots in hist. Counters are per-process and reset to 0 on restart, so sum the
    positive increments between consecutive snapshots; a drop means a reset, and then the new value is the increment."""
    out = {}
    for a, b in zip(hist, hist[1:]):
        for k, v in b["stats"].items():
            prev = a["stats"].get(k, 0)
            inc = v - prev if v >= prev else v
            if inc:
                out[k] = out.get(k, 0) + inc
    return out


def hazard_routes(c):
    """Trip routes worth hazard alerts: warm non-corridor routes that are watched, or used by an active saved trip."""
    routes = lib.load_routes()
    keys = {w["target"] for w in polled_watches(c) if w["kind"] == "route" and not str(w["note"] or "").startswith("corridor:")}
    for t in c.execute("SELECT params FROM trips WHERE active=1"):
        k = json.loads(t["params"]).get("route")
        if k:
            keys.add(k)
    return [k for k in sorted(keys) if k in routes and routes[k].get("kind") != "corridor"]  # candidates only via a trip/watch


def hazard_changes(prev: dict, cur: dict):
    """Diff two hazard snapshots -> [(kind, severity, msg, mi)]. Snapshots: {"wssi": {date: (impact, span)},
    "avy": {zone: (level, span)}, "sensor": {station: (flag, mi)}}."""
    out = []
    rank = hazards.WSSI_RANK
    for d, (imp, sp) in cur.get("wssi", {}).items():
        old = (prev.get("wssi", {}).get(d) or ("", ""))[0]
        if rank.get(imp.lower(), 0) != rank.get(old.lower(), 0):
            r = rank.get(imp.lower(), 0)
            sev = 3 if r >= 4 else 2 if r == 3 else 1 if r > rank.get(old.lower(), 0) else 0
            out.append(("storm_impact", sev, f"Winter Storm Severity Index for {d}: {old or 'none'} -> {imp or 'none'}" + (f" ({sp})" if sp else ""), None))
    for d, (old, _) in prev.get("wssi", {}).items():
        if d not in cur.get("wssi", {}) and old and d >= dt.date.today().isoformat():
            out.append(("storm_impact", 0, f"Winter Storm Severity Index for {d}: {old} -> none", None))
    for z, (lvl, sp) in cur.get("avy", {}).items():
        old = (prev.get("avy", {}).get(z) or (-1, ""))[0]
        if lvl != old and (lvl >= 3 or old >= 3):
            sev = 2 if lvl >= 4 else 1 if lvl >= 3 else 0
            out.append(("avalanche", sev, f"avalanche danger {z} ({sp}): {hazards.AVY_NAME.get(old, 'no rating')} -> "
                        f"{hazards.AVY_NAME.get(lvl, 'no rating')}" + (" - expect highway avalanche control / holds" if lvl >= 4 else ""), None))
    for st, (fl, mi) in cur.get("sensor", {}).items():
        old = (prev.get("sensor", {}).get(st) or ("", mi))[0]
        if fl != old and (fl or old):
            sev = 3 if fl.startswith("ICY") else 2 if fl else 0
            out.append(("road_sensor", sev, f"road sensor {st} (mi {mi}): {old or 'ok'} -> {fl or 'ok'}", mi))
    return out


def job_hazards(c, keys=None):
    """Hourly per trip route: WSSI impact by date, avalanche danger crossed, road-sensor ice/freezing flags -> alerts."""
    done = {}
    hz = hazard_routes(c)
    w_routes = warm(c)
    for key in (hz if keys is None else keys):
        if key not in hz and not forced(c, "hazards", key):
            continue
        if time.time() - float(store.kv_get(c, f"hazts:{key}", 0) or 0) < CFG["HAZARDS_EVERY_MIN"] * 60 * route_factor(c, key, w_routes) \
                and not forced(c, "hazards", key):
            continue
        try:
            r = lib.Route(key)
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "hazards", f"{key}: route geometry {e!r}"[:200])
            continue
        cur = {}
        prov = lib.prov_start()
        try:
            w = hazards.wssi(r)
            cur["wssi"] = {}
            for day, v in w.items():
                d = (hazards._t(v.get("start")) or dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=day - 1)).date().isoformat()
                if v["max"]:
                    cur["wssi"][d] = (v["max"], "; ".join(f"mi {a}-{b} {i}" for a, b, i in v["spans"]))
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "hazards", f"{key} wssi: {e!r}"[:200])
        try:
            cur["avy"] = {f'{p.get("center_id")} {p.get("name")}': (p.get("danger_level") or -1, f"mi {a}-{b}") for a, b, p in hazards.avalanche(r)}
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "hazards", f"{key} avalanche: {e!r}"[:200])
        try:
            cur["sensor"] = {}
            sens = hazards.sensors(r)
            store.kv_set(c, f"sensorhealth:{key}", {"ts": time.time(), "down": [x["name"] for x in sens if x.get("mi") is None]})
            for x in sens:
                if x.get("mi") is None:
                    continue
                c.execute("INSERT OR IGNORE INTO sensor_history VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (key, x["name"], round(x.get("ts") or time.time()), x["mi"], x.get("air_f"), x.get("surface_f"), x.get("surface"),
                           x.get("precip"), x.get("gust_mph"), x.get("src") or x.get("state")))
                c.commit()
                fl = hazards.sensor_flag(x)
                cur["sensor"][x["name"]] = (fl if fl.startswith(("ICY", "FREEZING", "SNOW", "PRECIP")) else "", x["mi"])
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "hazards", f"{key} sensors: {e!r}"[:200])
        if synoptic.token():  # Synoptic/MesoWest pavement series (only with the owner's token)
            sy = synoptic.stations(r, hours=1)
            if sy.get("error"):
                store.event(c, "warn", "hazards", f"{key} synoptic: {sy['error']}"[:200])
            for st in sy.get("stations", []):
                for o in st["obs"]:
                    try:
                        ts = dt.datetime.fromisoformat(o["t"].replace("Z", "+00:00")).timestamp()
                    except (ValueError, AttributeError):
                        continue
                    c.execute("INSERT OR IGNORE INTO sensor_history VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (key, f'{st["name"]} [{st["station"]}]', round(ts), st["mi"], o["air_f"], o["road_f"], o["surface"],
                               None if o["precip_in"] is None else str(o["precip_in"]), o["gust_mph"], "Synoptic"))
            c.commit()
        # The change detector carries failed layers forward and drops WSSI validity times.
        # Keep only successful observations for the public routes page.
        impacts = {"ts": time.time(), "avy": cur.get("avy", {})}
        if "wssi" in cur:
            impacts["wssi"] = [(a.timestamp(), b.timestamp(), spans) for a, b, spans in hazards.wssi_ranges_utc(w)]
        store.kv_set(c, f"road_impacts:{key}", impacts)
        prev = json.loads(store.kv_get(c, f"hazards:{key}", "{}") or "{}")
        first = not prev
        merged = {k: cur.get(k, prev.get(k, {})) for k in ("wssi", "avy", "sensor")}  # a failed layer keeps its last state
        if not first:
            for kind, sev, msg, mi in hazard_changes({k: {kk: tuple(vv) for kk, vv in v.items()} for k, v in prev.items()}, merged):
                cond_event(c, kind, msg, route=key, mi=mi, severity=sev)
        store.kv_set(c, f"hazards:{key}", json.dumps(merged))
        try:  # pre-warm the road_hazards tool cache (inputs are HTTP-cached, so this is cheap)
            txt = hazards.render(r)
            store.kv_set(c, f"hz:{key}:", {"ts": time.time(), "text": txt, "prov": lib.prov_summary(prov)})
        except Exception:  # noqa: BLE001
            pass
        store.kv_set(c, f"hazts:{key}", time.time())
        store.kv_set(c, f"prov:hazards:{key}", lib.prov_summary(prov))
        served(c, "hazards", key)
        done[key] = {k: len(v) for k, v in merged.items()}
    return done or None


def job_roadwx(c, keys=None):
    """Every 10 min per trip route: plow breadcrumbs -> plow_passes, UDOT 3-h road forecast -> road_forecasts,
    CHP CAD incidents -> chp_incidents. Alerts: UDOT snow/ice on-route (new issuance), CHP closure / chain control."""
    done = {}
    t0 = time.time()
    # Most overdue first; stop starting routes after ROADWX_BUDGET_S so a cold cycle (CHP CAD ~2 min per CA route)
    # never runs into the 540 s job deadline. Routes left over go first on the next run, 60 s later.
    hz = hazard_routes(c)
    w_routes = warm(c)
    keys = sorted(hz if keys is None else [k for k in keys if k in hz or forced(c, "roadwx", k)],
                  key=lambda k: float(store.kv_get(c, f"rwxts:{k}", 0) or 0))
    for key in keys:
        if time.time() - float(store.kv_get(c, f"rwxts:{key}", 0) or 0) < CFG["ROADWX_EVERY_MIN"] * 60 * route_factor(c, key, w_routes) \
                and not forced(c, "roadwx", key):
            continue
        if time.time() - t0 > CFG["ROADWX_BUDGET_S"]:
            done["deferred"] = done.get("deferred", 0) + 1
            continue
        try:
            r = lib.Route(key)
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "roadwx", f"{key}: route geometry {e!r}"[:200])
            continue
        prov, n = lib.prov_start(), {}
        try:
            pts = roadwx.plows(r)
            for p in pts:
                if p.get("error"):
                    store.event(c, "warn", "roadwx", f'{key} plows {p["src"]}: {p["error"]}'[:200])
                    continue
                c.execute("INSERT OR IGNORE INTO plow_passes VALUES (?,?,?,?,?,?,?,?,?)",
                          (key, p["vehicle"], p["ts"], p["mi"], p["speed"], p["bearing"], p["lat"], p["lon"], p["src"]))
            c.commit()  # never hold the write lock across the network calls below
            n["plow_pts"] = len(pts)
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "roadwx", f"{key} plows: {e!r}"[:200])
        try:
            rows = [x for x in roadwx.udot_forecast(r) if not x.get("error")]
            new_issue = rows and not c.execute("SELECT 1 FROM road_forecasts WHERE route=? AND issued=? LIMIT 1", (key, rows[0]["issued"])).fetchone()
            for x in rows:
                c.execute("INSERT OR REPLACE INTO road_forecasts VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (key, x["issued"], x["start"], x["end"], x["from_mi"], x["to_mi"], x["roadway"], x["forecast"], x["rank"], time.time()))
            if new_issue:
                bad = [x for x in rows if (x["rank"] or 0) >= 2]
                if bad:
                    w = max(bad, key=lambda x: x["rank"])
                    cond_event(c, "udot_forecast", f'UDOT forecasts {w["forecast"]} on {w["roadway"]} {w["start"]}..{w["end"]} '
                               f'({len(bad)} segment-windows slush/snow/ice, issued {w["issued"]})', route=key, mi=w["from_mi"],
                               severity=3 if w["rank"] >= 3 else 2)
            c.commit()
            n["udot_rows"] = len(rows)
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "roadwx", f"{key} udot forecast: {e!r}"[:200])
        try:
            t_chp = time.time()
            inc = roadwx.chp(r)
            store.kv_set(c, f"chpts:{key}", {"ts": t_chp, "errors": [f'{x["center"]}: {x["error"]}' for x in inc if x.get("error")]})
            for x in inc:
                if x.get("error"):
                    store.event(c, "warn", "roadwx", f'{key} CHP {x["center"]}: {x["error"]}'[:200])
                    continue
                fl = roadwx.chp_flags(x)
                old = c.execute("SELECT flags FROM chp_incidents WHERE route=? AND center=? AND no=?", (key, x["center"], x["no"])).fetchone()
                c.execute("""INSERT INTO chp_incidents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(route, center, no) DO UPDATE SET
                             last_seen=excluded.last_seen, type=excluded.type, flags=excluded.flags, log=excluded.log""",
                          (key, x["center"], x["no"], time.time(), time.time(), x["time"], x["type"], x["location"], x["loc_desc"], x["area"],
                           x.get("lat"), x.get("lon"), x["mi"], json.dumps(fl), json.dumps(x.get("log", []))))
                hot = [f for f in fl if f in ("closure/hold mentioned", "chain control", "spinouts")] if "cleared" not in fl else []
                if hot and (old is None or set(hot) - set(json.loads(old["flags"] or "[]"))):
                    cond_event(c, "chp", f'CHP {x["type"]}: {x["location"]} / {x["loc_desc"]} ({", ".join(hot)})'
                               + (f' - {x["log"][0]}' if x.get("log") else ""), route=key, mi=x["mi"],
                               severity=3 if "closure/hold mentioned" in hot else 2)
            c.commit()
            n["chp"] = len(inc)
        except Exception as e:  # noqa: BLE001
            store.event(c, "warn", "roadwx", f"{key} chp: {e!r}"[:200])
        store.kv_set(c, f"rwxts:{key}", time.time())
        store.kv_set(c, f"prov:roadwx:{key}", lib.prov_summary(prov))
        served(c, "roadwx", key)
        done[key] = n
    return done or None


def trip_expired(params: dict) -> bool:
    import planner
    today = dt.date.today().isoformat()
    if params.get("day_windows"):
        return max(x[0] for x in planner.parse_windows("", "", 0, params["day_windows"])) < today
    return bool(params.get("start_date")) and params["start_date"] < today


def job_trips(c):
    """Re-plan each active saved trip every TRIP_EVERY_MIN; alert when the best plan changes (or stops fitting)."""
    import planner
    for t in c.execute("SELECT * FROM trips WHERE active=1 ORDER BY COALESCE(last_run, 0)").fetchall():
        if time.time() - (t["last_run"] or 0) < CFG["TRIP_EVERY_MIN"] * 60:
            continue
        params = json.loads(t["params"])
        if trip_expired(params):
            c.execute("UPDATE trips SET active=0 WHERE name=?", (t["name"],))
            c.commit()
            cond_event(c, "plan", f"trip {t['name']}: start date passed - stopped re-planning", route=params.get("route"), severity=0)
            continue
        prov = lib.prov_start()
        out = planner.run(**params)
        sig, summ, text = planner.signature(out), planner.summary(out), planner.render(out)
        if t["last_sig"] and sig != t["last_sig"]:
            p = planner.best_plan(out)
            old_score = None
            try:
                old_score = int(t["last_summary"].rsplit("score ", 1)[1])
            except Exception:  # noqa: BLE001
                pass
            sev = 3 if p is None else 2 if (old_score is not None and p["score"] - old_score >= 5) or t["last_sig"] == "NONE" else 1
            cond_event(c, "plan", f"trip {t['name']}: best plan changed: {t['last_summary']} -> {summ}", route=out["route"].key, severity=sev)
        c.execute("UPDATE trips SET last_run=?, last_sig=?, last_summary=?, last_text=? WHERE name=?", (time.time(), sig, summ, text, t["name"]))
        store.kv_set(c, f"prov:trip:{t['name']}", lib.prov_summary(prov))
        c.commit()
        return {"trip": t["name"], "best": summ}  # one trip per run keeps the job inside its deadline
    return None


def due_work(c, now=None):
    """Yields (kind, key, why) for per-route jobs due now, for the Huey dispatcher (a generator, so cheap checks are
    enqueued before the camera pass, which may need route geometry). why: "forced" (MCP refresh_now),
    "first" (warm route with no data yet), or the route's warm reason ("storm" / "demand" / "all"). Cold routes only
    appear when forced. Mirrors the interval checks inside the job functions (which re-check, so a stale queue entry
    is a cheap no-op)."""
    now = now or time.time()
    w_routes = warm(c)
    routes_cfg = lib.load_routes()
    forced_keys = {}
    for r in c.execute("SELECT k, v FROM kv WHERE k LIKE 'force:%'"):
        _, kind, key = r["k"].split(":", 2)
        if kind in ("conditions", "weather", "hazards", "roadwx") and forced(c, kind, key):
            forced_keys.setdefault(kind, set()).add(key)
    for kind in ("conditions", "weather", "hazards", "roadwx"):
        for key in sorted(forced_keys.get(kind, ())):
            yield (kind, key, "forced")
    polled = watched_routes(c)
    for key in polled:
        why = w_routes.get(key, "all")
        f = demand.interval_factor(why)
        if key not in forced_keys.get("conditions", ()):
            last = c.execute("SELECT MAX(ts) t FROM conditions WHERE route=?", (key,)).fetchone()["t"]
            if last is None or now - last >= CFG["COND_EVERY_MIN"] * 60 * f:
                yield ("conditions", key, "first" if last is None else why)
        if key not in forced_keys.get("weather", ()):
            corridor = (routes_cfg.get(key) or {}).get("kind") == "corridor"
            last = c.execute("SELECT MAX(ts) t FROM weather WHERE route=?", (key,)).fetchone()["t"]
            every = CFG["CORRIDOR_WEATHER_EVERY_MIN" if corridor else "WEATHER_EVERY_MIN"] * 60 * f
            if last is None or now - last >= every:
                yield ("weather", key, "first" if last is None else why)
    for key in hazard_routes(c):
        f = demand.interval_factor(w_routes.get(key))
        for kind, stamp, every in (("hazards", "hazts", CFG["HAZARDS_EVERY_MIN"]), ("roadwx", "rwxts", CFG["ROADWX_EVERY_MIN"])):
            if key in forced_keys.get(kind, ()):
                continue
            last = float(store.kv_get(c, f"{stamp}:{key}", 0) or 0)
            if now - last >= every * 60 * f:
                yield (kind, key, "first" if not last else w_routes.get(key, "trip"))
    if camqueue.enabled():
        return  # cameras are scheduled by service/camqueue.py (priority queue, per-host limits), not per-route tasks
    groups = {}
    for cam in due_cameras(c, watched_cameras(c)):
        groups.setdefault(cam.get("route") or DIRECT, 0)
        groups[cam.get("route") or DIRECT] += 1
    for g in sorted(groups):
        yield ("cameras", g, w_routes.get(g, "watch"))


SNAPSHOT_PATH = os.path.join(store.DATA, "public", "snapshot.json")


def job_snapshot(c, now=None):
    """Every 60 s: a small public JSON of the latest stored state (per route: worst chain control, snapshot time and
    age, polling state; regions; collector heartbeat) at $RW_DATA/public/snapshot.json, written atomically, for the
    front end / Worker to serve. Reads the DB only: never an upstream call."""
    now = now or time.time()
    w_routes = warm(c)
    routes_cfg = lib.load_routes()
    latest = {r["route"]: r for r in c.execute(
        "SELECT route, ts, worst, n_alerts FROM conditions WHERE id IN (SELECT MAX(id) FROM conditions GROUP BY route)")}
    routes = {}
    for k, m in routes_cfg.items():
        if k.startswith("_"):
            continue
        r = latest.get(k)
        routes[k] = {"name": m.get("name", k), "kind": m.get("kind") or "trip", "states": m.get("states", []),
                     "worst": r["worst"] if r else None, "ts": round(r["ts"]) if r else None,
                     "age_s": round(now - r["ts"]) if r else None, "nws_alerts": r["n_alerts"] if r else None,
                     "polling": w_routes.get(k, "cold")}
    regions = [{"key": rg.get("key"), "name": rg.get("name"), "active": rg.get("active") is True,
                "routes": [x for x in rg.get("routes") or [] if x in routes]} for rg in demand.load_regions()]
    snap = {"generated_at": round(now), "heartbeat": store.kv_get(c, "heartbeat"), "routes": routes, "regions": regions}
    os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
    tmp = f"{SNAPSHOT_PATH}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(snap, f, separators=(",", ":"))
    os.replace(tmp, SNAPSHOT_PATH)
    return None  # idle result: no kv churn every minute


def job_health(c, now=None):
    """Every 5 min: Slack health alerts (RW_SLACK_WEBHOOK; rate-limited): disk over ALERT_DISK_PCT, and conditions
    ingestion stopped for storm-set routes for INGEST_STALE_MIN (other polled routes: that or 3 polling intervals). A stale collector heartbeat is alerted by
    deploy/route-watch-health.sh (this process cannot report its own death); job failure streaks by record_job_result."""
    now = now or time.time()
    out = {}
    used, free = disk_pct()
    if used >= CFG["ALERT_DISK_PCT"]:
        out["disk"] = lib.slack_alert("disk", f"disk {used:.0f}% full, {free:.1f} GB free: resize the droplet/volume", 6 * 3600)
    started = float(store.kv_get(c, "collector_started", 0) or 0)
    stale_s = CFG["INGEST_STALE_MIN"] * 60
    if started and now - started > stale_s:
        stale = []
        # storm-set routes: INGEST_STALE_MIN. Every other route the collector is polling (demand / tracked): the same
        # floor, or 3 of its own polling intervals when demand polling spaces it out more (a route whose fetch keeps
        # failing must never sit frozen unnoticed, as i80 & co did for three weeks behind an NDOT 403).
        w_routes = warm(c)
        limits = {k: stale_s for k in demand.storm_set()}
        for k in watched_routes(c):
            limits.setdefault(k, max(stale_s, 3 * CFG["COND_EVERY_MIN"] * 60 * route_factor(c, k, w_routes)))
        for key in sorted(limits):
            last = c.execute("SELECT MAX(ts) t FROM conditions WHERE route=?", (key,)).fetchone()["t"] or 0
            if now - last > limits[key]:
                stale.append(f"{key} ({'never' if not last else f'{(now - last) / 60:.0f} min'})")
        if stale:
            out["ingest"] = lib.slack_alert("ingest", f"no conditions ingested for storm-set/tracked routes in {CFG['INGEST_STALE_MIN']}+ min: "
                                            + ", ".join(stale[:12]), props={"routes": len(stale)})
            out["stale"] = len(stale)
    return out or None


def record_job_result(c, name, r, e, dur, deadline, label=None):
    """Bookkeeping after one job run (legacy loop and Huey tasks): kv job:<name> result, failure streak per label,
    a service alert after 2 failures and a Slack alert after ALERT_JOB_FAILS, sampled job_run telemetry."""
    label = label or name
    if e is not None:
        store.event(c, "error", name, repr(e) if label == name else f"{label}: {e!r}")
        fails = (store.kv_get(c, f"jobfails:{label}", 0) or 0) + 1
        store.kv_set(c, f"jobfails:{label}", fails)
        if fails >= 2 and time.time() - (store.kv_get(c, f"jobalert:{label}", 0) or 0) > 3600:
            store.kv_set(c, f"jobalert:{label}", time.time())
            cond_event(c, "service", f"collector job '{label}' failed {fails}x in a row: {repr(e)[:160]} - data from it may be stale",
                       severity=1)
        if fails >= CFG["ALERT_JOB_FAILS"]:
            lib.slack_alert(f"job:{label}", f"collector job '{label}' failed {fails}x in a row: {repr(e)[:200]}")
    elif r:
        store.kv_set(c, f"job:{name}", {"ts": time.time(), "result": r, **({"key": label} if label != name else {})})
        store.kv_set(c, f"jobfails:{label}", 0)
    else:
        store.kv_set(c, f"job:{name}:idle", time.time())
        if label != name:
            store.kv_set(c, f"jobfails:{label}", 0)
    if e is not None or (r and (dur > JOB_SLOW_FRAC * deadline or telemetry.sample(f"job_run:{name}", JOB_RUN_SAMPLE_N))):
        telemetry.capture("job_run", {"job": name, "key": label, "ok": e is None, "duration_s": round(dur, 2), "slow": dur > JOB_SLOW_FRAC * deadline,
                                      "error": repr(e)[:200] if e is not None else None,
                                      **({"result": json.dumps(r, default=str)[:400]} if r else {})})


JOBS = [  # name, fn, every_s, deadline_s
    ("machine", job_machine, 60, 60),
    ("catalog", job_catalog, 600, 600),
    ("cameras", job_cameras, 30, 240),
    ("conditions", job_conditions, 60, 300),
    ("weather", job_weather, 60, 180),
    ("prune", job_prune, 900, 300),
    ("places", job_places, 60, 240),
    ("corridors", job_corridors, 300, 60),
    ("hazards", job_hazards, 60, 540),
    ("roadwx", job_roadwx, 60, 540),
    ("trips", job_trips, 300, 540),
    ("snapshot", job_snapshot, 60, 60),
    ("health", job_health, 300, 120),
]


MAX_ABANDONED = 6  # hung threads tolerated before the process exits so systemd restarts it clean

# Telemetry thinning (only what is sent to PostHog; jobs, the machine table and the systemd watchdog are unaffected).
TELEMETRY_OPS_INTERVAL_S = int(os.environ.get("RW_TELEMETRY_OPS_INTERVAL_S", 300))  # heartbeat + cameras_polled cadence
JOB_RUN_SAMPLE_N = int(os.environ.get("RW_TELEMETRY_JOB_SAMPLE_N", 10))  # send 1 in N successful job_run events
JOB_SLOW_FRAC = 0.5  # a successful run taking over half its deadline is always sent


def _job_thread(name, fn, box):
    try:
        jc = store.connect()  # sqlite connections are per-thread
        try:
            box["r"] = fn(jc)
        finally:
            jc.close()
    except Exception as e:  # noqa: BLE001
        box["e"] = e


WAL_CHECKPOINT_S = int(os.environ.get("RW_WAL_CHECKPOINT_S", 600))  # keep the WAL small: page reads stay fast for the server


def loop(once=False, max_ticks=None):
    """Jobs run concurrently, each in its own thread with its own deadline: a slow upstream (e.g. a weather API
    stalling for minutes) never delays camera polling or the heartbeat. A job is not restarted while its previous
    run is still going. Threads past their deadline are abandoned and logged; too many abandoned threads -> exit(1)
    and systemd restarts the process (the only way to truly kill a hung thread)."""
    global _last_beat
    _last_ckpt = time.time()
    c = store.connect()
    store.event(c, "info", "collector", f"start (legacy loop) pid={os.getpid()} cfg={CFG}")
    store.kv_set(c, "collector_started", time.time())
    try:
        store.event(c, "info", "collector", f"interstate corridors tracked: {ensure_corridor_watches(c)}")
    except Exception as e:  # noqa: BLE001
        store.event(c, "error", "collector", f"corridor watches: {e!r}")
    telemetry.capture("collector_start", {"pid": os.getpid(), "classifier": os.environ.get("RW_CLASSIFIER") or None})
    sd_notify("READY=1")
    last_run, running, abandoned, ticks = {}, {}, 0, 0
    while True:
        t0 = time.time()
        ticks += 1
        if max_ticks and ticks > max_ticks:
            return {"abandoned": abandoned}
        for name, fn, every, deadline in JOBS:
            if name in running:
                th, started, box = running[name]
                if th.is_alive() and t0 - started > deadline:
                    abandoned += 1
                    telemetry.capture("job_timeout", {"job": name, "deadline_s": deadline, "abandoned": abandoned})
                    store.event(c, "error", name, f"timed out after {deadline}s (abandoned thread #{abandoned})")
                    del running[name]
                elif not th.is_alive():
                    del running[name]
                    record_job_result(c, name, box.get("r"), box.get("e"), time.time() - started, deadline)
                continue
            kicked = float(store.kv_get(c, f"kick:{name}", 0) or 0) > last_run.get(name, 0)  # MCP refresh_now
            if not once and t0 - last_run.get(name, 0) < every and not kicked:
                continue
            last_run[name] = t0
            box = {}
            th = threading.Thread(target=_job_thread, args=(name, fn, box), name=name, daemon=True)
            th.start()
            running[name] = (th, t0, box)
        if abandoned >= MAX_ABANDONED:
            store.event(c, "error", "collector", f"{abandoned} hung job threads; exiting for a clean systemd restart")
            telemetry.capture("collector_exit_hung", {"abandoned": abandoned}); telemetry.flush(5)
            sys.exit(1)
        _last_beat = time.time()
        store.kv_set(c, "heartbeat", _last_beat)
        sd_notify("WATCHDOG=1")
        if _last_beat - _last_ckpt >= WAL_CHECKPOINT_S:
            _last_ckpt = _last_beat
            store.checkpoint(c)
        if once:
            deadline_all = time.time() + max(d for *_, d in JOBS)
            while running and time.time() < deadline_all:
                for name in list(running):
                    th, _, box = running[name]
                    th.join(0.5)
                    if not th.is_alive():
                        del running[name]
                        if "e" in box:
                            store.event(c, "error", name, repr(box["e"]))
                        elif box.get("r"):
                            store.kv_set(c, f"job:{name}", {"ts": time.time(), "result": box["r"]})
            return
        wake = t0 + max(min(1, CFG["LOOP_S"]), CFG["LOOP_S"] - (time.time() - t0))
        while time.time() < wake:  # sleep, but wake early when an agent asks for a refresh
            time.sleep(min(2, max(0.05, wake - time.time())))
            if float(store.kv_get(c, "kick:any", 0) or 0) > t0:
                break


HEARTBEAT_STALE_S = int(os.environ.get("RW_HEARTBEAT_STALE_S", 600))


def check_heartbeat(now=None) -> int:
    """Outside watchdog (deploy/route-watch-alerts.timer, every 5 min): Slack when the collector heartbeat is stale or
    the server's /health fails, since neither process can report its own death. Returns 1 if anything was wrong."""
    now = now or time.time()
    bad = 0
    c = store.connect()
    try:
        hb = float(store.kv_get(c, "heartbeat", 0) or 0)
    finally:
        c.close()
    if now - hb > HEARTBEAT_STALE_S:
        bad = 1
        lib.slack_alert("heartbeat", f"collector heartbeat is {(now - hb) / 60:.0f} min old" if hb else "collector has no heartbeat yet",
                        props={"age_s": round(now - hb) if hb else None})
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{os.environ.get('RW_PORT', '8787')}/health", timeout=10) as r:
            ok = b'"ok":true' in r.read().replace(b" ", b"")
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        bad = 1
        lib.slack_alert("server", "server /health is failing (route-watch-health.timer restarts it every 2 min)")
    return bad


if __name__ == "__main__":
    os.environ.setdefault("RW_OM_ROLE", "background")  # Open-Meteo: the collector gets a share; agents' tool calls keep the rest
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="one pass of every job on the legacy loop, then exit")
    ap.add_argument("--legacy", action="store_true", help="run on the legacy thread loop instead of Huey")
    ap.add_argument("--check-heartbeat", action="store_true", help="Slack if the collector heartbeat is stale or /health fails")
    a = ap.parse_args()
    if a.check_heartbeat:
        sys.exit(check_heartbeat())
    if a.once or a.legacy or os.environ.get("RW_ORCHESTRATOR") == "legacy":
        loop(a.once)
    else:
        try:
            import jobs
        except ImportError as e:  # huey missing (e.g. a dev run without the lockfile): keep collecting
            print(f"huey unavailable ({e}); falling back to the legacy loop", file=sys.stderr)
            loop()
        else:
            jobs.run_consumer()

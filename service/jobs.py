"""Scout job orchestration on Huey (SqliteHuey at $RW_DATA/jobs.db, one consumer process, a small thread pool).

Replaces the hand-rolled thread loop in collector.loop() (kept as a fallback: collector.py --legacy, and --once).

  periodic (crontab, every minute unless noted)      priority
    heartbeat   watchdog + overdue-task monitor        100   sd_notify WATCHDOG=1 only from here
    dispatch    enqueue due per-route work             95    conditions / weather / cameras / hazards / roadwx
    snapshot    write $RW_DATA/public/snapshot.json    90    from the DB only, no upstream calls
    machine     disk/mem/load + http accounting        70
    places      ZIP weather points + NWS alerts        55
    health      Slack health alerts (every 5 min)      30
    corridors   standing watches (every 5 min)         20
    prune       cache + disk alerts (every 15 min)     20
    trips       saved trip re-plans (every 5 min)      15
    catalog     camera catalog, warm states only (hourly check; 24 h per state)  10
  per-route tasks (enqueued by dispatch, one lock per route+kind, retries with back-off, expire if stale)
    t_conditions 80 (85 when an agent/page asked)  t_weather 60  t_cameras 50  t_hazards 40  t_roadwx 40
  camera images: NOT Huey tasks while RW_CAMQUEUE is on (default): service/camqueue.py runs its own scheduler thread
  (priority queue by demand + staleness, per-host token buckets / concurrency / circuit breakers, conditional GETs);
  t_cameras is kept for RW_CAMQUEUE=0.

What gets dispatched is decided by service/demand.py: only storm-set (active region) and recently demanded routes.

Never stuck: Huey thread workers cannot be killed, so (1) every network task takes a slot of a semaphore sized
WORKERS-1, leaving one worker free for heartbeat/dispatch/snapshot (a full semaphore re-queues the task in 20 s);
(2) heartbeat logs any task past its deadline and, when WORKERS-1 tasks are stuck past their deadlines, exits so
systemd restarts the process; (3) if the heartbeat task itself stops running (consumer wedged), WATCHDOG=1 stops and
systemd's WatchdogSec kills the process. Locks are flushed at start (a killed task's lock would otherwise stay).

  uv run service/collector.py           # runs this consumer (default)
  RW_JOB_WORKERS=4                       # thread pool size
"""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

from huey import SqliteHuey, crontab  # noqa: E402
from huey.exceptions import RetryTask, TaskLockedException  # noqa: E402

import camqueue  # noqa: E402
import collector as col  # noqa: E402
import demand  # noqa: E402
import lib  # noqa: E402
import store  # noqa: E402
import telemetry  # noqa: E402

WORKERS = max(2, int(os.environ.get("RW_JOB_WORKERS", "4")))
JOBS_DB = os.path.join(store.DATA, "jobs.db")
HUEY_NAME = "scout"

os.makedirs(store.DATA, exist_ok=True)
huey = SqliteHuey(HUEY_NAME, filename=JOBS_DB, results=False, store_none=False, utc=True,
                  immediate=os.environ.get("RW_HUEY_IMMEDIATE") == "1")

P_HEART, P_DISPATCH, P_SNAPSHOT, P_URGENT, P_COND, P_MACHINE = 100, 95, 90, 85, 80, 70
P_WEATHER, P_PLACES, P_CAMERAS, P_HAZ, P_HEALTH, P_MAINT, P_TRIPS, P_CATALOG = 60, 55, 50, 40, 30, 20, 15, 10

DEADLINES = {"conditions": 300, "weather": 180, "cameras": 240, "hazards": 540, "roadwx": 540, "places": 240,
             "trips": 540, "catalog": 900, "prune": 300, "corridors": 60, "machine": 60, "snapshot": 60, "health": 120,
             "dispatch": 60}

NET = threading.BoundedSemaphore(max(1, WORKERS - 1))  # network tasks; one worker always free for the light ones
RUNNING: dict[str, dict] = {}   # task label -> {start, deadline, reported}
PENDING: set[str] = set()       # labels enqueued and not finished (in this process), to avoid queue pile-ups
_state_lock = threading.Lock()
STARTED = time.time()
log = logging.getLogger("scout.jobs")


def _label(kind, key=None):
    return f"{kind}:{key}" if key is not None else kind


def run_job(kind, fn, key=None, net=True, deadline=None):
    """Run fn(c) under a per-(kind,key) Huey lock, with deadline tracking and the collector's result bookkeeping
    (kv job:<kind>, failure streaks, service alerts). Raises on failure so Huey retries with back-off."""
    label = _label(kind, key)
    deadline = deadline or DEADLINES.get(kind, 300)
    if net and not NET.acquire(blocking=False):
        raise RetryTask(delay=20)
    try:
        with huey.lock_task(label):
            with _state_lock:
                RUNNING[label] = {"start": time.time(), "deadline": deadline, "reported": False}
            c = store.connect()
            t0, err, r = time.time(), None, None
            try:
                r = fn(c)
            except Exception as e:  # noqa: BLE001
                err = e
            finally:
                try:
                    col.record_job_result(c, kind, r, err, time.time() - t0, deadline, label=label)
                finally:
                    c.close()
            if err is not None:
                raise err
            return r
    except TaskLockedException:
        return None  # the previous run for this route/kind is still going: skip, the next dispatch will catch up
    finally:
        with _state_lock:
            RUNNING.pop(label, None)
            PENDING.discard(label)
        if net:
            NET.release()


# ---------------- per-route tasks ----------------
_RT = dict(retries=2, retry_delay=60, retry_backoff=2, expires=900)


@huey.task(priority=P_COND, **_RT)
def t_conditions(route):
    return run_job("conditions", lambda c: col.job_conditions(c, keys=[route]), key=route)


@huey.task(priority=P_WEATHER, **_RT)
def t_weather(route):
    return run_job("weather", lambda c: col.job_weather(c, keys=[route]), key=route)


@huey.task(priority=P_CAMERAS, retries=1, retry_delay=120, expires=600)
def t_cameras(group):
    return run_job("cameras", lambda c: col.job_cameras(c, route=group), key=group)


@huey.task(priority=P_HAZ, **_RT)
def t_hazards(route):
    return run_job("hazards", lambda c: col.job_hazards(c, keys=[route]), key=route)


@huey.task(priority=P_HAZ, **_RT)
def t_roadwx(route):
    return run_job("roadwx", lambda c: col.job_roadwx(c, keys=[route]), key=route)


TASKS = {"conditions": t_conditions, "weather": t_weather, "cameras": t_cameras, "hazards": t_hazards, "roadwx": t_roadwx}
DEFAULT_PRIORITY = {"conditions": P_COND, "weather": P_WEATHER, "cameras": P_CAMERAS, "hazards": P_HAZ, "roadwx": P_HAZ}


def enqueue(kind, key, urgent=False):
    """Enqueue one per-route task unless the same one is already pending in this process. Returns True if queued."""
    label = _label(kind, key)
    with _state_lock:
        if label in PENDING:
            return False
        PENDING.add(label)
    TASKS[kind](key, priority=P_URGENT if urgent else DEFAULT_PRIORITY[kind])
    return True


def dispatch_once(c, urgent_new=False, now=None):
    """Enqueue every due per-route job (collector.due_work decides, from demand.warm_routes and data ages)."""
    queued = []
    for kind, key, why in col.due_work(c, now=now):
        urgent = why in ("forced", "first") or (urgent_new and why == "demand")
        if enqueue(kind, key, urgent=urgent):
            queued.append(f"{kind}:{key}" + ("!" if urgent else ""))
    return queued


# ---------------- periodic tasks ----------------
MAX_STUCK = max(1, WORKERS - 1)


def check_overdue(now=None):
    """Tasks past their deadline: log once each; returns how many are stuck."""
    now = now or time.time()
    stuck = 0
    with _state_lock:
        items = list(RUNNING.items())
    for label, st in items:
        if now - st["start"] > st["deadline"]:
            stuck += 1
            if not st["reported"]:
                st["reported"] = True
                c = store.connect()
                try:
                    store.event(c, "error", label.split(":")[0], f"{label} timed out after {st['deadline']}s (worker still busy)")
                finally:
                    c.close()
                telemetry.capture("job_timeout", {"job": label, "deadline_s": st["deadline"], "stuck": stuck})
    return stuck


@huey.periodic_task(crontab(minute="*"), priority=P_HEART)
def heartbeat():
    stuck = check_overdue()
    if stuck >= MAX_STUCK:
        msg = f"{stuck} job workers stuck past their deadlines ({', '.join(RUNNING)}); exiting for a clean systemd restart"
        c = store.connect()
        store.event(c, "error", "collector", msg)
        c.close()
        lib.slack_alert("collector:stuck", f"collector: {msg}", sync=True)
        telemetry.capture("collector_exit_hung", {"stuck": stuck})
        telemetry.flush(5)
        os._exit(1)
    col._last_beat = time.time()
    c = store.connect()
    try:
        store.kv_set(c, "heartbeat", col._last_beat)
        if camqueue.ensure_running():  # the camera fetch scheduler thread died: restart it
            store.event(c, "warn", "camqueue", "camera scheduler thread was not running; restarted")
        store.kv_set(c, "jobs:state", {"running": {k: round(time.time() - v["start"]) for k, v in RUNNING.items()},
                                       "pending": len(PENDING), "workers": WORKERS, "started": STARTED,
                                       "camqueue": camqueue.state()})
    finally:
        c.close()
    col.sd_notify("WATCHDOG=1")
    return {"stuck": stuck}


@huey.periodic_task(crontab(minute="*"), priority=P_DISPATCH)
def dispatch():
    c = store.connect()
    try:
        return dispatch_once(c)
    finally:
        c.close()


def _periodic(kind, fn, cron, priority, net=True):
    def body():
        return run_job(kind, fn, net=net)
    body.__name__ = f"p_{kind}"
    return huey.periodic_task(cron, priority=priority, name=f"p_{kind}")(body)


p_snapshot = _periodic("snapshot", col.job_snapshot, crontab(minute="*"), P_SNAPSHOT, net=False)
p_machine = _periodic("machine", col.job_machine, crontab(minute="*"), P_MACHINE, net=False)
p_places = _periodic("places", col.job_places, crontab(minute="*"), P_PLACES)
p_health = _periodic("health", col.job_health, crontab(minute="*/5"), P_HEALTH, net=False)
p_corridors = _periodic("corridors", col.job_corridors, crontab(minute="*/5"), P_MAINT, net=False)
p_prune = _periodic("prune", col.job_prune, crontab(minute="*/15"), P_MAINT, net=False)
p_trips = _periodic("trips", col.job_trips, crontab(minute="*/5"), P_TRIPS)
p_catalog = _periodic("catalog", col.job_catalog, crontab(minute="7"), P_CATALOG)


# ---------------- consumer ----------------
def flush_all_locks():
    """Delete every scout lock left in jobs.db by a killed process (Huey only flushes locks it knows by name)."""
    try:
        with sqlite3.connect(JOBS_DB, timeout=10) as db:
            return db.execute("DELETE FROM kv WHERE key LIKE ?", (f"{HUEY_NAME}.lock.%",)).rowcount
    except sqlite3.Error:
        return 0


def demand_watcher(stop: threading.Event, every_s: float = 5.0):
    """Every few seconds: when a cold route was just requested (demand:kick) or an agent asked for a refresh
    (kick:any, MCP refresh_now), dispatch at once with high priority instead of waiting for the minute tick."""
    seen = {"demand:kick": time.time(), "kick:any": time.time()}
    while not stop.wait(every_s):
        try:
            c = store.connect()
            try:
                fresh = False
                for k in seen:
                    v = float(store.kv_get(c, k, 0) or 0)
                    if v > seen[k]:
                        seen[k], fresh = v, True
                if fresh:
                    q = dispatch_once(c, urgent_new=True)
                    if q:
                        log.info("demand dispatch: %s", q)
            finally:
                c.close()
        except Exception as e:  # noqa: BLE001
            log.warning("demand watcher: %r", e)


def run_consumer():
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    n = flush_all_locks()
    c = store.connect()
    store.event(c, "info", "collector", f"start (huey, {WORKERS} workers) pid={os.getpid()} flushed_locks={n} cfg={col.CFG}")
    store.kv_set(c, "collector_started", time.time())
    try:
        store.event(c, "info", "collector", f"standing watches: {col.ensure_corridor_watches(c)}; "
                    f"polling: {demand.summary(c)}"[:1900])
    except Exception as e:  # noqa: BLE001
        store.event(c, "error", "collector", f"corridor watches: {e!r}")
    c.close()
    telemetry.capture("collector_start", {"pid": os.getpid(), "orchestrator": "huey", "workers": WORKERS})
    consumer = huey.create_consumer(workers=WORKERS, worker_type="thread", periodic=True, check_worker_health=True,
                                    flush_locks=True)
    stop = threading.Event()
    threading.Thread(target=demand_watcher, args=(stop,), daemon=True, name="demand-watcher").start()
    camqueue.start()  # camera images: one priority queue with per-host limits (service/camqueue.py)
    heartbeat()   # first beat + dispatch right away rather than at the next minute boundary
    dispatch()
    col.sd_notify("READY=1")
    try:
        consumer.run()
    finally:
        stop.set()
        camqueue.stop()

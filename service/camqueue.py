"""Camera fetch scheduler: the one path every collector camera image fetch goes through.

Why: camera stills are by far Scout's biggest upstream load (hundreds of cameras, every 10-30 min), on a 1 vCPU / 1 GB
droplet, from free public DOT servers. Before this module, each Huey camera task fetched its route's due cameras with
an 8-thread pool and wrote a `fetch_error` frames row for every camera of a host that was in back-off (NV/ID/AZ: about
a third of all camera "polls" on 2026-12-27 were rows for hosts we had stopped asking).

Design (all state in route_watch.db, so it survives restarts and the server can read the metrics):

  cam_jobs   the queue: one row per camera (PRIMARY KEY cam_id = a camera is never queued twice). priority =
             tier * 1000 + staleness (0..999). Tiers: 4 viewed/asked-about camera (demand kind=camera), 3 subscribed or
             explicitly watched camera/route, 2 storm-set route, 1 route warm by demand, 0 background (corridors).
             Every job has a deadline; a job still queued after it is dropped (counted as `expired`), because a camera
             image that old no longer answers the question that queued it. Refill re-queues it when due again.
  cam_state  per camera: last check / last success / last usable frame, consecutive failures, ETag, Last-Modified and
             SHA-1 of the last image. Requests are conditional (If-None-Match / If-Modified-Since); a 304 or a
             byte-identical body costs no decode, no classifier and no file: a cheap frames row copies the previous
             verdict (3 identical in a row -> frozen_feed, same rule as tools/camquality.py).
  cam_hosts  per-host circuit breaker: closed -> open on 429/503 (Retry-After honoured), 403 (refusal), or
             BREAKER_FAILS network/5xx failures in a row; open for base * 2^n (capped), then half-open: one probe;
             success closes it, failure re-opens it longer. While a host is open (or tools/lib.py's shared host
             cool-down is on, or its daily cap is used), its cameras are not queued and NO frames rows are written.

Per-host limits (config/upstreams.json "cameras": defaults + per host): concurrency (in flight) and a token bucket
(rate req/s, burst). On top of that every request still goes through tools/lib.py's shared per-host spacing, daily
caps, usage ledger and 403/429 handling, with Scout's honest User-Agent (lib.UA). No identity changes, no proxies.

Global concurrency WORKERS (default 3: network-bound threads; image decode/classify runs on the single runner thread,
so CPU work never overlaps on the 1 vCPU box). Metrics: kv 'camq:metrics' (written every METRICS_EVERY_S), read by
/internal/usage, the usage_report MCP tool and the ops page. Slack (lib.slack_alert, rate-limited per key): a breaker
opening, and a sustained backlog (>= BACKLOG_N jobs overdue by BACKLOG_AGE_S for BACKLOG_MIN minutes).

  start() / stop() / alive()    the runner thread (service/jobs.py starts it with the Huey consumer)
  enabled()                     RW_CAMQUEUE != 0
  refill(c) / step(c)           one planning pass / one scheduling pass (tests drive these directly)
  blocked_hosts(c), health(c)   for collector.watched_cameras' camera choice within each every_mi window
  spaced_pick(cams, every_mi, health, blocked)
  read_metrics(c)               the last persisted metrics dict
"""
from __future__ import annotations

import collections
import concurrent.futures as cf
import email.utils
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(os.path.dirname(HERE), "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import lib  # noqa: E402

CFG = {  # override with env RW_CAMQ_<NAME>
    "WORKERS": 4,             # global in-flight camera fetches
    "TICK_S": 1.0,            # scheduler pass
    "REFILL_S": 20.0,         # planning pass (which cameras are due)
    "SELECT_LIMIT": 300,      # jobs looked at per scheduling pass
    "TIMEOUT_S": 20,
    "DEADLINE_URGENT_S": 600,   # tiers 3-4: viewed / subscribed cameras
    "DEADLINE_MIN_S": 600,      # others: max(this, 2 x interval)
    "RETRY_DELAY_S": 60,        # one retry for a timeout / 5xx when the deadline allows
    "BREAKER_FAILS": 5,
    "BREAKER_BASE_S": 120,      # network / 5xx streak
    "BREAKER_MAX_S": 3600,
    "RATE_LIMIT_BASE_S": 300,   # 429 / 503 without Retry-After
    "RATE_LIMIT_MAX_S": 6 * 3600,
    "DENY_BASE_S": 3600,        # 403
    "DENY_MAX_S": 24 * 3600,
    "BACKLOG_N": 100,
    "BACKLOG_AGE_S": 600,
    "BACKLOG_MIN": 15,
    "METRICS_EVERY_S": 15,
    "FROZEN_RUNS": 3,
    "OFFLINE_RECHECK_MIN": 45,  # a camera showing a provider "offline" card / flat frame is re-checked this often
    # full-catalog sweep: every active camera on a reachable host, on a rolling cadence derived from the host's budget
    "SWEEP": 0,                 # OFF (owner 2026-12-27: fetch only what someone asks about). 1 = full-catalog sweep
    "SWEEP_TARGET_MIN": 60,     # fastest sweep cadence (minutes per full pass of a host's catalog)
    "SWEEP_RATE_SHARE": 0.5,    # the sweep may plan for at most this share of a host's token-bucket rate
    "SWEEP_CAP_SHARE": 0.85,    # ... and this share of its daily cap (config/upstreams.json), after the watched cameras
    "CPU_TARGET": 0.5,          # collector process CPU (1 vCPU): above this the sweep cadence stretches (adaptive)
    "ADAPT_MAX": 8.0,
    "CPU_EVERY_S": 60,
    "COVERAGE_ALERT": 0.8,      # Slack when < 80 % of reachable cameras were checked in the last 2 h
    # retention (owner 2026-12-27): watched/viewed cameras 7 days; sweep-only cameras the latest good frame plus one per
    # hour for 48 h. Disk guard: > 80 % used -> 3 days / 12 h + Slack; > 90 % -> sweep paused.
    "KEEP_WATCHED_DAYS": 7.0,
    "KEEP_SWEEP_H": 48.0,
    "KEEP_WATCHED_DAYS_TIGHT": 3.0,
    "KEEP_SWEEP_H_TIGHT": 12.0,
    "DISK_TIGHT_PCT": 80.0,
    "DISK_PAUSE_PCT": 90.0,
    "PRUNE_EVERY_S": 3600,
    "PRUNE_HISTORY": 0,         # 0 = only prune frames recorded after the sweep first ran (kv camq:prune_since); the
                                # pre-sweep archive (owner's earlier "keep ALL data" policy) is left alone unless set to 1
    "SWEEP_DEFAULT_CAP": 10000, # sweep planning budget/day for image hosts with no daily_cap in config/upstreams.json
    "PRUNE_BATCH": 20000,
}
OFFLINE_FLAGS = ("camera_offline", "placeholder", "blank")
for _k in CFG:
    if os.environ.get(f"RW_CAMQ_{_k}"):
        CFG[_k] = type(CFG[_k])(os.environ[f"RW_CAMQ_{_k}"])

DEFAULT_POLICY = {"concurrency": 1, "rate": 1.0, "burst": 2, "bust": False}
T_VIEWED, T_EXPLICIT, T_STORM, T_DEMAND, T_BACKGROUND, T_SWEEP = 4, 3, 2, 1, 0, -1
TIER_NAMES = {4: "viewed", 3: "explicit", 2: "storm", 1: "demand", 0: "background", -1: "sweep"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cam_jobs (     -- camera fetch queue (service/camqueue.py); one row per camera
  cam_id TEXT PRIMARY KEY, host TEXT, url TEXT, tier INTEGER, priority REAL, reason TEXT, route TEXT,
  enqueued REAL, not_before REAL, deadline REAL, attempts INTEGER DEFAULT 0, cam TEXT);
CREATE INDEX IF NOT EXISTS cam_jobs_prio ON cam_jobs (priority DESC, enqueued);
CREATE INDEX IF NOT EXISTS frames_ts ON frames (ts);  -- retention prune
CREATE TABLE IF NOT EXISTS cam_state (    -- per-camera fetch state: validators, content hash, health
  cam_id TEXT PRIMARY KEY, last_check REAL, last_ok REAL, last_usable REAL, last_change REAL, fails INTEGER DEFAULT 0,
  etag TEXT, last_modified TEXT, sha1 TEXT, last_status TEXT, offline_since REAL);
CREATE TABLE IF NOT EXISTS cam_hosts (    -- per-host circuit breaker for camera fetches
  host TEXT PRIMARY KEY, state TEXT DEFAULT 'closed', fails INTEGER DEFAULT 0, opens INTEGER DEFAULT 0,
  until REAL DEFAULT 0, reason TEXT, changed REAL);
"""


def enabled() -> bool:
    return os.environ.get("RW_CAMQUEUE", "1") not in ("0", "false", "no", "")


def ensure(c):
    c.executescript(SCHEMA)
    if "offline_since" not in {r[1] for r in c.execute("PRAGMA table_info(cam_state)")}:
        c.execute("ALTER TABLE cam_state ADD COLUMN offline_since REAL")


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url or "").netloc.lower()


def host_policy(host: str) -> dict:
    cfg = (lib.upstreams() or {}).get("cameras") or {}
    return {**DEFAULT_POLICY, **(cfg.get("defaults") or {}), **((cfg.get("hosts") or {}).get(host) or {})}


# ---------------------------------------------------------------- per-host token bucket + breaker

class TokenBucket:
    """rate tokens/s up to burst; take() spends one if available."""

    def __init__(self, rate: float, burst: float, now: float):
        self.rate, self.burst = max(0.001, float(rate)), max(1.0, float(burst))
        self.tokens, self.t = self.burst, now

    def _fill(self, now):
        if now > self.t:
            self.tokens = min(self.burst, self.tokens + (now - self.t) * self.rate)
            self.t = now

    def take(self, now: float) -> bool:
        self._fill(now)
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


def breaker_get(c, host) -> dict:
    r = c.execute("SELECT * FROM cam_hosts WHERE host=?", (host,)).fetchone()
    return dict(r) if r else {"host": host, "state": "closed", "fails": 0, "opens": 0, "until": 0, "reason": None, "changed": None}


def _breaker_put(c, b):
    c.execute("""INSERT INTO cam_hosts (host, state, fails, opens, until, reason, changed) VALUES (?,?,?,?,?,?,?)
                 ON CONFLICT(host) DO UPDATE SET state=excluded.state, fails=excluded.fails, opens=excluded.opens,
                 until=excluded.until, reason=excluded.reason, changed=excluded.changed""",
              (b["host"], b["state"], b["fails"], b["opens"], b["until"], b["reason"], b["changed"]))


def lib_cooldown(host: str, now: float) -> float:
    """tools/lib.py's shared host back-off end (set by any process on 429/503/403 streaks, or by ops), or 0."""
    try:
        cool = float(lib._host_file(host).get("cool", 0) or 0)
    except (OSError, ValueError, AttributeError):
        return 0.0
    return cool if cool > now else 0.0


def host_open(c, host: str, now: float) -> tuple[bool, str | None, float]:
    """(blocked, reason, until). Moves an expired 'open' breaker to 'half_open' (one probe allowed)."""
    b = breaker_get(c, host)
    if b["state"] == "open":
        if b["until"] > now:
            return True, b["reason"], b["until"]
        b.update(state="half_open", changed=now)
        _breaker_put(c, b)
        c.commit()
    cool = lib_cooldown(host, now)
    if cool:
        return True, "shared host back-off (tools/lib.py)", cool
    return False, None, 0.0


def breaker_success(c, host, now):
    b = breaker_get(c, host)
    if b["state"] != "closed" or b["fails"]:
        b.update(state="closed", fails=0, opens=0, until=0, reason=None, changed=now)
        _breaker_put(c, b)


def breaker_failure(c, host, now, code=None, retry_after=None) -> dict | None:
    """Count a failure; returns the breaker dict when this call opened it (for alerting)."""
    b = breaker_get(c, host)
    b["fails"] = int(b["fails"] or 0) + 1
    half = b["state"] == "half_open"
    opens = int(b["opens"] or 0)
    dur = None
    if code in (429, 503):
        dur = max(float(retry_after or 0), min(CFG["RATE_LIMIT_BASE_S"] * 2 ** opens, CFG["RATE_LIMIT_MAX_S"]))
        reason = f"HTTP {code}" + (f" (Retry-After {int(retry_after)}s)" if retry_after else "")
    elif code == 403:
        dur = min(CFG["DENY_BASE_S"] * 2 ** opens, CFG["DENY_MAX_S"])
        reason = "HTTP 403 (refused)"
    elif half or b["fails"] >= CFG["BREAKER_FAILS"]:
        dur = min(CFG["BREAKER_BASE_S"] * 2 ** opens, CFG["BREAKER_MAX_S"])
        reason = f"{b['fails']} failures in a row" + (f" (last HTTP {code})" if code else " (network)")
    if dur is None:
        _breaker_put(c, b)
        return None
    b.update(state="open", opens=opens + 1, until=now + dur, reason=reason, changed=now)
    _breaker_put(c, b)
    return b


# ---------------------------------------------------------------- the fetch (network only; runs on worker threads)

class Result:
    __slots__ = ("kind", "status", "body", "etag", "last_modified", "error", "code", "retry_after")

    def __init__(self, kind, status=None, body=None, etag=None, last_modified=None, error=None, code=None, retry_after=None):
        self.kind, self.status, self.body = kind, status, body          # kind: ok | error | skip
        self.etag, self.last_modified = etag, last_modified
        self.error, self.code, self.retry_after = error, code, retry_after


def _retry_after(h) -> float | None:
    v = (h or {}).get("Retry-After") if h is not None else None
    if not v:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        try:
            return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - time.time())
        except (TypeError, ValueError):
            return None


def http_fetch(job: dict) -> Result:
    """One conditional GET through tools/lib.py's politeness layer (shared spacing, daily cap, ledger, back-off)."""
    url, host = job["url"], job["host"]
    if job.get("bust"):
        url += ("&" if "?" in url else "?") + f"t={int(time.time())}"
    try:
        lib._cap_check(host)
        sem = lib._throttle(host, url)
    except RuntimeError as e:  # cool-down / daily cap / rate window: not a fetch, nothing was sent
        return Result("skip", error=str(e))
    try:
        hdr = {**lib.UA, "Cache-Control": "no-cache"}  # caches between us and the camera revalidate with the origin
        if job.get("etag"):
            hdr["If-None-Match"] = job["etag"]
        if job.get("last_modified"):
            hdr["If-Modified-Since"] = job["last_modified"]
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=CFG["TIMEOUT_S"]) as r:
                body = r.read()
                res = Result("ok", status=r.status, body=body, etag=r.headers.get("ETag"), last_modified=r.headers.get("Last-Modified"))
            lib._note_response(host, time.time(), ok=True, nbytes=len(body))
            return res
        except urllib.error.HTTPError as e:
            if e.code == 304:
                lib._note_response(host, time.time(), ok=True, nbytes=0)
                return Result("ok", status=304, etag=e.headers.get("ETag") or job.get("etag"),
                              last_modified=e.headers.get("Last-Modified") or job.get("last_modified"))
            ra = _retry_after(e.headers)
            until = None
            if e.code in (429, 503):  # every Scout process backs off from the whole host, as lib.get does
                until = time.time() + max(60, min(ra or 0, 1800))
                try:
                    lib._host_file(host, lambda st: {**st, "cool": max(float(st.get("cool", 0) or 0), until)})
                except OSError:
                    pass
            elif e.code == 403:
                until = lib._note_deny(host)
            lib._note_response(host, time.time(), code=e.code, until=until)
            return Result("error", error=f"HTTP Error {e.code}: {e.reason}", code=e.code, retry_after=ra)
    except Exception as e:  # noqa: BLE001  (timeouts, DNS, resets)
        lib._note_response(host, time.time())
        return Result("error", error=f"{type(e).__name__}: {e}"[:200])
    finally:
        sem.release()


# ---------------------------------------------------------------- metrics

class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.time()
        self.totals = collections.Counter()
        self.hosts: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        self.recent = collections.deque(maxlen=5000)   # (ts, host, outcome)
        self.waits = collections.deque(maxlen=500)     # seconds from due to dispatch
        self.max_inflight: dict[str, int] = collections.Counter()

    def count(self, outcome, host=None, n=1, now=None):
        with self.lock:
            self.totals[outcome] += n
            if host:
                self.hosts[host][outcome] += n
                self.recent.append((now or time.time(), host, outcome))

    def wait(self, s):
        with self.lock:
            self.waits.append(max(0.0, s))

    def snapshot(self, now, queue: dict, hosts: dict, inflight: dict) -> dict:
        with self.lock:
            w = sorted(self.waits)
            def pct(p):
                return round(w[min(len(w) - 1, int(p * len(w)))], 1) if w else None
            per_host = {}
            for h in set(self.hosts) | set(hosts) | set(inflight):
                last5 = [o for t, hh, o in self.recent if hh == h and t > now - 300]
                fetched = [o for o in last5 if o in ("fetched", "not_modified", "unchanged", "error")]
                per_host[h] = {**dict(self.hosts.get(h, {})), "req_per_min_5m": round(len(fetched) / 5, 1),
                               "errors_5m": last5.count("error"), "inflight": inflight.get(h, 0),
                               "max_inflight": self.max_inflight.get(h, 0), **hosts.get(h, {})}
            return {"ts": now, "since": self.started, "totals": dict(self.totals), "queue": queue,
                    "wait_s": {"p50": pct(0.5), "p95": pct(0.95), "n": len(w)}, "hosts": per_host,
                    "limits": {"workers": CFG["WORKERS"]}}


def read_metrics(c) -> dict | None:
    r = c.execute("SELECT v FROM kv WHERE k='camq:metrics'").fetchone()
    try:
        return json.loads(r[0]) if r else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- camera choice within an every_mi window

def health(c) -> dict[str, tuple]:
    """cam_id -> (last_check, last_usable) from cam_state (empty before the first run)."""
    try:
        return {r[0]: (r[1], r[2]) for r in c.execute("SELECT cam_id, last_check, last_usable FROM cam_state")}
    except sqlite3.OperationalError:
        return {}


def blocked_hosts(c, now=None) -> set[str]:
    now = now or time.time()
    out = set()
    try:
        for r in c.execute("SELECT host, until FROM cam_hosts WHERE state='open'"):
            if r[1] > now:
                out.add(r[0])
    except sqlite3.OperationalError:
        pass
    return out


def _cam_rank(cam, hl, blocked, now):
    if host_of(cam.get("url")) in blocked:
        return (0, 0.0, -(cam.get("off_mi") or 0))
    chk, usable = hl.get(cam["id"], (None, None))
    if usable and now - usable < 86400:
        r = 3                      # gave a usable picture in the last day (also at night: keep the day's choice)
    elif chk is None:
        r = 2                      # never tried: worth one look
    else:
        r = 1                      # tried, nothing usable for a day (dead, placeholder, or always dark)
    return (r, usable or 0.0, -(cam.get("off_mi") or 0))


def spaced_pick(cams: list[dict], every_mi: float, hl: dict, blocked: set, now=None) -> list[dict]:
    """One camera per every_mi-mile window (cams sorted by route mile): the best working one, not just the first.
    Old rule took the first camera of each window, so a dead or blocked camera could blank a whole window
    (e.g. I-80 Castle Peak / Soda Springs were never polled while a placeholder neighbour was)."""
    now = now or time.time()
    out, i = [], 0
    cams = sorted(cams, key=lambda x: x["mi"])
    while i < len(cams):
        start, window = cams[i]["mi"], []
        while i < len(cams) and cams[i]["mi"] - start < every_mi:
            window.append(cams[i])
            i += 1
        out.append(max(window, key=lambda x: _cam_rank(x, hl, blocked, now)))
    return out


def cpu_seconds() -> float:
    """This process's CPU seconds (all threads) plus finished children (OCR)."""
    t = os.times()
    return t.user + t.system + t.children_user + t.children_system


def disk_used_pct() -> float:
    """Used % of the fullest of the root disk, the data dir and the frames dir (prod: / and the 50 GB volume)."""
    import shutil

    import store
    worst = 0.0
    for p in {"/", str(store.DATA), str(store.FRAMES)}:
        try:
            u = shutil.disk_usage(p)
        except OSError:
            continue
        worst = max(worst, u.used / u.total * 100)
    return worst


def _lower_thread_priority(n: int = 10):
    """Linux: nice this thread (camera work must never starve the web server or the Huey jobs). No-op elsewhere."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), n)
    except (AttributeError, OSError, PermissionError):
        pass


# ---------------------------------------------------------------- the scheduler

class Scheduler:
    def __init__(self, fetch=http_fetch, recorder=None, clock=time.time, workers=None, executor=None, alert=None):
        self.fetch, self.clock = fetch, clock
        self._recorder = recorder
        self.workers = int(workers or CFG["WORKERS"])
        self.ex = executor or cf.ThreadPoolExecutor(self.workers, thread_name_prefix="camfetch", initializer=_lower_thread_priority)
        self.alert = alert or (lambda key, text: lib.slack_alert(key, text))
        self.metrics = Metrics()
        self.buckets: dict[str, TokenBucket] = {}
        self.inflight: dict[str, int] = collections.Counter()
        self.running: dict = {}     # future -> job
        self.inflight_ids: set = set()
        self.last_refill = 0.0
        self.last_metrics = 0.0
        self.backlog_since = None
        self.bootstrapped = False
        self.watched_ids: set | None = None   # cameras with long retention (None until the first full refill)
        self.adapt = 1.0                      # sweep cadence multiplier (CPU-adaptive)
        self.cpu = {"t": None, "cpu": None, "frac": None}
        self.cpu_fn = cpu_seconds
        self.disk_fn = disk_used_pct
        self.sweep_paused = False
        self.retention_tight = False
        self.last_prune = 0.0
        self.last_coverage = 0.0
        self.coverage: dict = {}
        self.cadence: dict[str, float] = {}
        self.watched_log: dict[str, collections.deque] = collections.defaultdict(collections.deque)
        self.last_kick = None
        self.started = clock()

    # -- recording (runner thread only)
    def recorder(self):
        if self._recorder is None:
            import collector  # lazy: collector imports this module
            self._recorder = collector.record_frame
        return self._recorder

    def bootstrap(self, c):
        ensure(c)
        if not self.bootstrapped and not c.execute("SELECT 1 FROM cam_state LIMIT 1").fetchone():
            c.execute("""INSERT OR IGNORE INTO cam_state (cam_id, last_check, last_usable)
                         SELECT cam_id, MAX(ts), MAX(CASE WHEN usable=1 AND path IS NOT NULL THEN ts END) FROM frames GROUP BY cam_id""")
            c.commit()
        self.bootstrapped = True

    # -- planning
    def enqueue(self, c, cam: dict, tier: int, reason: str, now: float, interval_s: float = 600, staleness: float = 0.0) -> bool:
        """Upsert one job; returns True if new (False = deduplicated into the existing job)."""
        host = host_of(cam.get("url"))
        prio = tier * 1000 + min(999.0, max(0.0, staleness) * 100)
        dl = now + (CFG["DEADLINE_URGENT_S"] if tier >= T_EXPLICIT else max(CFG["DEADLINE_MIN_S"], 2 * interval_s))
        keep = {k: cam.get(k) for k in ("id", "name", "url", "lat", "lon", "state", "route", "mi", "low_priority", "subscribed")}
        new = c.execute("SELECT 1 FROM cam_jobs WHERE cam_id=?", (cam["id"],)).fetchone() is None
        c.execute("""INSERT INTO cam_jobs (cam_id, host, url, tier, priority, reason, route, enqueued, not_before, deadline, attempts, cam)
                     VALUES (?,?,?,?,?,?,?,?,?,?,0,?)
                     ON CONFLICT(cam_id) DO UPDATE SET
                       reason=CASE WHEN excluded.tier > tier THEN excluded.reason ELSE reason END,
                       tier=max(tier, excluded.tier), priority=max(priority, excluded.priority),
                       deadline=max(deadline, excluded.deadline), url=excluded.url, host=excluded.host, cam=excluded.cam""",
                  (cam["id"], host, cam.get("url"), tier, prio, reason, cam.get("route"), now, now, dl, json.dumps(keep)))
        self.metrics.count("enqueued" if new else "deduped", host, now=now)
        return new

    def refill(self, c, cams: dict | None = None, w_routes: dict | None = None, viewed: set | None = None) -> dict:
        """Queue every due watched camera. cams/w_routes/viewed default to the collector's view (watches + demand)."""
        now = self.clock()
        self.bootstrap(c)
        if cams is None or w_routes is None or viewed is None:
            import collector
            import demand
            cams = collector.watched_cameras(c) if cams is None else cams
            w_routes = collector.cam_warm(c) if w_routes is None else w_routes
            viewed = demand.demanded_cameras(c) if viewed is None else viewed
        self.watched_ids = set(cams) | set(viewed)
        last = {r[0]: (r[1], r[2]) for r in c.execute("SELECT cam_id, last_check, offline_since FROM cam_state")}
        out = collections.Counter()
        open_hosts = {}
        for cid, cam in cams.items():
            if cid in self.inflight_ids or not cam.get("url"):
                continue
            interval = max(60.0, float(cam.get("interval_min") or 10) * 60)
            chk, offline = last.get(cid, (None, None))
            if offline:  # provider "camera offline" card: back off until a real picture returns
                interval = max(interval, CFG["OFFLINE_RECHECK_MIN"] * 60)
            age = now - (chk or 0)
            if age < interval:
                continue
            host = host_of(cam["url"])
            if host not in open_hosts:
                open_hosts[host] = host_open(c, host, now)[0]
            if open_hosts[host]:
                self.metrics.count("skipped_blocked", host, now=now)
                out["blocked"] += 1
                continue
            if cid in viewed:
                tier, why = T_VIEWED, "viewed"
            elif cam.get("subscribed") or (cam.get("sticky") and cam.get("route") is None):
                tier, why = T_EXPLICIT, "subscribed" if cam.get("subscribed") else "watch"
            elif w_routes.get(cam.get("route")) in ("watch", "demand"):  # asked about: burst at the top tiers
                why = w_routes[cam["route"]]
                tier = T_EXPLICIT
            elif cam.get("pinned"):
                tier, why = T_STORM, "pinned"
            else:
                why = w_routes.get(cam.get("route")) or "background"
                tier = {"storm": T_STORM}.get(why, T_BACKGROUND)
                if cam.get("low_priority") and tier < T_STORM:
                    tier = T_BACKGROUND
            out["new" if self.enqueue(c, cam, tier, why, now, interval, staleness=min(age, 30 * interval) / interval - 1)
                else "deduped"] += 1
        if CFG["SWEEP"] and not self.sweep_paused:
            out.update(self.sweep(c, now, cams, last, open_hosts))
        # drop queued jobs of hosts that became blocked (no point holding them; no fetch_error rows either)
        for host, blocked in open_hosts.items():
            if blocked:
                n = c.execute("DELETE FROM cam_jobs WHERE host=?", (host,)).rowcount
                if n:
                    self.metrics.count("skipped_blocked", host, n=n, now=now)
        c.commit()
        self.last_refill = now
        return dict(out)

    # -- full-catalog sweep
    def sweep_cadence(self, host: str, n: int, watched_per_day: float) -> float:
        """Seconds per full pass over a host's n catalog cameras: the slowest of the target, the rate share and the
        daily-cap share left after the watched cameras, times the CPU-adaptive factor. inf = no budget left."""
        if n <= 0:
            return float("inf")
        pol = host_policy(host)
        by_rate = n / max(0.001, float(pol["rate"]) * CFG["SWEEP_RATE_SHARE"])
        cap = lib.host_daily_cap(host) or CFG["SWEEP_DEFAULT_CAP"]
        by_cap = 0.0
        if cap:
            left = cap * CFG["SWEEP_CAP_SHARE"] - watched_per_day
            if left <= 0:
                return float("inf")
            by_cap = n * 86400 / left
        return max(CFG["SWEEP_TARGET_MIN"] * 60, by_rate, by_cap) * self.adapt

    def sweep(self, c, now, watched: dict, last: dict, open_hosts: dict) -> dict:
        """Queue the due share of every reachable host's catalog (tier sweep, below everything else). Blocked hosts:
        nothing queued, no rows. New catalog cameras join automatically (never checked = due first)."""
        out = collections.Counter()
        per_host: dict[str, list] = collections.defaultdict(list)
        for r in c.execute("SELECT id, name, url, lat, lon, state FROM cameras WHERE active=1 AND url IS NOT NULL AND url != ''"):
            per_host[host_of(r["url"])].append(dict(r))
        # requests/day the watched cameras use: measured over the last hour once we have one (polling is demand-gated,
        # so the nominal intervals overstate it ~5x); nominal before that
        watched_per_day = collections.Counter()
        if now - self.started >= 3600:
            for h, log in self.watched_log.items():
                watched_per_day[h] = 24 * sum(1 for t in log if t >= now - 3600)
        else:
            for cam in watched.values():
                if cam.get("url"):
                    watched_per_day[host_of(cam["url"])] += 86400 / max(60.0, float(cam.get("interval_min") or 10) * 60)
        queued = {r[0] for r in c.execute("SELECT cam_id FROM cam_jobs")}
        self.cadence = {}
        for host, rows in per_host.items():
            if host not in open_hosts:
                open_hosts[host] = host_open(c, host, now)[0]
            if open_hosts[host]:
                out["sweep_blocked"] += len(rows)
                continue
            cad = self.sweep_cadence(host, len(rows), watched_per_day[host])
            self.cadence[host] = cad
            if cad == float("inf"):
                out["sweep_no_budget"] += len(rows)
                continue
            due = []
            for cam in rows:
                cid = cam["id"]
                if cid in watched or cid in self.inflight_ids or cid in queued:
                    continue
                chk, offline = last.get(cid, (None, None))
                every = max(cad, CFG["OFFLINE_RECHECK_MIN"] * 60) if offline else cad
                if now - (chk or 0) >= every:
                    due.append((chk or 0, cam))
            # queue only what the host can do before the next refills (keeps the queue small; the rest stays due)
            room = max(1, int(len(rows) * CFG["REFILL_S"] * 3 / cad) + 1)
            due.sort(key=lambda x: x[0])
            for chk, cam in due[:room]:
                cam.update(low_priority=True, route=None, mi=None)
                self.enqueue(c, cam, T_SWEEP, "sweep", now, interval_s=cad / 2, staleness=min(9.0, (now - chk) / cad - 1))
                out["sweep_new"] += 1
        return dict(out)

    # -- CPU-adaptive cadence
    def adapt_cpu(self, now) -> float:
        """Every CPU_EVERY_S: collector process CPU share (threads + OCR children). Above CPU_TARGET the sweep cadence
        stretches by 25 % per step (up to ADAPT_MAX); well below it, it recovers."""
        t, cpu = now, self.cpu_fn()
        if self.cpu["t"] is None:
            self.cpu.update(t=t, cpu=cpu)
            return self.adapt
        if t - self.cpu["t"] < CFG["CPU_EVERY_S"]:
            return self.adapt
        frac = max(0.0, (cpu - self.cpu["cpu"]) / max(1e-6, t - self.cpu["t"]))
        self.cpu.update(t=t, cpu=cpu, frac=round(frac, 3))
        if frac > CFG["CPU_TARGET"]:
            self.adapt = min(CFG["ADAPT_MAX"], self.adapt * 1.25)
        elif frac < 0.6 * CFG["CPU_TARGET"]:
            self.adapt = max(1.0, self.adapt / 1.25)
        return self.adapt

    # -- retention + disk guard
    def disk_guard(self, c, now) -> float:
        used = self.disk_fn()
        tight, pause = used >= CFG["DISK_TIGHT_PCT"], used >= CFG["DISK_PAUSE_PCT"]
        if tight and not self.retention_tight:
            self.alert("camq:disk", f"frames volume {used:.0f}% full: camera retention shortened to "
                       f"{CFG['KEEP_WATCHED_DAYS_TIGHT']:g} d (watched) / {CFG['KEEP_SWEEP_H_TIGHT']:g} h (sweep)")
        if pause and not self.sweep_paused:
            self.alert("camq:disk-pause", f"frames volume {used:.0f}% full: full-catalog camera sweep PAUSED")
            c.execute("DELETE FROM cam_jobs WHERE tier=?", (T_SWEEP,))
        self.retention_tight, self.sweep_paused = tight, pause
        return used

    def prune(self, c, now, frames_dir: str | None = None) -> dict:
        """Delete old frame files per the retention rules (never the newest good frame of a camera). Sweep-only
        cameras: rows older than KEEP_SWEEP_H go; inside it, images beyond one per hour are dropped (row kept, path
        cleared). Watched/viewed cameras: rows older than KEEP_WATCHED_DAYS go. Also clears the 3 KB frozen-feed
        signature of rows that are not a camera's newest. Runs in batches; returns counts."""
        if self.watched_ids is None:  # no full refill yet: we don't know which cameras are watched
            return {"skipped": "no refill yet"}
        if frames_dir is None:
            import store
            frames_dir = store.FRAMES
        keep_w = (CFG["KEEP_WATCHED_DAYS_TIGHT"] if self.retention_tight else CFG["KEEP_WATCHED_DAYS"]) * 86400
        keep_s = (CFG["KEEP_SWEEP_H_TIGHT"] if self.retention_tight else CFG["KEEP_SWEEP_H"]) * 3600
        long_ids = set(self.watched_ids)
        try:
            long_ids |= {r[0] for r in c.execute("SELECT cam_id FROM subscriptions")}
            long_ids |= {r[0] for r in c.execute("SELECT key FROM demand WHERE kind='camera' AND last_ts > ?", (now - 7 * 86400,))}
        except sqlite3.OperationalError:
            pass
        c.execute("CREATE TEMP TABLE IF NOT EXISTS camq_long (cam_id TEXT PRIMARY KEY)")
        c.execute("DELETE FROM camq_long")
        c.executemany("INSERT OR IGNORE INTO camq_long VALUES (?)", [(x,) for x in long_ids])
        keep_good = """id NOT IN (SELECT MAX(id) FROM frames WHERE usable=1 AND path IS NOT NULL GROUP BY cam_id)"""
        out = collections.Counter()

        def drop(rows, delete_rows):
            ids = []
            for fid, path in rows:
                ids.append((fid,))
                if path:
                    try:
                        os.remove(os.path.join(frames_dir, path))
                        out["files"] += 1
                    except FileNotFoundError:
                        pass
                    except OSError:
                        out["file_errors"] += 1
            if delete_rows:
                c.executemany("DELETE FROM frames WHERE id=?", ids)
                out["rows_deleted"] += len(ids)
            else:
                c.executemany("UPDATE frames SET path=NULL, bytes=0 WHERE id=?", ids)
                out["images_thinned"] += len(ids)

        lim = CFG["PRUNE_BATCH"]
        since = 0.0
        if not CFG["PRUNE_HISTORY"]:
            row = c.execute("SELECT v FROM kv WHERE k='camq:prune_since'").fetchone()
            if row is None:
                c.execute("INSERT OR REPLACE INTO kv (k, v) VALUES ('camq:prune_since', ?)", (str(now),))
                since = now
            else:
                since = float(row[0])
        drop(c.execute(f"""SELECT id, path FROM frames WHERE ts < ? AND ts >= ? AND cam_id NOT IN (SELECT cam_id FROM camq_long)
                           AND {keep_good} LIMIT ?""", (now - keep_s, since, lim)).fetchall(), True)
        drop(c.execute(f"""SELECT id, path FROM frames WHERE ts < ? AND ts >= ? AND cam_id IN (SELECT cam_id FROM camq_long)
                           AND {keep_good} LIMIT ?""", (now - keep_w, since, lim)).fetchall(), True)
        # sweep-only cameras inside the window: keep the first image of each hour (and the newest good one)
        drop(c.execute(f"""SELECT id, path FROM frames f WHERE path IS NOT NULL AND ts >= max(?, ?) AND ts < ?
                           AND cam_id NOT IN (SELECT cam_id FROM camq_long) AND {keep_good}
                           AND id != (SELECT MIN(id) FROM frames g WHERE g.cam_id=f.cam_id AND g.path IS NOT NULL
                                      AND CAST(g.ts / 3600 AS INTEGER) = CAST(f.ts / 3600 AS INTEGER)) LIMIT ?""",
                   (now - keep_s, since, now - 3600, lim)).fetchall(), False)
        out["sigs_cleared"] = c.execute("""UPDATE frames SET sig=NULL WHERE sig IS NOT NULL AND ts < ? AND id NOT IN
                                           (SELECT MAX(id) FROM frames GROUP BY cam_id)""", (now - 7200,)).rowcount
        c.commit()
        self.last_prune = now
        return dict(out)

    # -- sweep coverage
    def sweep_coverage(self, c, now, open_hosts: dict | None = None) -> dict:
        """Catalog / reachable / checked in the last 60 min and 2 h / median check age / oldest check, per host."""
        hosts: dict[str, dict] = {}
        ages: dict[str, list] = collections.defaultdict(list)
        for url, chk in c.execute("""SELECT cam.url, st.last_check FROM cameras cam LEFT JOIN cam_state st ON st.cam_id=cam.id
                                     WHERE cam.active=1 AND cam.url IS NOT NULL AND cam.url != ''"""):
            ages[host_of(url)].append(now - chk if chk else None)
        tot = collections.Counter()
        all_ages = []
        for h, a in ages.items():
            blocked = (open_hosts or {}).get(h)
            if blocked is None:
                blocked = host_open(c, h, now)[0]
            known = sorted(x for x in a if x is not None)
            e = {"catalog": len(a), "reachable": not blocked, "checked_60m": sum(1 for x in known if x <= 3600),
                 "checked_2h": sum(1 for x in known if x <= 7200), "never": len(a) - len(known),
                 "median_age_s": round(known[len(known) // 2]) if known else None,
                 "oldest_s": None if len(known) < len(a) else (round(known[-1]) if known else None),
                 "cadence_s": round(self.cadence[h]) if self.cadence.get(h, float("inf")) != float("inf") else None}
            hosts[h] = e
            tot["catalog"] += len(a)
            if not blocked:
                tot["reachable"] += len(a)
                tot["checked_60m"] += e["checked_60m"]
                tot["checked_2h"] += e["checked_2h"]
                all_ages += known + [float("inf")] * e["never"]
        all_ages.sort()
        cov = {**dict(tot), "median_age_s": (round(all_ages[len(all_ages) // 2]) if all_ages and all_ages[len(all_ages) // 2]
                                             != float("inf") else None),
               "coverage_2h": round(tot["checked_2h"] / tot["reachable"], 3) if tot["reachable"] else None,
               "paused": self.sweep_paused, "retention_tight": self.retention_tight, "adapt": round(self.adapt, 2),
               "cpu": self.cpu.get("frac"), "hosts": hosts}
        self.coverage = cov
        if (cov["coverage_2h"] is not None and cov["coverage_2h"] < CFG["COVERAGE_ALERT"] and now - self.started > 7200
                and CFG["SWEEP"] and not self.sweep_paused):
            self.alert("camq:coverage", f"camera sweep coverage {cov['coverage_2h']:.0%} of {tot['reachable']} reachable cameras "
                       f"checked in the last 2 h (target {CFG['COVERAGE_ALERT']:.0%}; adaptive x{self.adapt:.2f})")
        return cov

    # -- scheduling
    def bucket(self, host, now):
        pol = host_policy(host)
        b = self.buckets.get(host)
        if b is None or (b.rate, b.burst) != (max(0.001, float(pol["rate"])), max(1.0, float(pol["burst"]))):
            b = self.buckets[host] = TokenBucket(pol["rate"], pol["burst"], now)
        return b, pol

    def step(self, c) -> int:
        """Collect finished fetches, then dispatch as many eligible jobs as limits allow. Returns jobs dispatched."""
        self.collect(c)
        now = self.clock()
        free = self.workers - len(self.running)
        if free <= 0:
            return 0
        sent, host_state = 0, {}
        rows = c.execute("SELECT * FROM cam_jobs WHERE not_before <= ? ORDER BY priority DESC, enqueued LIMIT ?",
                         (now, CFG["SELECT_LIMIT"])).fetchall()
        for r in rows:
            if sent >= free:
                break
            job = dict(r)
            host = job["host"]
            if now > job["deadline"]:
                c.execute("DELETE FROM cam_jobs WHERE cam_id=?", (job["cam_id"],))
                self.metrics.count("expired", host, now=now)
                continue
            if host not in host_state:
                host_state[host] = host_open(c, host, now)
            if host_state[host][0]:
                c.execute("DELETE FROM cam_jobs WHERE cam_id=?", (job["cam_id"],))
                self.metrics.count("skipped_blocked", host, now=now)
                continue
            b, pol = self.bucket(host, now)
            if breaker_get(c, host)["state"] == "half_open" and self.inflight[host] > 0:
                continue  # half-open: exactly one probe in flight
            if self.inflight[host] >= int(pol["concurrency"]):
                continue
            if not b.take(now):
                continue
            st = c.execute("SELECT etag, last_modified, sha1 FROM cam_state WHERE cam_id=?", (job["cam_id"],)).fetchone()
            job.update(etag=st["etag"] if st else None, last_modified=st["last_modified"] if st else None,
                       bust=bool(pol.get("bust")), dispatched=now)
            c.execute("DELETE FROM cam_jobs WHERE cam_id=?", (job["cam_id"],))
            self.inflight[host] += 1
            self.metrics.max_inflight[host] = max(self.metrics.max_inflight[host], self.inflight[host])
            self.inflight_ids.add(job["cam_id"])
            self.metrics.wait(now - job["not_before"])
            self.running[self.ex.submit(self.fetch, job)] = job
            sent += 1
        c.commit()
        return sent

    def collect(self, c, wait: float = 0.0):
        if not self.running:
            return 0
        done, _ = cf.wait(list(self.running), timeout=wait, return_when=cf.FIRST_COMPLETED) if wait else (
            [f for f in self.running if f.done()], None)
        for f in done:
            job = self.running.pop(f)
            self.inflight[job["host"]] -= 1
            self.inflight_ids.discard(job["cam_id"])
            try:
                res = f.result()
            except Exception as e:  # noqa: BLE001
                res = Result("error", error=f"{type(e).__name__}: {e}"[:200])
            try:
                self.finish(c, job, res)
            except Exception as e:  # noqa: BLE001  (one bad image must never stop the scheduler)
                self.metrics.count("finish_error", job["host"])
                try:
                    c.execute("INSERT INTO events VALUES (?,?,?,?)", (time.time(), "warn", "camqueue", f"{job['cam_id']}: {e!r}"[:300]))
                except sqlite3.Error:
                    pass
        c.commit()
        return len(done)

    def finish(self, c, job: dict, res: Result):
        now = self.clock()
        host, cid = job["host"], job["cam_id"]
        cam = json.loads(job["cam"])
        if res.kind == "skip":  # refused locally before sending (cool-down, cap, window): nothing to record
            self.metrics.count("skipped_local", host, now=now)
            return
        if int(job.get("tier") or 0) != T_SWEEP:
            log = self.watched_log[host]
            log.append(now)
            while log and log[0] < now - 3600:
                log.popleft()
        st = c.execute("SELECT * FROM cam_state WHERE cam_id=?", (cid,)).fetchone()
        st = dict(st) if st else {}
        if res.kind == "error":
            transient = res.code is None or res.code in (500, 502, 504)
            if transient and int(job.get("attempts") or 0) < 1 and now + CFG["RETRY_DELAY_S"] < job["deadline"]:
                c.execute("""INSERT OR IGNORE INTO cam_jobs (cam_id, host, url, tier, priority, reason, route, enqueued, not_before,
                             deadline, attempts, cam) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (cid, host, job["url"], job["tier"], job["priority"], job["reason"], job["route"], job["enqueued"],
                           now + CFG["RETRY_DELAY_S"], job["deadline"], int(job.get("attempts") or 0) + 1, job["cam"]))
                self.metrics.count("retried", host, now=now)
            opened = breaker_failure(c, host, now, res.code, res.retry_after)
            if opened:
                self.metrics.count("breaker_opened", host, now=now)
                self.alert(f"camq:breaker:{host}", f"camera host {host} circuit OPEN for {opened['until'] - now:.0f}s: "
                           f"{opened['reason']}; its cameras are not fetched until then")
            self.metrics.count("error", host, now=now)
            self.metrics.count(f"http_{res.code}" if res.code else "neterr", host, now=now)
            self._state(c, cid, st, now, fails=int(st.get("fails") or 0) + 1, last_status=(str(res.code) if res.code else "neterr"))
            self.recorder()(c, cam, None, res.error)
            return
        breaker_success(c, host, now)
        sha = hashlib.sha1(res.body).hexdigest() if res.body else None
        if res.status == 304 or (sha and sha == st.get("sha1")):
            self.metrics.count("not_modified" if res.status == 304 else "unchanged", host, now=now)
            usable = self.record_unchanged(c, cam, now)
            self._state(c, cid, st, now, last_ok=now, fails=0, etag=res.etag or st.get("etag"), offline_since=st.get("offline_since"),
                        last_modified=res.last_modified or st.get("last_modified"), last_status=str(res.status),
                        last_usable=now if usable else st.get("last_usable"))
            return
        rec = self.recorder()(c, cam, res.body, None) or {}
        self.metrics.count("fetched", host, now=now)
        offline = any(f in OFFLINE_FLAGS for f in rec.get("flags") or [])
        if offline:
            self.metrics.count("offline_card", host, now=now)
        self._state(c, cid, st, now, last_ok=now, fails=0, etag=res.etag, last_modified=res.last_modified, sha1=sha,
                    offline_since=(st.get("offline_since") or now) if offline else None,
                    last_change=now, last_status=str(res.status or 200),
                    last_usable=now if rec.get("usable") and rec.get("path") else st.get("last_usable"))

    def record_unchanged(self, c, cam, now) -> bool:
        """Same picture as last time (304 / identical bytes): a cheap frames row with the previous verdict."""
        prev = c.execute("SELECT usable, confidence, flags, sig, frozen_runs FROM frames WHERE cam_id=? ORDER BY ts DESC LIMIT 1",
                         (cam["id"],)).fetchone()
        if not prev:
            c.execute("INSERT INTO frames (cam_id, ts, usable, confidence, flags, bytes) VALUES (?,?,0,'low','unchanged',0)",
                      (cam["id"], now))
            return False
        runs = int(prev["frozen_runs"] or 0) + 1
        flags = [f for f in (prev["flags"] or "").split(",") if f and f != "unchanged"]
        usable = bool(prev["usable"])
        if runs >= CFG["FROZEN_RUNS"] and "frozen_feed" not in flags:
            flags.append("frozen_feed")
            usable = False
        c.execute("""INSERT INTO frames (cam_id, ts, usable, confidence, flags, path, bytes, sig, frozen_runs)
                     VALUES (?,?,?,?,?,NULL,0,?,?)""",
                  (cam["id"], now, int(usable), prev["confidence"], ",".join(flags + ["unchanged"]), prev["sig"], runs))
        return usable

    def _state(self, c, cid, st, now, **kw):
        row = {"cam_id": cid, "last_check": now, "last_ok": st.get("last_ok"), "last_usable": st.get("last_usable"),
               "last_change": st.get("last_change"), "fails": st.get("fails") or 0, "etag": st.get("etag"),
               "last_modified": st.get("last_modified"), "sha1": st.get("sha1"), "last_status": st.get("last_status"),
               "offline_since": st.get("offline_since")}
        row.update(kw)
        c.execute(f"INSERT OR REPLACE INTO cam_state ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))

    # -- metrics + alerts
    def queue_stats(self, c, now) -> dict:
        tiers = {TIER_NAMES.get(t, str(t)): n for t, n in c.execute("SELECT tier, COUNT(*) FROM cam_jobs GROUP BY tier")}
        depth, oldest = c.execute("SELECT COUNT(*), MIN(not_before) FROM cam_jobs").fetchone()
        overdue = c.execute("SELECT COUNT(*) FROM cam_jobs WHERE not_before < ?", (now - CFG["BACKLOG_AGE_S"],)).fetchone()[0]
        return {"depth": depth, "by_tier": tiers, "overdue": overdue, "oldest_wait_s": round(now - oldest) if oldest else 0,
                "inflight": len(self.running)}

    def report(self, c, force=False) -> dict | None:
        now = self.clock()
        if not force and now - self.last_metrics < CFG["METRICS_EVERY_S"]:
            return None
        self.last_metrics = now
        q = self.queue_stats(c, now)
        hosts = {r["host"]: {"breaker": r["state"], "breaker_until": r["until"] if r["state"] == "open" else None,
                             "breaker_reason": r["reason"] if r["state"] != "closed" else None}
                 for r in c.execute("SELECT * FROM cam_hosts")}
        for h in list(hosts) + [h for h in self.inflight if h not in hosts]:
            cool = lib_cooldown(h, now)
            if cool:
                hosts.setdefault(h, {})["shared_backoff_until"] = cool
            hosts.setdefault(h, {})["policy"] = host_policy(h)
        m = self.metrics.snapshot(now, q, hosts, dict(self.inflight))
        if now - self.last_coverage >= 60 or force:
            self.last_coverage = now
            try:
                self.sweep_coverage(c, now)
            except sqlite3.Error as e:
                self.coverage = {"error": str(e)[:200]}
        m["sweep"] = self.coverage
        c.execute("INSERT INTO kv VALUES ('camq:metrics', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (json.dumps(m, default=str),))
        c.commit()
        if q["overdue"] >= CFG["BACKLOG_N"]:
            self.backlog_since = self.backlog_since or now
            if now - self.backlog_since >= CFG["BACKLOG_MIN"] * 60:
                self.alert("camq:backlog", f"camera queue backlog: {q['overdue']} jobs overdue > {CFG['BACKLOG_AGE_S'] // 60} min "
                           f"for {(now - self.backlog_since) / 60:.0f} min (depth {q['depth']}, by tier {q['by_tier']})")
        else:
            self.backlog_since = None
        return m

    def kicked(self, c) -> bool:
        """True once per new demand:kick (a cold route/camera was just asked about): refill at once, not in 20 s."""
        try:
            row = c.execute("SELECT v FROM kv WHERE k='demand:kick'").fetchone()
        except sqlite3.Error:
            return False
        v = float(json.loads(row[0])) if row and row[0] else 0.0
        if self.last_kick is None:
            self.last_kick = v
            return False
        if v > self.last_kick:
            self.last_kick = v
            return True
        return False

    def tick(self, c):
        if self.kicked(c) or self.clock() - self.last_refill >= CFG["REFILL_S"]:
            try:
                self.refill(c)
            except Exception as e:  # noqa: BLE001
                c.execute("INSERT INTO events VALUES (?,?,?,?)", (time.time(), "error", "camqueue", f"refill: {e!r}"[:300]))
                c.commit()
                self.last_refill = self.clock()
        self.step(c)
        now = self.clock()
        self.adapt_cpu(now)
        if now - self.last_prune >= CFG["PRUNE_EVERY_S"]:
            try:
                self.disk_guard(c, now)
                r = self.prune(c, now)
                if r.get("files") or r.get("rows_deleted"):
                    c.execute("INSERT INTO events VALUES (?,?,?,?)", (time.time(), "info", "camqueue", f"prune: {r}"[:300]))
                    c.commit()
            except (sqlite3.Error, OSError) as e:
                c.execute("INSERT INTO events VALUES (?,?,?,?)", (time.time(), "error", "camqueue", f"prune: {e!r}"[:300]))
                c.commit()
                self.last_prune = now
        self.report(c)


# ---------------------------------------------------------------- runner thread

_RUNNER = {"thread": None, "stop": None, "beat": 0.0, "sched": None}


def _run(stop: threading.Event):
    import store
    _lower_thread_priority()
    c = store.connect()
    ensure(c)
    s = _RUNNER["sched"] = Scheduler()
    try:
        while not stop.is_set():
            _RUNNER["beat"] = time.time()
            try:
                s.tick(c)
            except sqlite3.OperationalError as e:  # database locked etc.: try again next tick
                print(f"camqueue: {e}", file=sys.stderr)
            s.collect(c, wait=CFG["TICK_S"]) if s.running else stop.wait(CFG["TICK_S"])
    finally:
        s.ex.shutdown(wait=False, cancel_futures=True)
        c.close()


def start() -> bool:
    if not enabled() or alive():
        return False
    stop = threading.Event()
    t = threading.Thread(target=_run, args=(stop,), daemon=True, name="camqueue")
    _RUNNER.update(thread=t, stop=stop, beat=time.time())
    t.start()
    return True


def alive() -> bool:
    t = _RUNNER["thread"]
    return bool(t and t.is_alive())


def ensure_running() -> bool:
    """For the heartbeat: restart the runner if it was started in this process and has died. True if restarted."""
    return start() if enabled() and _RUNNER["thread"] is not None and not alive() else False


def stop(timeout: float = 5.0):
    if _RUNNER["stop"]:
        _RUNNER["stop"].set()
    if _RUNNER["thread"]:
        _RUNNER["thread"].join(timeout)
    _RUNNER.update(thread=None, stop=None)


def state() -> dict:
    return {"enabled": enabled(), "alive": alive(), "beat_age_s": round(time.time() - _RUNNER["beat"]) if _RUNNER["beat"] else None}

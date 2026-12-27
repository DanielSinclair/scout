"""Camera fetch scheduler (service/camqueue.py): priority queue, dedupe, deadlines, per-host token buckets, concurrency,
circuit breakers, conditional requests, content-hash dedup, metrics - and a load test against a fake upstream (no real
hosts are contacted: an in-process fake and a local http.server)."""
import collections
import http.server
import os
import sys
import tempfile
import threading
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    monkeypatch.delenv("RW_SLACK_WEBHOOK", raising=False)
    for m in ("store", "camqueue", "collector"):
        sys.modules.pop(m, None)
    import camqueue
    import lib
    import store
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    for state in (lib._led_buf, lib._host_cool, lib._url_fail):
        state.clear()
    c = store.connect()
    camqueue.ensure(c)
    yield camqueue, lib, c
    c.close()


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Inline:
    """Executor that runs the fetch at submit time (deterministic unit tests)."""
    def submit(self, fn, *a):
        import concurrent.futures as cf
        f = cf.Future()
        try:
            f.set_result(fn(*a))
        except Exception as e:  # noqa: BLE001
            f.set_exception(e)
        return f

    def shutdown(self, **_):
        pass


def cam(i, host="cams.example", **kw):
    return {"id": f"X-{i}", "name": f"cam {i}", "url": f"https://{host}/img/{i}.jpg", "lat": 39.3, "lon": -120.3,
            "state": "CA", "route": "r1", "mi": float(i), "interval_min": 10, "sticky": 0, **kw}


def recorder(log):
    def rec(c, cm, body, err=None):
        log.append((cm["id"], body, err))
        c.execute("INSERT INTO frames (cam_id, ts, usable, confidence, flags, path, bytes, sig, frozen_runs) VALUES (?,?,?,?,?,?,?,?,0)",
                  (cm["id"], time.time(), 0 if err else 1, "normal", "fetch_error" if err else "", None if err else "d/x.jpg",
                   len(body or b""), b"sig"))
        return {"usable": not err, "path": None if err else "d/x.jpg", "flags": ["fetch_error"] if err else []}
    return rec


# ---------------------------------------------------------------- units

def test_token_bucket(env):
    cq, *_ = env
    b = cq.TokenBucket(rate=2, burst=3, now=0)
    assert [b.take(0) for _ in range(4)] == [True, True, True, False]
    assert b.take(0.5) and not b.take(0.5)       # 0.5 s * 2/s = one token
    assert sum(b.take(10) for _ in range(10)) == 3  # never more than burst


def test_spaced_pick_prefers_working_cameras(env):
    cq, *_ = env
    now = 1_800_000_000
    cams = [cam(0, off_mi=0.1), cam(1, off_mi=0.2), cam(2, off_mi=0.3), cam(5), cam(6, host="blocked.example")]
    hl = {"X-0": (now - 60, None),          # tried, never usable: dead
          "X-1": (now - 60, now - 3600),    # usable an hour ago
          "X-5": (None, None)}
    picks = cq.spaced_pick(cams, 3, hl, {"blocked.example"}, now)
    assert [p["id"] for p in picks] == ["X-1", "X-5"]  # window [0,3): the working one, not the first; [5,8): not the blocked
    # a never-tried camera beats a dead one (exploration)
    assert cq.spaced_pick([cam(0), cam(1)], 3, {"X-0": (now, None)}, set(), now)[0]["id"] == "X-1"
    # same count as before: one per window
    assert len(cq.spaced_pick([cam(i) for i in range(30)], 3, {}, set(), now)) == 10


def test_enqueue_dedupes_and_orders_by_tier_then_staleness(env):
    cq, lib, c = env
    clk = Clock()
    s = cq.Scheduler(fetch=lambda j: cq.Result("ok", status=200, body=b"x"), recorder=recorder([]), clock=clk, executor=Inline())
    assert s.enqueue(c, cam(1), cq.T_BACKGROUND, "background", clk(), staleness=5)
    assert not s.enqueue(c, cam(1), cq.T_VIEWED, "viewed", clk())   # same camera: merged, tier raised
    s.enqueue(c, cam(2), cq.T_STORM, "storm", clk(), staleness=0.1)
    s.enqueue(c, cam(3), cq.T_STORM, "storm", clk(), staleness=3)
    rows = c.execute("SELECT cam_id, tier, reason FROM cam_jobs ORDER BY priority DESC").fetchall()
    assert [tuple(r) for r in rows] == [("X-1", 4, "viewed"), ("X-3", 2, "storm"), ("X-2", 2, "storm")]
    assert s.metrics.totals["deduped"] == 1


def test_deadline_drops_stale_jobs(env):
    cq, lib, c = env
    clk = Clock()
    seen = []
    s = cq.Scheduler(fetch=lambda j: seen.append(j["cam_id"]) or cq.Result("ok", status=200, body=b"x"),
                     recorder=recorder([]), clock=clk, executor=Inline())
    s.enqueue(c, cam(1), cq.T_VIEWED, "viewed", clk())
    clk.t += cq.CFG["DEADLINE_URGENT_S"] + 1
    s.step(c)
    assert seen == [] and s.metrics.totals["expired"] == 1
    assert c.execute("SELECT COUNT(*) FROM cam_jobs").fetchone()[0] == 0


def test_refill_skips_blocked_hosts_without_writing_frames(env):
    cq, lib, c = env
    clk = Clock(time.time())
    log = []
    s = cq.Scheduler(fetch=lambda j: cq.Result("ok", status=200, body=b"x"), recorder=recorder(log), clock=clk, executor=Inline())
    lib._host_file("nv.example", lambda st: {**st, "cool": clk() + 86400})  # e.g. ops' 24 h WAF back-off
    cams = {x["id"]: x for x in [cam(1), cam(2, host="nv.example")]}
    out = s.refill(c, cams, {"r1": "storm"}, set())
    assert out == {"new": 1, "blocked": 1}
    s.step(c)
    s.collect(c)
    assert [x[0] for x in log] == ["X-1"]  # the blocked camera got no fetch and no fetch_error row
    assert c.execute("SELECT COUNT(*) FROM frames WHERE cam_id='X-2'").fetchone()[0] == 0


def test_refill_tiers_and_due(env):
    cq, lib, c = env
    clk = Clock(time.time())
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=clk, executor=Inline())
    c.execute("INSERT INTO cam_state (cam_id, last_check) VALUES ('X-4', ?)", (clk() - 60,))  # checked a minute ago
    cams = {x["id"]: x for x in [cam(1), cam(2, route="r2"), cam(3, route=None, sticky=1, subscribed=True), cam(4),
                                  cam(5, route="r3", low_priority=True)]}
    s.refill(c, cams, {"r1": "storm", "r2": "demand", "r3": "demand"}, {"X-2"})
    tiers = dict(c.execute("SELECT cam_id, tier FROM cam_jobs").fetchall())
    assert tiers == {"X-1": 2, "X-2": 4, "X-3": 3, "X-5": 3}  # X-4 not due yet; asked-about routes burst at the top tier


def test_breaker_429_403_streak_and_half_open(env):
    cq, lib, c = env
    now = 1000.0
    b = cq.breaker_failure(c, "h", now, 429, retry_after=900)
    assert b["state"] == "open" and b["until"] == now + 900
    assert cq.host_open(c, "h", now + 10)[0]
    assert not cq.host_open(c, "h", now + 901)[0]           # expired -> half-open, one probe allowed
    assert cq.breaker_get(c, "h")["state"] == "half_open"
    b = cq.breaker_failure(c, "h", now + 902, None)           # probe failed: re-open, longer (opens=1 -> 2x base)
    assert b["state"] == "open" and b["until"] - (now + 902) == cq.CFG["BREAKER_BASE_S"] * 2
    cq.breaker_success(c, "h", now + 5000)
    assert cq.breaker_get(c, "h")["state"] == "closed"
    assert cq.breaker_failure(c, "d", now, 403)["until"] == now + cq.CFG["DENY_BASE_S"]
    for _ in range(cq.CFG["BREAKER_FAILS"] - 1):
        assert cq.breaker_failure(c, "n", now, None) is None
    assert cq.breaker_failure(c, "n", now, 502)["state"] == "open"


def test_breaker_opening_alerts_and_stops_fetches(env):
    cq, lib, c = env
    clk = Clock(time.time())
    alerts, calls = [], []

    def fetch(j):
        calls.append(j["cam_id"])
        return cq.Result("error", error="HTTP Error 429", code=429, retry_after=1200)
    s = cq.Scheduler(fetch=fetch, recorder=recorder([]), clock=clk, executor=Inline(), alert=lambda k, t: alerts.append(k))
    for i in range(5):
        s.enqueue(c, cam(i), cq.T_STORM, "storm", clk())
    s.step(c)
    s.collect(c)
    s.step(c)  # host now open: remaining jobs dropped, not fetched
    assert len(calls) == 1 and alerts == ["camq:breaker:cams.example"]
    assert c.execute("SELECT COUNT(*) FROM cam_jobs").fetchone()[0] == 0
    assert s.metrics.totals["skipped_blocked"] == 4


def test_conditional_and_hash_dedup_cost_nothing(env):
    cq, lib, c = env
    clk = Clock(time.time())
    log = []
    answers = iter([cq.Result("ok", status=200, body=b"IMG1", etag='"e1"', last_modified="Sun, 27 Dec 2026 04:54:04 GMT"),
                    cq.Result("ok", status=304), cq.Result("ok", status=200, body=b"IMG1"), cq.Result("ok", status=304),
                    cq.Result("ok", status=200, body=b"IMG2")])
    sent = []
    s = cq.Scheduler(fetch=lambda j: sent.append((j.get("etag"), j.get("last_modified"))) or next(answers),
                     recorder=recorder(log), clock=clk, executor=Inline())
    flags = []
    for _ in range(5):
        s.enqueue(c, cam(1), cq.T_STORM, "storm", clk())
        s.step(c)
        s.collect(c)
        clk.t += 600
        flags.append(c.execute("SELECT usable, flags FROM frames WHERE cam_id='X-1' ORDER BY id DESC LIMIT 1").fetchone())
    assert [x[1] for x in log] == [b"IMG1", b"IMG2"]          # decode/classify/save only for new pictures
    assert sent[1] == ('"e1"', "Sun, 27 Dec 2026 04:54:04 GMT")  # validators sent back
    assert [tuple(f) for f in flags[1:4]] == [(1, "unchanged"), (1, "unchanged"), (0, "frozen_feed,unchanged")]
    assert s.metrics.totals["not_modified"] == 2 and s.metrics.totals["unchanged"] == 1 and s.metrics.totals["fetched"] == 2


def test_transient_error_retries_once_then_records(env):
    cq, lib, c = env
    clk = Clock(time.time())
    log = []
    s = cq.Scheduler(fetch=lambda j: cq.Result("error", error="timeout"), recorder=recorder(log), clock=clk, executor=Inline())
    s.enqueue(c, cam(1), cq.T_STORM, "storm", clk(), interval_s=600)
    s.step(c)
    s.collect(c)
    assert c.execute("SELECT attempts FROM cam_jobs").fetchone()[0] == 1   # re-queued for one retry
    clk.t += cq.CFG["RETRY_DELAY_S"] + 1
    s.step(c)
    s.collect(c)
    assert c.execute("SELECT COUNT(*) FROM cam_jobs").fetchone()[0] == 0
    assert len(log) == 2 and all(x[2] for x in log)


def test_metrics_persisted_and_backlog_alert(env, monkeypatch):
    cq, lib, c = env
    clk = Clock(time.time())
    alerts = []
    monkeypatch.setitem(cq.CFG, "BACKLOG_N", 3)
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=clk, executor=Inline(), alert=lambda k, t: alerts.append(k))
    for i in range(4):
        s.enqueue(c, cam(i), cq.T_BACKGROUND, "background", clk() - 3600, interval_s=3 * 3600)
    s.report(c, force=True)
    m = cq.read_metrics(c)
    assert m["queue"]["depth"] == 4 and m["queue"]["overdue"] == 4 and m["queue"]["by_tier"] == {"background": 4}
    assert alerts == []
    clk.t += cq.CFG["BACKLOG_MIN"] * 60 + 1
    s.report(c, force=True)
    assert alerts == ["camq:backlog"]


def test_restart_keeps_queue(env):
    cq, lib, c = env
    clk = Clock(time.time())
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=clk, executor=Inline())
    s.enqueue(c, cam(1), cq.T_VIEWED, "viewed", clk())
    s2 = cq.Scheduler(fetch=lambda j: cq.Result("ok", status=200, body=b"x"), recorder=recorder([]), clock=clk, executor=Inline())
    assert s2.step(c) == 1  # a new process (same DB) picks the job up


# ---------------------------------------------------------------- http_fetch against a local fake upstream

class FakeUpstream(http.server.ThreadingHTTPServer):
    daemon_threads = True


def serve(handler_fn):
    log = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            log.append({"t": time.time(), "path": self.path, "h": dict(self.headers)})
            code, headers, body = handler_fn(self, len(log))
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = FakeUpstream(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, log


def test_http_fetch_conditional_304_and_429(env):
    cq, lib, c = env

    def h(req, n):
        if n == 1:
            return 200, {"ETag": '"v1"', "Content-Type": "image/jpeg"}, b"JPEG"
        if req.headers.get("If-None-Match") == '"v1"' and n == 2:
            return 304, {"ETag": '"v1"'}, b""
        return 429, {"Retry-After": "120"}, b""
    srv, log = serve(h)
    host = f"127.0.0.1:{srv.server_port}"
    try:
        job = {"url": f"http://{host}/cam.jpg", "host": host}
        r1 = cq.http_fetch(job)
        assert (r1.kind, r1.status, r1.body, r1.etag) == ("ok", 200, b"JPEG", '"v1"')
        r2 = cq.http_fetch({**job, "etag": r1.etag})
        assert (r2.kind, r2.status, r2.body) == ("ok", 304, None)
        r3 = cq.http_fetch({**job, "etag": r1.etag})
        assert (r3.kind, r3.code, r3.retry_after) == ("error", 429, 120.0)
        assert cq.lib_cooldown(host, time.time()) > time.time() + 100   # shared back-off for every process
        r4 = cq.http_fetch(job)
        assert r4.kind == "skip" and len(log) == 3                       # nothing sent while backing off
        assert log[0]["h"]["User-Agent"] == lib.UA["User-Agent"]          # Scout's own UA, never spoofed
        assert "t=" not in log[0]["path"] and log[1]["h"]["Cache-Control"] == "no-cache"
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- load test: limits hold under a big backlog

def test_load_fake_upstream_respects_limits(env, monkeypatch):
    """600 jobs over 4 hosts, 4 global workers, per-host concurrency/rate from policy, 20 ms fake latency, one host
    slow and one refusing. Checks: never more than `workers` in flight, never more than a host's concurrency,
    per-host starts within rate * T + burst, high tiers first, refused host's breaker opens after one request."""
    cq, lib, c = env
    pol = {"a.example": {"concurrency": 2, "rate": 40.0, "burst": 4}, "b.example": {"concurrency": 1, "rate": 15.0, "burst": 2},
           "slow.example": {"concurrency": 2, "rate": 100.0, "burst": 5}, "deny.example": {"concurrency": 1, "rate": 50.0, "burst": 2}}
    monkeypatch.setattr(cq, "host_policy", lambda h: {**cq.DEFAULT_POLICY, **pol[h]})
    lock = threading.Lock()
    inflight, peak, starts = collections.Counter(), collections.Counter(), collections.defaultdict(list)
    glob = {"now": 0, "peak": 0}
    order = []

    def fetch(job):
        h = job["host"]
        with lock:
            inflight[h] += 1
            glob["now"] += 1
            peak[h] = max(peak[h], inflight[h])
            glob["peak"] = max(glob["peak"], glob["now"])
            starts[h].append(time.monotonic())
            order.append(job["tier"])
        time.sleep(0.2 if h == "slow.example" else 0.02)
        with lock:
            inflight[h] -= 1
            glob["now"] -= 1
        if h == "deny.example":
            return cq.Result("error", error="HTTP Error 403", code=403)
        return cq.Result("ok", status=200, body=os.urandom(64))

    s = cq.Scheduler(fetch=fetch, recorder=lambda c, cm, b, e=None: {"usable": True, "path": "p"}, workers=4,
                     alert=lambda k, t: None)
    hosts = list(pol)
    now = time.time()
    for i in range(600):
        s.enqueue(c, cam(i, host=hosts[i % 4]), cq.T_VIEWED if i < 20 else cq.T_BACKGROUND, "x", now, interval_s=3600)
    t0 = time.monotonic()
    while time.monotonic() - t0 < 3.0:
        s.step(c)
        s.collect(c, wait=0.01)
    T = time.monotonic() - t0
    assert glob["peak"] <= 4
    for h, p in pol.items():
        assert peak[h] <= p["concurrency"], (h, peak[h])
        assert len(starts[h]) <= p["rate"] * T + p["burst"] + 1, (h, len(starts[h]), T)
    assert len(starts["deny.example"]) == 1                      # 403 -> breaker open, no further requests
    assert len(starts["b.example"]) >= 0.6 * pol["b.example"]["rate"] * T   # limits are used, not starved
    assert order[:4] == [cq.T_VIEWED] * 4                          # viewed cameras jump the queue
    m = s.report(c, force=True)
    assert m["hosts"]["deny.example"]["breaker"] == "open" and m["queue"]["depth"] > 0
    s.ex.shutdown(wait=True)


def test_load_through_http_fetch_and_lib_spacing(env, monkeypatch):
    """End to end through http_fetch + tools/lib.py throttling against a local server: per-host concurrency holds."""
    cq, lib, c = env
    lock = threading.Lock()
    st = {"now": 0, "peak": 0}

    def h(req, n):
        with lock:
            st["now"] += 1
            st["peak"] = max(st["peak"], st["now"])
        time.sleep(0.03)
        with lock:
            st["now"] -= 1
        return 200, {"ETag": f'"{n}"'}, b"x" * 100
    srv, log = serve(h)
    host = f"127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(lib, "host_spacing", lambda h: 0.02)
    monkeypatch.setattr(cq, "host_policy", lambda h: {**cq.DEFAULT_POLICY, "concurrency": 2, "rate": 30.0, "burst": 3})
    s = cq.Scheduler(recorder=lambda c, cm, b, e=None: {"usable": True, "path": "p"}, workers=4, alert=lambda k, t: None)
    now = time.time()
    try:
        for i in range(40):
            s.enqueue(c, {**cam(i), "url": f"http://{host}/{i}.jpg"}, cq.T_STORM, "storm", now)
        t0 = time.monotonic()
        while (c.execute("SELECT COUNT(*) FROM cam_jobs").fetchone()[0] or s.running) and time.monotonic() - t0 < 10:
            s.step(c)
            s.collect(c, wait=0.01)
        assert len(log) == 40 and st["peak"] <= 2
        assert s.metrics.totals["fetched"] == 40
    finally:
        s.ex.shutdown(wait=True)
        srv.shutdown()


def test_offline_card_backs_off_until_a_real_picture(env):
    cq, lib, c = env
    clk = Clock(time.time())
    flags = iter([["placeholder"], ["night"]])

    def rec(c_, cm, body, err=None):
        return {"usable": False, "path": None, "flags": next(flags)} if body != b"REAL" else {"usable": True, "path": "p", "flags": []}
    bodies = iter([b"CARD", b"REAL"])
    s = cq.Scheduler(fetch=lambda j: cq.Result("ok", status=200, body=next(bodies)), recorder=rec, clock=clk, executor=Inline())
    cams = {"X-1": cam(1)}
    s.refill(c, cams, {"r1": "storm"}, set())
    s.step(c)
    s.collect(c)
    assert c.execute("SELECT offline_since FROM cam_state").fetchone()[0] == clk()
    clk.t += 15 * 60                                    # normal 10-min interval passed, but the camera is offline
    assert s.refill(c, cams, {"r1": "storm"}, set()) == {}
    clk.t += cq.CFG["OFFLINE_RECHECK_MIN"] * 60
    assert s.refill(c, cams, {"r1": "storm"}, set()) == {"new": 1}
    s.step(c)
    s.collect(c)
    assert c.execute("SELECT offline_since FROM cam_state").fetchone()[0] is None   # real image: back to normal
    assert s.metrics.totals["offline_card"] == 1


# ---------------------------------------------------------------- full-catalog sweep, retention, disk guard, adaptive CPU

SWEEP_POL = {"a.example": {"concurrency": 2, "rate": 2.0, "burst": 4}, "b.example": {"concurrency": 2, "rate": 2.0, "burst": 4},
             "c.example": {"concurrency": 1, "rate": 0.5, "burst": 2}}
SWEEP_CAPS = {"a.example": 100000, "b.example": 20000, "c.example": 10000}


def catalog(c, n_by_host):
    i = 0
    for h, n in n_by_host.items():
        for _ in range(n):
            c.execute("INSERT INTO cameras (id, state, name, url, lat, lon, active) VALUES (?,?,?,?,?,?,1)",
                      (f"S-{i}", "CA", f"cam {i}", f"https://{h}/{i}.jpg", 39.0, -120.0))
            i += 1
    c.commit()


def test_sweep_5000_cameras_within_host_budgets(env, monkeypatch):
    cq, lib, c = env
    monkeypatch.setitem(cq.CFG, "SWEEP", 1)
    monkeypatch.setattr(cq, "host_policy", lambda h: {**cq.DEFAULT_POLICY, **SWEEP_POL[h]})
    monkeypatch.setattr(lib, "host_daily_cap", lambda h: SWEEP_CAPS.get(h))
    catalog(c, {"a.example": 3500, "b.example": 1000, "c.example": 500})
    clk = Clock(1_800_000_000.0)
    lib._host_file("c.example", lambda st: {**st, "cool": clk() + 10 * 86400})   # blocked (e.g. WAF): skipped, no rows
    fetched = collections.Counter()

    def fetch(j):
        fetched[j["host"]] += 1
        return cq.Result("ok", status=200, body=os.urandom(16))
    s = cq.Scheduler(fetch=fetch, recorder=lambda c_, cm, b, e=None: {"usable": True, "path": "p", "flags": []},
                     clock=clk, executor=Inline(), workers=3, alert=lambda k, t: None)
    s.cpu_fn = lambda: 0.0
    T = 2 * 3600
    for _ in range(T):
        if clk() - s.last_refill >= cq.CFG["REFILL_S"]:
            s.refill(c, {}, {}, set())
        s.step(c)
        clk.t += 1
    s.collect(c)
    cad_a = s.cadence["a.example"]
    cad_b = s.cadence["b.example"]
    assert cad_a == pytest.approx(3600)                       # 3,500 cams at 1 req/s (half of 2/s) ~ the 60-min target
    assert cad_b == pytest.approx(1000 * 86400 / (20000 * 0.85))   # daily cap binds: ~85 min
    for h in ("a.example", "b.example"):
        assert fetched[h] <= SWEEP_POL[h]["rate"] * T + SWEEP_POL[h]["burst"]
    # per-day volume inside the cap: one catch-up pass of never-checked cameras, then one pass per cadence
    n = {"a.example": 3500, "b.example": 1000}
    for h, cad in (("a.example", cad_a), ("b.example", cad_b)):
        assert fetched[h] <= n[h] * (1 + T / cad) + 10
        assert n[h] * 86400 / cad <= SWEEP_CAPS[h] * 0.85 + 1      # steady state
    checked = dict(c.execute("""SELECT substr(cam.url, 9, 9), COUNT(*) FROM cam_state st JOIN cameras cam ON cam.id=st.cam_id
                                 WHERE st.last_check > ? GROUP BY 1""", (clk() - cad_b - 120,)).fetchall())
    assert checked["a.example"] == 3500 and checked["b.example"] == 1000      # every reachable camera checked within its cadence
    assert fetched["c.example"] == 0 and "c.example" not in checked
    assert c.execute("SELECT COUNT(*) FROM cam_jobs WHERE host='c.example'").fetchone()[0] == 0
    cov = s.sweep_coverage(c, clk())
    assert cov["reachable"] == 4500 and cov["catalog"] == 5000 and cov["coverage_2h"] == 1.0
    assert cov["hosts"]["c.example"]["reachable"] is False and cov["hosts"]["a.example"]["checked_60m"] > 3000


def test_sweep_ranks_below_everything_and_new_cameras_join(env, monkeypatch):
    cq, lib, c = env
    monkeypatch.setitem(cq.CFG, "SWEEP", 1)
    monkeypatch.setattr(cq, "host_policy", lambda h: {**cq.DEFAULT_POLICY, "rate": 2.0, "burst": 4})
    catalog(c, {"cams.example": 30})
    clk = Clock(time.time())
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=clk, executor=Inline())
    s.refill(c, {"X-1": cam(1)}, {"r1": "storm"}, set())
    tiers = [r[0] for r in c.execute("SELECT tier FROM cam_jobs ORDER BY priority DESC")]
    assert tiers[0] == cq.T_STORM and set(tiers[1:]) == {cq.T_SWEEP}
    c.execute("INSERT INTO cameras (id, state, name, url, lat, lon, active) VALUES ('NEW-1','CA','new','https://cams.example/new.jpg',39,-120,1)")
    c.execute("DELETE FROM cam_jobs")
    c.execute("INSERT OR REPLACE INTO cam_state (cam_id, last_check) SELECT id, ? FROM cameras WHERE id != 'NEW-1'", (clk(),))
    s.refill(c, {}, {}, set())
    first = c.execute("SELECT cam_id FROM cam_jobs WHERE tier=-1 ORDER BY priority DESC LIMIT 40").fetchall()
    assert ("NEW-1",) in [tuple(r) for r in first]                   # never checked: due at once


def frames_fixture(c, tmp_path, cam_id, ages_h, now, usable=1):
    d = tmp_path / "frames"
    d.mkdir(exist_ok=True)
    for a in sorted(ages_h, reverse=True):  # chronological, like production (ids grow with time)
        p = f"{cam_id}_{int(a * 100)}.jpg"
        (d / p).write_bytes(b"x")
        c.execute("INSERT INTO frames (cam_id, ts, usable, flags, path, bytes, sig) VALUES (?,?,?,?,?,1,?)",
                  (cam_id, now - a * 3600, usable, "", p, b"s" * 10))
    c.commit()
    return d


def test_prune_leaves_pre_sweep_archive_alone(env, tmp_path):
    cq, lib, c = env
    now = 1_800_000_000.0
    d = frames_fixture(c, tmp_path, "S", [100, 200], now)          # recorded before the sweep existed
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=Clock(now), executor=Inline())
    s.watched_ids = set()
    assert s.prune(c, now, frames_dir=str(d)).get("rows_deleted", 0) == 0
    frames_fixture(c, tmp_path, "S", [1], now + 60 * 3600)
    assert s.prune(c, now + 100 * 3600, frames_dir=str(d)).get("rows_deleted", 0) == 0   # archive still untouched


def test_retention_prune_rules(env, tmp_path, monkeypatch):
    cq, lib, c = env
    monkeypatch.setitem(cq.CFG, "PRUNE_HISTORY", 1)
    now = 1_800_000_000.0
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=Clock(now), executor=Inline())
    s.watched_ids = {"W"}
    # watched camera: frames at 1 h, 100 h, 200 h (> 7 d = 168 h)
    d = frames_fixture(c, tmp_path, "W", [1, 100, 200], now)
    # sweep-only camera: 3 frames inside one hour 5 h ago, one 30 h ago, two 60 h ago (> 48 h)
    frames_fixture(c, tmp_path, "S", [5.1, 5.3, 5.5, 30, 60, 61], now)
    # sweep-only camera whose ONLY good frame is old: never deleted
    frames_fixture(c, tmp_path, "OLD", [500], now)
    r = s.prune(c, now, frames_dir=str(d))
    left = {k: sorted(round((now - t) / 3600, 1) for (t,) in c.execute("SELECT ts FROM frames WHERE cam_id=? AND path IS NOT NULL", (k,)))
            for k in ("W", "S", "OLD")}
    assert left["W"] == [1, 100]                     # 7 days
    assert left["S"] == [5.1, 5.5, 30]               # newest good (5.1) + first image of that hour (5.5) + 30 h; > 48 h gone
    assert left["OLD"] == [500]                      # latest good frame always kept
    assert r["rows_deleted"] == 3 and r["images_thinned"] == 1 and r["files"] == 4
    assert not (d / "W_20000.jpg").exists() and (d / "W_10000.jpg").exists()
    assert c.execute("SELECT COUNT(*) FROM frames WHERE sig IS NOT NULL").fetchone()[0] == 3   # newest row per camera only
    assert cq.Scheduler(fetch=None, recorder=recorder([]), executor=Inline()).prune(c, now) == {"skipped": "no refill yet"}


def test_disk_guard_shortens_retention_then_pauses_sweep(env, monkeypatch):
    cq, lib, c = env
    alerts = []
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=Clock(), executor=Inline(), alert=lambda k, t: alerts.append(k))
    s.disk_fn = lambda: 50.0
    s.disk_guard(c, 0)
    assert not s.retention_tight and not s.sweep_paused and alerts == []
    s.disk_fn = lambda: 85.0
    s.disk_guard(c, 0)
    assert s.retention_tight and not s.sweep_paused and alerts == ["camq:disk"]
    c.execute("INSERT INTO cam_jobs (cam_id, host, tier, priority, enqueued, not_before, deadline) VALUES ('S1','h',-1,-1000,0,0,9e9)")
    s.disk_fn = lambda: 92.0
    s.disk_guard(c, 0)
    assert s.sweep_paused and alerts == ["camq:disk", "camq:disk-pause"]
    assert c.execute("SELECT COUNT(*) FROM cam_jobs").fetchone()[0] == 0
    catalog(c, {"cams.example": 5})
    assert "sweep_new" not in s.refill(c, {}, {}, set())       # paused: nothing queued
    s.disk_fn = lambda: 60.0
    s.disk_guard(c, 0)
    assert not s.sweep_paused and not s.retention_tight


def test_adaptive_cadence_follows_cpu(env, monkeypatch):
    cq, lib, c = env
    monkeypatch.setattr(cq, "host_policy", lambda h: {**cq.DEFAULT_POLICY, "rate": 2.0})
    monkeypatch.setattr(lib, "host_daily_cap", lambda h: None)
    clk = Clock(0.0)
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=clk, executor=Inline())
    cpu = {"v": 0.0}
    s.cpu_fn = lambda: cpu["v"]
    base = s.sweep_cadence("h", 3600, 0)
    s.adapt_cpu(0)
    for t in range(60, 601, 60):        # 80 % CPU for 10 minutes
        cpu["v"] += 0.8 * 60
        s.adapt_cpu(t)
    assert s.adapt > 3 and s.sweep_cadence("h", 3600, 0) == pytest.approx(base * s.adapt)
    for t in range(660, 3000, 60):      # 10 % CPU: recovers to the budget cadence
        cpu["v"] += 0.1 * 60
        s.adapt_cpu(t)
    assert s.adapt == 1.0
    for _ in range(40):
        cpu["v"] += 60
        clk.t += 60
        s.adapt_cpu(clk.t + 3000)
    assert s.adapt == cq.CFG["ADAPT_MAX"]


def test_cap_exhausted_by_watched_means_no_sweep(env, monkeypatch):
    cq, lib, c = env
    monkeypatch.setattr(cq, "host_policy", lambda h: {**cq.DEFAULT_POLICY, "rate": 2.0})
    monkeypatch.setattr(lib, "host_daily_cap", lambda h: 1000)
    s = cq.Scheduler(fetch=None, recorder=recorder([]), executor=Inline())
    assert s.sweep_cadence("h", 100, watched_per_day=900) == float("inf")


# ---------------------------------------------------------------- demand-only fetching (owner 2026-12-27)

def demand_env(env, monkeypatch, n=60):
    """A catalog of n cameras on route r1 (one host) plus 40 elsewhere; collector/demand wired to a fake route."""
    cq, lib, c = env
    import collector
    import demand
    for i in range(n):
        c.execute("INSERT INTO cameras (id, state, name, url, lat, lon, active) VALUES (?,?,?,?,?,?,1)",
                  (f"R-{i}", "KS", f"r1 cam {i}", f"https://cams.example/{i}.jpg", 45.0, -100.0 + i * 0.0001))  # outside the repo's Tahoe pin
    for i in range(40):
        c.execute("INSERT INTO cameras (id, state, name, url, lat, lon, active) VALUES (?,?,?,?,?,?,1)",
                  (f"F-{i}", "CA", f"far cam {i}", f"https://cams.example/f{i}.jpg", 34.0, -118.0))
    c.commit()
    route_cams = [{**dict(c.execute("SELECT * FROM cameras WHERE id=?", (f"R-{i}",)).fetchone()), "mi": float(i)} for i in range(n)]
    monkeypatch.setattr(collector.catalog, "route_cameras", lambda c_, key, off=0.5: route_cams if key == "r1" else [])
    monkeypatch.setattr(demand, "route_keys", lambda: {"r1", "r2"})
    monkeypatch.setattr(demand, "load_regions", lambda: [{"key": "storm", "active": True, "routes": ["r1", "r2"]}])
    monkeypatch.setattr(collector, "active_watches", lambda c_: [])
    monkeypatch.setattr(cq, "host_policy", lambda h: {**cq.DEFAULT_POLICY, "concurrency": 2, "rate": 2.0, "burst": 4})
    demand._PIN_CACHE.update(t=0.0, path=None, pins=[])
    return cq, lib, c, collector, demand


def run(s, c, clk, seconds):
    for _ in range(seconds):
        s.tick(c) if hasattr(s, "tick") else None
        clk.t += 1


def test_sweep_off_by_default_and_cold_areas_get_no_requests(env, monkeypatch):
    cq, lib, c, collector, demand = demand_env(env, monkeypatch)
    assert cq.CFG["SWEEP"] == 0
    assert collector.cam_warm(c) == {}          # an active storm region alone pulls no cameras
    fetched = []
    clk = Clock(time.time())
    s = cq.Scheduler(fetch=lambda j: fetched.append(j["cam_id"]) or cq.Result("ok", status=200, body=b"x"),
                     recorder=recorder([]), clock=clk, executor=Inline(), alert=lambda k, t: None)
    s.cpu_fn, s.disk_fn = (lambda: 0.0), (lambda: 10.0)
    run(s, c, clk, 120)
    assert fetched == [] and c.execute("SELECT COUNT(*) FROM cam_jobs").fetchone()[0] == 0


def test_demand_bursts_every_camera_on_the_route_fast(env, monkeypatch):
    cq, lib, c, collector, demand = demand_env(env, monkeypatch, n=60)
    fetched = {}
    clk = Clock(time.time())
    s = cq.Scheduler(fetch=lambda j: fetched.setdefault(j["cam_id"], clk()) and cq.Result("ok", status=200, body=os.urandom(8)),
                     recorder=recorder([]), clock=clk, executor=Inline(), alert=lambda k, t: None)
    s.cpu_fn, s.disk_fn = (lambda: 0.0), (lambda: 10.0)
    run(s, c, clk, 5)                            # warm-up: nothing asked, nothing fetched
    assert not fetched
    t0 = clk()
    assert demand.touch("route", "r1", c, now=time.time())["was_cold"]
    assert collector.cam_warm(c) == {"r1": "demand"}
    run(s, c, clk, 40)
    assert {f"R-{i}" for i in range(60)} <= set(fetched)             # every camera, not one per every_mi window
    assert max(fetched.values()) - t0 <= 35                          # 60 cams at 2 req/s: first frames in seconds
    assert not any(k.startswith("F-") for k in fetched)              # the rest of the catalog stays cold
    assert min(fetched.values()) - t0 <= 2                           # kick: no wait for the 20 s refill


def test_pinned_demand_keeps_area_warm_until_expiry(env, monkeypatch, tmp_path):
    cq, lib, c, collector, demand = demand_env(env, monkeypatch, n=10)
    now = time.time()
    import json as _json
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("RW_DATA", str(tmp_path / "data"))
    (tmp_path / "data" / "pinned_demand.json").write_text(_json.dumps({"pins": [
        {"key": "storm", "bbox": [-100.01, 44.9, -99.99, 45.1], "routes": ["r2"], "every_min": 10, "expires": now + 3600}]}))
    assert demand.pinned_path().startswith(str(tmp_path))            # $RW_DATA overrides the repo copy
    pins = demand.pinned_cameras(c, now)
    assert set(pins) == {f"R-{i}" for i in range(10)} and set(pins.values()) == {10.0}
    assert demand.pinned_routes(now) == {"r2"} and demand.warm_routes(c, now)["r2"] in ("pinned", "storm")
    cams = collector.watched_cameras(c)
    assert all(cams[f"R-{i}"]["pinned"] for i in range(10)) and not any(k.startswith("F-") for k in cams)
    s = cq.Scheduler(fetch=None, recorder=recorder([]), clock=Clock(now), executor=Inline())
    s.refill(c, cams, {}, set())
    assert {r[0] for r in c.execute("SELECT tier FROM cam_jobs")} == {cq.T_STORM}
    assert demand.pins(now + 3601) == [] and demand.pinned_cameras(c, now + 3601) == {}   # expired: cold again
    (tmp_path / "data" / "pinned_demand.json").write_text(_json.dumps({"pins": [{"key": "x", "bbox": [0, 0, 1, 1], "expires": "garbage"}]}))
    demand._PIN_CACHE.update(t=0.0)
    assert demand.pins(now) == []                                    # unparseable expiry never pins forever


def test_repo_pins_cover_tahoe_and_colorado_ski_country_for_the_season():
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))
    import demand
    import json as _json
    d = _json.load(open(demand.PINNED_PATH))
    p = d["pins"][0]
    w, s_, e, n = p["bbox"]
    for lat, lon in ((39.32, -120.33), (38.94, -119.98), (38.69, -119.99), (39.16, -119.77), (39.53, -119.81)):  # Donner, SLT, Carson Pass, Carson City, Reno
        assert w <= lon <= e and s_ <= lat <= n
    assert {"i80", "us50tahoe", "ca89", "ca267", "ca28", "ca88", "i580nv"} <= set(p["routes"])
    season_end = demand._expiry("2027-04-15T00:00:00Z")
    assert demand._expiry(p["expires"]) == season_end
    co = next(x for x in d["pins"] if x["key"].startswith("colorado-i70"))
    w, s_, e, n = co["bbox"]
    for lat, lon in ((39.64, -106.37), (39.53, -106.22), (39.48, -106.04), (39.68, -105.93), (39.89, -105.78)):  # Vail, Vail Pass, Breckenridge, Eisenhower, Winter Park
        assert w <= lon <= e and s_ <= lat <= n
    assert {"i70co", "co9", "us6loveland", "us40berthoud"} <= set(co["routes"]) and demand._expiry(co["expires"]) == season_end

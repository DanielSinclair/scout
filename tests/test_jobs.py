"""Demand-driven polling (service/demand.py), the usage/throttling ledger (tools/lib.py) and the Huey orchestrator
(service/jobs.py, immediate mode). Huey tests are skipped when huey is not installed (add `--with huey`)."""
import io
import json
import os
import sys
import tempfile
import time
import urllib.error

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]

REGIONS = [
    {"key": "storm", "active": True, "routes": ["a", "b", "nope"], "passes": [{"name": "Donner Summit (I-80)", "route": "a"}]},
    {"key": "calm", "active": False, "routes": ["c"], "passes": [{"name": "Monida Pass (I-15)", "route": "c"}]},
]
ROUTES = {"a", "b", "c", "d"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("RW_DATA", d)
    monkeypatch.setenv("RW_HUEY_IMMEDIATE", "1")
    monkeypatch.delenv("RW_POLL_ALL", raising=False)
    monkeypatch.delenv("RW_SLACK_WEBHOOK", raising=False)
    for m in ("store", "collector", "catalog", "classify", "demand", "jobs"):
        sys.modules.pop(m, None)
    import demand
    import lib
    import store
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    for state in (lib._led_buf, lib._host_cool, lib._url_fail):  # in-process state left by other tests
        state.clear()
    monkeypatch.setattr(demand, "load_regions", lambda: REGIONS)
    monkeypatch.setattr(demand, "route_keys", lambda: set(ROUTES))
    c = store.connect()
    yield {"demand": demand, "lib": lib, "store": store, "c": c, "monkeypatch": monkeypatch}
    c.close()


# ---------------- demand ----------------

def test_storm_set_only_active_regions_and_known_routes(env):
    d = env["demand"]
    assert d.storm_set(REGIONS, ROUTES) == {"a", "b"}
    assert d.storm_set([{**REGIONS[1], "active": "yes"}], ROUTES) == set()  # only active=true counts


def test_demand_warm_then_cold(env):
    d, c = env["demand"], env["c"]
    t = 1_000_000.0
    assert "d" not in d.warm_routes(c, now=t)
    r = d.touch("route", "d", c=c, now=t)
    assert r["was_cold"] and env["store"].kv_get(c, "demand:kick") == t
    w = d.warm_routes(c, now=t + 60)
    assert w["d"] == "demand" and w["a"] == "storm" and "c" not in w
    assert d.interval_factor(w["d"]) == 3 and d.interval_factor(w["a"]) == 1
    assert not d.touch("route", "d", c=c, now=t + 120)["was_cold"]  # still warm: no new kick
    assert "d" in d.warm_routes(c, now=t + 120 + 3 * 3600 - 5)
    assert "d" not in d.warm_routes(c, now=t + 120 + 3 * 3600 + 5)  # TTL passed: cold again


def test_demand_resolves_regions_and_passes(env):
    d, c = env["demand"], env["c"]
    t = time.time()
    d.touch("region", "calm", c=c, now=t)
    assert d.warm_routes(c, now=t)["c"] == "demand"
    assert d.resolve("pass", "monida-pass") == {"c"} and d.resolve("pass", "Donner Summit (I-80)") == {"a"}
    assert d.resolve("region", "unknown") == set() and d.touch("bogus", "x", c=c) is None


def test_poll_all_restores_every_standing_watch(env):
    d, c = env["demand"], env["c"]
    c.execute("INSERT INTO watches (kind, target, interval_min, sticky, note, created) VALUES ('route','d',20,0,'trip:d',0)")
    c.commit()
    assert "d" not in d.warm_routes(c)
    env["monkeypatch"].setenv("RW_POLL_ALL", "1")
    assert d.warm_routes(c)["d"] == "all"


def test_collector_polls_only_warm_routes(env):
    import collector as col
    c, d = env["c"], env["demand"]
    for k in ("a", "c", "d"):
        c.execute("INSERT INTO watches (kind, target, interval_min, sticky, note, created) VALUES ('route',?,20,0,?,0)", (k, f"trip:{k}"))
    c.execute("INSERT INTO watches (kind, target, interval_min, sticky, note, created) VALUES ('route','c',5,1,'my watch',0)")
    c.commit()
    d.touch("route", "d", c=c)
    pw = {(w["target"], w["note"]): w for w in col.polled_watches(c)}
    assert ("a", "trip:a") in pw and pw[("a", "trip:a")]["interval_min"] == 20       # storm set: normal interval
    assert pw[("d", "trip:d")]["interval_min"] == 60                                   # demand only: 3x slower
    assert ("c", "my watch") in pw and pw[("c", "my watch")]["interval_min"] == 5      # explicit MCP watch kept as asked
    assert pw[("c", "trip:c")]["interval_min"] == 20                                   # (and it makes the route warm)
    assert ("b", "demand:b") in pw                                                     # warm route with no watch: default
    assert col.watched_routes(c) == ["a", "b", "c", "d"]
    work = list(col.due_work(c))
    kinds = {(k, key) for k, key, _ in work}
    assert ("conditions", "a") in kinds and all(key != "zzz" for _, key, _ in work)
    assert dict(((k, key), why) for k, key, why in work)[("conditions", "a")] == "first"


def test_due_work_cold_route_only_when_forced(env):
    import collector as col
    c, store = env["c"], env["store"]
    assert not [w for w in col.due_work(c) if w[1] == "zzz"]
    store.kv_set(c, "force:conditions:zzz", time.time())
    assert ("conditions", "zzz", "forced") in col.due_work(c)


def test_snapshot_written_from_db_only(env, monkeypatch):
    import collector as col
    c = env["c"]
    monkeypatch.setattr(col.lib, "load_routes", lambda: {"a": {"name": "A"}, "c": {"name": "C", "kind": "corridor"}})
    c.execute("INSERT INTO conditions (route, ts, worst, n_alerts, data) VALUES ('a', ?, 'R-2', 1, '{}')", (time.time() - 30,))
    c.commit()
    monkeypatch.setattr(col.lib, "get", lambda *a, **k: pytest.fail("snapshot must not fetch"))
    col.job_snapshot(c)
    snap = json.load(open(col.SNAPSHOT_PATH))
    assert snap["routes"]["a"]["worst"] == "R-2" and snap["routes"]["a"]["polling"] == "storm"
    assert snap["routes"]["c"]["polling"] == "cold" and snap["routes"]["c"]["worst"] is None


def test_catalog_only_warm_states_and_not_every_start(env, monkeypatch):
    import collector as col
    c = env["c"]
    monkeypatch.setattr(col.lib, "load_routes", lambda: {"a": {"states": ["CA"]}, "b": {"states": ["NV"]}, "c": {"states": ["MT"]}})
    seen = []

    def refresh(conn):
        seen.append(sorted(col.lib.providers()))
        return {st: 5 for st in col.lib.providers()}
    monkeypatch.setattr(col.catalog, "refresh", refresh)
    out = col.job_catalog(c)
    assert out["states"] == ["CA", "NV"] and seen == [["CA", "NV"]]   # MT (calm region) never fetched
    assert col.job_catalog(c) is None                                  # restart / next hour: respects last refresh


def test_health_alerts_ingest_stale(env, monkeypatch):
    import collector as col
    c = env["c"]
    sent = []
    monkeypatch.setattr(col.lib, "slack_alert", lambda key, text, *a, **k: sent.append((key, text)) or True)
    env["store"].kv_set(c, "collector_started", time.time() - 3600)
    out = col.job_health(c)
    ingest = [t for k, t in sent if k == "ingest"]
    assert out["stale"] == 2 and ingest and "a (never)" in ingest[0]


# ---------------- usage ledger ----------------

def _fake_urlopen(responses, calls):
    def fake(req, timeout=0):
        url = req.full_url if hasattr(req, "full_url") else req
        calls.append(url)
        code = responses.get(url.split("?")[0], 200)
        if code != 200:
            raise urllib.error.HTTPError(url, code, "x", {"Retry-After": "120"}, io.BytesIO(b""))
        return io.BytesIO(b'{"ok": 1}')
    return fake


def test_ledger_counts_requests_cache_bytes_and_status(env):
    lib, mp = env["lib"], env["monkeypatch"]
    calls = []
    mp.setattr(lib.urllib.request, "urlopen", _fake_urlopen({"https://h.example/bad": 404}, calls))
    mp.setattr(lib.time, "sleep", lambda s: None)
    u = "https://cwwp2.dot.ca.gov/data/d3/cc/ccStatusD03.json"
    lib.get(u)
    lib.get(u)  # cache hit
    with pytest.raises(urllib.error.HTTPError):
        lib.get("https://h.example/bad")
    r = lib.usage_report()
    e = r["hosts"]["cwwp2.dot.ca.gov"]
    assert e["requests"] == 1 and e["cache"] == 1 and e["s2xx"] == 1 and e["bytes"] == 9 and e["daily_cap"] == 40000
    assert r["hosts"]["h.example"]["s4xx"] == 1 and r["totals"]["requests"] == 2
    assert "cwwp2.dot.ca.gov: 1 req, 1 cache" in lib.usage_text()


def test_backoff_and_denials_alert_once_per_host_per_hour(env):
    lib, mp = env["lib"], env["monkeypatch"]
    calls, posts = [], []
    mp.setattr(lib.urllib.request, "urlopen", _fake_urlopen({"https://busy-ledger.example/a": 429}, calls))
    mp.setattr(lib, "slack_alert", lambda key, text, *a, **k: posts.append((key, text)) or True)
    with pytest.raises(urllib.error.HTTPError):
        lib.get("https://busy-ledger.example/a")
    e = lib.usage_report()["hosts"]["busy-ledger.example"]
    assert e["s429"] == 1 and e["backoff"] == 1 and e["backing_off"] and e["alerts"] == 1
    assert posts and posts[0][0] == "upstream:busy-ledger.example" and "back-off" in posts[0][1]
    with pytest.raises(RuntimeError):
        lib.get("https://busy-ledger.example/b")  # cooling down: refused locally, no request
    assert len(calls) == 1 and lib.usage_report()["hosts"]["busy-ledger.example"]["refused"] == 1


def test_slack_alert_rate_limit_and_webhook(env):
    lib, mp = env["lib"], env["monkeypatch"]
    posts = []
    mp.setattr(lib.urllib.request, "urlopen", lambda req, timeout=0: posts.append(json.loads(req.data)) or io.BytesIO(b"ok"))
    assert lib.slack_alert("k", "first", now=1000.0) is True  # no webhook: still rate-limited state, nothing posted
    mp.setenv("RW_SLACK_WEBHOOK", "https://hooks.example/x")
    assert lib.slack_alert("k", "again", now=2000.0) is False  # within the hour
    assert lib.slack_alert("k", "later", now=1000.0 + 3601, sync=True) is True
    assert posts == [{"text": "[Scout] later"}]


def test_daily_cap_refuses_and_alerts_at_80pct(env):
    lib, mp = env["lib"], env["monkeypatch"]
    calls, posts = [], []
    mp.setattr(lib.urllib.request, "urlopen", _fake_urlopen({}, calls))
    mp.setattr(lib.time, "sleep", lambda s: None)
    mp.setattr(lib, "slack_alert", lambda key, text, *a, **k: posts.append(text) or True)
    mp.setattr(lib, "_UP", {"t": time.time() + 1e6, "mtime": None, "cfg": {"hosts": {"capped.example": {"daily_cap": 5, "spacing_s": 0}}}})
    for i in range(5):
        lib.get(f"https://capped.example/{i}", ttl=0)
    with pytest.raises(RuntimeError, match="daily request cap"):
        lib.get("https://capped.example/6", ttl=0)
    assert len(calls) == 5 and any("daily cap 4/5" in p for p in posts)
    e = lib.usage_report()["hosts"]["capped.example"]
    assert e["refused"] == 1 and e["cap_used_pct"] == 100.0


def test_rolling_window_rule(env):
    lib, mp = env["lib"], env["monkeypatch"]
    calls = []
    mp.setattr(lib.urllib.request, "urlopen", _fake_urlopen({}, calls))
    mp.setattr(lib.time, "sleep", lambda s: None)
    mp.setattr(lib, "_UP", {"t": time.time() + 1e6, "mtime": None,
                            "cfg": {"hosts": {"az.example": {"spacing_s": 0}},
                                    "rules": [{"id": "iteris", "match": "/api/v\\d+/get/", "window": [2, 60]}]}})
    lib.get("https://az.example/api/v2/get/cameras?key=k&a=1", ttl=0)
    lib.get("https://az.example/api/v2/get/cameras?key=k&a=2", ttl=0)
    with pytest.raises(RuntimeError, match="rate window full"):
        lib.get("https://az.example/api/v2/get/cameras?key=k&a=3", ttl=0)
    lib.get("https://az.example/List/GetData/Cameras?x=1", ttl=0)  # keyless web endpoint: not in the window
    assert len(calls) == 3


# ---------------- huey orchestrator ----------------

@pytest.fixture
def jobs(env):
    pytest.importorskip("huey")
    import jobs
    assert jobs.huey.immediate
    return jobs


def test_tasks_and_periodic_schedule_registered(jobs):
    names = {n.rsplit(".", 1)[-1] for n in jobs.huey._registry._registry}
    assert {"t_conditions", "t_weather", "t_cameras", "t_hazards", "t_roadwx", "heartbeat", "dispatch", "p_snapshot",
            "p_machine", "p_catalog", "p_prune", "p_health"} <= names
    pri = {t.__name__: t.default_priority for t in jobs.huey._registry._periodic_tasks}
    assert pri["heartbeat"] > pri["p_snapshot"] > pri["p_catalog"] and jobs.t_conditions.settings["default_priority"] > jobs.t_cameras.settings["default_priority"]


def test_locked_task_is_skipped_not_overlapped(jobs, monkeypatch):
    ran = []
    monkeypatch.setattr(jobs.col, "job_conditions", lambda c, keys=None: ran.append(keys) or {"x": "none"})
    with jobs.huey.lock_task("conditions:x"):
        jobs.t_conditions("x")
    assert ran == []
    jobs.t_conditions("x")
    assert ran == [["x"]] and not jobs.huey.is_locked("conditions:x")


def test_failing_job_streak_alerts_slack(jobs, monkeypatch):
    sent = []
    monkeypatch.setattr(jobs.col.lib, "slack_alert", lambda key, text, *a, **k: sent.append(key) or True)
    monkeypatch.setattr(jobs.col, "job_weather", lambda c, keys=None: (_ for _ in ()).throw(RuntimeError("upstream down")))
    for _ in range(3):
        try:
            jobs.run_job("weather", lambda c: jobs.col.job_weather(c, keys=["a"]), key="a")
        except RuntimeError:
            pass
    c = jobs.store.connect()
    assert jobs.store.kv_get(c, "jobfails:weather:a") == 3 and sent == ["job:weather:a"]


def test_heartbeat_and_dispatch(jobs, monkeypatch):
    queued = []
    monkeypatch.setattr(jobs, "enqueue", lambda kind, key, urgent=False: queued.append((kind, key, urgent)) or True)
    jobs.heartbeat()
    c = jobs.store.connect()
    assert jobs.store.kv_get(c, "heartbeat", 0) > time.time() - 5
    jobs.store.kv_set(c, "force:conditions:zzz", time.time())
    jobs.dispatch()
    assert ("conditions", "zzz", True) in queued and ("conditions", "a", True) in queued  # forced + first fetch urgent


def test_overdue_tasks_trigger_exit(jobs, monkeypatch):
    monkeypatch.setattr(jobs.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    monkeypatch.setattr(jobs.lib, "slack_alert", lambda *a, **k: True)
    for i in range(jobs.MAX_STUCK):
        jobs.RUNNING[f"hazards:{i}"] = {"start": time.time() - 9999, "deadline": 540, "reported": False}
    try:
        with pytest.raises(SystemExit):
            jobs.heartbeat()
    finally:
        jobs.RUNNING.clear()

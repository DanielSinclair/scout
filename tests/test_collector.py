"""The collector must keep going when a job hangs or crashes, honour watch expiry/stickiness, and prune safely."""
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")


@pytest.fixture
def col(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("RW_DATA", d)
    for m in ("store", "collector", "catalog", "classify"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service"), os.path.join(ROOT, "tools")]
    import collector
    collector.CFG["LOOP_S"] = 0.2
    yield collector


def test_hung_job_does_not_block_heartbeat_or_other_jobs(col):
    calls = {"fast": 0}

    def hang(c):
        time.sleep(30)

    def fast(c):
        calls["fast"] += 1
        return {"ok": calls["fast"]}

    col.JOBS[:] = [("hang", hang, 0, 0.5), ("fast", fast, 0, 5)]
    t = time.time()
    col.loop(max_ticks=8)
    assert time.time() - t < 6, "loop must not wait for the hung job"
    c = col.store.connect()
    assert calls["fast"] >= 3, "fast job kept running while the other hung"
    assert col.store.kv_get(c, "heartbeat", 0) > t
    errs = [r["msg"] for r in c.execute("SELECT msg FROM events WHERE source='hang' AND level='error'")]
    assert any("timed out" in e for e in errs)


def test_too_many_hung_threads_exit_for_restart(col):
    col.JOBS[:] = [("hang", lambda c: time.sleep(30), 0, 0.1)]
    col.MAX_ABANDONED = 2
    with pytest.raises(SystemExit):
        col.loop(max_ticks=50)


def test_crashing_job_is_logged_not_fatal(col):
    col.JOBS[:] = [("boom", lambda c: 1 / 0, 0, 5), ("fine", lambda c: {"ok": True}, 0, 5)]
    col.loop(once=True)
    c = col.store.connect()
    assert c.execute("SELECT COUNT(*) n FROM events WHERE source='boom' AND msg LIKE '%ZeroDivision%'").fetchone()["n"] == 1
    assert col.store.kv_get(c, "job:fine")["result"] == {"ok": True}


def test_expired_watches_removed_sticky_kept(col):
    c = col.store.connect()
    now = time.time()
    rows = [("camera", "A", 0, now - 10), ("camera", "B", 1, None), ("camera", "C", 0, now + 3600)]
    for kind, tgt, sticky, exp in rows:
        c.execute("INSERT INTO watches (kind,target,sticky,expires_at,interval_min,created) VALUES (?,?,?,?,10,?)", (kind, tgt, sticky, exp, now))
    c.commit()
    assert sorted(w["target"] for w in col.active_watches(c)) == ["B", "C"]


def test_camera_budget_prefers_sticky_and_most_overdue(col):
    col.CFG["MAX_CAMS_PER_TICK"] = 2
    cams = {f"c{i}": {"id": f"c{i}", "interval_min": 10, "sticky": int(i == 3)} for i in range(5)}
    c = col.store.connect()
    c.execute("INSERT INTO frames (cam_id, ts, usable) VALUES ('c0', ?, 1)", (time.time() - 60,))  # c0 recently polled
    c.commit()
    due = [x["id"] for x in col.due_cameras(c, cams)]
    assert len(due) == 2 and due[0] == "c3" and "c0" not in due


def test_prune_never_deletes_data_and_alerts_on_disk(col, monkeypatch):
    c = col.store.connect()
    os.makedirs(os.path.join(col.store.FRAMES, "d"), exist_ok=True)
    for name, age_h in (("old.jpg", 24 * 400), ("new.jpg", 1)):
        open(os.path.join(col.store.FRAMES, "d", name), "wb").write(b"x")
        c.execute("INSERT INTO frames (cam_id, ts, usable, path) VALUES ('x', ?, 1, ?)", (time.time() - age_h * 3600, f"d/{name}"))
    c.execute("INSERT INTO cond_events (ts, kind, severity, msg) VALUES (?, 'rain', 1, 'ancient')", (time.time() - 400 * 86400,))
    c.commit()
    monkeypatch.setattr(col, "disk_pct", lambda: (50.0, 4.0))
    col.job_prune(c)
    assert os.path.exists(os.path.join(col.store.FRAMES, "d", "old.jpg")) and os.path.exists(os.path.join(col.store.FRAMES, "d", "new.jpg"))
    assert c.execute("SELECT COUNT(*) n FROM frames WHERE path IS NOT NULL").fetchone()["n"] == 2
    assert c.execute("SELECT COUNT(*) n FROM cond_events WHERE msg='ancient'").fetchone()["n"] == 1
    monkeypatch.setattr(col, "disk_pct", lambda: (82.0, 1.5))
    col.job_prune(c)
    col.job_prune(c)  # same level: no repeat
    al = c.execute("SELECT severity, msg FROM cond_events WHERE kind='service'").fetchall()
    assert len(al) == 1 and al[0]["severity"] == 2 and "82%" in al[0]["msg"] and "resize" in al[0]["msg"]


def test_machine_health_tolerates_all_kv_shapes(col, monkeypatch):
    monkeypatch.setenv("RW_TOKEN", "t")
    sys.modules.pop("server", None)
    import server
    c = col.store.connect()
    col.store.kv_set(c, "job:weather:idle", time.time())       # float marker
    col.store.kv_set(c, "job:cameras", {"ts": time.time(), "result": {"polled": 1}})
    col.job_machine(c)
    h = server._health(c)
    assert "cameras" in h["jobs"] and "weather:idle" not in h["jobs"] and h["status"]


def test_http_cache_and_cooldown(monkeypatch, tmp_path):
    import io
    import urllib.error
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import lib
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    calls = []

    def fake(req, timeout=0):
        calls.append(req.full_url)
        if "busy" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", {"Retry-After": "120"}, io.BytesIO(b""))
        return io.BytesIO(b'{"ok": 1}')
    monkeypatch.setattr(lib.urllib.request, "urlopen", fake)
    u = "https://cwwp2.dot.ca.gov/data/d3/cc/ccStatusD03.json"
    assert lib.get(u) == {"ok": 1} and lib.get(u) == {"ok": 1}
    assert len(calls) == 1  # second call served from the 180 s cache
    lib.get("https://cwwp2.dot.ca.gov/data/d3/cctv/image/x.jpg", raw=True)
    lib.get("https://cwwp2.dot.ca.gov/data/d3/cctv/image/x.jpg", raw=True)
    assert len(calls) == 3  # live camera images are never cached
    with pytest.raises(Exception):
        lib.get("https://busy.example/a")
    n = len(calls)
    with pytest.raises(RuntimeError):
        lib.get("https://busy.example/b")  # whole host cooling down: no request sent
    assert len(calls) == n


def test_failed_feed_negative_cached(monkeypatch, tmp_path):
    import io
    import urllib.error
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import lib
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    monkeypatch.setattr(lib.time, "sleep", lambda s: None)
    calls = []

    def fake(req, timeout=0):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 500, "err", {}, io.BytesIO(b""))
    monkeypatch.setattr(lib.urllib.request, "urlopen", fake)
    u = "https://cwwp2.dot.ca.gov/data/d4/cc/ccStatusD04.json"
    for _ in range(3):
        with pytest.raises(Exception):
            lib.get(u, retries=2)
    assert len(calls) == 3  # one call's retries, then served from the negative cache


def test_classifier_hourly_cap_and_failure_isolated(monkeypatch):
    sys.path.insert(0, os.path.join(ROOT, "service"))
    import classify
    monkeypatch.setenv("RW_CLASSIFIER", "workers-ai")
    monkeypatch.setenv("RW_CLASSIFIER_MAX_PER_H", "2")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "x")
    monkeypatch.setenv("RW_WORKERS_AI_TOKEN", "y")
    classify._calls.clear()
    monkeypatch.setattr(classify, "_post", lambda *a: {"result": {"response": '{"surface":"snow_covered","confidence":0.9,"reason":"r"}'}})
    assert classify.classify(b"img", {})[0] == "snow_covered"
    monkeypatch.setattr(classify, "_post", lambda *a: (_ for _ in ()).throw(TimeoutError("down")))
    assert classify.classify(b"img", {})[0] == "unknown"  # outage -> unknown, never raises
    assert classify.classify(b"img", {}) is None          # over the hourly cap -> not classified


def test_hour_counts_survive_restart(col):
    h = [{"ts": 0, "stats": {"a net": 100}}, {"ts": 1, "stats": {"a net": 130}},
         {"ts": 2, "stats": {"a net": 4}},  # restart
         {"ts": 3, "stats": {"a net": 24, "b net": 2}}]
    assert col.hour_counts(h) == {"a net": 54, "b net": 2}
    assert all(v >= 0 for v in col.hour_counts(h).values())


def test_open_meteo_alert_on_exhaustion(col, monkeypatch, tmp_path):
    lib = col.lib
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    monkeypatch.setattr(lib, "OM_DAILY_BUDGET", 100)
    monkeypatch.setenv("RW_OM_ROLE", "interactive")  # importing collector marks the process as background
    c = col.store.connect()
    assert col.om_alert(c) == "ok"
    lib.om_budget(96)
    assert col.om_alert(c) == "exhausted"
    assert col.om_alert(c) == "exhausted"  # no repeat
    n = c.execute("SELECT COUNT(*) n FROM cond_events WHERE kind='service' AND msg LIKE '%Open-Meteo%'").fetchone()["n"]
    assert n == 1

import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_flush_waits_for_inflight_batch(monkeypatch):
    monkeypatch.setenv("RW_POSTHOG_KEY", "phc_test")
    sys.modules.pop("telemetry", None)
    sys.path.insert(0, os.path.join(ROOT, "service"))
    import telemetry
    sent = []
    monkeypatch.setattr(telemetry, "_send", lambda b: sent.extend(b))
    telemetry.capture("a", {"x": 1})
    telemetry.capture("b")
    assert telemetry.flush(10) is True
    assert [e["event"] for e in sent] == ["a", "b"] and telemetry.STATS["sent"] == 2
    assert sent[0]["properties"]["service"] == "scout" and sent[0]["distinct_id"] == telemetry.DISTINCT


def test_disabled_without_key(monkeypatch):
    monkeypatch.delenv("RW_POSTHOG_KEY", raising=False)
    sys.modules.pop("telemetry", None)
    import telemetry
    telemetry.capture("x")
    assert not telemetry.enabled() and telemetry.flush(0.1)


def _fresh(monkeypatch, key=None, salt="test-salt"):
    if key:
        monkeypatch.setenv("RW_POSTHOG_KEY", key)
    else:
        monkeypatch.delenv("RW_POSTHOG_KEY", raising=False)
    monkeypatch.setenv("RW_TELEMETRY_SALT", salt)
    monkeypatch.delenv("RW_POSTHOG_ID", raising=False)
    sys.modules.pop("telemetry", None)
    if os.path.join(ROOT, "service") not in sys.path:
        sys.path.insert(0, os.path.join(ROOT, "service"))
    import telemetry
    return telemetry


UA = {"User-Agent": "Grok/1.0"}
NOON = 1798286400  # 2026-12-26 12:00 UTC


def test_default_distinct_id(monkeypatch):
    assert _fresh(monkeypatch).DISTINCT == "scout-collector"


def test_anon_id_stable_within_a_day(monkeypatch):
    t = _fresh(monkeypatch)
    h = {**UA, "CF-Connecting-IP": "203.0.113.7"}
    a = t.anon_id(h, now=NOON)
    assert len(a) == 16 and int(a, 16) >= 0
    assert t.anon_id(h, now=NOON + 3600 * 11) == a  # 23:00 same UTC day
    assert t.anon_id({k.lower(): v for k, v in h.items()}, now=NOON) == a  # header case does not matter
    assert t.anon_id(h, now=NOON + 86400) != a  # rotates daily


def test_anon_id_differs_across_ips_and_prefers_cf(monkeypatch):
    t = _fresh(monkeypatch)
    a = t.anon_id({**UA, "CF-Connecting-IP": "203.0.113.7"}, now=NOON)
    b = t.anon_id({**UA, "CF-Connecting-IP": "203.0.113.8"}, now=NOON)
    assert a != b
    # CF-Connecting-IP wins over X-Forwarded-For and peer; XFF first hop wins over peer
    assert t.anon_id({**UA, "CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "1.1.1.1"}, peer="9.9.9.9", now=NOON) == a
    assert t.anon_id({**UA, "X-Forwarded-For": "203.0.113.7, 10.0.0.1"}, peer="9.9.9.9", now=NOON) == a
    assert t.anon_id(UA, peer="203.0.113.7", now=NOON) == a
    assert t.anon_id({"User-Agent": "Claude"}, peer="203.0.113.7", now=NOON) != a


def test_anon_id_accepts_request_like_and_salt_matters(monkeypatch):
    t = _fresh(monkeypatch)

    class Req:
        headers = UA
        client = type("C", (), {"host": "203.0.113.7"})()

    a = t.anon_id(Req(), now=NOON)
    assert a == t.anon_id(UA, peer="203.0.113.7", now=NOON)
    assert _fresh(monkeypatch, salt="other").anon_id(UA, peer="203.0.113.7", now=NOON) != a


def test_anon_id_has_no_raw_ip_or_ua(monkeypatch):
    t = _fresh(monkeypatch)
    a = t.anon_id({"User-Agent": "abc", "X-Forwarded-For": "1.2.3.4"}, now=NOON)
    assert "1.2.3.4" not in a and "1234" not in a and "abc" not in a


def test_capture_is_noop_without_key(monkeypatch):
    t = _fresh(monkeypatch)
    t.capture("x", {"a": 1})
    t.accumulate("y", {"n": 1}, 0)
    assert t._q.qsize() == 0 and t._pending == 0 and not t._started


def test_throttle_sample_accumulate(monkeypatch):
    t = _fresh(monkeypatch, key="phc_test")
    sent = []
    monkeypatch.setattr(t, "capture", lambda e, p=None, distinct_id=None: sent.append((e, p)))
    assert t.throttle("hb", 300, now=0) and not t.throttle("hb", 300, now=299) and t.throttle("hb", 300, now=300)
    assert [t.sample("j", 3) for _ in range(6)] == [True, False, False, True, False, False]
    assert t.accumulate("cams", {"polled": 2, "watched": 10}, 300, gauges=("watched",), now=0) is None
    out = t.accumulate("cams", {"polled": 3, "watched": 12}, 300, gauges=("watched",), now=300)
    assert out["polled"] == 5 and out["watched"] == 12 and out["samples"] == 2 and sent == [("cams", out)]

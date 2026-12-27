"""tools/lib.py: a host that keeps answering 403 is backed off whole (hours, doubling to a day), 4xx answers on cached
feeds are negative-cached, and every failed attempt lands in .cache/failures for ops/request_backlog.py."""
import io
import json
import os
import sys
import urllib.error

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "tools")]


@pytest.fixture
def lib(monkeypatch, tmp_path):
    import lib as L
    monkeypatch.setattr(L, "CACHE", str(tmp_path))
    for state in (L._led_buf, L._host_cool, L._url_fail, L._denied):
        state.clear()
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    monkeypatch.setattr(L, "slack_alert", lambda *a, **k: True)
    return L


def _urlopen(codes, calls):
    def fake(req, timeout=0):
        url = req.full_url
        calls.append(url)
        code = codes(url)
        if code != 200:
            raise urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(b""))
        return io.BytesIO(b'{"ok": 1}')
    return fake


def test_403_streak_backs_off_whole_host(lib, monkeypatch):
    calls = []
    monkeypatch.setattr(lib.urllib.request, "urlopen", _urlopen(lambda u: 403, calls))
    for i in range(lib.DENY_BLOCK_N):
        with pytest.raises(urllib.error.HTTPError):
            lib.get(f"https://deny.example/x{i}?key=s3cret", ttl=0)
    assert len(calls) == lib.DENY_BLOCK_N  # no retries on a 403
    with pytest.raises(RuntimeError, match="back off"):
        lib.get("https://deny.example/other", ttl=0)  # whole host refused locally
    assert len(calls) == lib.DENY_BLOCK_N
    st = lib._host_file("deny.example")
    assert st["cool"] - lib.time.time() == pytest.approx(lib.DENY_BASE_S, abs=5)
    rows = [json.loads(x) for x in open(os.path.join(lib.CACHE, "failures", lib._day() + ".jsonl"))]
    assert rows[0]["kind"] == "403" and "s3cret" not in rows[0]["url"] and "REDACTED" in rows[0]["url"]


def test_success_resets_streak(lib, monkeypatch):
    calls = []
    monkeypatch.setattr(lib.urllib.request, "urlopen", _urlopen(lambda u: 200 if u.endswith("ok") else 403, calls))
    for u in ("bad1", "bad2", "ok", "bad3", "bad4"):
        try:
            lib.get(f"https://flaky.example/{u}", ttl=0)
        except urllib.error.HTTPError:
            pass
    assert lib._host_file("flaky.example").get("deny_n") == 2 and not lib._host_file("flaky.example").get("cool")


def test_404_on_cached_feed_is_negative_cached(lib, monkeypatch):
    calls = []
    monkeypatch.setattr(lib.urllib.request, "urlopen", _urlopen(lambda u: 404, calls))
    u = "https://gone.example/feed.json"
    with pytest.raises(urllib.error.HTTPError):
        lib.get(u, ttl=300)
    with pytest.raises(urllib.error.HTTPError):
        lib.get(u, ttl=300)  # answered from the negative cache
    assert len(calls) == 1

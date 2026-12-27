"""PostHog telemetry (optional). OFF unless RW_POSTHOG_KEY is set.

Sends operational events only, so you can see in PostHog whether the service works:
- collector heartbeat and job results (duration, ok/error)
- camera polling (counts, usable ratio)
- classifier calls
- chain-control alerts
- MCP tool calls (tool, client, duration, ok)
- machine health (disk, memory, lag)

Never sends tokens, image bytes, URLs with secrets or tool arguments.
Batched, non-blocking and bounded: a PostHog outage can never slow or break the service.

RW_POSTHOG_KEY  = project API key (phc_...)
RW_POSTHOG_HOST = https://us.i.posthog.com (default) | https://eu.i.posthog.com | self-hosted URL
RW_POSTHOG_ID   = distinct id for ops events (default "scout-collector")
RW_TELEMETRY_SALT = salt for anon_id() (default: random per process start, so ids also rotate on restart)

Public users are never identified: anon_id() gives a salted, daily-rotating hash; raw IPs and user agents are never
stored or sent. High-frequency ops events can be thinned with throttle() / sample() / accumulate().
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import secrets
import threading
import time
import urllib.request

KEY = os.environ.get("RW_POSTHOG_KEY", "")
HOST = os.environ.get("RW_POSTHOG_HOST", "https://us.i.posthog.com").rstrip("/")
DISTINCT = os.environ.get("RW_POSTHOG_ID", "scout-collector")
SERVICE = "scout"
_SALT = os.environ.get("RW_TELEMETRY_SALT") or secrets.token_hex(16)
_q: queue.Queue = queue.Queue(maxsize=5000)
_started = False
_lock = threading.Lock()
STATS = {"sent": 0, "dropped": 0, "errors": 0, "last_error": ""}
_pending = 0  # events captured but not yet sent (queued or in the current batch)


def enabled() -> bool:
    return bool(KEY)


def capture(event: str, props: dict | None = None, distinct_id: str | None = None):
    """Queue an event. Never raises, never blocks."""
    if not KEY:
        return
    global _pending
    _ensure_thread()
    try:
        with _lock:
            _pending += 1
        _q.put_nowait({"event": event, "distinct_id": distinct_id or DISTINCT,
                       "properties": {"service": SERVICE, "$process_person_profile": False, **(props or {})},
                       "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    except queue.Full:
        with _lock:
            _pending -= 1
        STATS["dropped"] += 1


def _client_ip(headers, peer: str | None) -> str:
    ip = headers.get("cf-connecting-ip") or ""
    if not ip:
        ip = (headers.get("x-forwarded-for") or "").split(",")[0]
    return ip.strip() or (peer or "")


def anon_id(src, peer: str | None = None, now: float | None = None) -> str:
    """Anonymous, daily-rotating id for a public client: sha256(salt | ip | user-agent | UTC date), 16 hex chars.

    src is a Starlette Request (headers + client.host) or a plain dict of headers (any key case) with optional peer.
    IP preference: CF-Connecting-IP, then the first X-Forwarded-For hop, then the peer address. The raw IP and UA
    are only hashed, never stored or returned."""
    raw = getattr(src, "headers", src) or {}
    headers = {str(k).lower(): str(v) for k, v in dict(raw).items()}
    if peer is None:
        client = getattr(src, "client", None)
        peer = getattr(client, "host", None) if client else None
    day = time.strftime("%Y-%m-%d", time.gmtime(now if now is not None else time.time()))
    msg = "\x1f".join((_SALT, _client_ip(headers, peer), headers.get("user-agent", ""), day))
    return hashlib.sha256(msg.encode("utf-8", "replace")).hexdigest()[:16]


# --- thinning helpers for high-frequency ops events (all thread-safe, all in-memory and bounded) ---
_last_sent: dict[str, float] = {}
_counts: dict[str, int] = {}
_aggs: dict[str, dict] = {}


def throttle(key: str, min_interval_s: float, now: float | None = None) -> bool:
    """True at most once per min_interval_s for this key (the first call is always True)."""
    now = time.time() if now is None else now
    with _lock:
        if now - _last_sent.get(key, float("-inf")) < min_interval_s:
            return False
        if len(_last_sent) > 1000:
            _last_sent.clear()
        _last_sent[key] = now
        return True


def sample(key: str, every_n: int) -> bool:
    """True for the 1st, (n+1)th, (2n+1)th ... call for this key."""
    with _lock:
        n = _counts.get(key, 0)
        _counts[key] = n + 1 if len(_counts) < 1000 else 1
        return n % max(1, every_n) == 0


def accumulate(event: str, props: dict, interval_s: float, gauges: tuple = (), now: float | None = None):
    """Aggregate an event over interval_s and send one event per window: numeric props are summed (except keys in
    gauges, which keep the latest value), plus "samples" = number of calls in the window. The first call of a window
    only starts it; the event goes out on the first call after the window ends (or at exit via flush_aggregates)."""
    now = time.time() if now is None else now
    out = None
    with _lock:
        a = _aggs.get(event)
        if a is None:
            a = _aggs[event] = {"t0": now, "n": 0, "props": {}}
        a["n"] += 1
        for k, v in props.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in gauges:
                a["props"][k] = a["props"].get(k, 0) + v
            else:
                a["props"][k] = v
        if now - a["t0"] >= interval_s:
            out = {**a["props"], "samples": a["n"], "window_s": round(now - a["t0"])}
            del _aggs[event]
    if out is not None:
        capture(event, out)
    return out


def flush_aggregates():
    """Send any partial aggregation windows now (called at exit)."""
    with _lock:
        pending = [(e, {**a["props"], "samples": a["n"], "window_s": round(time.time() - a["t0"])}) for e, a in _aggs.items()]
        _aggs.clear()
    for e, p in pending:
        capture(e, p)


def _ensure_thread():
    global _started
    with _lock:
        if not _started:
            threading.Thread(target=_loop, daemon=True, name="posthog").start()
            _started = True


def _send(batch):
    body = json.dumps({"api_key": KEY, "batch": batch}).encode()
    req = urllib.request.Request(f"{HOST}/batch/", data=body, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def _loop():
    global _pending
    while True:
        batch = [_q.get()]
        t_end = time.time() + 5
        while len(batch) < 200 and time.time() < t_end:
            try:
                batch.append(_q.get(timeout=max(0.05, t_end - time.time())))
            except queue.Empty:
                break
        try:
            _send(batch)
            STATS["sent"] += len(batch)
        except Exception as e:  # noqa: BLE001
            STATS["errors"] += 1
            STATS["last_error"] = str(e)[:200]
        finally:
            with _lock:
                _pending -= len(batch)


def flush(timeout=10):
    """Wait until every captured event has been sent (or failed), up to timeout seconds."""
    t = time.time() + timeout
    while _pending > 0 and time.time() < t:
        time.sleep(0.05)
    return _pending == 0


def _at_exit():
    flush_aggregates()
    flush(5)


atexit.register(_at_exit)

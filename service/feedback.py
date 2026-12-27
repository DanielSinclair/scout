"""User / model feedback for Scout: issue reports, route requests and data-coverage requests.

Used by the public MCP tools report_issue / request_route / request_data (service/server.py, source "mcp") and by the
Cloudflare Worker through POST /internal/feedback (source "worker"). Everything lands in the `feedback` table of
route_watch.db. Privacy: callers are identified only by the daily-rotating salted anon id (never a raw IP or user
agent); the optional `contact` field is stored for follow-up but never sent to Slack, telemetry or the ops summary.

Abuse limits: per anon id at most PER_ANON_PER_HOUR submissions an hour, all callers together GLOBAL_PER_HOUR; control
characters are stripped and every field is truncated. Slack (RW_SLACK_WEBHOOK) gets at most one digest message per
SLACK_DIGEST_S across processes (kv 'feedback:slack_last'); items that arrive inside the window wait for the next one.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
import unicodedata
import urllib.request

KINDS = ("broken", "wrong_data", "missing_data", "suggestion", "other")
STATUSES = ("open", "investigating", "resolved", "wont_fix")
TOOLS = ("report_issue", "request_route", "request_data")
SOURCES = ("mcp", "worker")
PER_ANON_PER_HOUR = int(os.environ.get("RW_FEEDBACK_PER_ANON_HOUR", "10"))
GLOBAL_PER_HOUR = int(os.environ.get("RW_FEEDBACK_GLOBAL_HOUR", "200"))
SLACK_DIGEST_S = 300
DUP_WINDOW_S = 600
MAX = {"message": 1000, "route": 40, "pass_name": 60, "location": 200, "camera_id": 80, "contact": 200,
       "origin": 120, "destination": 120, "name": 80, "why": 500, "region_or_state": 80, "what": 500, "note": 1000}

SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (          -- issue reports / route + data requests from users and models (MCP, Worker)
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, tool TEXT, message TEXT, route TEXT, pass_name TEXT,
  location TEXT, camera_id TEXT, anon_id TEXT, source TEXT, status TEXT DEFAULT 'open', note TEXT,
  details TEXT, contact TEXT, updated_ts REAL, slack_sent INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS feedback_ts ON feedback(ts);
CREATE INDEX IF NOT EXISTS feedback_anon_ts ON feedback(anon_id, ts);
CREATE INDEX IF NOT EXISTS feedback_status ON feedback(status, ts);
"""


class FeedbackError(ValueError):
    """A submission was rejected. .status is the HTTP status to answer with (400 invalid, 429 rate limited)."""

    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def ensure(c) -> None:
    c.executescript(SCHEMA)


_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean(v, n: int, multiline: bool = False) -> str:
    """Printable text only: control / format characters (incl. zero-width and bidi overrides) removed, whitespace
    collapsed (newlines kept when multiline), truncated to n characters."""
    s = "" if v is None else str(v)
    s = "".join(ch for ch in s if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co"))
    s = _CTRL.sub(" ", s)
    if multiline:
        s = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in s.splitlines())
        s = re.sub(r"\n{3,}", "\n\n", s).strip()
    else:
        s = re.sub(r"\s+", " ", s).strip()
    return s[:n]


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split())


def _place(s: str) -> str:
    """'Salt Lake City, UT' -> 'salt lake city' (the part before the first comma, normalized)."""
    return _norm(str(s).split(",")[0])


def match_routes(origin: str, destination: str, name: str = "", routes: dict | None = None) -> list[str]:
    """Configured route keys that already cover origin -> destination (either direction), best first. A `name` equal
    to a route key matches that route outright."""
    if routes is None:
        import lib  # noqa: PLC0415
        routes = lib.load_routes()
    out: list[str] = []
    nk = _norm(name).replace(" ", "")
    if nk and nk in routes:
        out.append(nk)
    o, d = _place(origin), _place(destination)
    if len(o) < 3 or len(d) < 3:
        return out
    for k, r in routes.items():
        if k in out:
            continue
        a = _norm((r.get("start") or {}).get("label", ""))
        b = _norm((r.get("end") or {}).get("label", ""))
        if (o in a and d in b) or (o in b and d in a):
            out.append(k)
    if not out:  # looser: both places named anywhere in the route's name / endpoint labels
        for k, r in routes.items():
            blob = " ".join([_norm(r.get("name", "")), _norm((r.get("start") or {}).get("label", "")),
                             _norm((r.get("end") or {}).get("label", ""))])
            if o in blob and d in blob:
                out.append(k)
    return out


def _check_limits(c, anon: str, now: float) -> None:
    if anon != "admin":
        n = c.execute("SELECT count(*) FROM feedback WHERE anon_id=? AND ts>?", (anon, now - 3600)).fetchone()[0]
        if n >= PER_ANON_PER_HOUR:
            raise FeedbackError("You've sent a lot of reports this hour. Thanks! Please try again later.", 429)
    n = c.execute("SELECT count(*) FROM feedback WHERE ts>?", (now - 3600,)).fetchone()[0]
    if n >= GLOBAL_PER_HOUR:
        raise FeedbackError("Scout is getting a lot of reports right now. Please try again in an hour.", 429)


def validate(tool: str, args: dict) -> dict:
    """Clean + validate one submission. Returns the row fields (message, kind, route, ..., details) or raises."""
    if tool not in TOOLS:
        raise FeedbackError(f"tool must be one of {', '.join(TOOLS)}")
    a = {k: clean(args.get(k), n, multiline=k in ("message", "why", "what")) for k, n in MAX.items() if k != "note"}
    row = {"kind": None, "message": "", "route": a["route"] or None, "pass_name": a["pass_name"] or None,
           "location": a["location"] or None, "camera_id": a["camera_id"] or None, "contact": a["contact"] or None,
           "details": {}}
    if tool == "report_issue":
        kind = str(args.get("kind") or "").strip().lower()
        if kind not in KINDS:
            raise FeedbackError(f"kind must be one of {', '.join(KINDS)}")
        if len(a["message"]) < 5:
            raise FeedbackError("Please describe the problem in a few words (message).")
        row.update(kind=kind, message=a["message"])
    elif tool == "request_route":
        if len(a["origin"]) < 2 or len(a["destination"]) < 2:
            raise FeedbackError("Please give both a starting place (origin) and a destination.")
        if _norm(a["origin"]) == _norm(a["destination"]):
            raise FeedbackError("Origin and destination are the same place.")
        row.update(kind="missing_data", message=f"{a['origin']} -> {a['destination']}" + (f": {a['why']}" if a["why"] else ""),
                   location=f"{a['origin']} to {a['destination']}"[:MAX["location"]],
                   details={k: a[k] for k in ("origin", "destination", "name", "why") if a[k]})
    else:  # request_data
        if len(a["region_or_state"]) < 2:
            raise FeedbackError("Please say which state or region (region_or_state).")
        if len(a["what"]) < 5:
            raise FeedbackError("Please say what data is missing (what), e.g. 'cameras on US-395'.")
        row.update(kind="missing_data", message=f"{a['region_or_state']}: {a['what']}" + (f" ({a['why']})" if a["why"] else ""),
                   location=row["location"] or a["region_or_state"],
                   details={k: a[k] for k in ("region_or_state", "what", "why") if a[k]})
    row["message"] = row["message"][:MAX["message"]]
    return row


def submit(c, tool: str, args: dict, anon: str, source: str = "mcp", now: float | None = None,
           touch=None, notify: bool = True) -> dict:
    """Store one submission. Returns {"id", "text" (short, speakable), "duplicate", "matched_routes"}.
    touch(kind, key) is called for a matched route (demand warm-up). Raises FeedbackError."""
    now = time.time() if now is None else now
    ensure(c)
    anon = clean(anon, 40) or "anon"
    source = source if source in SOURCES else "mcp"
    row = validate(tool, args)
    matched: list[str] = []
    status, note = "open", None
    if tool == "request_route":
        matched = match_routes(row["details"].get("origin", ""), row["details"].get("destination", ""), row["details"].get("name", ""))
        if matched:
            row["route"] = matched[0]
            status, note = "resolved", f"matches configured route(s): {', '.join(matched[:5])}"
    c.execute("BEGIN IMMEDIATE")
    try:
        dup = c.execute("SELECT id FROM feedback WHERE anon_id=? AND tool=? AND message=? AND ts>?",
                        (anon, tool, row["message"], now - DUP_WINDOW_S)).fetchone()
        if dup:
            c.execute("ROLLBACK")
            return {"id": dup[0], "duplicate": True, "matched_routes": matched,
                    "text": f"I already have that report, reference number {dup[0]}. Thanks!"}
        _check_limits(c, anon, now)
        cur = c.execute("INSERT INTO feedback (ts, kind, tool, message, route, pass_name, location, camera_id, anon_id, source, "
                        "status, note, details, contact, updated_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (now, row["kind"], tool, row["message"], row["route"], row["pass_name"], row["location"], row["camera_id"],
                         anon, source, status, note, json.dumps(row["details"]) if row["details"] else None, row["contact"], now))
        c.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(Exception):
            c.execute("ROLLBACK")
        raise
    fid = cur.lastrowid
    try:
        import analytics  # noqa: PLC0415  (one source of truth for feedback_submitted: the Worker forwards here)
        analytics.track("feedback_submitted", {"tool": tool, "kind": row["kind"], "via": source, "has_route": bool(row["route"]),
                                               "has_location": bool(row["location"]), "matched": bool(matched)},
                        distinct_id=anon)
    except Exception:  # noqa: BLE001
        pass
    if matched and touch:
        for k in matched[:3]:
            with contextlib.suppress(Exception):
                touch("route", k)
    if notify:
        with contextlib.suppress(Exception):
            notify_slack(c, now)
    if tool == "report_issue":
        text = f"Thanks, I've logged that for the Scout team. Reference number {fid}."
    elif matched:
        import lib  # noqa: PLC0415
        label = lib.load_routes().get(matched[0], {}).get("name", matched[0])
        text = (f"Scout already covers that drive: {label} (route {matched[0]}). I've asked Scout to refresh it now; "
                f"ask for route_status {matched[0]}. Reference number {fid}.")
    elif tool == "request_route":
        text = f"Thanks, I've asked the Scout team to add that route. Reference number {fid}. It isn't added automatically."
    else:
        text = f"Thanks, I've passed that data request to the Scout team. Reference number {fid}."
    return {"id": fid, "duplicate": False, "matched_routes": matched, "text": text}


# ------------------------------------------------------------------ Slack digest

_timer = {"t": None, "lock": threading.Lock()}


def slack_escape(s: str) -> str:
    """Slack mrkdwn: &, <, > must be escaped (this also neutralizes <!channel>, <@U..> and link markup)."""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _post(url: str, text: str) -> None:
    try:
        body = json.dumps({"text": text[:3500]}).encode()
        urllib.request.urlopen(urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=5).read()
    except Exception:  # noqa: BLE001
        pass


def digest_text(rows) -> str:
    lines = [f"[Scout] {len(rows)} new feedback item{'s' if len(rows) != 1 else ''}:"]
    for r in rows[:15]:
        where = " ".join(f"{lbl}={slack_escape(clean(r[k], 60))}" for k, lbl in (("route", "route"), ("pass_name", "pass"),
                                                                                    ("camera_id", "cam")) if r[k])
        lines.append(f"• #{r['id']} {r['tool']}/{r['kind'] or '-'} ({r['source']}){' ' + where if where else ''}: "
                     f"{slack_escape(clean(r['message'], 200))}")
    if len(rows) > 15:
        lines.append(f"…and {len(rows) - 15} more (list_feedback)")
    return "\n".join(lines)


def notify_slack(c, now: float | None = None, send=None, schedule: bool = True) -> bool:
    """Send one digest of unsent feedback if none went out in the last SLACK_DIGEST_S (shared across processes via kv).
    Otherwise schedule a flush for when the window ends. Returns True when a digest was sent."""
    url = os.environ.get("RW_SLACK_WEBHOOK")
    if not url:
        return False
    now = time.time() if now is None else now
    ensure(c)
    c.execute("BEGIN IMMEDIATE")
    try:
        r = c.execute("SELECT v FROM kv WHERE k='feedback:slack_last'").fetchone()
        last = float(json.loads(r[0])) if r else 0.0
        if now - last < SLACK_DIGEST_S:
            c.execute("ROLLBACK")
            if schedule:
                _schedule(SLACK_DIGEST_S - (now - last) + 1)
            return False
        rows = c.execute("SELECT id, tool, kind, source, route, pass_name, camera_id, message FROM feedback "
                         "WHERE slack_sent=0 ORDER BY id LIMIT 100").fetchall()
        if not rows:
            c.execute("ROLLBACK")
            return False
        c.execute(f"UPDATE feedback SET slack_sent=1 WHERE id IN ({','.join('?' * len(rows))})", [r[0] for r in rows])
        c.execute("INSERT INTO kv VALUES ('feedback:slack_last', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (json.dumps(now),))
        c.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(Exception):
            c.execute("ROLLBACK")
        raise
    rows = [dict(zip(("id", "tool", "kind", "source", "route", "pass_name", "camera_id", "message"), tuple(r))) for r in rows]
    text = digest_text(rows)
    if send is not None:
        send(url, text)
    else:
        threading.Thread(target=_post, args=(url, text), daemon=True, name="feedback-slack").start()
    return True


def _schedule(delay: float) -> None:
    with _timer["lock"]:
        if _timer["t"] is not None and _timer["t"].is_alive():
            return
        t = threading.Timer(max(1.0, delay), _flush_from_timer)
        t.daemon = True
        _timer["t"] = t
        t.start()


def _flush_from_timer() -> None:
    try:
        import store  # noqa: PLC0415
        with contextlib.closing(store.connect()) as c:
            notify_slack(c, schedule=True)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ admin

def list_items(c, status: str = "open", kind: str = "", limit: int = 50, include_private: bool = True) -> dict:
    """{"counts": {status: n}, "kinds_open": {kind: n}, "items": [...]} newest first. include_private=False drops
    contact and anon_id (for the ops summary)."""
    ensure(c)
    limit = max(1, min(int(limit or 50), 500))
    where, params = [], []
    if status and status != "all":
        if status not in STATUSES:
            raise FeedbackError(f"status must be one of {', '.join(STATUSES)} or all")
        where.append("status=?")
        params.append(status)
    if kind:
        if kind not in KINDS:
            raise FeedbackError(f"kind must be one of {', '.join(KINDS)}")
        where.append("kind=?")
        params.append(kind)
    sql = "SELECT * FROM feedback" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    items = []
    for r in c.execute(sql, [*params, limit]).fetchall():
        d = {k: r[k] for k in r.keys() if k != "slack_sent"}
        d["details"] = json.loads(d["details"]) if d.get("details") else None
        d["when"] = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(d["ts"]))
        if not include_private:
            d.pop("contact", None)
            d.pop("anon_id", None)
        items.append(d)
    counts = {s: 0 for s in STATUSES}
    counts.update({r[0]: r[1] for r in c.execute("SELECT status, count(*) FROM feedback GROUP BY status")})
    kinds = {r[0]: r[1] for r in c.execute("SELECT coalesce(kind,'-'), count(*) FROM feedback WHERE status='open' GROUP BY kind")}
    last24 = c.execute("SELECT count(*) FROM feedback WHERE ts>?", (time.time() - 86400,)).fetchone()[0]
    return {"counts": counts, "kinds_open": kinds, "last_24h": last24, "items": items}


def update(c, fid: int, status: str, note: str = "", now: float | None = None) -> dict:
    ensure(c)
    if status not in STATUSES:
        raise FeedbackError(f"status must be one of {', '.join(STATUSES)}")
    now = time.time() if now is None else now
    note = clean(note, MAX["note"], multiline=True)
    cur = c.execute("UPDATE feedback SET status=?, note=CASE WHEN ?='' THEN note ELSE ? END, updated_ts=? WHERE id=?",
                    (status, note, note, now, int(fid)))
    c.commit()
    if not cur.rowcount:
        raise FeedbackError(f"no feedback item #{fid}", 404)
    r = c.execute("SELECT id, status, note FROM feedback WHERE id=?", (int(fid),)).fetchone()
    return {"id": r[0], "status": r[1], "note": r[2]}

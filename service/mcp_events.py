"""MCP Events extension (io.modelcontextprotocol/events, SEP-3415): poll delivery over stateless Streamable HTTP.

Implements:
- `events/list`: declares the event types and their schemas.
- `events/poll`: cursor-based, stateless, replayable within the retention window.

Also advertises the extension under `capabilities.extensions` in initialize / server/discover results.

Push (`events/stream`) and webhook delivery are not offered yet: this server runs stateless with JSON responses.
Clients that can't use events can call the `condition_events` tool, which reads the same feed.

Cursor: the decimal id of the last `cond_events` row delivered. A null cursor means "from now".
`maxAgeMs` bounds replay. If the cursor is older than retention, `truncated` is true.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import time

import store

EXT = "io.modelcontextprotocol/events"
KINDS = ["chain_control", "advisory", "forecast", "camera_surface", "camera_feed", "rain", "service", "storm_impact", "avalanche",
         "road_sensor", "plan", "incident"]
PAYLOAD = {"type": "object", "properties": {
    "kind": {"type": "string", "enum": KINDS}, "route": {"type": ["string", "null"]}, "cam_id": {"type": ["string", "null"]},
    "mi": {"type": ["number", "null"]}, "old": {"type": ["string", "null"]}, "new": {"type": ["string", "null"]},
    "severity": {"type": "integer", "description": "0 = improving/info, 1 = minor, 2 = notable, 3 = dangerous (worse chain controls, snow, freezing rain)"},
    "message": {"type": "string"}}, "required": ["kind", "severity", "message"]}
EVENTS = [
    {"name": "route.conditions_changed",
     "description": "Road conditions changed on a watched route: official chain controls (Caltrans), a camera's lane surface "
                    "(dry/wet/slush/snow_covered, from a vetted vision classifier), or rain starting/stopping along the route.",
     "delivery": ["poll"],
     "inputSchema": {"type": "object", "properties": {
         "route": {"type": "string", "description": "route key (list_routes); omit for all watched routes"},
         "kinds": {"type": "array", "items": {"type": "string", "enum": KINDS}},
         "min_severity": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0}}},
     "payloadSchema": PAYLOAD},
    {"name": "service.alert",
     "description": "Service health alerts for agents: an official data feed went down (its data becomes UNKNOWN, never "
                    "clear) or came back, or a collector job failed (its data may be stale).",
     "delivery": ["poll"],
     "inputSchema": {"type": "object", "properties": {"route": {"type": "string"}}},
     "payloadSchema": PAYLOAD},
    {"name": "camera.changed",
     "description": "A specific camera's lane surface or feed status changed. Subscribe the camera first (subscribe_camera tool) "
                    "so it is polled continuously.",
     "delivery": ["poll"],
     "inputSchema": {"type": "object", "properties": {"cam_id": {"type": "string"}}, "required": ["cam_id"]},
     "payloadSchema": PAYLOAD},
]
RETENTION_S = 30 * 86400
NEXT_POLL_MS = 30000


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def _occ(r, name):
    return {"eventId": f"ce-{r['id']}", "name": name,
            "timestamp": dt.datetime.fromtimestamp(r["ts"], dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "data": {"kind": r["kind"], "route": r["route"], "cam_id": r["cam_id"], "mi": r["mi"], "old": r["old"], "new": r["new"],
                     "severity": r["severity"] or 0, "message": r["msg"]},
            "cursor": str(r["id"])}


def poll(params, connect=store.connect):
    name = params.get("name")
    ev = next((e for e in EVENTS if e["name"] == name), None)
    if not ev:
        raise RpcError(-32023, f"unknown event {name!r}", {"kind": "event"})
    args = params.get("arguments") or {}
    if name == "camera.changed" and not args.get("cam_id"):
        raise RpcError(-32602, "arguments.cam_id is required")
    max_events = max(1, min(int(params.get("maxEvents") or 100), 500))
    cursor = params.get("cursor")
    with contextlib.closing(connect()) as c:
        head = c.execute("SELECT COALESCE(MAX(id), 0) m, COALESCE(MIN(id), 0) lo FROM cond_events").fetchone()
        if cursor is None:
            start, truncated = head["m"], False
        else:
            try:
                start = int(cursor)
            except (TypeError, ValueError):
                raise RpcError(-32602, "invalid cursor") from None
            truncated = start + 1 < head["lo"]
        q, a = "SELECT * FROM cond_events WHERE id > ?", [start]
        if params.get("maxAgeMs") is not None:
            q += " AND ts >= ?"
            a.append(time.time() - float(params["maxAgeMs"]) / 1000)
        if name == "camera.changed":
            q += " AND cam_id = ?"
            a.append(args["cam_id"])
        elif name == "service.alert":
            q += " AND kind = 'service'"
            if args.get("route"):
                q += " AND route = ?"
                a.append(args["route"])
        else:
            if args.get("route"):
                q += " AND route = ?"
                a.append(args["route"])
            if args.get("kinds"):
                q += f" AND kind IN ({','.join('?' * len(args['kinds']))})"
                a += list(args["kinds"])
            if args.get("min_severity"):
                q += " AND severity >= ?"
                a.append(int(args["min_severity"]))
        rows = c.execute(q + " ORDER BY id LIMIT ?", [*a, max_events + 1]).fetchall()
    has_more = len(rows) > max_events
    rows = rows[:max_events]
    # cursor advances to the last delivered row, or to head when nothing matched (filters skip non-matching ids)
    new_cursor = rows[-1]["id"] if rows else max(start, head["m"])
    if has_more:
        new_cursor = rows[-1]["id"]
    return {"resultType": "complete", "events": [_occ(r, name) for r in rows], "cursor": str(new_cursor),
            "truncated": truncated, "hasMore": has_more, "nextPollMs": NEXT_POLL_MS}


def handle(method, params):
    if method == "events/list":
        return {"resultType": "complete", "events": EVENTS}
    if method == "events/poll":
        return poll(params or {})
    if method in ("events/stream", "events/subscribe", "events/unsubscribe"):
        raise RpcError(-32026, f"{method} not supported: this server offers poll delivery only", {"supported": ["poll"]})
    raise RpcError(-32601, f"method not found: {method}")


def dispatch(method, params):
    """Route extension methods: events/* here, skills/* and resources/directory/read to mcp_skills."""
    import mcp_skills
    if method.startswith("events/"):
        return handle(method, params)
    try:
        return mcp_skills.handle(method, params)
    except mcp_skills.RpcError as e:
        raise RpcError(e.code, e.message) from None


EXT_METHODS = ("events/", "skills/", "resources/directory/")


on_request = None  # set by the server: called (method, params) for every JSON-RPC request, for the client log


class EventsMiddleware:
    """ASGI middleware on /mcp: answers extension methods (events/*, skills/*, resources/directory/read) itself and
    adds both extensions to capability advertisements."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].rstrip("/").endswith("/mcp"):
            return await self.app(scope, receive, send)
        body, more = b"", True
        while more:
            m = await receive()
            body += m.get("body", b"")
            more = m.get("more_body", False)
        try:
            msg = json.loads(body)
        except ValueError:
            msg = None
        method = msg.get("method") if isinstance(msg, dict) else None
        if method and on_request is not None:
            try:
                on_request(method, msg.get("params"))
            except Exception:  # noqa: BLE001
                pass
        if method and method.startswith(EXT_METHODS):
            try:
                out = {"jsonrpc": "2.0", "id": msg.get("id"), "result": dispatch(method, msg.get("params"))}
            except RpcError as e:
                out = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": e.code, "message": e.message, **({"data": e.data} if e.data else {})}}
            raw = json.dumps(out).encode()
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]})
            await send({"type": "http.response.body", "body": raw})
            return
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        if method not in ("initialize", "server/discover"):
            return await self.app(scope, replay, send)
        start, chunks = None, []

        async def capture(m):
            nonlocal start
            if m["type"] == "http.response.start":
                start = m
            elif m["type"] == "http.response.body":
                chunks.append(m.get("body", b""))
                if not m.get("more_body"):
                    raw = b"".join(chunks)
                    try:
                        r = json.loads(raw)
                        caps = r["result"].setdefault("capabilities", {})
                        caps.setdefault("extensions", {})[EXT] = {}
                        caps["extensions"]["io.modelcontextprotocol/skills"] = {"directoryRead": True}
                        caps.setdefault("resources", {})
                        raw = json.dumps(r).encode()
                    except Exception:  # noqa: BLE001  (SSE or error body: pass through unchanged)
                        pass
                    hdrs = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"] + [(b"content-length", str(len(raw)).encode())]
                    await send({**start, "headers": hdrs})
                    await send({"type": "http.response.body", "body": raw})
            else:
                await send(m)
        return await self.app(scope, replay, capture)

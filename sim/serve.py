# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.2,<2", "starlette", "uvicorn", "httpx"]
# ///
"""Scout car simulator: a true-to-size Tesla screen showing Scout's pages, plus a "Grok" chat pane that talks to a
real agent with Scout's MCP server attached.

  portless scout-sim uv run sim/serve.py        # -> http://scout-sim.localhost:1355
  uv run sim/serve.py                           # plain: http://127.0.0.1:$PORT (default 8790)

Env: SCOUT_URL (default http://localhost:8787, the Scout dev server), GROK_BIN / GROK_MODEL, XAI_API_KEY / XAI_MODEL.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import agents  # noqa: E402

SCOUT_URL = os.environ.get("SCOUT_URL", "http://localhost:8787").rstrip("/")
_grok_lock = asyncio.Lock()  # one Grok CLI run at a time (they share one project folder)


async def index(request: Request):
    return FileResponse(os.path.join(HERE, "index.html"), headers={"Cache-Control": "no-store"})


async def config(request: Request):
    return JSONResponse({"scout": SCOUT_URL, "modes": agents.available_modes(),
                         "default_mode": next((m for m, why in agents.available_modes().items() if why is None), "scripted")})


def _scout_arg(request: Request, body: dict | None = None) -> str:
    s = ((body or {}).get("scout") or request.query_params.get("scout") or SCOUT_URL).strip().rstrip("/")
    if not s.startswith(("http://", "https://")):
        raise ValueError("scout must be an http(s) URL")
    return s


async def scout_health(request: Request):
    """Is the Scout instance up, and which public tools does it offer? (server-side: no CORS needed)."""
    try:
        scout = _scout_arg(request)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, 400)
    out: dict = {"scout": scout}
    try:
        async with httpx.AsyncClient(timeout=6) as h:
            r = await h.get(scout + "/health")
            out["health"] = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"status": r.status_code}
        async with agents.Scout(scout) as s:
            out["tools"] = sorted(t.name for t in await s.tools())
        out["ok"] = True
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, error=f"{type(e).__name__}: {e}"[:300])
    return JSONResponse(out)


async def ask(request: Request):
    """POST {prompt, mode, scout?, session?} -> NDJSON stream of agent events (see agents.py)."""
    body = await request.json()
    prompt = (body.get("prompt") or "").strip()
    mode = body.get("mode") or "scripted"
    try:
        scout = _scout_arg(request, body)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)
    if not prompt or mode not in agents.MODES:
        return JSONResponse({"error": "need prompt and a valid mode"}, 400)

    async def stream():
        yield json.dumps({"t": "start", "mode": mode, "scout": scout}) + "\n"
        lock = _grok_lock if mode == "grok" else None
        try:
            if lock:
                await lock.acquire()
            async for ev in agents.MODES[mode](prompt, scout, body.get("session")):
                yield json.dumps(ev) + "\n"
        except Exception as e:  # noqa: BLE001
            yield json.dumps({"t": "error", "text": f"{type(e).__name__}: {e}"[:500]}) + "\n"
        finally:
            if lock and lock.locked():
                lock.release()
        yield json.dumps({"t": "done"}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


app = Starlette(routes=[Route("/", index), Route("/api/config", config), Route("/api/scout", scout_health),
                        Route("/api/ask", ask, methods=["POST"])])

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8790"))
    print(f"scout-sim: http://127.0.0.1:{port}  (Scout: {SCOUT_URL}; modes: {agents.available_modes()})", file=sys.stderr)
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=port, log_level="warning")

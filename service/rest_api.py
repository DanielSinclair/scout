"""Scout REST API v1, /docs, Markdown pages and llms.txt on the droplet (parity with worker/src/rest.ts, site.ts and
docs.ts for local dev and as a fallback).

Each tool endpoint calls the same registered public MCP tool (mcp_public's tool manager: same schema, same audited wrapper,
same text), so REST and MCP answers match. Friendly paths come from config/rest_api.json (shared with the Worker); a
path is served only when this server registers its tool on /mcp. Every public tool is also at
/api/v1/tools/{tool-name}. Rate limits: the Gate middleware's per-client and global buckets (server.py).

Wire-up: server.build_app() adds rest_api.routes(server) and wraps the app with rest_api.MarkdownLinkMiddleware.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path

import anyio
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

import live_routes
import mdhtml
import regions

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TABLE = json.load(open(os.path.join(ROOT, "config", "rest_api.json"), encoding="utf-8"))
DOCS_MARK = ('<svg viewBox="0 0 36 36" aria-hidden="true"><circle cx="18" cy="18" r="18" fill="currentColor"/>'
             '<path d="M27 7 21 21 9 29l6-14z" fill="var(--on-accent)"/><circle cx="18" cy="18" r="2.5" fill="currentColor"/></svg>')
DOCS_CSS = open(os.path.join(HERE, "static", "docs.css"), encoding="utf-8").read()
API = "/api/v1"
FRESH_MAX_AGE_S, STALE_MAX_AGE_S, STALE_AFTER_S = 60, 15, 300
REPO_URL = "https://github.com/DanielSinclair/scout"
STALE_NOTE = ("Scout's data is stale (the origin is unreachable or the collector is behind). Treat every condition as UNKNOWN, "
              "never as clear; check the state 511 site and weather.gov.")
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Accept, If-None-Match",
        "Access-Control-Expose-Headers": "ETag, Retry-After, X-Scout-Stale, X-Scout-Generated-At", "Access-Control-Max-Age": "86400"}
WRITE_TOOLS = {"report_issue", "request_route", "request_data"}
NO_LIVE_EXAMPLE = WRITE_TOOLS | {"watch_route", "route_updates"}


_SENTENCE = re.compile(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)(?<!\bvs\.)(?<!\bMt\.)(?<!\bSt\.)(?<!\betc\.)\s+(?=[A-Z(\"'])")


def summary(description: str | None) -> str:
    """Public one-line summary: the first whole sentence ("e.g." doesn't end one), without code ticks or shouting.
    Mirrors worker/src/docs.ts firstSentence."""
    text = _SENTENCE.split(" ".join((description or "").split()))[0]
    return re.sub(r"\bONE\b", "one", text.replace("`", "")).strip()


def setup_md(page: str, base: str) -> str:
    """Every assistant's setup steps from the landing page's setup block (the steps' one source). Mirrors site.ts setupMarkdown."""
    import html as htmllib  # noqa: PLC0415
    out = ["## Set up your assistant", "", f"Add `{base}/mcp` as a remote MCP connector (Streamable HTTP, no sign-in).", ""]
    for name, body in re.findall(r'<div class="steps" id="setup-[a-z-]+"><h3>(.*?)</h3>(.*?)\n    </div>', page, re.S):
        body = re.sub(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', lambda m: f"[{re.sub(r'<[^>]+>', '', m[2]).strip()}]({m[1]})", body, flags=re.S)
        body = re.sub(r"</?b>", "**", body)
        items = [re.sub(r"<[^>]+>", "", x).strip() for x in re.findall(r"<li>(.*?)</li>", body, re.S)]
        lines = [f"{i}. {x}" for i, x in enumerate(items, 1)] or [x.strip() for x in re.sub(r"<[^>]+>", "\n", body).split("\n") if x.strip()]
        out += [f"### {htmllib.unescape(name)}", "", *(htmllib.unescape(x) for x in lines), ""]
    return "\n".join(out)


def slug(k: str) -> str:
    return k.replace("_", "-")


def api_error(status: int, code: str, message: str, extra: dict | None = None) -> JSONResponse:
    cc = "no-store" if status >= 500 or status in (400, 429) else "public, max-age=60"
    return JSONResponse({"error": {"code": code, "message": message}}, status, headers={**CORS, "Cache-Control": cc, **(extra or {})})


def conditional(request, response):
    tag = 'W/"' + hashlib.sha256(response.body).hexdigest()[:32] + '"'
    headers = {**CORS, "ETag": tag, "Cache-Control": "public, max-age=60", "Vary": "Accept"}
    if tag in [x.strip() for x in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


class Api:
    """Bound to the server module (passed in, so this file never imports server.py)."""

    def __init__(self, srv):
        self.srv = srv
        self.base = srv.PUBLIC_URL.rstrip("/")

    # ------------------------------------------------------------------ registry
    @property
    def tm(self):
        return self.srv.mcp_public._tool_manager

    def tools(self) -> list:
        return [t for t in self.tm.list_tools() if t.name in self.srv.PUBLIC_TOOLS]

    def tool(self, name: str):
        return next((t for t in self.tools() if t.name == name), None)

    def is_write(self, t) -> bool:
        a = t.annotations
        return bool(a is not None and a.readOnlyHint is False) or t.name in WRITE_TOOLS

    def endpoints(self) -> list[dict]:
        have = {t.name for t in self.tools()}
        return [{**e, "params": re.findall(r"\{([a-z_]+)\}", e["path"])} for e in TABLE["endpoints"] if e["tool"] in have]

    def agents_md(self) -> str:
        b = self.base
        return "\n".join(["## For agents and developers", "",
            "### MCP", "", f"Remote MCP server at `{b}/mcp` (Streamable HTTP, no sign-in). Tools and schemas: [server card]({b}/mcp/server-card). "
            f"Agents without MCP can install the [Scout skill]({b}/skill.md). Examples: `route_status i80`, `camera_frames`, `plan_route`.", "",
            "### REST API", "", f"Every tool is also a REST endpoint: see the [OpenAPI spec]({b}/api/v1/openapi.json). Examples:", "",
            f"- [`/api/v1/routes/i80`]({b}/api/v1/routes/i80): I-80 status, chain controls and cameras",
            f"- [`/api/v1/regions/sierra-tahoe/live`]({b}/api/v1/regions/sierra-tahoe/live): a region's live cameras and conditions",
            f"- [`/api/v1/coverage`]({b}/api/v1/coverage): states and sources", ""])

    async def routes_page(self, request, path):
        data = await anyio.to_thread.run_sync(live_routes.board, self.srv)
        if path == "/routes.json":
            return conditional(request, JSONResponse(data))
        body = live_routes.markdown(data, self.base)
        if path == "/routes.md":
            return conditional(request, _md(body))
        template = Path(HERE, "routes.html").read_text()
        return conditional(request, HTMLResponse(template.replace("<!--ROUTES-->", live_routes.notice_html(mdhtml.md_to_html(body)[0]))))

    # ------------------------------------------------------------------ provenance
    def provenance(self) -> dict:
        hb = None
        try:
            import contextlib  # noqa: PLC0415
            with contextlib.closing(self.srv.ro_db()) as c:
                row = c.execute("SELECT v FROM kv WHERE k='heartbeat'").fetchone()
            hb = float(json.loads(row[0])) if row else None
        except Exception:  # noqa: BLE001
            hb = None
        age = round(time.time() - hb) if hb else -1
        stale = hb is None or age > STALE_AFTER_S
        out = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(hb or 0)), "age_s": age, "stale": stale, "source": "origin"}
        if stale:
            out["warning"] = STALE_NOTE
        return out

    # ------------------------------------------------------------------ calling a tool (same path as /mcp)
    async def run(self, name: str, args: dict) -> dict:
        from mcp.types import CallToolResult, ImageContent, TextContent  # noqa: PLC0415
        try:
            res = await self.tm.call_tool(name, args, context=self.srv.mcp_public.get_context(), convert_result=True)
        except Exception as e:  # noqa: BLE001  (ToolError and tool exceptions: MCP reports them as isError text)
            return {"content": [{"type": "text", "text": str(e)}], "isError": True, "structured": None}
        structured, err = None, False
        if isinstance(res, CallToolResult):
            content, structured, err = res.content, res.structuredContent, bool(res.isError)
        elif isinstance(res, tuple):
            content, structured = res
        elif isinstance(res, dict):
            content, structured = [TextContent(type="text", text=json.dumps(res))], res
        else:
            content = res
        items = []
        for c in content:
            if isinstance(c, TextContent):
                items.append({"type": "text", "text": c.text})
            elif isinstance(c, ImageContent):
                items.append({"type": "image", "mimeType": c.mimeType, "omitted": True})
        return {"content": items, "isError": err, "structured": structured}

    def result(self, name: str, r: dict) -> dict:
        texts = [c["text"] for c in r["content"] if c["type"] == "text"]
        return {"tool": name, "ok": not r["isError"], "text": "\n\n".join(texts), "content": r["content"],
                "data": r["structured"] if isinstance(r["structured"], dict) and set(r["structured"]) != {"result"} else None,
                **self.provenance()}

    def parse(self, t, raw: dict, from_path: dict) -> tuple[dict | None, str | None]:
        from pydantic import ValidationError  # noqa: PLC0415
        props = (t.parameters or {}).get("properties", {})
        for k in raw:
            if k not in props:
                return None, f'unknown parameter "{k}". Parameters: {", ".join(props) or "none"}'
        args = {**raw, **from_path}
        try:
            t.fn_metadata.arg_model.model_validate(args)
        except ValidationError as e:
            return None, "; ".join(f'{".".join(map(str, x["loc"])) or "input"}: {x["msg"]}' for x in e.errors())
        return args, None

    @staticmethod
    def error_status(write: bool, text: str) -> tuple[int, str]:
        if write:
            if re.search(r"in the last minute|too many|per hour", text, re.I):
                return 429, "rate_limited"
            if re.search(r"couldn't save that report", text, re.I):
                return 503, "unavailable"
            return 400, "invalid_request"
        return 404, "not_found"

    async def respond(self, request, t, args: dict) -> Response:
        write = self.is_write(t)
        body = self.result(t.name, await self.run(t.name, args))
        if t.name == "list_routes" and request.url.path == f"{API}/routes" and not args:
            body["data"] = await anyio.to_thread.run_sync(live_routes.board, self.srv)
        h = {**CORS, "X-Scout-Stale": str(body["stale"]).lower(), "X-Scout-Generated-At": body["generated_at"]}
        if not body["ok"]:
            st, code = self.error_status(write, body["text"])
            return JSONResponse({"error": {"code": code, "message": body["text"]}, **body}, st,
                                headers={**h, "Cache-Control": "public, max-age=60" if st == 404 else "no-store",
                                         **({"Retry-After": "60"} if st == 429 else {})})
        if write or request.method == "POST":
            return JSONResponse(body, 201 if write else 200, headers={**h, "Cache-Control": "no-store"})
        stable = {k: v for k, v in body.items() if k not in ("age_s", "source")}
        etag = 'W/"' + hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()[:32] + '"'
        h["ETag"] = etag
        h["Cache-Control"] = f"public, max-age={STALE_MAX_AGE_S}" if body["stale"] else f"public, max-age={FRESH_MAX_AGE_S}, stale-while-revalidate=30"
        if etag in [x.strip() for x in request.headers.get("if-none-match", "").split(",")]:
            return Response(status_code=304, headers=h)
        return JSONResponse(body, headers=h)

    # ------------------------------------------------------------------ HTTP handlers
    def index(self) -> dict:
        return {"name": "Scout REST API", "version": "v1", "openapi": f"{self.base}{API}/openapi.json", "docs": f"{self.base}/docs",
                "mcp": f"{self.base}/mcp",
                "endpoints": [{"method": e["method"], "path": e["path"], "tool": e["tool"], "summary": e["summary"]} for e in self.endpoints()]
                + [{"method": "GET", "path": API + "/regions/{key}/live", "tool": None, "summary": "Road segments, cameras and current weather by region"},
                   {"method": "GET", "path": f"{API}/coverage", "tool": None, "summary": "Coverage: states, regions, routes, data sources"},
                   {"method": "GET | POST", "path": f"{API}/tools/{{tool-name}}", "tool": "*",
                    "summary": "Any public MCP tool by name (underscores become hyphens)"}]}

    async def handle(self, request) -> Response:
        p = request.url.path.rstrip("/") or "/"
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS)
        if p == API:
            return JSONResponse(self.index(), headers={**CORS, "Cache-Control": "public, max-age=300"})
        if p == f"{API}/openapi.json":
            return JSONResponse(self.openapi(), headers={**CORS, "Cache-Control": "public, max-age=3600"})
        live = re.fullmatch(r"/api/v1/regions/([a-z0-9-]{1,64})/live", p)
        if live:
            if request.method not in ("GET", "HEAD"):
                return api_error(405, "method_not_allowed", "Use GET.")
            area = next((r for r in regions.load_regions() if slug(r["key"]) == live[1]), None)
            if not area:
                return api_error(404, "not_found", "Unknown region.")
            return conditional(request, JSONResponse(await anyio.to_thread.run_sync(live_routes.region_live, self.srv, area)))
        if p == f"{API}/coverage":
            body = {**await anyio.to_thread.run_sync(self.srv.coverage_report), **self.provenance()}
            return JSONResponse(body, headers={**CORS, "Cache-Control": f"public, max-age={STALE_MAX_AGE_S if body['stale'] else 300}"})
        m = re.fullmatch(r"/api/v1/tools/([a-z0-9-]{1,64})", p)
        params: dict = {}
        if m:
            t = next((x for x in self.tools() if slug(x.name) == m[1]), None)
            if not t:
                return api_error(404, "not_found", f'No public tool "{m[1]}". See {self.base}/docs#mcp-tools.')
            if self.is_write(t) != (request.method == "POST"):
                return api_error(405, "method_not_allowed", "This tool writes: use POST with a JSON body." if self.is_write(t)
                                 else "This tool is read-only: use GET with query parameters.")
        else:
            t, wrong = None, False
            for e in self.endpoints():
                mm = re.fullmatch(re.sub(r"\{[a-z_]+\}", "([^/]+)", e["path"]), p)
                if not mm:
                    continue
                if e["method"] != request.method and not (e["method"] == "GET" and request.method == "HEAD"):
                    wrong = True
                    continue
                t = self.tool(e["tool"])
                params = {k: urllib.parse.unquote(v)[:200] for k, v in zip(e["params"], mm.groups())}
                break
            if t is None:
                if wrong:
                    return api_error(405, "method_not_allowed", "Wrong method for this endpoint. Reads are GET; feedback is POST.")
                return api_error(404, "not_found", f"No endpoint {p}. See {self.base}{API}/openapi.json or {self.base}/docs.")
        if request.method == "POST":
            raw_body = await request.body()
            if len(raw_body) > 16_000:
                return api_error(400, "invalid_request", "request body too large (max 16 KB)")
            try:
                raw = json.loads(raw_body or b"{}")
            except ValueError:
                return api_error(400, "invalid_request", "body must be a JSON object")
            if not isinstance(raw, dict):
                return api_error(400, "invalid_request", "body must be a JSON object")
        else:
            raw = {k: v[:2000] for k, v in request.query_params.items()}
        args, err = self.parse(t, raw, params)
        if err:
            return api_error(400, "invalid_request", err)
        return await self.respond(request, t, args)

    # ------------------------------------------------------------------ OpenAPI (from the tools' JSON schemas)
    def openapi(self) -> dict:
        err = {"description": "Error", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}

        def op(t, summary: str, method: str, path_params: list[str], op_id: str) -> dict:
            schema = t.parameters or {"type": "object", "properties": {}}
            props, req = schema.get("properties", {}), set(schema.get("required", []))
            o = {"operationId": op_id, "summary": summary, "description": f"{t.description}\n\nSame as the MCP tool `{t.name}`.",
                 "tags": ["feedback" if self.is_write(t) else "conditions"], "x-mcp-tool": t.name,
                 "parameters": [{"name": k, "in": "path" if k in path_params else "query",
                                 "required": k in path_params or (k in req and "default" not in s), "description": s.get("description"),
                                 "schema": {x: y for x, y in s.items() if x not in ("description", "title")}}
                                for k, s in props.items() if k in path_params or method == "GET"],
                 "responses": {"201" if method == "POST" else "200": {"description": "Tool answer", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Result"}}}},
                               "400": err, "404": err, "429": err, "503": err}}
            if method == "POST":
                o["requestBody"] = {"required": True, "content": {"application/json": {"schema": {**schema, "properties": {k: v for k, v in props.items() if k not in path_params}}}}}
            return o
        paths: dict = {}
        for e in self.endpoints():
            paths.setdefault(e["path"], {})[e["method"].lower()] = op(self.tool(e["tool"]), e["summary"], e["method"], e["params"], e["tool"])
        paths[API + "/regions/{key}/live"] = {"get": {"operationId": "regionLive", "summary": "Road segments and cameras",
            "parameters": [{"name": "key", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "Regional live map data"}, "404": err}}}
        paths[f"{API}/coverage"] = {"get": {"operationId": "coverage", "summary": "Coverage by state", "tags": ["meta"],
                                            "responses": {"200": {"description": "Coverage", "content": {"application/json": {"schema": {"type": "object"}}}}}}}
        for t in self.tools():
            m = "POST" if self.is_write(t) else "GET"
            paths[f"{API}/tools/{slug(t.name)}"] = {m.lower(): op(t, f"{t.name} (generic tool endpoint)", m, [], f"tool_{t.name}")}
        return {"openapi": "3.1.0",
                "info": {"title": "Scout REST API", "version": "1.0.0", "license": {"name": "MIT", "identifier": "MIT"},
                         "description": "Read-only, public, no key. Every endpoint is one of Scout's public MCP tools with the same arguments and text. "
                                        "When `stale` is true, treat every condition as unknown, never clear."},
                "servers": [{"url": self.base}], "paths": paths,
                "components": {"schemas": {
                    "Error": {"type": "object", "required": ["error"], "properties": {"error": {"type": "object", "required": ["code", "message"],
                              "properties": {"code": {"type": "string"}, "message": {"type": "string"}}}}},
                    "Result": {"type": "object", "required": ["tool", "ok", "text", "content", "data", "generated_at", "age_s", "stale", "source"],
                               "properties": {"tool": {"type": "string"}, "ok": {"type": "boolean"}, "text": {"type": "string"},
                                              "content": {"type": "array", "items": {"type": "object"}}, "data": {"type": ["object", "null"]},
                                              "generated_at": {"type": "string", "format": "date-time"}, "age_s": {"type": "integer"},
                                              "stale": {"type": "boolean"}, "source": {"type": "string"}, "warning": {"type": "string"}}}}}}

    # ------------------------------------------------------------------ docs (Markdown, then HTML from the same text)
    def example(self, t) -> tuple[str, str, dict | None]:
        args = dict(TABLE.get("examples", {}).get(t.name) or {k: s["default"] for k, s in (t.parameters or {}).get("properties", {}).items()
                                                               if s.get("default") not in (None, "")})
        e = next((x for x in self.endpoints() if x["tool"] == t.name), None)
        method = e["method"] if e else ("POST" if self.is_write(t) else "GET")
        path = e["path"] if e else f"{API}/tools/{slug(t.name)}"
        for k in (e["params"] if e else []):
            path = path.replace("{" + k + "}", urllib.parse.quote(str(args.pop(k, "")).replace("_", "-")))
        if method == "POST":
            return method, f"{self.base}{path}", args
        q = urllib.parse.urlencode({k: v for k, v in args.items()})
        return method, f"{self.base}{path}{'?' + q if q else ''}", None

    def docs_md(self) -> str:
        b = self.base
        tools = self.tools()
        out = ["# Scout docs", "",
               "> Scout gives AI assistants live winter road conditions: official chain controls and closures, NWS alerts, forecasts at the passes, "
               "and road-camera images. Use it from any MCP client or over plain HTTP. It's free, read-only and open source.", "",
               f"Markdown: [docs.md]({b}/docs.md). Machine-readable: [OpenAPI]({b}{API}/openapi.json), [llms.txt]({b}/llms.txt).", "",
               "## Connect", "", "No account and no key. Add this URL as a remote MCP server (Streamable HTTP, no authentication):", "",
               "```", f"{b}/mcp", "```", "",
               f"- **Claude Code:** `claude mcp add --transport http scout {b}/mcp`",
               "- **Grok, ChatGPT, Claude:** add a custom connector with the URL above and no authentication. Step-by-step: the "
               f"[home page]({b}/).", "",
               "## MCP tools", "", "| Tool | REST | What it does |", "|---|---|---|"]
        for t in tools:
            m, u, _ = self.example(t)
            out.append(f"| [`{t.name}`](#{slug(t.name)}) | `{m} {u.replace(b, '').split('?')[0]}` | {summary(t.description).replace('|', '/')} |")
        out.append("")
        for t in tools:
            m, u, body = self.example(t)
            props = (t.parameters or {}).get("properties", {})
            out += [f"### {t.name}", "", (t.description or "").strip(), "",
                    f"{'**Writes** (files a report).' if self.is_write(t) else '**Read-only.**'} REST: `{m} {u.replace(b, '').split('?')[0]}`.", ""]
            if props:
                out += ["| parameter | type | default | description |", "|---|---|---|---|"]
                for k, s in props.items():
                    typ = s.get("type") or "/".join(x.get("type", "any") for x in s.get("anyOf", [])) or "any"
                    d = json.dumps(s["default"]) if "default" in s else ""
                    out.append(f"| `{k}` | {typ} | {d.replace('|', '/')} | {(s.get('description') or '').replace('|', '/')} |")
            else:
                out.append("No parameters.")
            args = TABLE.get("examples", {}).get(t.name, {})
            curl = (f"curl -s -X POST '{u}' -H 'Content-Type: application/json' -d '{json.dumps(body)}'" if m == "POST" else f"curl -s '{u}'")
            out += ["", "MCP call:", "", "```json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": t.name, "arguments": args}}), "```", "",
                    "REST:", "", "```bash", curl, "```", ""]
        out += ["## REST API", "", f"[Live routes]({b}/routes) are also available as [Markdown]({b}/routes.md) and [JSON]({b}/routes.json).", "",
                f"Base URL `{b}{API}`. Public, no key, CORS `*`. Reads are GET; feedback is POST with a JSON body. "
                "Path segments use hyphens; parameter names match the MCP tools. Responses: `{tool, ok, text, content, data, generated_at, "
                "age_s, stale, source}`; errors: `{\"error\": {\"code\", \"message\"}}`. Read responses carry an ETag (send If-None-Match "
                f"for 304) and `Cache-Control: max-age={FRESH_MAX_AGE_S}` (`{STALE_MAX_AGE_S}` while stale).", "",
                "| method | path | MCP tool |", "|---|---|---|"]
        out += [f"| {e['method']} | `{e['path']}` | `{e['tool']}` |" for e in self.endpoints()]
        out += ["| GET | `/api/v1/regions/{key}/live` | (REST only) |", f"| GET | `{API}/coverage` | (REST only) |", f"| GET or POST | `{API}/tools/{{tool-name}}` | any |", "",
                "## Freshness and safety", "",
                "- **Official chain controls and closures always win.** Camera images may only make Scout report conditions worse, never better.",
                "- **Stale means unknown.** Scout never says a road is clear on old or missing data; REST adds `stale: true` and a warning.",
                "- If Scout doesn't cover a road, check the state 511 site and [weather.gov](https://www.weather.gov/).", "",
                "## Rate limits", "", "This server allows about 30 requests per minute per client and 600 per minute overall. "
                "The public instance (Cloudflare) documents its own limits at its /docs.", "",
                "## Terms and source", "", f"MIT License: [{REPO_URL.replace('https://', '')}]({REPO_URL}). Scout is not an official traffic service.", ""]
        return "\n".join(out)

    def docs_html(self) -> str:
        body, heads = mdhtml.md_to_html(self.docs_md())
        toc = "".join(f'<li class="l{h["level"]}"><a href="#{h["id"]}">{mdhtml._esc(h["text"])}</a></li>' for h in heads if h["level"] in (2, 3))
        return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>Scout docs: MCP tools and REST API</title><link rel="alternate" type="text/markdown" href="{self.base}/docs.md">'
                "<script>if(/Tesla|QtCarBrowser/i.test(navigator.userAgent)||new URLSearchParams(location.search).get('car')==='1')"
                "document.documentElement.classList.add('car')</script>"
                f'<meta name="theme-color" content="#181b1e"><style>{DOCS_CSS}</style></head><body><header><a class="brand" href="/">{DOCS_MARK}Scout</a>'
                '<nav aria-label="Main"><a href="/map">Live map</a><a href="/routes">Routes</a></nav></header>'
                f'<div class="layout"><aside aria-label="On this page"><details open><summary>On this page</summary><ol>{toc}</ol></details></aside>'
                f"<main>{body}</main></div><footer>Markdown: <a href=\"/docs.md\">/docs.md</a> · <a href=\"/llms.txt\">llms.txt</a> · "
                f'<a href="{API}/openapi.json">OpenAPI</a> · <a href="/docs" aria-current="page">Docs</a> · <a href="{REPO_URL}">GitHub</a></footer>'
                "<script>if(matchMedia('(max-width:880px)').matches||document.documentElement.classList.contains('car'))"
                "document.querySelector('aside details').removeAttribute('open')</script></body></html>")

    def llms_txt(self) -> str:
        b = self.base
        return "\n".join(
            ["# Scout", "", "> Live winter road conditions for AI assistants and developers: official chain controls and closures, NWS alerts, "
             "forecasts at mountain passes, and road-camera images. Free, read-only, no key. Use it as a remote MCP server or a REST API. "
             "Official controls always override camera images; stale data means unknown, never clear.", "",
             f"MCP server (Streamable HTTP, no auth): {b}/mcp", "", "## Docs", "",
             f"- [Scout docs]({b}/docs.md): how to connect, every MCP tool and REST endpoint",
             f"- [OpenAPI 3.1 spec]({b}{API}/openapi.json): the REST API, generated from the MCP tool schemas", "", "## MCP tools", ""]
            + [f"- [{t.name}]({b}/docs.md#{slug(t.name)}): {summary(t.description)}" for t in self.tools()]
            + ["", "## REST API", ""] + [f"- [{e['method']} {e['path']}]({b}/docs.md#{slug(e['tool'])}): {e['summary']}" for e in self.endpoints()]
            + ["", "## Pages", "", f"- [Home]({b}/index.md): what Scout is and how to connect, with setup steps for Grok, Grok Bot, ChatGPT, Claude and any MCP client", f"- [Map]({b}/map.md): every tracked route now",
               f"- [Regional live map data]({b}/api/v1/regions/sierra-tahoe/live)",
               f"- [Routes]({b}/routes.md): current problems and storms by route, each region at /r/{{region}}.md", "", "## Optional", "",
               f"- [Full docs in one file]({b}/llms-full.txt)", f"- [Source code (MIT)]({REPO_URL})", ""])

    def server_card(self) -> dict:
        return {"$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json", "name": "me.danielsinclair/scout",
                "version": "2.0.0", "title": "Scout",
                "description": "Live winter road conditions: chain controls, closures, NWS alerts, pass weather, road cameras.",
                "websiteUrl": f"{self.base}/", "repository": {"url": REPO_URL, "source": "github"},
                "remotes": [{"type": "streamable-http", "url": f"{self.base}/mcp", "supportedProtocolVersions": ["2025-11-25", "2025-06-18", "2025-03-26"]}]}

    def ai_catalog(self) -> dict:
        # ARD / AI Catalog: one entry pointing at the MCP server card (served at both catalog paths).
        return {"entries": [{"type": "application/mcp-server-card+json", "url": f"{self.base}/mcp/server-card",
                             "name": "Scout", "description": self.server_card()["description"]}]}

    def sources_md(self) -> str:
        rep = self.srv.coverage_report()
        out = ["# Scout data sources", "", "Every source Scout reads, by state and nationwide. All are official or open data.", "", "## State road data", ""]
        for r in sorted(rep.get("states", []), key=lambda r: r.get("name", "")):
            if r.get("status") == "live" and r.get("source"):
                out.append(f"- {r['name']}: {r['source']} ({', '.join(r.get('layers') or []).replace('_', ' ')})")
        out += ["", "## Nationwide", ""]
        for n in rep.get("nationwide", []):
            if isinstance(n, dict) and n.get("name"):
                name = f"[{n['name']}]({n['url']})" if str(n.get("url", "")).startswith("https://") else n["name"]
                out.append(f"- {name}: {n.get('provides', '')}".rstrip(": "))
        return "\n".join(out + [""])

    # ------------------------------------------------------------------ Markdown pages (from data, not HTML)
    async def text(self, name: str, args: dict) -> str | None:
        if not self.tool(name):
            return None
        return "\n\n".join(c["text"] for c in (await self.run(name, args))["content"] if c["type"] == "text")

    def _stale_line(self, prov: dict) -> list[str]:
        return [f"> **Stale data:** {STALE_NOTE}", ""] if prov["stale"] else []

    async def page_md(self, path: str, query) -> tuple[int, str] | None:
        b, prov = self.base, self.provenance()
        as_of = f"Data as of {prov['generated_at']}{' (stale: treat as unknown)' if prov['stale'] else ''}."
        if path in ("/index.md", "/.md"):
            return 200, "\n".join(["# Scout", "", "> Winter road conditions for your assistant: chain controls and closures, road cameras, storm alerts "
                                   "and forecasts at the passes. Free and open source.", "",
                                   f"Add Scout as a remote MCP connector (no sign-in): `{b}/mcp`. Setup: [docs]({b}/docs.md#connect).", "",
                                   *self._stale_line(prov), "## More", "", f"- [Live map]({b}/map.md)", f"- [Routes]({b}/routes.md)",
                                   f"- [Docs]({b}/docs.md)", f"- [llms.txt]({b}/llms.txt)", "",
                                   setup_md(Path(HERE, "landing.html").read_text(encoding="utf-8"), b), as_of, "", self.agents_md()])
        if path == "/map.md":
            routes = await self.text("list_routes", {}) or "Scout couldn't load routes right now."
            return 200, "\n".join(["# Scout live map", "", f"Text summary of the [interactive map]({b}/map).", "", *self._stale_line(prov),
                                   "## Routes", "", "```text", routes, "```", "", as_of, ""])
        import regions as regmod  # noqa: PLC0415
        regs = [r for r in regmod.load_regions() if r.get("active", True) is not False]
        if path == "/regions.md":
            rows = [f"| [{r['name']}]({b}/r/{slug(r['key'])}.md) | {'covered' if r.get('covered') is True else 'partial' if r.get('covered') == 'partial' else 'coming soon'} | {(r.get('alert') or '').replace('|', '/')} |" for r in regs]
            return 200, "\n".join(["# Scout regions", "", *self._stale_line(prov), "| region | coverage | alert |", "|---|---|---|", *rows, "", as_of, ""])
        if path == "/cams.md":
            g = lambda k: (query.get(k) or "")[:120]  # noqa: E731
            args = {"route": g("route"), "pass_name": g("pass"), "region": g("region"), "camera_ids": (query.get("ids") or "")[:2000],
                    "from_place": g("from"), "to_place": g("to"), "direction": g("dir")}
            txt = await self.text("camera_page", args) or "Scout couldn't load cameras right now."
            return 200, "\n".join(["# Scout road cameras", "", *self._stale_line(prov), txt, ""])
        m = re.fullmatch(r"/r/([a-z0-9-]{1,64})\.md", path)
        if m:
            reg = next((r for r in regs if slug(r["key"]) == m[1]), None)
            if not reg:
                return 404, f"# Not found\n\nUnknown region \"{m[1]}\". See [all routes]({b}/routes.md).\n"
            lines = [f"# {reg['name']}", "", reg.get("blurb") or "", "", *self._stale_line(prov), "## Routes", ""]
            for k in reg.get("routes") or []:
                raw = ((await self.text("route_status", {"route": k})) or "").split("\n\n")[0]
                try:  # droplet route_status answers JSON: summarize it; never a status from stale data
                    st = json.loads(raw)
                    c = st.get("conditions") or {}
                    closed = c.get("closed_now")
                    worst = "unknown (stale)" if prov["stale"] else (
                        f"closed: {'; '.join(map(str, closed))[:160]}" if closed
                        else c.get("worst_chain_control") or "no official data")
                    lines.append(f"- {k} {st.get('name', '')}: {worst}" + (f" (checked {c['checked']})" if c.get("checked") else ""))
                except (ValueError, AttributeError):
                    lines.append(f"- {k}: {raw.splitlines()[0] if raw else 'no data'}")
            lines += ["", f"[Live cameras]({b}/cams?region={slug(reg['key'])})", "", as_of, "", f"[All routes]({b}/routes.md)", ""]
            return 200, "\n".join(lines)
        return None


# ------------------------------------------------------------------ content negotiation + Link header

def md_path_for(p: str) -> str | None:
    if p in ("/", "/index.html"):
        return "/index.md"
    if p.rstrip("/") in ("/docs", "/map", "/routes", "/cams"):
        return p.rstrip("/") + ".md"
    m = re.fullmatch(r"/r/([a-z0-9-]{1,64})/?", p)
    return f"/r/{m[1]}.md" if m else None


def wants_markdown(accept: str) -> bool:
    md_q, html_q = -1.0, -1.0
    for part in (accept or "").split(","):
        bits = [x.strip() for x in part.split(";")]
        t = bits[0].lower()
        q = next((float(x[2:]) for x in bits[1:] if x.startswith("q=") and re.fullmatch(r"q=[0-9.]+", x)), 1.0)
        if t in ("text/markdown", "text/x-markdown"):
            md_q = max(md_q, q)
        elif t == "text/html":
            html_q = max(html_q, q)
        elif t in ("text/*", "*/*"):
            html_q = max(html_q, q - 0.001)
    return md_q > 0 and md_q >= html_q


def _md(body: str, status: int = 200, ttl: int = 60) -> Response:
    return Response(body, status, media_type="text/markdown; charset=utf-8",
                    headers={"Cache-Control": f"public, max-age={ttl}", "Access-Control-Allow-Origin": "*", "Vary": "Accept"})


class MarkdownLinkMiddleware(BaseHTTPMiddleware):
    """Accept: text/markdown on an HTML page -> its Markdown; HTML pages get Link: <….md>; rel="alternate"."""

    def __init__(self, app, api: Api):
        super().__init__(app)
        self.api = api

    async def dispatch(self, request, call_next):
        p = request.url.path
        alt = md_path_for(p) if request.method in ("GET", "HEAD") else None
        if alt and wants_markdown(request.headers.get("accept", "")):
            return await self.api_md(alt, request)
        res = await call_next(request)
        if alt and "text/html" in res.headers.get("content-type", "") and res.status_code < 300:
            res.headers.append("Link", f'<{self.api.base}{alt}{"?" + request.url.query if alt == "/cams.md" and request.url.query else ""}>; rel="alternate"; type="text/markdown"')
            res.headers["Vary"] = "Accept"
        return res

    async def api_md(self, path: str, request) -> Response:
        if path == "/routes.md":
            return await self.api.routes_page(request, path)
        if path == "/docs.md":
            return _md(self.api.docs_md(), ttl=300)
        out = await self.api.page_md(path, request.query_params)
        return _md(out[1], out[0]) if out else Response("not found", 404)


def routes(srv) -> tuple[list, Api]:
    api = Api(srv)

    async def rest(request):
        return await api.handle(request)

    async def docs(request):
        return HTMLResponse(api.docs_html(), headers={"Cache-Control": "public, max-age=300", "Vary": "Accept"})

    async def md_page(request):
        p = request.url.path
        if p == "/docs.md":
            return _md(api.docs_md(), ttl=300)
        if p == "/llms-full.txt":
            return _md(api.docs_md(), ttl=300)
        if re.fullmatch(r"/r/[a-z0-9_-]+\.md", p) and "_" in p:
            return RedirectResponse(slug(p), 301)
        out = await api.page_md(p, request.query_params)
        return _md(out[1], out[0]) if out else Response("not found", 404)

    async def llms(request):
        return _md(api.llms_txt(), ttl=3600)

    async def skill(request):
        text = Path(HERE, "skill", "SKILL.md").read_text().replace("{BASE}", api.base)
        return _md(text, ttl=3600)

    async def card(request):
        return JSONResponse(api.server_card(), media_type="application/mcp-server-card+json" if request.url.path != "/.well-known/mcp.json" else None,
                            headers={**CORS, "Cache-Control": "public, max-age=3600"})

    async def catalog(request):
        return JSONResponse(api.ai_catalog(), headers={**CORS, "Cache-Control": "public, max-age=3600"})

    async def sources(request):
        text = await anyio.to_thread.run_sync(api.sources_md)
        if request.url.path == "/sources.md":
            return conditional(request, _md(text))
        body = mdhtml.md_to_html(text)[0]
        return conditional(request, HTMLResponse(Path(HERE, "routes.html").read_text().replace("<title>Routes · Scout", "<title>Data sources · Scout", 1).replace(' aria-current="page" href="/routes"', ' href="/routes"').replace('<a href="/sources">', '<a aria-current="page" href="/sources">')
                                                 .replace("<!--ROUTES-->", body)))

    def _station_report(rid):
        import stations
        with contextlib.closing(srv.ro_db()) as c:
            try:
                r = stations.get(c, rid)
            except sqlite3.Error:
                return None, None
            if not r:
                return None, None
            return r, stations.active(c, [r["station_id"]]).get(r["station_id"])

    async def station_report(request):
        """A shareable driver's report (/s/<id>, /s/<id>.json): what was reported, when, how many agree, whether it
        still stands. Unverified, temporary; never indexed."""
        import stations
        raw = request.path_params["rid"]
        as_json = raw.endswith(".json")
        try:
            rid = int(raw[:-5] if as_json else raw)
        except ValueError:
            return PlainTextResponse("not found", status_code=404)
        r, now_state = await anyio.to_thread.run_sync(_station_report, rid)
        if not r:
            return PlainTextResponse("not found", status_code=404)
        now = time.time()
        live = r["expires"] > now and bool(now_state) and now_state["id"] == r["id"]
        superseded = r["expires"] > now and bool(now_state) and now_state["id"] != r["id"]
        state = "current" if live else "superseded" if superseded else "expired"
        maps = f"https://www.openstreetmap.org/?mlat={r['lat']:.5f}&mlon={r['lon']:.5f}#map=17/{r['lat']:.5f}/{r['lon']:.5f}"
        doc = {"id": r["id"], "station_id": r["station_id"], "station": r["name"], "address": r["address"],
               "lat": r["lat"], "lon": r["lon"], "kind": r["kind"], "status": r["status"], "label": stations.label(r["status"]),
               "note": r["note"], "reported_at": round(r["ts"]), "expires_at": round(r["expires"]), "state": state,
               "agreeing_drivers": now_state["reports"] if live else None,
               "latest": {"status": now_state["status"], "label": now_state["label"], "reported_at": round(now_state["newest_ts"])} if superseded else None,
               "map": maps, "verified": False}
        hdr = {**CORS, "Cache-Control": "public, max-age=60", "X-Robots-Tag": "noindex"}
        if as_json:
            return JSONResponse(doc, headers=hdr)
        e = mdhtml._esc
        if live:
            who = "a driver" if now_state["reports"] == 1 else f"{now_state['reports']} drivers"
            line = f"Reported <b>{e(doc['label'])}</b> by {who}, {stations.ago(r['ts'], now)}. Expires in {stations.ago(now - (r['expires'] - now), now).replace(' ago', '')}."
        elif superseded:
            line = f"Reported {e(doc['label'])} {stations.ago(r['ts'], now)}; since then drivers report <b>{e(now_state['label'])}</b> ({stations.ago(now_state['newest_ts'], now)})."
        else:
            line = f"This report ({e(doc['label'])}, {stations.ago(r['ts'], now)}) has expired."
        body = (f"<h2>{e(r['name'])}</h2><p>{e(r['address'] or '')}</p><p>{line}</p>"
                + (f"<p>Driver's note: {e(r['note'])}</p>" if r["note"] else "")
                + f'<p><a href="{e(maps)}">Open in a map</a></p>'
                "<p>Reports come from drivers, aren't verified and expire on their own. Check with the station.</p>")
        page = (Path(HERE, "routes.html").read_text().replace("<title>Routes · Scout", f"<title>{e(r['name'])} · Scout", 1)
                .replace(' aria-current="page" href="/routes"', ' href="/routes"').replace("<!--ROUTES-->", body))
        return HTMLResponse(page, headers={"Cache-Control": "public, max-age=60", "X-Robots-Tag": "noindex"})

    async def station_reports_feed(request):
        """Active drivers' reports in a box: /api/v1/station-reports?bbox=minLon,minLat,maxLon,maxLat (or all)."""
        import stations
        bbox = None
        if request.query_params.get("bbox"):
            try:
                bbox = [float(x) for x in request.query_params["bbox"].split(",")][:4]
                assert len(bbox) == 4
            except (ValueError, AssertionError):
                return JSONResponse({"error": "bbox=minLon,minLat,maxLon,maxLat"}, status_code=400, headers=CORS)

        def read():
            with contextlib.closing(srv.ro_db()) as c:
                try:
                    return stations.active(c, None, bbox=bbox)
                except sqlite3.Error:
                    return {}
        act = await anyio.to_thread.run_sync(read)
        out = [{"station_id": k, "station": v["name"], "lat": v["lat"], "lon": v["lon"], "kind": v["kind"], "status": v["status"],
                "label": v["label"], "agreeing_drivers": v["reports"], "reported_at": round(v["newest_ts"]),
                "expires_at": round(v["expires"]), "url": f"{api.base}/s/{v['id']}", "verified": False} for k, v in act.items()]
        return JSONResponse({"reports": out}, headers={**CORS, "Cache-Control": "public, max-age=60"})

    async def board_page(request):
        return await api.routes_page(request, request.url.path)

    async def sitemap(request):
        paths = ["/", "/map", "/routes", "/cams", "/docs"] + ["/r/" + slug(r["key"]) for r in regions.load_regions()]
        links = "".join(f"<url><loc>{mdhtml._esc(api.base + path)}</loc></url>" for path in paths)
        return Response(f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{links}</urlset>', media_type="application/xml")

    async def robots(request):
        return PlainTextResponse("User-agent: *\nAllow: /\nAllow: /llms.txt\nAllow: /llms-full.txt\nAllow: /docs\n"
                                 f"Allow: {API}/openapi.json\nDisallow: /admin/\nDisallow: /mcp\nDisallow: /internal/\n\nSitemap: {api.base}/sitemap.xml\n# Docs for LLMs: {api.base}/llms.txt\n",
                                 headers={"Cache-Control": "public, max-age=86400"})

    async def redirect_docs(request):
        return RedirectResponse("/docs#rest-api" if request.url.path == "/docs/api" else "/docs#mcp-tools", 301)

    rs = [Route(API + "/station-reports", station_reports_feed),
          Route(API, rest, methods=["GET", "HEAD", "POST", "OPTIONS"]), Route(API + "/{rest:path}", rest, methods=["GET", "HEAD", "POST", "OPTIONS"]),
          Route("/docs", docs), Route("/docs/api", redirect_docs), Route("/docs/mcp", redirect_docs),
          Route("/routes", board_page), Route("/routes.md", board_page), Route("/routes.json", board_page),
          Route("/sitemap.xml", sitemap), Route("/.md", md_page), Route("/docs.md", md_page), Route("/index.md", md_page), Route("/map.md", md_page), Route("/regions.md", md_page),
          Route("/cams.md", md_page), Route("/r/{key}.md", md_page), Route("/llms.txt", llms), Route("/skill.md", skill), Route("/llms-full.txt", md_page),
          Route("/mcp/server-card", card), Route("/.well-known/mcp/server-card.json", card), Route("/.well-known/mcp.json", card),
          Route("/.well-known/ard.json", catalog), Route("/.well-known/ai-catalog.json", catalog),
          Route("/s/{rid}", station_report),
          Route("/sources", sources), Route("/sources.md", sources), Route("/robots.txt", robots)]
    return rs, api

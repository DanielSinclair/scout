"""Agent backends for the Scout car simulator.

Each backend turns one driver utterance into a stream of small JSON events the page renders:

  {"t": "start", "mode": ...}
  {"t": "tool_call", "id", "name", "args"}            the agent called a Scout tool
  {"t": "tool_result", "id", "name", "ok", "text"}    what the agent got back
  {"t": "text", "delta"}                              streamed reply text
  {"t": "answer", "text", "screen"?}                  the final spoken reply (+ a page to open on the car screen)
  {"t": "session", "id"}                              pass back next turn to continue the conversation
  {"t": "log" | "error", "text"}

Modes:
  grok      the owner's local Grok CLI (Grok Build) in headless mode, with Scout as the only allowed MCP server.
  xai       a minimal tool loop against the xAI API (needs XAI_API_KEY), tools listed live from Scout's /mcp.
  scripted  no model: calls Scout tools directly (pass_status / route_status / camera_frames) and reads the first
            speakable line, so the sim works offline and shows exactly what Grok would receive.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from collections.abc import AsyncIterator

# The car-context line every backend gets (the Grok CLI as --rules, xAI as the system message).
CAR_RULES = (
    "You are Grok talking to a driver who is in their Tesla right now; your reply is read aloud. "
    "Use only the `scout` MCP tools (Scout: live winter road conditions) for road, pass, chain-control, weather and "
    "camera questions; never use shell, file or web tools. "
    "Start with one or two short spoken sentences that answer the question: no markdown, no lists, no URLs, no "
    "provenance. Add details only if the driver asks. "
    "Official chain controls and closures override anything a camera image seems to show: never report better "
    "conditions than the official data, and missing data is unknown, never clear. "
    "When you fetch camera images (camera_frames), look at the images yourself and judge the lane surface "
    "(dry, wet, slush, snow, or unknown at night, glare or fog); mention it only if it adds to or is worse than the "
    "official data. "
    "If a Scout web page would help on the car screen (the live map at {scout}/map, a region page at "
    "{scout}/r/<region key>, or {scout}/regions), add one last line exactly like `SCREEN: <url>`; it is opened in the "
    "car's browser and not read aloud."
)

SCREEN_RE = re.compile(r"^\s*SCREEN:\s*(\S+)\s*$", re.MULTILINE)


def car_rules(scout: str) -> str:
    return CAR_RULES.replace("{scout}", scout.rstrip("/"))


def split_screen(text: str) -> tuple[str, str | None]:
    """Strip the trailing `SCREEN: <url>` line (if any) from a reply: (spoken text, url)."""
    m = None
    for m in SCREEN_RE.finditer(text):
        pass
    if not m:
        return text.strip(), None
    return (text[: m.start()] + text[m.end():]).strip(), m.group(1)


# ------------------------------------------------------------------ grok (local CLI)

def grok_binary() -> str | None:
    return os.environ.get("GROK_BIN") or shutil.which("grok") or (
        p if os.path.exists(p := os.path.expanduser("~/.local/bin/grok")) else None)


# One fixed project folder: `--trust` records each folder it trusts in ~/.grok/trusted_folders.toml, so a fresh temp
# dir per run would pile entries up there. The owner's global ~/.grok/config.toml is never touched.
GROK_PROJECT = os.path.expanduser(os.environ.get("SCOUT_SIM_GROK_DIR", "~/.cache/scout-sim/grok"))


def grok_config_toml(scout: str, headers: dict[str, str] | None = None) -> str:
    q = json.dumps
    lines = ["[mcp_servers.scout]", f"url = {q(scout.rstrip('/') + '/mcp')}", "enabled = true"]
    if headers:
        lines += ["", "[mcp_servers.scout.headers]", *[f"{q(k)} = {q(v)}" for k, v in headers.items()]]
    return "\n".join(lines) + "\n"


def grok_args(prompt: str, scout: str, project: str = GROK_PROJECT, session: str | None = None,
              model: str | None = None) -> list[str]:
    """Least privilege, as in Glance's TUI: only scout__* MCP tools are pre-approved (dontAsk denies every other
    tool, including MCP servers the owner configured globally); shell, file-write and web tools are removed."""
    args = [grok_binary() or "grok", "-p", prompt, "--cwd", project, "--trust",
            "--permission-mode", "dontAsk", "--allow", "MCPTool(scout__*)",
            "--disallowed-tools", "run_terminal_cmd,write,search_replace,web_fetch,image_gen,image_edit,image_to_video,reference_to_video",
            "--disable-web-search", "--no-memory", "--no-subagents",
            "--rules", car_rules(scout), "--output-format", "streaming-json"]
    if session:
        args += ["--resume", session]
    else:
        args += ["--session-id", str(uuid.uuid4())]
    if model or os.environ.get("GROK_MODEL"):
        args += ["-m", model or os.environ["GROK_MODEL"]]
    return args


def _result_text(ev: dict) -> tuple[bool, str]:
    """MCP results arrive in rawOutput.output ({"OkayOutput": text} or an error variant); built-in tools such as
    search_tool put their text in content[] instead."""
    raw = ev.get("rawOutput")
    if isinstance(raw, dict) and isinstance(raw.get("output"), (dict, str)):
        out = raw.get("output", raw)
        if isinstance(out, dict):
            if "OkayOutput" in out:
                v = out["OkayOutput"]
                return True, v if isinstance(v, str) else json.dumps(v, indent=1)
            k, v = next(iter(out.items()), ("", ""))
            return not re.search(r"err|fail|denied", k, re.IGNORECASE), v if isinstance(v, str) else json.dumps(v, indent=1)
        return True, out if isinstance(out, str) else json.dumps(out, indent=1)
    parts = []
    for c in ev.get("content") or []:
        inner = c.get("content") if isinstance(c, dict) else None
        if isinstance(inner, dict) and inner.get("type") == "text":
            parts.append(inner.get("text", ""))
    if not parts and raw:
        parts.append(raw if isinstance(raw, str) else json.dumps(raw, indent=1))
    return ev.get("status") != "failed", "\n".join(parts)


class GrokStreamParser:
    """Turns Grok CLI `--output-format streaming-json` lines into sim events. MCP tools reach the model through
    the CLI's `search_tool` / `use_tool` indirection; this unwraps `use_tool` so the page shows `scout__pass_status`."""

    def __init__(self) -> None:
        self.calls: dict[str, str] = {}
        self.answer = ""        # text since the last tool call = the spoken reply
        self.session: str | None = None

    def feed(self, line: str) -> list[dict]:
        try:
            ev = json.loads(line)
        except ValueError:
            return [{"t": "log", "text": line[:500]}] if line.strip() else []
        t = ev.get("type")
        if t == "text":
            self.answer += ev.get("data", "")
            return [{"t": "text", "delta": ev.get("data", "")}]
        if t == "tool_call":
            name, args = ev.get("toolName") or ev.get("title") or "tool", ev.get("rawInput") or {}
            if name == "use_tool" and isinstance(args, dict):
                name, args = args.get("tool_name", name), args.get("tool_input", {})
            self.calls[ev.get("toolCallId", "")] = name
            self.answer = ""
            return [{"t": "tool_call", "id": ev.get("toolCallId"), "name": name, "args": args}]
        if t == "tool_call_update" and ev.get("status") in ("completed", "failed"):
            ok, text = _result_text(ev)
            return [{"t": "tool_result", "id": ev.get("toolCallId"), "name": self.calls.get(ev.get("toolCallId", ""), "tool"),
                     "ok": ok and ev.get("status") == "completed", "text": text}]
        if t == "end":
            self.session = ev.get("sessionId")
            out: list[dict] = []
            if self.session:
                out.append({"t": "session", "id": self.session})
            cost = ev.get("total_cost_usd")
            if cost is not None:
                out.append({"t": "log", "text": f'{ev.get("num_turns", "?")} turns, ${cost:.3f}, stop: {ev.get("stopReason")}'})
            return out
        if t == "error":
            return [{"t": "error", "text": str(ev.get("message") or ev.get("data") or ev)[:500]}]
        return []


async def run_grok(prompt: str, scout: str, session: str | None = None) -> AsyncIterator[dict]:
    if not grok_binary():
        yield {"t": "error", "text": "grok CLI not found (install Grok Build or set GROK_BIN)"}
        return
    os.makedirs(os.path.join(GROK_PROJECT, ".grok"), mode=0o700, exist_ok=True)
    with open(os.path.join(GROK_PROJECT, ".grok", "config.toml"), "w") as fh:
        fh.write(grok_config_toml(scout))
    proc = await asyncio.create_subprocess_exec(*grok_args(prompt, scout, session=session), cwd=GROK_PROJECT,
                                                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE, env={**os.environ, "NO_COLOR": "1"},
                                                limit=16 * 1024 * 1024)
    parser, err_tail = GrokStreamParser(), []

    async def drain_stderr():
        assert proc.stderr
        async for raw in proc.stderr:
            s = raw.decode(errors="replace").rstrip()
            # MCP servers from the owner's other configs fail auth here; dontAsk denies them anyway.
            if s and "AuthRequired" not in s:
                err_tail.append(s)
                del err_tail[:-20]

    errs = asyncio.create_task(drain_stderr())
    try:
        assert proc.stdout
        async for raw in proc.stdout:
            for e in parser.feed(raw.decode(errors="replace")):
                yield e
        code = await proc.wait()
        await errs
        if code != 0:
            yield {"t": "error", "text": f"grok exited {code}: " + " | ".join(err_tail[-5:])}
        spoken, screen = split_screen(parser.answer)
        yield {"t": "answer", "text": spoken, "screen": screen}
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        errs.cancel()


# ------------------------------------------------------------------ Scout MCP client (xai + scripted)

class Scout:
    """Async context manager around one MCP session with Scout's public /mcp."""

    def __init__(self, scout: str):
        self.url = scout.rstrip("/") + "/mcp"

    async def __aenter__(self):
        from contextlib import AsyncExitStack

        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        self._stack = AsyncExitStack()
        read, write, _ = await self._stack.enter_async_context(streamablehttp_client(self.url))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def tools(self) -> list:
        return (await self.session.list_tools()).tools

    async def call(self, name: str, args: dict) -> tuple[bool, str, list[tuple[str, str]]]:
        """(ok, text, images as (mime, base64))."""
        r = await self.session.call_tool(name, args)
        texts, images = [], []
        for c in r.content:
            if c.type == "text":
                texts.append(c.text)
            elif c.type == "image":
                images.append((c.mimeType, c.data))
        return not r.isError, "\n".join(texts), images


def _result_event(cid: str, name: str, ok: bool, text: str, images: list) -> dict:
    ev = {"t": "tool_result", "id": cid, "name": name, "ok": ok, "text": text}
    if images:
        ev["images"] = [f"data:{m};base64,{d}" for m, d in images[:4]]
    return ev


# ------------------------------------------------------------------ scripted (no model)

PASS_WORDS = ["donner", "echo summit", "echo", "us50", "us 50", "highway 50", "i80", "i-80", "i 80", "truckee",
              "carson", "highway 88", "mt rose", "mount rose", "spooner", "kingsbury", "yuba", "tioga", "grapevine",
              "cajon", "parleys", "sherman", "vail", "eisenhower", "snoqualmie", "stevens", "white pass"]


def scripted_plan(prompt: str) -> list[tuple[str, dict]]:
    """Which Scout tools a voice question maps to, without a model. Deliberately simple keyword matching."""
    p = prompt.lower()
    hit = next((w for w in PASS_WORDS if re.search(r"\b" + re.escape(w) + r"\b", p)), None)
    plan: list[tuple[str, dict]] = []
    if hit:
        plan.append(("pass_status", {"pass_name": hit.replace("i-80", "i80")}))
    else:  # no road named: Scout has no default route, so route_status answers with how to ask
        plan.append(("route_status", {}))
    if re.search(r"\b(camera|cameras|cam|cams|look like|see|picture|pictures|image|images)\b", p):
        plan.append(("camera_frames", {"max_images": 2}))
    return plan


def first_sentence(text: str) -> str:
    line = next((x.strip() for x in text.splitlines() if x.strip()), "")
    return line[:300]


async def run_scripted(prompt: str, scout: str, session: str | None = None) -> AsyncIterator[dict]:
    yield {"t": "log", "text": "scripted mode: no model, Scout tools called directly"}
    spoken = []
    async with Scout(scout) as s:
        for i, (name, args) in enumerate(scripted_plan(prompt)):
            cid = f"s{i}"
            yield {"t": "tool_call", "id": cid, "name": f"scout__{name}", "args": args}
            try:
                ok, text, images = await s.call(name, args)
            except Exception as e:  # noqa: BLE001
                ok, text, images = False, f"{type(e).__name__}: {e}", []
            yield _result_event(cid, f"scout__{name}", ok, text, images)
            if ok and name != "camera_frames":
                spoken.append(first_sentence(text))
            elif ok and images:
                spoken.append(f"I have {len(images)} camera image{'s' if len(images) > 1 else ''}; a model would judge them, official controls still win.")
    text = " ".join(x for x in spoken if x) or "Scout returned nothing I can read aloud."
    yield {"t": "answer", "text": text, "screen": None}


# ------------------------------------------------------------------ xai (API tool loop)

XAI_URL = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1").rstrip("/") + "/chat/completions"
XAI_MODEL = os.environ.get("XAI_MODEL", "grok-4-latest")
_xai_sessions: dict[str, list[dict]] = {}  # conversation history per sim session (in memory)


async def run_xai(prompt: str, scout: str, session: str | None = None) -> AsyncIterator[dict]:
    import httpx
    key = os.environ.get("XAI_API_KEY")
    if not key:
        yield {"t": "error", "text": "XAI_API_KEY is not set"}
        return
    sid = session if session in _xai_sessions else str(uuid.uuid4())
    msgs = _xai_sessions.setdefault(sid, [{"role": "system", "content": car_rules(scout)}])
    msgs.append({"role": "user", "content": prompt})
    async with Scout(scout) as s, httpx.AsyncClient(timeout=120) as http:
        tools = [{"type": "function", "function": {"name": t.name, "description": (t.description or "")[:1000],
                                                   "parameters": t.inputSchema}} for t in await s.tools()]
        answer = ""
        for _turn in range(8):
            r = await http.post(XAI_URL, headers={"authorization": f"Bearer {key}"},
                                json={"model": XAI_MODEL, "messages": msgs, "tools": tools})
            if r.status_code != 200:
                yield {"t": "error", "text": f"xAI HTTP {r.status_code}: {r.text[:300]}"}
                return
            m = r.json()["choices"][0]["message"]
            msgs.append({k: v for k, v in m.items() if k in ("role", "content", "tool_calls")})
            if m.get("content"):
                yield {"t": "text", "delta": m["content"]}
            calls = m.get("tool_calls") or []
            if not calls:
                answer = m.get("content") or ""
                break
            pics = []
            for c in calls:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except ValueError:
                    args = {}
                yield {"t": "tool_call", "id": c["id"], "name": f"scout__{name}", "args": args}
                try:
                    ok, text, images = await s.call(name, args)
                except Exception as e:  # noqa: BLE001
                    ok, text, images = False, f"{type(e).__name__}: {e}", []
                yield _result_event(c["id"], f"scout__{name}", ok, text, images)
                msgs.append({"role": "tool", "tool_call_id": c["id"], "content": text[:20000]})
                pics += images
            if pics:  # chat-completions tool messages carry text only: hand the frames over as a user turn
                msgs.append({"role": "user", "content": [{"type": "text", "text": "Camera images from that tool call:"}] +
                             [{"type": "image_url", "image_url": {"url": f"data:{mt};base64,{d}"}} for mt, d in pics[:4]]})
    yield {"t": "session", "id": sid}
    spoken, screen = split_screen(answer)
    yield {"t": "answer", "text": spoken, "screen": screen}


MODES = {"grok": run_grok, "xai": run_xai, "scripted": run_scripted}


def available_modes() -> dict[str, str | None]:
    """mode -> reason it is unavailable (None = available)."""
    return {"grok": None if grok_binary() else "grok CLI not found",
            "xai": None if os.environ.get("XAI_API_KEY") else "set XAI_API_KEY",
            "scripted": None}

# /// script
# requires-python = ">=3.11"
# dependencies = ["starlette>=0.37", "uvicorn>=0.30", "httpx>=0.27", "mcp>=1.10"]
# ///
"""Scout ops dashboard - LOCAL ONLY. Runs on the owner's Mac, never deployed.

    portless scout-ops uv run ops/serve.py        (or: PORT=8794 uv run ops/serve.py)

Read-only by construction: it opens an SSH local port-forward to the droplet's 127.0.0.1:8787 for the admin MCP,
runs a fixed set of read-only shell commands over SSH (systemctl show, df, free, du, journalctl, sqlite3 -readonly),
and reads DigitalOcean billing/monitoring and Cloudflare subscriptions via doctl / cf. No user input ever reaches a
shell. The admin token is read from the repo .env at startup and never sent to the browser.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opslib
import posthog_dashboard
import request_backlog

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SSH_TARGET = opslib.ssh_target(REPO)
DROPLET_ID = int(os.environ.get("OPS_DROPLET_ID", opslib.DROPLET_ID))
REMOTE_APP = "127.0.0.1:8787"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3"]
FAST_TTL, SLOW_TTL, COST_TTL = 20, 300, 600
MCP_TTL = 60  # the server logs every admin MCP call as an events row; keep our footprint small
KNOWN_TOUCHY = ("nvroads", "az511", "511.idaho", "idaho")  # hosts known to block/throttle us: always highlighted
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

# --------------------------------------------------------------------------- secrets


def _env_token() -> str | None:
    for k in ("RW_ADMIN_TOKEN", "RW_TOKEN"):
        if os.environ.get(k):
            return os.environ[k]
    f = REPO / ".env"
    if f.exists():
        vals = {}
        for line in f.read_text().splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*)", line)
            if m:
                vals[m.group(1)] = m.group(2).strip().strip("'\"")
        return vals.get("RW_ADMIN_TOKEN") or vals.get("RW_TOKEN")
    return None


TOKEN = _env_token()

# --------------------------------------------------------------------------- cache


def _err_text(e: BaseException) -> str:
    """Unwrap (nested) ExceptionGroups so the dashboard shows the real cause, not 'unhandled errors in a TaskGroup'."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return f"{type(e).__name__}: {e}"[:300]


class Cache:
    def __init__(self):
        self.d: dict[str, tuple[float, object]] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    async def get(self, key: str, ttl: float, fn):
        hit = self.d.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            hit = self.d.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            try:
                val = await fn()
            except Exception as e:  # noqa: BLE001 - every section degrades on its own
                val = {"error": _err_text(e)}
            self.d[key] = (time.time(), val)
            return val


CACHE = Cache()

# --------------------------------------------------------------------------- subprocess helpers


async def run(cmd: list[str], timeout: float = 40, cwd: str | None = None, env: dict | None = None) -> tuple[int, str, str]:
    p = await asyncio.create_subprocess_exec(*cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except TimeoutError:
        p.kill()
        return 124, "", "timeout"
    return p.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


async def ssh(script: str, timeout: float = 40) -> str:
    """Run a fixed read-only script on the droplet. `script` is always a constant from this file."""
    rc, out, err = await run(["ssh", *SSH_OPTS, SSH_TARGET, script], timeout)
    if rc != 0 and not out:
        raise RuntimeError(f"ssh failed ({rc}): {err.strip()[:200]}")
    return out


# --------------------------------------------------------------------------- SSH tunnel to the admin MCP


class Tunnel:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.lock = asyncio.Lock()  # concurrent sections must not each spawn their own ssh -L

    def _free_port(self) -> int:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    async def ensure(self) -> int:
        async with self.lock:
            return await self._ensure()

    async def _ensure(self) -> int:
        if self.proc and self.proc.poll() is None:
            return self.port
        self.port = self._free_port()
        self.proc = subprocess.Popen(
            ["ssh", *SSH_OPTS, "-o", "ExitOnForwardFailure=yes", "-N", "-L", f"127.0.0.1:{self.port}:{REMOTE_APP}", SSH_TARGET],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):  # wait up to ~10 s for the forward to accept connections
            await asyncio.sleep(0.2)
            if self.proc.poll() is not None:
                raise RuntimeError("ssh tunnel exited")
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", self.port), 0.5):
                return self.port
        raise RuntimeError("ssh tunnel did not come up")

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            with contextlib.suppress(Exception):
                self.proc.wait(5)


TUNNEL = Tunnel()
MCP_LOCK = asyncio.Lock()  # one admin MCP session at a time: concurrent sessions over the tunnel fail


async def mcp_session_calls(calls: list[tuple[str, dict]]) -> dict:
    """Open one admin MCP session over the tunnel, list tools, call each (name, args) that exists.
    Returns {"tools": [...], "results": {name: text | None}, "error"?: str}."""
    try:
        from mcp.client.streamable_http import streamable_http_client as _client
        new_api = True
    except ImportError:  # older mcp
        from mcp.client.streamable_http import streamablehttp_client as _client
        new_api = False
    if not TOKEN:
        return {"tools": [], "results": {}, "error": "RW_ADMIN_TOKEN not found in .env"}
    async with MCP_LOCK:
        return await _mcp_session(calls, _client, new_api)


async def _mcp_session(calls: list[tuple[str, dict]], _client, new_api: bool) -> dict:
    from mcp import ClientSession
    port = await TUNNEL.ensure()
    url = f"http://127.0.0.1:{port}/admin/mcp"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    out: dict = {"tools": [], "results": {}}
    if new_api:
        cm = _client(url, http_client=httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(30, read=60)))
    else:
        cm = _client(url, headers=headers)
    async with cm as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as s:
            await s.initialize()
            tools = await s.list_tools()
            names = [t.name for t in tools.tools]
            out["tools"] = names
            for name, args in calls:
                if name not in names:
                    out["results"][name] = None
                    continue
                r = await s.call_tool(name, args)
                txt = "\n".join(getattr(c, "text", "") for c in r.content)
                out["results"][name] = txt
    return out


def _json_or_text(t: str | None):
    if t is None:
        return None
    try:
        return json.loads(t)
    except (json.JSONDecodeError, TypeError):
        return t


JOB_TOOL_RX = re.compile(r"^(job|jobs|queue|huey)_?(status|queue|report)?$|^(job_status|queue_status|jobs_status)$")


async def mcp_overview() -> dict:
    tools = (await mcp_session_calls([]))["tools"]
    job_tools = [t for t in tools if JOB_TOOL_RX.match(t)]
    calls = [("machine_health", {})] + [(t, {}) for t in job_tools]
    r = await mcp_session_calls(calls)
    return {"tools": r["tools"], "machine_health": _json_or_text(r["results"].get("machine_health")),
            "jobs_tool": job_tools[0] if job_tools else None,
            "jobs": _json_or_text(r["results"].get(job_tools[0])) if job_tools else None}


# --------------------------------------------------------------------------- remote read-only scripts

UNIT_GLOBS = "'route-watch*' 'scout*' 'caddy*' 'cloudflared*'"
FAST_SCRIPT = f"""
D=/var/lib/scout; [ -d $D ] || D=/var/lib/route-watch
echo "@@datadir"; echo $D
echo "@@units"; systemctl list-units --all --no-legend --plain {UNIT_GLOBS} 2>/dev/null | awk '{{print $1}}'
for u in $(systemctl list-units --all --no-legend --plain {UNIT_GLOBS} 2>/dev/null | awk '{{print $1}}'); do
  echo "@@show $u"
  systemctl show "$u" -p Id,Description,ActiveState,SubState,Result,ActiveEnterTimestamp,NRestarts,MemoryCurrent,LastTriggerUSec,NextElapseUSecRealtime 2>/dev/null
done
echo "@@df"; df -P -k -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs 2>/dev/null
echo "@@free"; free -m
echo "@@loadavg"; cat /proc/loadavg
echo "@@nproc"; nproc
echo "@@uptime"; cat /proc/uptime
echo "@@journal"; journalctl -p warning -n 50 --no-pager -o short-iso -u 'route-watch*' -u 'scout*' 2>/dev/null
echo "@@jobsdb"
if [ -f $D/jobs.db ] && command -v sqlite3 >/dev/null; then
  sqlite3 -readonly -separator '|' $D/jobs.db "SELECT 'table',name FROM sqlite_master WHERE type='table'" 2>&1
  for t in task schedule; do sqlite3 -readonly -separator '|' $D/jobs.db "SELECT '$t',queue,count(*) FROM $t GROUP BY queue" 2>/dev/null; done
else echo "absent"; fi
"""
SLOW_SCRIPT = """
D=/var/lib/scout; [ -d $D ] || D=/var/lib/route-watch
echo "@@du"; du -sk $D/frames $D/*.db $D/*.db-wal $D/backup $D/jobs.db 2>/dev/null
for m in $(findmnt -rn -o TARGET -t ext4,xfs | grep '^/mnt/'); do du -sk "$m"/* 2>/dev/null | sort -rn | head -5; done
echo "@@datadir_mount"; findmnt -T $D -no TARGET,SOURCE
"""


def parse_fast(text: str) -> dict:
    sec = opslib.split_sections(text)
    units = []
    for k, v in sec.items():
        if k.startswith("show "):
            u = opslib.parse_systemctl_show(v)
            mem = u.get("MemoryCurrent", "")
            units.append({"unit": u.get("Id", k[5:]), "description": u.get("Description", ""),
                          "active": u.get("ActiveState"), "sub": u.get("SubState"), "result": u.get("Result"),
                          "since": u.get("ActiveEnterTimestamp") or None, "restarts": int(u.get("NRestarts") or 0),
                          "memory_mb": round(int(mem) / 2**20, 1) if mem.isdigit() else None,
                          "last_trigger": (u.get("LastTriggerUSec") or None) if u.get("LastTriggerUSec") not in ("", "n/a", "0") else None,
                          "next": u.get("NextElapseUSecRealtime") or None})
    units.sort(key=lambda u: (u["unit"].endswith(".timer"), u["unit"]))
    df = [d for d in opslib.parse_df(sec.get("df", "")) if d["mount"] == "/" or d["mount"].startswith("/mnt/")]
    load = sec.get("loadavg", "0 0 0").split()
    queues: dict = {}
    tables = []
    for line in sec.get("jobsdb", "").splitlines():
        p = line.split("|")
        if p[0] == "table" and len(p) > 1:
            tables.append(p[1])
        elif p[0] in ("task", "schedule") and len(p) == 3:
            queues.setdefault(p[1], {})[p[0]] = int(p[2])
    jobsdb = None if sec.get("jobsdb", "").strip() == "absent" else {"tables": tables, "queues": queues}
    journal = [opslib.redact(x) for x in sec.get("journal", "").splitlines() if x.strip() and not x.startswith("-- ")]
    try:
        up = float(sec.get("uptime", "0").split()[0])
    except (ValueError, IndexError):
        up = None
    return {"datadir": sec.get("datadir", "").strip(), "units": units, "df": df, "free": opslib.parse_free(sec.get("free", "")),
            "load": [float(x) for x in load[:3]], "nproc": int(sec.get("nproc", "1").strip() or 1), "uptime_s": up,
            "journal": journal[-50:], "jobsdb": jobsdb}


def parse_slow(text: str) -> dict:
    sec = opslib.split_sections(text)
    du = []
    for line in sec.get("du", "").splitlines():
        p = line.split("\t", 1)
        if len(p) == 2 and p[0].isdigit():
            du.append({"path": p[1], "mb": round(int(p[0]) / 1024, 1)})
    return {"du": du, "datadir_mount": sec.get("datadir_mount", "").strip()}


async def remote_fast():
    return parse_fast(await ssh(FAST_SCRIPT))


async def remote_slow():
    return parse_slow(await ssh(SLOW_SCRIPT, timeout=120))


# --------------------------------------------------------------------------- DigitalOcean / Cloudflare


async def doctl_json(*args: str):
    rc, out, err = await run(["doctl", *args, "-o", "json"], 60, cwd="/tmp")
    if rc != 0:
        raise RuntimeError(f"doctl {' '.join(args[:3])}: {err.strip()[:200]}")
    return json.loads(out)


def _do_token() -> str | None:
    for p in (Path.home() / "Library/Application Support/doctl/config.yaml", Path.home() / ".config/doctl/config.yaml"):
        if p.exists():
            ctx, toks = "default", {}
            text = p.read_text()
            m = re.search(r"^context:\s*(\S+)", text, re.MULTILINE)
            if m:
                ctx = m.group(1)
            m = re.search(r"^access-token:\s*(\S+)", text, re.MULTILINE)
            if m:
                toks["default"] = m.group(1)
            for name, tok in re.findall(r"^\s{2}(\S+):\s*(dop_v1_\S+)", text, re.MULTILINE):
                toks[name] = tok
            return toks.get(ctx) or toks.get("default")
    return None


async def do_metrics(hours: int = 24) -> dict:
    tok = _do_token()
    if not tok:
        return {"error": "no doctl token"}
    end = int(time.time())
    start = end - hours * 3600
    base = "https://api.digitalocean.com/v2/monitoring/metrics/droplet/"
    params = {"host_id": str(DROPLET_ID), "start": str(start), "end": str(end)}
    names = ["memory_total", "memory_available", "cpu", "filesystem_free", "filesystem_size", "load_1"]
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {tok}"}, timeout=30) as c:
        rs = await asyncio.gather(*(c.get(base + n, params=params) for n in names), return_exceptions=True)
    data = {}
    for n, r in zip(names, rs):
        data[n] = r.json() if isinstance(r, httpx.Response) and r.status_code == 200 else {}
    mem = opslib.mem_used_pct_series(data["memory_total"], data["memory_available"])
    cpu = opslib.cpu_busy_pct_series(data["cpu"])
    disk = opslib.fs_used_pct_series(data["filesystem_free"], data["filesystem_size"], "/")
    load = [float(v) for s in (data["load_1"].get("data") or {}).get("result", []) for _, v in s.get("values", [])]

    def summ(v):
        return {"p95": _r(opslib.percentile(v, 95)), "max": _r(max(v) if v else None), "n": len(v),
                "spark": [round(x, 1) for x in v[-96:]]}
    return {"hours": hours, "mem": summ(mem), "cpu": summ(cpu), "disk": summ(disk), "load1": summ(load)}


def _r(x, n=1):
    return None if x is None else round(x, n)


async def cf_info() -> dict:
    """Cloudflare: Workers Paid subscription + any scout worker. Runs from /tmp without the repo's stale token."""
    if not shutil.which("cf"):
        return {"error": "cf CLI not installed"}
    env = {k: v for k, v in os.environ.items() if k not in ("CLOUDFLARE_API_TOKEN", "CF_API_TOKEN")}

    def parse(out: str):
        i = out.find("[")
        return json.loads(out[i:]) if i >= 0 else []
    _, subs, _ = await run(["cf", "accounts", "subscriptions", "get"], 45, cwd="/tmp", env=env)
    _, scripts, _ = await run(["cf", "workers", "scripts", "search"], 45, cwd="/tmp", env=env)
    res: dict = {}
    try:
        s = parse(subs)
        wp = [x for x in s if (x.get("rate_plan") or {}).get("id") == "workers_paid" and x.get("state") == "Paid"]
        res["workers_paid"] = bool(wp)
        res["workers_paid_price"] = float(wp[0].get("price") or 5) if wp else 0
        res["paid_subscriptions"] = [{"plan": (x.get("rate_plan") or {}).get("public_name") or (x.get("rate_plan") or {}).get("id"),
                                      "price": x.get("price")} for x in s if (x.get("price") or 0) > 0]
    except (json.JSONDecodeError, ValueError) as e:
        res["error"] = f"subscriptions: {e}"
    with contextlib.suppress(json.JSONDecodeError, ValueError):
        res["scout_workers"] = [x.get("script_name") for x in parse(scripts) if "scout" in (x.get("script_name") or "")]
    return res


async def do_account() -> dict:
    bal, drop, vols, sizes = await asyncio.gather(
        doctl_json("balance", "get"), doctl_json("compute", "droplet", "get", str(DROPLET_ID)),
        doctl_json("compute", "volume", "list"), doctl_json("compute", "size", "list"))
    d = drop[0] if isinstance(drop, list) else drop
    region = d["region"]["slug"]
    region_sizes = set(d["region"].get("sizes") or [])
    vols = [v for v in vols if DROPLET_ID in (v.get("droplet_ids") or [])]
    sz = [{"slug": s["slug"], "memory": s["memory"], "vcpus": s["vcpus"], "disk": s["disk"],
           "price_monthly": float(s["price_monthly"]), "available": s.get("available", True)}
          for s in sizes if (not region_sizes or s["slug"] in region_sizes) and region in (s.get("regions") or [region])]
    return {"balance": bal, "droplet": {"name": d["name"], "slug": d["size_slug"], "status": d["status"], "region": region,
                                        "memory": d["memory"], "vcpus": d["vcpus"], "disk": d["disk"],
                                        "price_monthly": float(d["size"]["price_monthly"]),
                                        "backups": "backups" in (d.get("features") or []),
                                        "features": d.get("features") or []},
            "volumes": [{"name": v["name"], "id": v["id"], "size_gb": v["size_gigabytes"],
                         "price_monthly": round(0.10 * v["size_gigabytes"], 2)} for v in vols],
            "sizes": sz}


# --------------------------------------------------------------------------- endpoints


async def api_overview(_: Request):
    fast, slow, mcp = await asyncio.gather(CACHE.get("fast", FAST_TTL, remote_fast), CACHE.get("slow", SLOW_TTL, remote_slow),
                                           CACHE.get("mcp", MCP_TTL, mcp_overview))
    mh = mcp.get("machine_health") if isinstance(mcp, dict) else None
    if isinstance(mh, dict):
        mh = {k: v for k, v in mh.items() if k != "upstream_usage"}  # shown in /api/usage
        if isinstance(mh.get("recent_errors_warnings"), list):
            for e in mh["recent_errors_warnings"]:
                if isinstance(e, dict) and isinstance(e.get("msg"), str):
                    e["msg"] = opslib.redact(e["msg"])
    return JSONResponse({"generated": time.time(), "remote": fast, "storage": slow, "health": mh,
                         "mcp_error": mcp.get("error") if isinstance(mcp, dict) else None,
                         "admin_tools": mcp.get("tools") if isinstance(mcp, dict) else None,
                         "jobs_tool": mcp.get("jobs_tool") if isinstance(mcp, dict) else None,
                         "jobs": mcp.get("jobs") if isinstance(mcp, dict) else None})




async def api_events(request: Request):
    level = request.query_params.get("level", "").lower()
    level = level if re.fullmatch(r"-?[a-z]{1,16}", level) else ""
    sql = "SELECT ts, level, source, msg FROM events"
    if level.startswith("-"):
        sql += f" WHERE level != '{level[1:]}'"  # [a-z]{1,16} only
    elif level:
        sql += f" WHERE level = '{level}'"
    sql += " ORDER BY ts DESC LIMIT 100"

    async def fetch():
        r = await mcp_session_calls([("query_database", {"sql": sql})])
        rows = _json_or_text(r["results"].get("query_database"))
        if not isinstance(rows, list):
            return {"error": str(rows)[:300] if rows else r.get("error", "query_database unavailable"), "events": []}
        for e in rows:
            e["msg"] = opslib.redact(str(e.get("msg", "")))
        return {"events": rows}
    return JSONResponse(await CACHE.get(f"events:{level}", MCP_TTL, fetch))


def _touchy(host: str) -> bool:
    return any(k in host for k in KNOWN_TOUCHY)


async def api_usage(_: Request):
    async def fetch():
        r = await mcp_session_calls([("usage_report", {}), ("machine_health", {})])
        u = _json_or_text(r["results"].get("usage_report"))
        if isinstance(u, dict) and "hosts" in u:
            hosts = []
            for h, e in u["hosts"].items():
                e = dict(e)
                e["host"] = h
                e["touchy"] = _touchy(h)
                # Local refusals (negative cache, caps) are politeness, not a block. A known WAF block that we are
                # backing off from is the intended state; it is only a problem while we keep hitting the host.
                e["known_blocked"] = h in request_backlog.WAF_BLOCKED
                if e["known_blocked"]:
                    e["blocked"] = not e.get("backing_off") and bool(e.get("s403"))
                else:
                    e["blocked"] = bool(e.get("backing_off") or e.get("s403") or e.get("s429"))
                hosts.append(e)
            return {"source": "usage_report", "hosts": hosts, "open_meteo": u.get("open_meteo"), "totals": u.get("totals"),
                    "days": u.get("days"), "camera_queue": u.get("camera_queue")}
        mh = _json_or_text(r["results"].get("machine_health"))
        last = mh.get("upstream_requests_last_hour") if isinstance(mh, dict) else None
        agg: dict[str, dict] = {}
        for key, n in (last or {}).items():  # keys look like "host net" / "host cache" / "host err" / "host negcache"
            h, _, kind = key.rpartition(" ") if " " in key else (key, "", "net")
            e = agg.setdefault(h, {"host": h, "touchy": _touchy(h)})
            e[kind] = e.get(kind, 0) + (n if isinstance(n, (int, float)) else 0)
        for e in agg.values():
            e["known_blocked"] = e["host"] in request_backlog.WAF_BLOCKED
            e["blocked"] = bool(e.get("err")) and e.get("err", 0) >= max(1, e.get("net", 0)) * 0.5
        hosts = sorted(agg.values(), key=lambda e: -sum(v for k, v in e.items() if isinstance(v, (int, float))))
        why = "usage_report tool not deployed yet" if r["results"].get("usage_report") is None else str(u)[:200]
        return {"source": "machine_health.upstream_requests_last_hour", "waiting": why, "hosts": hosts}
    return JSONResponse(await CACHE.get("usage", MCP_TTL, fetch))


async def api_cost(_: Request):
    acct, cf = await asyncio.gather(CACHE.get("do", COST_TTL, do_account), CACHE.get("cf", COST_TTL, cf_info))
    if "error" in acct:
        return JSONResponse({"error": acct["error"], "cloudflare": cf})
    d = acct["droplet"]
    lines = [{"name": f"Droplet {d['name']} ({d['slug']})", "monthly": d["price_monthly"]}]
    if d["backups"]:
        lines.append({"name": "Droplet backups (20%)", "monthly": round(d["price_monthly"] * 0.2, 2)})
    for v in acct["volumes"]:
        lines.append({"name": f"Volume {v['name']} ({v['size_gb']} GB)", "monthly": v["price_monthly"]})
    if isinstance(cf, dict) and cf.get("workers_paid"):
        lines.append({"name": "Cloudflare Workers Paid", "monthly": cf.get("workers_paid_price", 5),
                      "note": "account-wide plan, shared with other projects"})
    lines.append({"name": "PostHog", "monthly": 0, "note": "free under 1M events/month"})
    mtd = None
    with contextlib.suppress(Exception):
        mtd = float(acct["balance"]["month_to_date_usage"])
    out = opslib.project_cost(mtd, lines)
    out["do_balance"] = {k: acct["balance"].get(k) for k in ("month_to_date_usage", "account_balance", "generated_at")}
    out["cloudflare"] = cf
    return JSONResponse(out)


async def api_scaling(_: Request):
    acct, met, fast, mcp = await asyncio.gather(CACHE.get("do", COST_TTL, do_account), CACHE.get("metrics", SLOW_TTL, do_metrics),
                                                CACHE.get("fast", FAST_TTL, remote_fast), CACHE.get("mcp", MCP_TTL, mcp_overview))
    if "error" in acct:
        return JSONResponse({"error": acct["error"]})
    m = {"mem_p95": (met.get("mem") or {}).get("p95"), "cpu_p95": (met.get("cpu") or {}).get("p95"),
         "disk_p95": (met.get("disk") or {}).get("p95")}
    if isinstance(fast, dict) and "free" in fast:
        m["swap_pct"] = (fast["free"].get("swap") or {}).get("pct")
        vols = [d for d in fast.get("df", []) if d["mount"].startswith("/mnt/")]
        if vols:
            m["volume_pct"] = max(v["pct"] for v in vols)
        if m["disk_p95"] is None:
            m["disk_p95"] = next((d["pct"] for d in fast.get("df", []) if d["mount"] == "/"), None)
    mh = mcp.get("machine_health") if isinstance(mcp, dict) else None
    if isinstance(mh, dict) and mh.get("disk_days_until_full") is not None:
        m["disk_days_until_full"] = mh["disk_days_until_full"]
    d = acct["droplet"]
    rec = opslib.recommend(m, {k: d[k] for k in ("slug", "memory", "vcpus", "disk", "price_monthly")}, acct["sizes"],
                           droplet_id=DROPLET_ID)
    return JSONResponse({"metrics": m, "series": met, "recommendation": rec,
                         "region_sizes": sorted({s["slug"] for s in acct["sizes"] if s["slug"].startswith("s-")})})


BACKLOG_MD_EVERY_S = 3600
_backlog_md_at = [0.0]


async def api_backlog(_: Request):
    """Failing upstream requests (ops/request_backlog.py): groups from the droplet + the decisions in
    docs/REQUEST_BACKLOG.md. Rewrites that file at most hourly so the backlog stays current in the background."""
    async def fetch():
        write = time.time() - _backlog_md_at[0] > BACKLOG_MD_EVERY_S
        out = await asyncio.to_thread(request_backlog.refresh, write)
        if write:
            _backlog_md_at[0] = time.time()
        for e in out["items"]:
            e["example"] = opslib.redact(e.get("example", ""))
        return out
    return JSONResponse(await CACHE.get("backlog", SLOW_TTL, fetch))


async def api_feedback(_: Request):
    """Latest open user reports (report_issue / request_route / request_data) via the admin list_feedback tool.
    Contact details and anonymous ids never reach the browser."""
    async def fetch():
        r = await mcp_session_calls([("list_feedback", {"status": "open", "limit": 20})])
        d = _json_or_text(r["results"].get("list_feedback"))
        if not isinstance(d, dict):
            return {"error": str(d)[:300] if d else r.get("error", "list_feedback not deployed yet"), "items": []}
        for e in d.get("items", []):
            e.pop("contact", None)
            e.pop("anon_id", None)
            e["message"] = opslib.redact(str(e.get("message", "")))
        return d
    return JSONResponse(await CACHE.get("feedback", MCP_TTL, fetch))


ANALYTICS_TTL = 300


async def api_analytics(_: Request):
    """Headline usage numbers (24 h). From PostHog's query API when a personal key and SCOUT_POSTHOG_PROJECT_ID are
    set (ops/posthog_dashboard.py), else from the droplet's own client_log via the admin MCP (anonymous ids only)."""
    async def fetch():
        key, project = posthog_dashboard.personal_key(), posthog_dashboard.project_id()
        if key and project:
            out = await asyncio.to_thread(posthog_dashboard.headline, key, project)
            return {"source": "posthog", "project": project, **out}
        sql = ("SELECT name AS tool, COUNT(*) AS calls, SUM(1 - ok) AS errors, COUNT(DISTINCT client) AS clients "
               "FROM client_log WHERE kind = 'tool' AND ts > strftime('%s','now') - 86400 AND client LIKE 'anon:%' "
               "GROUP BY name ORDER BY calls DESC LIMIT 20")
        r = await mcp_session_calls([("query_database", {"sql": sql})])
        rows = _json_or_text(r["results"].get("query_database"))
        if not isinstance(rows, list):
            return {"source": "droplet client_log", "error": str(rows)[:300] if rows else r.get("error", "query_database unavailable")}
        return {"source": "droplet client_log (public MCP only; set SCOUT_POSTHOG_PROJECT_ID for PostHog numbers)",
                "mcp_calls_24h": sum(int(x.get("calls") or 0) for x in rows),
                "mcp_errors_24h": sum(int(x.get("errors") or 0) for x in rows),
                "tools_24h": [{"tool": x.get("tool"), "client": "-", "calls": x.get("calls")} for x in rows]}
    return JSONResponse(await CACHE.get("analytics", ANALYTICS_TTL, fetch))


async def index(_: Request):
    return FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})


async def favicon(_: Request):
    from starlette.responses import Response
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><circle cx="8" cy="8" r="7" fill="#2f6f4f"/>'
           '<path d="M4 8h2l1-3 2 6 1-3h2" stroke="#fff" stroke-width="1.4" fill="none"/></svg>')
    return Response(svg, media_type="image/svg+xml")


@contextlib.asynccontextmanager
async def lifespan(app):
    yield
    TUNNEL.close()


class LocalOnly:
    """Reject requests whose Host header isn't local (blocks DNS-rebinding pages from reading the API)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            host = dict(scope.get("headers") or []).get(b"host", b"").decode().lower()
            name = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
            if not (name in ("127.0.0.1", "localhost", "[::1]") or name.endswith(".localhost")):
                from starlette.responses import PlainTextResponse
                return await PlainTextResponse("local only", 403)(scope, receive, send)
        return await self.app(scope, receive, send)


app = Starlette(routes=[Route("/", index), Route("/favicon.ico", favicon), Route("/favicon.svg", favicon),
                        Route("/api/overview", api_overview), Route("/api/events", api_events),
                        Route("/api/usage", api_usage), Route("/api/cost", api_cost), Route("/api/scaling", api_scaling),
                        Route("/api/backlog", api_backlog), Route("/api/feedback", api_feedback),
                        Route("/api/analytics", api_analytics)],
                lifespan=lifespan)
app.add_middleware(LocalOnly)  # type: ignore[arg-type]


def main():
    host = os.environ.get("HOST", "127.0.0.1")
    if host not in LOCAL_HOSTS:
        sys.exit(f"refusing to bind {host!r}: the ops dashboard is local-only (127.0.0.1)")
    host = "127.0.0.1"
    port = int(os.environ.get("PORT", "8794"))
    print(f"scout ops: http://127.0.0.1:{port}  (ssh {SSH_TARGET}, droplet {DROPLET_ID})", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()

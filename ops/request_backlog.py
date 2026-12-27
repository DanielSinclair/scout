# /// script
# requires-python = ">=3.11"
# ///
"""Backlog of failing upstream web requests - LOCAL ONLY, read-only on the droplet.

    uv run ops/request_backlog.py            # refresh docs/REQUEST_BACKLOG.md (+ ops/request_backlog.json)
    uv run ops/request_backlog.py --print    # also print the open items

Reads, over SSH with fixed read-only commands, the last 24 h of:
  - .cache/failures/YYYY-MM-DD.jsonl  (every failed upstream attempt, written by tools/lib.py get(); URLs redacted)
  - .cache/usage/YYYY-MM-DD.json      (per-host status counters: catches hosts whose failures predate the log)
  - .cache/hosts/<host>               (back-off state: cool-until, 403 streak)
and groups failures by host + URL pattern + kind (403 / 404 / 429 / 5xx / timeout / other).

docs/REQUEST_BACKLOG.md keeps four sections (Open, Investigating, Resolved, Won't fix). Each item has an id comment;
on re-run its section and its Cause / Decision / Notes lines are kept as written by a human, only the counts change.
New items land in Open (or Won't fix when the host is a known WAF block). Items no longer failing stay where they are
with "not seen in the last 24 h", so a Resolved item that fails again is flagged "RECURRING".
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opslib  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
MD = REPO / "docs" / "REQUEST_BACKLOG.md"
JSON_OUT = HERE / "request_backlog.json"
SSH_TARGET = opslib.ssh_target(REPO)
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
APP = "/opt/route-watch/app"
SECTIONS = ["Open", "Investigating", "Resolved", "Won't fix"]
# Hosts whose WAF refuses this server's IP: never evaded, only backed off (see docs/511_ACCESS.md).
WAF_BLOCKED = {"www.nvroads.com": "NDOT", "www.az511.com": "ADOT", "511.idaho.gov": "ITD"}
WAF_DECISION = "Won't fix: blocked; see docs/511_ACCESS.md. Provider is blocked_from_server and lib.get backs off the host (1 h doubling to 24 h after 3 straight 403s)."

# Runs on the droplet (python3 from stdin, argv = app dir). Read-only: opens files for reading only.
REMOTE = r'''
import json, os, sys, time, glob
app = sys.argv[1]; now = time.time(); since = now - 86400
day = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t))
days = sorted({day(now), day(since)})
fails = []
for d in days:
    p = os.path.join(app, ".cache", "failures", d + ".jsonl")
    try:
        for line in open(p):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("ts", 0) >= since:
                fails.append(r)
    except OSError:
        pass
usage = {}
for d in days:
    try:
        usage[d] = json.load(open(os.path.join(app, ".cache", "usage", d + ".json")))
    except (OSError, ValueError):
        pass
hosts = {}
for p in glob.glob(os.path.join(app, ".cache", "hosts", "*")):
    try:
        st = json.loads(open(p).read() or "{}")
    except (OSError, ValueError):
        continue
    hosts[os.path.basename(p)] = {k: st.get(k) for k in ("cool", "deny_n")}
events = []
try:
    import sqlite3
    db = sqlite3.connect("file:" + os.environ.get("RW_DATA", "/var/lib/route-watch") + "/route_watch.db?mode=ro", uri=True)
    events = db.execute("SELECT source, msg, count(*), min(ts), max(ts) FROM events WHERE level='error' AND ts >= ? "
                        "GROUP BY source, msg", (since,)).fetchall()
except Exception as e:
    events = [["backlog", "events unreadable: %s" % e, 1, now, now]]
print(json.dumps({"now": now, "fails": fails, "usage": usage, "hosts": hosts, "events": events}))
'''


def fetch_remote() -> dict:
    p = subprocess.run(["ssh", *SSH_OPTS, SSH_TARGET, f"python3 - {APP}"], input=REMOTE, capture_output=True, text=True,
                       timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"ssh failed ({p.returncode}): {p.stderr.strip()[:200]}")
    return json.loads(p.stdout)


_ID_SEG = re.compile(r"^(?:\d+|[0-9a-f]{8,}|[0-9a-f-]{32,36}|[A-Za-z0-9_-]{24,})$", re.I)


def pattern(url: str) -> str:
    """https://h/x/12345/img.jpg?t=1 -> /x/{id}/img.jpg ; digits-in-names kept short (d03, ccStatusD03.json)."""
    path = re.sub(r"^[a-z]+://[^/]+", "", url).split("?")[0] or "/"
    segs = ["{id}" if _ID_SEG.match(s) else re.sub(r"\d{4,}", "{n}", s) for s in path.split("/")]
    p = "/".join(segs)
    return p if len(p) <= 120 else p[:117] + "..."


def kind_of(k: str) -> str:
    if k.isdigit():
        c = int(k)
        return "5xx" if c >= 500 else k
    return "timeout" if "timeout" in k.lower() or "Timeout" in k else k


def group(data: dict) -> list[dict]:
    items: dict[str, dict] = {}
    for r in data.get("fails", []):
        host, k = r.get("host", "?"), kind_of(str(r.get("kind", "other")))
        pat = pattern(r.get("url", ""))
        iid = f"{host}|{pat}|{k}"
        e = items.setdefault(iid, {"id": iid, "host": host, "pattern": pat, "kind": k, "count": 0, "first": r["ts"],
                                   "last": r["ts"], "example": r.get("url", ""), "err": r.get("err", "")})
        e["count"] += 1
        e["first"], e["last"] = min(e["first"], r["ts"]), max(e["last"], r["ts"])
        if r["ts"] >= e["last"]:
            e["example"], e["err"] = r.get("url", ""), r.get("err", "")
    logged_hosts = {e["host"] for e in items.values()}
    # Hosts with error counters in the usage ledger but no per-URL log (failures before the log existed).
    agg: dict[str, dict] = {}
    for d, hosts in (data.get("usage") or {}).items():
        for h, e in hosts.items():
            a = agg.setdefault(h, {})
            for k in ("s403", "s429", "s5xx", "neterr"):
                a[k] = a.get(k, 0) + int(e.get(k, 0) or 0)
            a["s4xx_other"] = a.get("s4xx_other", 0) + int(e.get("s4xx", 0) or 0) - int(e.get("s403", 0) or 0) - int(e.get("s429", 0) or 0)
    for h, a in agg.items():
        if h in logged_hosts:
            continue
        for k, label in (("s403", "403"), ("s429", "429"), ("s5xx", "5xx"), ("neterr", "timeout"), ("s4xx_other", "4xx")):
            if a.get(k, 0) > 0:
                iid = f"{h}|*|{label}"
                items[iid] = {"id": iid, "host": h, "pattern": "*", "kind": label, "count": a[k], "first": None, "last": None,
                              "example": "", "err": "from usage ledger (today+yesterday UTC); no per-URL log yet"}
    # Error rows in the events table (collector/tool failures; route keys folded so one cause is one item).
    if not items:
        for src, msg, n, t0, t1 in data.get("events") or []:
            m = re.match(r"^([\w-]{1,24}): (.*)$", msg or "")
            pat = f"{{key}}: {m.group(2)}" if m else (msg or "")
            code = re.search(r"\b(403|404|410|429|5\d\d)\b", pat)
            pat = re.sub(r"\d{5,}", "{n}", pat)[:120]
            k = kind_of(code.group(1)) if code else ("timeout" if "timed out" in pat.lower() else "error")
            host = f"events:{src}"
            bo = re.search(r"([a-z0-9.-]+\.[a-z]{2,}) asked us to back off", pat)
            if bo:  # refused locally during a back-off: no request reached the host
                host, pat, k = bo.group(1), f"(local back-off refusal, from {src})", "backed-off"
            iid = f"events:{src}|{pat}|{k}" if not bo else f"{host}|{pat}|{k}"
            e = items.setdefault(iid, {"id": iid, "host": host, "pattern": pat, "kind": k, "count": 0, "first": t0,
                                       "last": t1, "example": "", "err": "from the events table (no per-URL log on this build yet)"})
            e["count"] += n
            e["first"], e["last"] = min(e["first"], t0), max(e["last"], t1)
    st = data.get("hosts") or {}
    now = data.get("now", time.time())
    for e in items.values():
        h = st.get(re.sub(r"[^a-z0-9.-]", "_", e["host"].lower())) or {}
        cool = float(h.get("cool") or 0)
        e["backing_off_until"] = cool if cool > now else None
        e["deny_streak"] = h.get("deny_n")
    return sorted(items.values(), key=lambda e: -e["count"])


# ------------------------------------------------------------------ markdown (human notes preserved)

_ITEM = re.compile(r"^### (.+?)\s*<!-- id: (.+?) -->\s*$")
_KEEP = ("- Cause:", "- Decision:", "- Notes:", "- Fix:")


def parse_md(text: str) -> dict[str, dict]:
    """{id: {"section", "keep": [human lines]}} from an existing backlog file."""
    out, section, cur = {}, None, None
    for line in text.splitlines():
        if line.startswith("## "):
            section, cur = line[3:].strip(), None
            continue
        m = _ITEM.match(line)
        if m:
            cur = out.setdefault(m.group(2), {"section": section, "keep": []})
            continue
        if cur is not None and (line.startswith(_KEEP) or (line.startswith("  ") and cur["keep"])):
            cur["keep"].append(line)
    return out


def _t(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(ts)) if ts else "-"


def default_section(e: dict) -> tuple[str, list[str]]:
    if e["kind"] == "backed-off":
        return "Won't fix", ["- Cause: Scout itself refused these calls while the host is in back-off; nothing reached the upstream.",
                             "- Decision: Expected while blocked. Disappears once the deployed build skips blocked_from_server providers quietly."]
    if e["host"] in WAF_BLOCKED and (e["kind"] in ("403", "timeout") or "wzdx" not in e["pattern"].lower()):
        return "Won't fix", [f"- Cause: {WAF_BLOCKED[e['host']]} WAF refuses the droplet's IP (403), confirmed by hand.",
                             f"- Decision: {WAF_DECISION}"]
    return "Open", ["- Cause: (to investigate)", "- Decision: (pending)"]


def render(items: list[dict], prev: dict[str, dict], now: float) -> tuple[str, list[dict]]:
    by_sec: dict[str, list[tuple[dict, list[str]]]] = {s: [] for s in SECTIONS}
    seen = set()
    for e in items:
        seen.add(e["id"])
        p = prev.get(e["id"])
        if p and p["section"] in by_sec:
            sec, keep = p["section"], p["keep"]
            if sec == "Resolved" and e["last"] and now - e["last"] < 3600:
                e["recurring"] = True
        else:
            sec, keep = default_section(e)
        e["section"] = sec
        e["keep"] = keep
        by_sec[sec].append((e, keep))
    for iid, p in prev.items():  # items that stopped failing keep their place and notes
        if iid in seen or p["section"] not in by_sec:
            continue
        host, pat, kind = (iid.split("|") + ["", "", ""])[:3]
        e = {"id": iid, "host": host, "pattern": pat, "kind": kind, "count": 0, "first": None, "last": None, "example": "",
             "err": "", "section": p["section"], "keep": p["keep"], "backing_off_until": None, "quiet": True}
        by_sec[p["section"]].append((e, p["keep"]))
        items.append(e)
    lines = ["# Failing upstream requests - backlog", "",
             f"Generated {_t(now)} by `uv run ops/request_backlog.py` from the droplet's last 24 h of failed upstream attempts "
             "(`.cache/failures/*.jsonl`, written by `tools/lib.py` `get()`), the usage ledger and per-host back-off state.",
             "Edit freely: move an item between sections and write its `- Cause:` / `- Decision:` / `- Notes:` lines; "
             "re-runs keep both and only refresh the counts. The ops dashboard shows the top Open items.", ""]
    for sec in SECTIONS:
        lines += [f"## {sec}", ""]
        rows = by_sec[sec]
        if not rows:
            lines += ["_none_", ""]
        for e, keep in rows:
            tag = " - RECURRING" if e.get("recurring") else ""
            lines.append(f"### `{e['host']}` `{e['pattern']}` - {e['kind']}{tag} <!-- id: {e['id']} -->")
            if e.get("quiet"):
                lines.append("- Last 24 h: not seen")
            else:
                bo = f" - backing off until {_t(e['backing_off_until'])}" if e.get("backing_off_until") else ""
                lines.append(f"- Last 24 h: {e['count']} failures, first {_t(e['first'])}, last {_t(e['last'])}{bo}")
                if e["example"]:
                    lines.append(f"- Example: `{e['example']}` ({e['err'][:120]})")
                elif e["err"]:
                    lines.append(f"- Source: {e['err']}")
            lines += keep + [""]
    return "\n".join(lines).rstrip() + "\n", items


def refresh(write_md: bool = True) -> dict:
    data = fetch_remote()
    items = group(data)
    prev = parse_md(MD.read_text()) if MD.exists() else {}
    text, items = render(items, prev, data["now"])
    if write_md:
        MD.write_text(text)
    out = {"generated": data["now"], "items": [{k: v for k, v in e.items() if k != "keep"} | {
        "decision": next((ln[len("- Decision:"):].strip() for ln in e.get("keep", []) if ln.startswith("- Decision:")), ""),
        "cause": next((ln[len("- Cause:"):].strip() for ln in e.get("keep", []) if ln.startswith("- Cause:")), "")}
        for e in items]}
    JSON_OUT.write_text(json.dumps(out, indent=1))
    return out


def main():
    out = refresh()
    print(f"wrote {MD} ({len(out['items'])} items)")
    if "--print" in sys.argv:
        for e in out["items"]:
            if e["section"] == "Open":
                print(f"  {e['count']:>5}  {e['kind']:>7}  {e['host']}{e['pattern']}")


if __name__ == "__main__":
    main()

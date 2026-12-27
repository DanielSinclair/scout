#!/usr/bin/env python3
"""Weekly camera-source check (deploy/route-watch-discovery.timer; disabled by default, see docs/CAMERA_SOURCES.md).

What it does, in order, and what it costs upstream:
  1. Catalog diff for every live provider (no upstream requests): reads the cameras table the collector's catalog
     refresh already maintains and compares each state's active camera ids with last week's snapshot (new, removed).
  2. Dead providers (no upstream requests): a usable provider whose last successful camera pull
     (kv catalog_refreshed:<key>) is older than max(3 x catalog_every_h, 72 h), or that has no active cameras.
  3. "needs key" providers: when the key env var is now set, one budgeted camera call (the provider's own limits apply)
     to confirm the key works; otherwise it is listed as still waiting, with its signup URL. Never more than one call.
  4. Disabled providers marked "recheck": true (e.g. SD, whose files were truncated): one budgeted camera call to see
     whether the feed works again. It does not enable anything; it tells the operator.
  5. docs/CAMERA_SOURCES.md is the running source log; its rows are counted by status for the summary, and every
     provider listed as added / needs key there must exist in config/providers.json (a drift warning otherwise).
Then a short Slack summary through RW_SLACK_WEBHOOK (lib.slack_alert) and a JSON report in $RW_DATA/camera_discovery.json.

Run by hand: uv run --script ops/camera_discovery.py [--dry-run] [--no-probe]
"""
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tools"), os.path.join(ROOT, "service")]

SOURCES_MD = os.path.join(ROOT, "docs", "CAMERA_SOURCES.md")
DEAD_MIN_H = 72


def parse_sources(text: str) -> list[dict]:
    """Rows of the log table in docs/CAMERA_SOURCES.md: | date | source | state | cameras | terms | status | notes |."""
    out = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 6 or not re.match(r"\d{4}-\d{2}-\d{2}$", cells[0]):
            continue
        status = cells[5].lower()
        status = "needs key" if status.startswith("needs key") else status.split()[0] if status else ""
        out.append({"date": cells[0], "source": cells[1], "state": cells[2].upper(), "cameras": cells[3],
                    "terms": cells[4], "status": status, "notes": cells[6] if len(cells) > 6 else ""})
    return out


def catalog_diff(c, prev: dict) -> tuple[dict, dict]:
    """({state: {active, new, removed}}, snapshot) from the cameras table vs. last run's {state: [ids]}."""
    now_ids: dict[str, set] = {}
    for r in c.execute("SELECT id, state FROM cameras WHERE active=1"):
        now_ids.setdefault(r["state"], set()).add(r["id"])
    diff = {}
    for st in sorted(set(now_ids) | set(prev)):
        cur, old = now_ids.get(st, set()), set(prev.get(st) or [])
        diff[st] = {"active": len(cur), "new": len(cur - old) if prev else 0, "removed": len(old - cur)}
    return diff, {st: sorted(ids) for st, ids in now_ids.items()}


def dead_providers(c, provs: dict, active: dict, now: float, pmod, store) -> list[dict]:
    out = []
    for key, pv in sorted(provs.items()):
        if key.startswith("_") or pmod.skip_reason(pv) or "cameras" not in pmod.capabilities(pv):
            continue
        every_h = float((pv.get("limits") or {}).get("catalog_every_h") or 24)
        last = float(store.kv_get(c, f"catalog_refreshed:{key}", 0) or 0)
        age_h = (now - last) / 3600 if last else None
        n = sum(active.get(st, {}).get("active", 0) for st in pmod.states_of(key, pv))
        if age_h is None or age_h > max(3 * every_h, DEAD_MIN_H) or n == 0:
            out.append({"provider": key, "label": pv.get("label", key), "active": n,
                        "last_pull_h": round(age_h) if age_h is not None else None})
    return out


def probe(key: str, pv: dict, pmod, u) -> dict:
    """One budgeted camera call. Spends a unit of the provider's own limits first (adapters that don't enforce limits
    themselves get the same guard), then counts what came back."""
    try:
        if pv.get("type") not in ("ibi_api", "cars511x", "carsapi", "arcgis", "chart", "deldot"):
            u.reserve(f"discovery-{pv.get('label') or key}", pv.get("limits") or {"calls_per_min": 2, "daily_cap": 5})
        a = pmod.adapter(pv["type"])
        cams = a.cameras(key, {**pv, "enabled": True}) if hasattr(a, "cameras") else []
        return {"provider": key, "ok": bool(cams), "cameras": len(cams)}
    except Exception as e:  # noqa: BLE001
        return {"provider": key, "ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}


def keyed_and_recheck(provs: dict, prev_keys: dict, pmod, u, do_probe: bool) -> tuple[list, list, list, dict]:
    """(keys newly set + probe result, still waiting for a key, disabled rechecks, {provider: key_set})."""
    new_keys, waiting, rechecks, key_state = [], [], [], {}
    for key, pv in sorted(provs.items()):
        if key.startswith("_"):
            continue
        if pv.get("needs_key") is True:
            have = bool(u.key(pv))
            key_state[key] = have
            if not have:
                waiting.append({"provider": key, "env": pv.get("key_env"), "signup": pv.get("signup", "")})
            elif not prev_keys.get(key):
                new_keys.append(probe(key, pv, pmod, u) if do_probe and pv.get("enabled", True) is not False
                                else {"provider": key, "ok": None})
        if pv.get("enabled", True) is False and pv.get("recheck") and do_probe:
            rechecks.append(probe(key, pv, pmod, u))
    return new_keys, waiting, rechecks, key_state


def summary_text(r: dict) -> str:
    d = r["diff"]
    tot = sum(x["active"] for x in d.values())
    new = {s: x["new"] for s, x in d.items() if x["new"]}
    gone = {s: x["removed"] for s, x in d.items() if x["removed"]}
    lines = [f"Camera discovery: {tot:,} active cameras in {sum(1 for x in d.values() if x['active'])} states/sources."]
    if new:
        lines.append("New: " + ", ".join(f"{s} +{n}" for s, n in sorted(new.items(), key=lambda kv: -kv[1])[:12]))
    if gone:
        lines.append("Removed: " + ", ".join(f"{s} -{n}" for s, n in sorted(gone.items(), key=lambda kv: -kv[1])[:12]))
    if r["dead"]:
        lines.append("Dead/stale providers: " + ", ".join(
            f"{x['provider']} ({x['active']} active, last pull {x['last_pull_h']} h ago)" if x["last_pull_h"] is not None
            else f"{x['provider']} (never pulled)" for x in r["dead"]))
    for x in r["new_keys"]:
        lines.append(f"Key now set for {x['provider']}: " + (f"{x.get('cameras')} cameras, works" if x.get("ok")
                     else "not probed" if x.get("ok") is None else f"probe failed ({x.get('error', 'no cameras')})"))
    for x in r["rechecks"]:
        lines.append(f"Disabled {x['provider']} recheck: " + (f"feed works again ({x['cameras']} cameras), consider enabling"
                                                             if x.get("ok") else f"still failing ({x.get('error', 'no cameras')})"))
    if r["waiting"]:
        lines.append("Waiting for keys: " + ", ".join(f"{x['provider']} ({x['env']})" for x in r["waiting"]))
    if r["drift"]:
        lines.append("Source log drift (in docs/CAMERA_SOURCES.md, missing from providers.json): " + ", ".join(r["drift"]))
    s = r["log_counts"]
    lines.append("Source log: " + ", ".join(f"{n} {k}" for k, n in sorted(s.items())))
    return "\n".join(lines)


def run(c, provs: dict, prev: dict, sources_md: str, now: float, do_probe: bool = True) -> tuple[dict, dict]:
    import providers as pmod
    import store
    from providers import _util as u
    diff, snap = catalog_diff(c, prev.get("snapshot") or {})
    new_keys, waiting, rechecks, key_state = keyed_and_recheck(provs, prev.get("keys") or {}, pmod, u, do_probe)
    rows = parse_sources(sources_md)
    counts: dict = {}
    for x in rows:
        counts[x["status"]] = counts.get(x["status"], 0) + 1
    drift = sorted({x["state"] for x in rows if x["status"] in ("added", "needs key")
                    and not pmod.for_state(x["state"], provs)[0]})
    r = {"generated_at": now, "diff": diff, "dead": dead_providers(c, provs, diff, now, pmod, store),
         "new_keys": new_keys, "waiting": waiting, "rechecks": rechecks, "drift": drift, "log_counts": counts}
    r["text"] = summary_text(r)
    return r, {"snapshot": snap, "keys": key_state, "ts": now}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="print the summary; no Slack, state file not updated")
    ap.add_argument("--no-probe", action="store_true", help="make no upstream requests at all")
    a = ap.parse_args(argv)
    import lib
    import store
    data = os.environ.get("RW_DATA") or os.path.dirname(store.DB)
    state_p = os.path.join(data, "camera_discovery_state.json")
    try:
        prev = json.load(open(state_p))
    except (OSError, ValueError):
        prev = {}
    c = store.connect()
    r, state = run(c, lib.providers(), prev, open(SOURCES_MD).read() if os.path.exists(SOURCES_MD) else "",
                   time.time(), do_probe=not a.no_probe)
    print(r["text"])
    if a.dry_run:
        return 0
    for p, obj in ((state_p, state), (os.path.join(data, "camera_discovery.json"), r)):
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            json.dump(obj, f)
        os.replace(tmp, p)
    store.event(c, "info", "discovery", r["text"][:1500])
    lib.slack_alert("camera_discovery", r["text"], min_interval_s=3600, sync=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

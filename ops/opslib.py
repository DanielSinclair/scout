"""Pure helpers for the local ops dashboard (stdlib only, so tests can import it without the server's deps).

Parsing of `df` / `free` / `systemctl show` output, percentiles, DigitalOcean metric reduction, the scaling
recommendation and cost projection. Nothing here touches the network or the droplet.
"""
from __future__ import annotations

import calendar
import math
import re
import time

# ----------------------------------------------------------------- parsing

_UNITS = {"": 1, "B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}


def parse_size(s: str, unit: int = 1) -> float:
    """'8.7G' -> bytes; plain numbers are multiplied by `unit` (1024 for `df -k`)."""
    s = s.strip()
    m = re.fullmatch(r"([\d.]+)([BKMGTP]?)i?B?", s, re.IGNORECASE)
    if not m:
        raise ValueError(f"bad size {s!r}")
    num, suf = float(m.group(1)), m.group(2).upper()
    return num * (_UNITS[suf] if suf else unit)


def parse_df(text: str, unit: int = 1024) -> list[dict]:
    """Parse `df -P -k` (or `df -h`) output into [{fs, size, used, avail, pct, mount}] (sizes in bytes)."""
    out = []
    for line in text.strip().splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[0] == "Filesystem" or not parts[4].endswith("%"):
            continue
        try:
            size, used, avail = (parse_size(p, unit) for p in parts[1:4])
        except ValueError:
            continue
        out.append({"fs": parts[0], "size": size, "used": used, "avail": avail,
                    "pct": float(parts[4].rstrip("%")), "mount": " ".join(parts[5:])})
    return out


def parse_free(text: str) -> dict:
    """Parse `free -m` into {mem: {total, used, free, available, buff_cache, pct}, swap: {total, used, free, pct}} (MiB).
    Memory pct uses (total - available) / total, which is what actually matters on Linux."""
    res: dict = {}
    header: list[str] = []
    for line in text.strip().splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "total":
            header = parts
            continue
        name = parts[0].rstrip(":").lower()
        if name not in ("mem", "swap"):
            continue
        vals = dict(zip(header or ["total", "used", "free", "shared", "buff/cache", "available"], (int(v) for v in parts[1:])))
        total = vals.get("total", 0)
        if name == "mem":
            avail = vals.get("available", vals.get("free", 0))
            res["mem"] = {"total": total, "used": vals.get("used", 0), "free": vals.get("free", 0), "available": avail,
                          "buff_cache": vals.get("buff/cache", 0),
                          "pct": round(100 * (total - avail) / total, 1) if total else 0.0}
        else:
            used = vals.get("used", 0)
            res["swap"] = {"total": total, "used": used, "free": vals.get("free", 0),
                           "pct": round(100 * used / total, 1) if total else 0.0}
    return res


def parse_systemctl_show(text: str) -> dict:
    """`systemctl show -p A,B unit` -> {A: ..., B: ...}."""
    d = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def split_sections(text: str, marker: str = "@@") -> dict[str, str]:
    """Split combined ssh output into sections started by lines '@@name'."""
    out: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        if line.startswith(marker):
            cur = line[len(marker):].strip()
            out.setdefault(cur, [])
        elif cur is not None:
            out[cur].append(line)
    return {k: "\n".join(v) for k, v in out.items()}


_SECRET_RES = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[redacted]"),
    (re.compile(r"(?i)\b((?:api[_-]?key|apikey|key|token|access_token|secret|password|sig|signature|auth)=)[^&\s\"']+"), r"\1[redacted]"),
]


def redact(s: str) -> str:
    """Strip anything that looks like a credential from text shown in the page (log lines, event messages)."""
    for rx, rep in _SECRET_RES:
        s = rx.sub(rep, s)
    return s


# ----------------------------------------------------------------- stats & DO metrics

def percentile(vals: list[float], p: float) -> float | None:
    v = sorted(x for x in vals if x is not None and not math.isnan(x))
    if not v:
        return None
    k = (len(v) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _series(resp: dict) -> list[dict]:
    return ((resp or {}).get("data") or {}).get("result") or []


def mem_used_pct_series(total_resp: dict, avail_resp: dict) -> list[float]:
    """DO memory_total + memory_available -> used % per sample (aligned by timestamp)."""
    tot = {int(t): float(v) for s in _series(total_resp) for t, v in s.get("values", [])}
    out = []
    for s in _series(avail_resp):
        for t, v in s.get("values", []):
            T = tot.get(int(t)) or (max(tot.values()) if tot else None)
            if T:
                out.append(max(0.0, min(100.0, 100 * (1 - float(v) / T))))
    return out


def cpu_busy_pct_series(cpu_resp: dict) -> list[float]:
    """DO `cpu` metric is cumulative seconds per mode; busy % per interval = 1 - d(idle)/d(all modes).
    Counter resets (reboots) are skipped."""
    by_ts: dict[int, dict[str, float]] = {}
    for s in _series(cpu_resp):
        mode = (s.get("metric") or {}).get("mode", "?")
        for t, v in s.get("values", []):
            by_ts.setdefault(int(t), {})[mode] = float(v)
    ts = sorted(by_ts)
    out = []
    for a, b in zip(ts, ts[1:]):
        A, B = by_ts[a], by_ts[b]
        modes = set(A) & set(B)
        d = {m: B[m] - A[m] for m in modes}
        if any(x < 0 for x in d.values()) or "idle" not in d:
            continue  # counter reset
        tot = sum(d.values())
        if tot > 0:
            out.append(100 * (1 - d["idle"] / tot))
    return out


def fs_used_pct_series(free_resp: dict, size_resp: dict, mount: str = "/") -> list[float]:
    def pick(resp):
        return {int(t): float(v) for s in _series(resp) if (s.get("metric") or {}).get("mountpoint", mount) == mount
                for t, v in s.get("values", [])}
    fr, sz = pick(free_resp), pick(size_resp)
    return [100 * (1 - fr[t] / sz[t]) for t in sorted(fr) if sz.get(t)]


# ----------------------------------------------------------------- scaling

DROPLET_ID = 626178324


def ssh_target(repo) -> str:
    """The droplet's ssh target: $OPS_SSH, else OPS_SSH in the repo's (gitignored) .env, else the ssh alias
    'scout-droplet' (define it in ~/.ssh/config). Kept out of the code so the public repo carries no server address."""
    import os  # noqa: PLC0415
    if os.environ.get("OPS_SSH"):
        return os.environ["OPS_SSH"]
    try:
        for line in (repo / ".env").read_text().splitlines():
            m = re.match(r"\s*(?:export\s+)?OPS_SSH\s*=\s*(.*)", line)
            if m and m.group(1).strip().strip("'\""):
                return m.group(1).strip().strip("'\"")
    except OSError:
        pass
    return "root@scout-droplet"


def resize_command(droplet_id: int, size: str) -> str:
    """Power off, resize CPU/RAM only (no --resize-disk, so it stays reversible), power on."""
    return (f"doctl compute droplet-action power-off {droplet_id} --wait && "
            f"doctl compute droplet-action resize {droplet_id} --size {size} --wait && "
            f"doctl compute droplet-action power-on {droplet_id} --wait")


def _next_size(sizes: list[dict], cur: dict, need_mem: bool, need_cpu: bool) -> dict | None:
    """Cheapest size in the region with >= current disk, more memory if needed, more vCPUs if needed. Prefers the
    same CPU family suffix (-amd / -intel) as the current size, and never needs a disk resize."""
    fam = "-amd" if cur["slug"].endswith("-amd") else "-intel" if cur["slug"].endswith("-intel") else ""
    cands = [s for s in sizes
             if s["slug"] != cur["slug"] and s.get("available", True)
             and s["disk"] >= cur["disk"]
             and (s["memory"] > cur["memory"] if need_mem else s["memory"] >= cur["memory"])
             and (s["vcpus"] > cur["vcpus"] if need_cpu else s["vcpus"] >= cur["vcpus"])]
    if not cands:
        return None
    same = [s for s in cands if fam and s["slug"].endswith(fam) and s["slug"].count("-") == cur["slug"].count("-")]
    return min(same or cands, key=lambda s: (s["price_monthly"], s["slug"]))


def recommend(metrics: dict, cur: dict, sizes: list[dict], *, mem_thr: float = 80, cpu_thr: float = 80,
              disk_thr: float = 80, swap_thr: float = 50, droplet_id: int = DROPLET_ID) -> dict:
    """metrics: {mem_p95, cpu_p95, disk_p95 (root fs %), swap_pct (now), volume_pct (now), disk_days_until_full}.
    cur: {slug, memory (MiB), vcpus, disk (GB), price_monthly}. sizes: same shape for sizes offered in the region.
    Returns {action: none|resize|disk, reasons, target, command, notes}."""
    reasons, notes = [], []
    mem, cpu, disk = metrics.get("mem_p95"), metrics.get("cpu_p95"), metrics.get("disk_p95")
    swap, vol = metrics.get("swap_pct"), metrics.get("volume_pct")
    need_mem = (mem is not None and mem > mem_thr) or (swap is not None and swap > swap_thr)
    need_cpu = cpu is not None and cpu > cpu_thr
    if mem is not None and mem > mem_thr:
        reasons.append(f"memory p95 {mem:.0f}% > {mem_thr:.0f}%")
    if swap is not None and swap > swap_thr:
        reasons.append(f"swap {swap:.0f}% used > {swap_thr:.0f}%")
    if need_cpu:
        reasons.append(f"CPU p95 {cpu:.0f}% > {cpu_thr:.0f}%")
    out: dict = {"action": "none", "reasons": reasons, "target": None, "command": None, "notes": notes,
                 "current": cur}
    if need_mem or need_cpu:
        tgt = _next_size(sizes, cur, need_mem, need_cpu)
        if tgt:
            out.update(action="resize", target=tgt, command=resize_command(droplet_id, tgt["slug"]),
                       delta_monthly=round(tgt["price_monthly"] - cur["price_monthly"], 2))
            notes.append("Resize keeps the disk size (no --resize-disk), so you can size back down later. "
                         "Expect ~1-3 min downtime.")
        else:
            notes.append("No larger size available in this region without a disk resize.")
    days = metrics.get("disk_days_until_full")
    if (disk is not None and disk > disk_thr) or (days is not None and days < 14):
        out["disk_warning"] = (f"root disk p95 {disk:.0f}%" if disk is not None else "root disk") + \
            (f", ~{days:.0f} days until full" if days is not None else "")
        notes.append("Root disk is filling: move frames/backups to the attached volume or prune; resizing the droplet "
                     "without --resize-disk does not add root disk.")
        if out["action"] == "none":
            out["action"] = "disk"
    if vol is not None and vol > disk_thr:
        notes.append(f"Volume {vol:.0f}% full: grow it (doctl compute volume-action resize <volume-id> --size <GB> "
                     "--region sfo3), $0.10/GB-month.")
        if out["action"] == "none":
            out["action"] = "disk"
    if out["action"] == "none":
        reasons.append("within limits" + "".join(
            f"; {k} {v:.0f}%" for k, v in (("mem p95", mem), ("CPU p95", cpu), ("disk p95", disk)) if v is not None))
    return out


# ----------------------------------------------------------------- cost

def month_fraction(now: float | None = None) -> tuple[float, int]:
    """(fraction of the UTC month elapsed, days in month)."""
    t = time.gmtime(now if now is not None else time.time())
    days = calendar.monthrange(t.tm_year, t.tm_mon)[1]
    elapsed = (t.tm_mday - 1 + (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec) / 86400) / days
    return max(elapsed, 1e-6), days


def project_cost(mtd: float | None, lines: list[dict], now: float | None = None) -> dict:
    """lines: [{name, monthly, note?}] fixed monthly prices. Returns the run-rate total and a linear projection of DO's
    month-to-date usage (which also catches anything not in `lines`, e.g. bandwidth overage or snapshots)."""
    frac, days = month_fraction(now)
    run_rate = round(sum(float(x.get("monthly") or 0) for x in lines), 2)
    proj = round(mtd / frac, 2) if mtd is not None else None
    return {"lines": lines, "run_rate_monthly": run_rate, "mtd_do": mtd, "month_elapsed_pct": round(100 * frac, 1),
            "days_in_month": days, "projected_do_linear": proj}

"""Drivers' short-lived reports about fuel and charging stations: closed, out of fuel, charger offline, full.

Reports are temporary and shared: every find_gas_stations / find_superchargers answer shows the active ones, and
each report has its own page (/s/<id>) that can be sent to someone. They are unverified (labelled "reported by
drivers"), expire on their own (STATUS_TTL), and a later "open" or "working" report for the same station clears
the earlier problem reports. Station name and location come from the station data, never from the reporter.

Privacy and abuse: reporters are identified only by the daily-rotating anonymous id (never an IP or user agent);
at most PER_ANON_PER_HOUR reports an hour per id and GLOBAL_PER_HOUR in all; the same id repeating the same status for
the same station within DUP_WINDOW_S counts once; notes are cleaned and capped.
"""
from __future__ import annotations

import os
import re
import time
import unicodedata

GAS = {"closed": "closed", "no_fuel": "out of fuel", "no_diesel": "out of diesel", "open": "open and selling fuel"}
EV = {"offline": "chargers offline", "partly_down": "some chargers down", "full": "full, with a wait", "working": "working"}
CLEARS = {"open", "working"}
STATUS_TTL = {"closed": 8 * 3600, "no_fuel": 6 * 3600, "no_diesel": 6 * 3600, "offline": 12 * 3600,
              "partly_down": 12 * 3600, "full": 90 * 60, "open": 6 * 3600, "working": 6 * 3600}
PER_ANON_PER_HOUR = int(os.environ.get("RW_STATION_REPORTS_PER_ANON_HOUR", "12"))
GLOBAL_PER_HOUR = int(os.environ.get("RW_STATION_REPORTS_GLOBAL_HOUR", "600"))
DUP_WINDOW_S = 1800
NOTE_MAX = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS station_reports (   -- drivers' temporary reports on gas / EV stations (unverified, expiring)
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, expires REAL, station_id TEXT, kind TEXT, status TEXT,
  name TEXT, lat REAL, lon REAL, address TEXT, note TEXT, anon_id TEXT);
CREATE INDEX IF NOT EXISTS station_reports_station ON station_reports(station_id, ts);
CREATE INDEX IF NOT EXISTS station_reports_expires ON station_reports(expires);
CREATE INDEX IF NOT EXISTS station_reports_anon ON station_reports(anon_id, ts);
"""


class ReportError(ValueError):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def ensure(c) -> None:
    c.executescript(SCHEMA)


def kind_of(station_id: str) -> str | None:
    if re.match(r"^osm:[nwr]\d{1,12}$", station_id or ""):
        return "gas"
    if re.match(r"^sc:\d{1,9}$", station_id or ""):
        return "ev"
    return None


def clean_note(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or ""))
    s = re.sub(r"[\x00-\x1f\x7f]", " ", s)
    s = re.sub(r"\S+@\S+|\+?\d[\d\s().-]{7,}\d", "", s)  # no emails or phone numbers
    return re.sub(r"\s+", " ", s).strip()[:NOTE_MAX]


def label(status: str) -> str:
    return GAS.get(status) or EV.get(status) or status


def submit(c, station: dict, status: str, note: str, anon: str, now: float | None = None) -> dict:
    """station: {id, name, lat, lon, address} from the station data. Returns the stored report (with id)."""
    now = time.time() if now is None else now
    kind = kind_of(station.get("id", ""))
    allowed = GAS if kind == "gas" else EV if kind == "ev" else {}
    if status not in allowed:
        raise ReportError(f"status for this station must be one of: {', '.join(allowed) or 'none'}")
    ensure(c)
    if anon != "admin":
        n = c.execute("SELECT count(*) FROM station_reports WHERE anon_id=? AND ts>?", (anon, now - 3600)).fetchone()[0]
        if n >= PER_ANON_PER_HOUR:
            raise ReportError("You've sent a lot of station reports this hour. Thanks! Please try again later.", 429)
    if c.execute("SELECT count(*) FROM station_reports WHERE ts>?", (now - 3600,)).fetchone()[0] >= GLOBAL_PER_HOUR:
        raise ReportError("Scout is getting a lot of station reports right now. Please try again in an hour.", 429)
    dup = c.execute("SELECT * FROM station_reports WHERE anon_id=? AND station_id=? AND status=? AND ts>? ORDER BY ts DESC",
                    (anon, station["id"], status, now - DUP_WINDOW_S)).fetchone()
    if dup:
        return dict(dup) | {"duplicate": True}
    cur = c.execute("""INSERT INTO station_reports (ts, expires, station_id, kind, status, name, lat, lon, address, note, anon_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (now, now + STATUS_TTL[status], station["id"], kind, status, (station.get("name") or "")[:120],
                     station.get("lat"), station.get("lon"), (station.get("address") or "")[:200], clean_note(note), anon))
    c.commit()
    return dict(c.execute("SELECT * FROM station_reports WHERE id=?", (cur.lastrowid,)).fetchone())


def active(c, station_ids=None, now: float | None = None, bbox=None) -> dict[str, dict]:
    """{station_id: {status, label, reports (count agreeing), newest_ts, expires, note, id}} for unexpired reports.
    The newest report decides: an 'open'/'working' report after a problem clears it (and is shown as such)."""
    now = time.time() if now is None else now
    ensure(c)
    sql, args = "SELECT * FROM station_reports WHERE expires>?", [now]
    if station_ids is not None:
        ids = list(station_ids)
        if not ids:
            return {}
        sql += f" AND station_id IN ({','.join('?' * len(ids))})"
        args += ids
    if bbox:
        sql += " AND lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?"
        args += [bbox[0], bbox[2], bbox[1], bbox[3]]
    by = {}
    for r in c.execute(sql + " ORDER BY ts", args).fetchall():
        by.setdefault(r["station_id"], []).append(dict(r))
    out = {}
    for sid, rows in by.items():
        last = rows[-1]
        agree = [r for r in rows if r["status"] == last["status"]]
        out[sid] = {"id": last["id"], "status": last["status"], "label": label(last["status"]),
                    "reports": len({r["anon_id"] for r in agree}), "newest_ts": last["ts"], "expires": last["expires"],
                    "note": last["note"], "name": last["name"], "lat": last["lat"], "lon": last["lon"],
                    "kind": last["kind"], "cleared": last["status"] in CLEARS}
    return out


def get(c, rid: int) -> dict | None:
    ensure(c)
    r = c.execute("SELECT * FROM station_reports WHERE id=?", (rid,)).fetchone()
    return dict(r) if r else None


def ago(ts: float, now: float) -> str:
    m = max(0, int((now - ts) / 60))
    return "just now" if m < 1 else f"{m} min ago" if m < 60 else f"{m // 60} h {m % 60} min ago" if m % 60 else f"{m // 60} h ago"


def phrase(a: dict, now: float) -> str:
    """'Reported out of fuel by 2 drivers, 25 min ago' (drivers' reports, unverified)."""
    who = "a driver" if a["reports"] == 1 else f"{a['reports']} drivers"
    return f"reported {a['label']} by {who}, {ago(a['newest_ts'], now)}"

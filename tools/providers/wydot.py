"""Wyoming: WYDOT wyoroad.info, keyless, road conditions only.

The per-route condition report (https://www.wyoroad.info/pls/Browse/WRR.RoutesResults?SelectedRoute=I80) is a plain
HTML table: segment, surface condition, advisory (closures, 'No Unnecessary Travel', chain law), restriction, report time.
Segments carry no coordinates, so rows are chosen by the route's WY highways (routes.json highways.WY, e.g. ["I80"],
else the highways the router uses). WYDOT's map feeds are deliberately obfuscated and its camera pages list no
coordinates, so no cameras here: ask WYDOT for its 511 data feed to add them.
"""
from __future__ import annotations

import re
import urllib.parse

from . import _util as u

NEEDS_KEY = False
BASE = "https://www.wyoroad.info"
MAX_ROADS = 6


def wy_code(ref: str) -> str | None:
    """'I 80' / 'I-80' / 'US 287' / 'WY-130' -> 'I80' / 'US287' / 'WY130' (the report's route codes)."""
    m = re.match(r"^\s*(I|US|WY|SR)[\s-]*(\d+[A-Z]?)\b", str(ref or "").upper())
    if not m:
        return None
    return ("WY" if m.group(1) == "SR" else m.group(1)) + m.group(2)


def parse_report(html_text: str, road: str) -> list[dict]:
    """Rows of one route report. Each row starts at a 'closurelocation' cell; the next cells up to 'rpttime' are
    condition, advisory, restriction (a closed segment may merge them into one 'closed' cell)."""
    rows, cur = [], None
    for cls, body in re.findall(r'<td class="([a-z]+)"[^>]*>(.*?)</td>', html_text, re.S):
        if cls == "closurelocation":
            cur = {"loc": u.strip_html(body), "cells": [], "closed": False}
            rows.append(cur)
        elif cur is None or cls in ("cameras", "sensors", "town"):
            continue
        elif cls == "rpttime":
            cur["time"] = u.strip_html(body)
            cur = None
        else:
            cur["cells"].append(u.strip_html(body))
            cur["closed"] = cur["closed"] or cls == "closed"
    out = []
    for r in rows:
        cond, adv, rest = (r["cells"] + ["", "", ""])[:3]
        d = re.match(r"^(EASTBOUND|WESTBOUND|NORTHBOUND|SOUTHBOUND)\b", r["loc"])
        if r["closed"] and "closed" not in (cond + adv).lower():
            adv = ("Closed " + adv).strip()
        row = u.condition_row(road, r["loc"], cond, "", rest, adv if adv.lower() not in ("", "none") else "", r.get("time", ""))
        if adv and adv.lower() != "none" and not row["condition"]:
            row["condition"] = adv  # an advisory (closure, no unnecessary travel, chain law) on a dry road still matters
        if d:
            row["dir"] = d.group(1).capitalize().replace("bound", "")
        out.append(row)
    return out


def _roads(route, roads):
    codes = [c for c in (wy_code(r) for r in roads or []) if c]
    if not codes:
        try:
            codes = [c for c in (wy_code(r) for r in (route.roads() or [])) if c]
        except Exception:  # noqa: BLE001
            codes = []
    return list(dict.fromkeys(codes))[:MAX_ROADS]


def conditions(state: str, pv: dict, route, roads) -> list[dict]:
    out = []
    for code in _roads(route, roads):
        url = f"{pv.get('base', BASE)}/pls/Browse/WRR.RoutesResults?SelectedRoute={urllib.parse.quote(code)}"
        out += parse_report(u.fetch_text(url, u.EVENTS_TTL), code)
    return out

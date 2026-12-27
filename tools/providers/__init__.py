"""Pluggable state DOT data providers.

config/providers.json maps a state code to {type, base, label, enabled, needs_key, key_env}. `type` picks an adapter
module in this package (TYPES below). An adapter is a module with any of:

  cameras(state, pv) -> [camera]                       catalog records (see _util.camera)
  conditions(state, pv, route, roads) -> [row]         road-condition rows (see _util.condition_row)
  chain_controls(state, pv, route) -> [row]            chain/traction/closure rows in Caltrans codes (see _util.chain_row)
  incidents(state, pv, route) -> [{mi,type,road,desc}] incidents/closures within ~1 mi of the route
  NEEDS_KEY = False | True | "optional"

A missing function means "this provider has no such data". Adding a region = a providers.json entry, plus one small
adapter module here when its platform is new. See docs/PROVIDERS.md.

Config fields that gate a provider (skip_reason): enabled=false; blocked_from_server=true (the upstream refuses this
server, e.g. NDOT 403: skipped quietly, existing catalog cameras are kept; RW_IGNORE_BLOCKED=1 overrides for local runs);
needs_key=true without its key_env set; an adapter module with STUB = True. 'supplies' (when given) limits which of the
four functions are used, so a layer the site does not serve (511PA RoadConditions 500s) is never requested. 'states'
lists every state one entry serves (New England 511 = VT/NH/ME under the VT key); for_state() resolves them.
"""
from __future__ import annotations

import importlib
import os

from . import _util

TYPES = {
    "ibi": "ibi",               # Iteris 511 keyless List/GetData: RETIRED (robots.txt disallows it); always skipped
    "caltrans": "caltrans",     # Caltrans CWWP2
    "wsdot": "wsdot",           # Washington
    "tripcheck": "tripcheck",   # Oregon
    "cars511x": "cars511x",     # Castle Rock 511x: Colorado
    "atis": "atis",             # Iteris ATIS SafeTravel CDN: Montana
    "wydot": "wydot",           # Wyoming
    "nmroads": "nmroads",       # New Mexico (WZDx)
    "ibi_api": "ibi_api",       # Iteris 511 developer API (/api/v2/get/<layer>?key=): UT, NV, ID, AZ, NC, CT, GA, AK, WI, LA
    "chart": "chart",           # Maryland CHART export JSON
    "deldot": "deldot",         # Delaware DelDOT TMC JSON
    "vdot": "vdot",             # Virginia VDOT SmarterRoads (stub until the owner's account is approved)
    "carsapi": "carsapi",       # Castle Rock CARS next-gen camera list (<xx>tg.carsprogram.org): KS, IN, NE
    "arcgis": "arcgis",         # official open-data ArcGIS camera layers (DOT/city portals): IA, IL (Lake County), TX (Austin)
    "ohgo": "ohgo",             # Ohio OHGO public API (free key)
}
# keyless Iteris /List/GetData: disallowed by every Iteris 511 robots.txt, so never used even if a config entry enables it
RETIRED_TYPES = ("ibi",)
FUNCS = ("cameras", "conditions", "chain_controls", "incidents")
# types whose conditions/incidents/chain controls tools/conditions.py still handles itself
LEGACY_CONDITIONS = ("ibi", "caltrans")


def adapter(type_: str):
    mod = TYPES.get(type_)
    return importlib.import_module(f"{__name__}.{mod}") if mod else None


def enabled(pv: dict) -> bool:
    return pv.get("enabled", True) is not False and adapter(pv.get("type", "")) is not None


def missing_key(pv: dict) -> str | None:
    """The env var a provider needs but doesn't have (needs_key true only; 'optional' keys never block)."""
    if pv.get("needs_key") is True and not _util.key(pv):
        return pv.get("key_env") or "API key"
    return None


def blocked(pv: dict) -> bool:
    """The upstream refuses this server (blocked_from_server: true in config). RW_IGNORE_BLOCKED=1 tries anyway."""
    return bool(pv.get("blocked_from_server")) and os.environ.get("RW_IGNORE_BLOCKED") != "1"


def skip_reason(pv: dict) -> str | None:
    """Why this provider is not asked at all right now, or None when it is usable. Short machine-readable codes:
    'disabled', 'blocked_from_server', 'needs_key:<ENV>', 'adapter_stub'."""
    if not enabled(pv) or pv.get("type") in RETIRED_TYPES:
        return "disabled"
    if blocked(pv):
        return "blocked_from_server"
    if missing_key(pv):
        return f"needs_key:{missing_key(pv)}"
    if getattr(adapter(pv["type"]), "STUB", False):
        return "adapter_stub"
    return None


def for_state(state: str, provs: dict | None = None) -> tuple[str | None, dict | None]:
    """(config key, provider) serving a state: its own entry, else an entry whose 'states' lists it (NH -> VT entry)."""
    import lib
    provs = lib.providers() if provs is None else provs
    if state in provs:
        return state, provs[state]
    for k, pv in provs.items():
        if state in (pv.get("states") or []):
            return k, pv
    return None, None


def states_of(key: str, pv: dict) -> list[str]:
    return list(pv.get("states") or [key])


def supplies(pv: dict, fn_name: str) -> bool:
    """Config allows this layer (no 'supplies' list = everything the adapter has)."""
    sup = pv.get("supplies")
    return sup is None or fn_name in sup


def _call(fn_name, state, pv, *args):
    if skip_reason(pv) or not supplies(pv, fn_name):
        return []
    fn = getattr(adapter(pv["type"]), fn_name, None)
    return fn(state, pv, *args) if fn else []


def cameras(state: str, pv: dict) -> list[dict]:
    """Every camera the provider lists ([] when disabled, keyless-impossible or unsupported). Raises on feed failure."""
    return _call("cameras", state, pv)


def conditions(state: str, pv: dict, route, roads=()) -> list[dict]:
    return _call("conditions", state, pv, route, list(roads or []))


def chain_controls(state: str, pv: dict, route) -> list[dict]:
    return _call("chain_controls", state, pv, route)


def incidents(state: str, pv: dict, route) -> list[dict]:
    return _call("incidents", state, pv, route)


def has(pv: dict, fn_name: str) -> bool:
    return enabled(pv) and hasattr(adapter(pv["type"]), fn_name) and supplies(pv, fn_name)


def capabilities(pv: dict) -> list[str]:
    """Layers this provider can supply (adapter functions + the legacy ibi/caltrans paths, limited by 'supplies')."""
    a = adapter(pv.get("type", ""))
    have = {f for f in FUNCS if a and hasattr(a, f)}
    have |= {"conditions", "incidents"} if pv.get("type") == "ibi" else set()
    have |= {"conditions", "chain_controls", "incidents"} if pv.get("type") == "caltrans" else set()
    return [f for f in FUNCS if f in have and supplies(pv, f)]


def status(provs: dict) -> list[dict]:
    """One line per configured provider: what it can supply right now (for docs, health checks and add_provider replies)."""
    out = []
    for st, pv in sorted(provs.items()):
        if st.startswith("_"):
            continue
        out.append({"state": st, "states": states_of(st, pv), "type": pv.get("type"), "label": pv.get("label", st),
                    "enabled": enabled(pv), "skip": skip_reason(pv), "blocked_from_server": bool(pv.get("blocked_from_server")),
                    "missing_key": missing_key(pv), "optional_key_set": bool(_util.key(pv)) if pv.get("key_env") else None,
                    "supplies": capabilities(pv), "limits": pv.get("limits") or {}})
    return out

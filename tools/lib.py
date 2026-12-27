"""Shared helpers for the Scout road-conditions tools.

All data sources here are public and need no API key:
  - OSRM demo router (route geometry)          router.project-osrm.org
  - Open-Meteo forecast + elevation            api.open-meteo.com
  - NWS alerts / forecasts                     api.weather.gov
  - Caltrans CWWP2 (CCTV, RWIS, chain control) cwwp2.dot.ca.gov
  - UDOT / NDOT 511 list endpoints             udottraffic.utah.gov, nvroads.com
  - supercharge.info Supercharger list         supercharge.info
"""
from __future__ import annotations

import contextvars
import hashlib
import functools
import json
import threading as _prov_th
import math
import os
import time
import urllib.parse
import urllib.request

UA = {"User-Agent": "Scout/1.0 (+https://scout.danielsinclair.me; open-source winter road conditions service)"}
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CACHE = os.path.join(ROOT, ".cache")

CONFIG = os.path.join(ROOT, "config")


def _cfg(name):
    return json.load(open(os.path.join(CONFIG, name)))


def _save_cfg(name, data):
    tmp = os.path.join(CONFIG, name + ".tmp")
    json.dump(data, open(tmp, "w"), indent=1)
    os.replace(tmp, os.path.join(CONFIG, name))


def load_routes() -> dict:
    """Routes from config/routes.json (editable by hand or through MCP upsert_route)."""
    # via stays absent when a route omits it, so lib.Route reports the config error instead of silently routing direct
    return {k: {**m, **({"via": [tuple(v) for v in m["via"]]} if "via" in m else {})} for k, m in _cfg("routes.json")["routes"].items()}


PROVIDER_SCOPE = contextvars.ContextVar("rw_provider_scope", default=None)


def providers() -> dict:
    """State code -> data provider ({type: ibi|caltrans, base, label}) from config/providers.json. Inside
    provider_scope(states) only those states are returned (the collector refreshes the catalog only where it polls)."""
    pv = _cfg("providers.json")["providers"]
    scope = PROVIDER_SCOPE.get()
    # an entry serving several states (VT entry -> VT/NH/ME) is in scope when any of its states is
    return pv if scope is None else {k: v for k, v in pv.items() if k in scope or scope.intersection(v.get("states") or ())}


class provider_scope:
    """with lib.provider_scope({"CA", "NV"}): ...  limits providers() to these states in this thread/context."""
    def __init__(self, states):
        self.states = frozenset(states)

    def __enter__(self):
        self._tok = PROVIDER_SCOPE.set(self.states)
        return self

    def __exit__(self, *a):
        PROVIDER_SCOPE.reset(self._tok)


def ibi_states(states) -> list[tuple[str, str]]:
    """[(state, base_url)] for the usable Iteris-511 providers among the given states (blocked, disabled,
    key-gated or stub providers are left out: providers.skip_reason)."""
    from providers import skip_reason  # tools/providers (lazy: it imports lib)
    pv = providers()
    return [(st, pv[st]["base"]) for st in states if pv.get(st, {}).get("type") == "ibi" and not skip_reason(pv[st])]


def extra_cameras() -> list[dict]:
    return _cfg("cameras.json")["cameras"]


ROUTES = load_routes()


# ---------------- polite HTTP: shared TTL cache, per-host throttle, cooldown on 429/503, accounting ----------------
# Every upstream is a free public service. Rules: never fetch the same feed more often than its TTL (cache is on disk,
# shared by the collector, the MCP server and CLI runs), at most HOST_CONCURRENCY requests in flight per host with
# HOST_SPACING_S between starts, and when a host says 429/503 we back off from the WHOLE host (Retry-After honoured).
import re as _re  # noqa: E402
import threading as _th  # noqa: E402
from collections import Counter as _Counter  # noqa: E402

TTL_RULES = [  # (regex on URL, seconds). First match wins; no match = not cached (e.g. live camera images).
    (r"cwwp2\.dot\.ca\.gov/data/d\d+/cc/", 180),
    (r"cwwp2\.dot\.ca\.gov/data/d\d+/lcs/", 600),
    (r"cwwp2\.dot\.ca\.gov/data/d\d+/rwis/", 300),
    (r"cwwp2\.dot\.ca\.gov/data/d\d+/cctv/cctvStatus", 3600),
    (r"api\.weather\.gov/alerts", 180),
    (r"api\.weather\.gov/(points|gridpoints|products|zones)", 1800),
    (r"roads\.dot\.ca\.gov/", 300),
    (r"api\.open-meteo\.com/v1/(forecast|gfs|ecmwf)", 900),
    (r"(geocoding-api|api)\.open-meteo\.com/v1/(search|elevation)", 30 * 86400),
    (r"windshield", 600),
]
HOST_SPACING_S = float(os.environ.get("RW_HOST_SPACING_S", "0.25"))
HOST_CONCURRENCY = int(os.environ.get("RW_HOST_CONCURRENCY", "4"))
# Per-site minimum spacing between requests, shared by every process (seconds). Public/government APIs that state
# limits get extra room: NWS asks for modest rates, Open-Meteo free tier is 600/min, CHP CAD is a web page.
HOST_SPACING = {"api.weather.gov": 0.5, "cad.chp.ca.gov": 2.0, "geocoding-api.open-meteo.com": 0.5, "api.open-meteo.com": 0.5,
                "mapservices.weather.noaa.gov": 0.5, "roads.dot.ca.gov": 1.0, "api.synopticdata.com": 1.0,
                "supercharge.info": 2.0, "router.project-osrm.org": 1.0, "api.avalanche.org": 1.0}
STATS = _Counter()           # "<host> net" / "<host> cache" / "<host> err" / "<host> cooldown"
_hosts_lock = _th.Lock()
_host_sem, _host_last, _host_cool = {}, {}, {}
_url_fail = {}               # url -> (until_ts, error): a feed that just failed with 5xx/timeout is not re-asked for FAIL_TTL_S
FAIL_TTL_S = int(os.environ.get("RW_FAIL_TTL_S", "120"))


WINDOW_MAX_WAIT_S = 30
_UP = {"t": 0.0, "mtime": None, "cfg": {}}


def upstreams() -> dict:
    """config/upstreams.json (per-host spacing, daily caps, rolling windows), re-read at most once a minute."""
    now = time.time()
    if now - _UP["t"] < 60:
        return _UP["cfg"]
    _UP["t"] = now
    p = os.path.join(CONFIG, "upstreams.json")
    try:
        m = os.path.getmtime(p)
        if m != _UP["mtime"]:
            _UP["cfg"], _UP["mtime"] = json.load(open(p)), m
    except (OSError, ValueError):
        pass
    return _UP["cfg"]


def _host_cfg(host) -> dict:
    return (upstreams().get("hosts") or {}).get(host) or {}


def host_spacing(host) -> float:
    """Minimum seconds between request starts to host: config/upstreams.json, else HOST_SPACING, else the default."""
    v = _host_cfg(host).get("spacing_s")
    return float(v) if v is not None else HOST_SPACING.get(host, HOST_SPACING_S)


def host_daily_cap(host) -> int | None:
    v = _host_cfg(host).get("daily_cap")
    if v is None:
        v = (upstreams().get("defaults") or {}).get("daily_cap")
    return int(v) if v else None


def _window_rule(url):
    """(rule_id, calls, per_s) of the first config rule whose 'match' regex hits url (host-specific 'window' first)."""
    w = _host_cfg(_host(url)).get("window")
    if w:
        return ("host", int(w[0]), float(w[1]))
    for r in upstreams().get("rules") or []:
        if r.get("window") and _re.search(r.get("match", "$^"), url):
            return (r.get("id", r["match"]), int(r["window"][0]), float(r["window"][1]))
    return None


def _ttl_for(url):
    for rx, ttl in TTL_RULES:
        if _re.search(rx, url):
            return ttl
    return 0


def _host(url):
    return urllib.parse.urlsplit(url).netloc


def _cache_path(url):
    return os.path.join(CACHE, "http", hashlib.sha1(url.encode()).hexdigest()[:20])


def _host_file(host, update=None):
    """Cross-process per-host state {"next": earliest next request ts, "cool": back-off-until ts}, under a file lock.
    update(state) -> state is applied atomically. Every process (collector, server, tool subprocesses) shares it, so
    together they keep one polite request spacing per site and all honour a 429/503 back-off."""
    import fcntl
    d = os.path.join(CACHE, "hosts")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, _re.sub(r"[^a-z0-9.-]", "_", host.lower())), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            st = json.loads(f.read() or "{}")
        except ValueError:
            st = {}
        if update:
            st = update(st)
            f.seek(0)
            f.truncate()
            f.write(json.dumps(st))
        return st


def _shared_slot(host, spacing, window=None):
    """Reserve this process's next request slot for host; returns seconds to wait (and raises during a back-off).
    window = (rule_id, calls, per_s) also keeps a shared rolling window (e.g. keyed Iteris APIs: 10 calls / 60 s);
    a slot more than WINDOW_MAX_WAIT_S away raises instead of sleeping."""
    now = time.time()
    box = {}

    def upd(st):
        if st.get("cool", 0) > now:
            box["cool"] = st["cool"]
            return st
        nxt = max(now, st.get("next", 0))
        if window:
            rid, n, per = window
            log = [t for t in (st.get("win") or {}).get(rid, []) if t > now - per]
            if len(log) >= n:
                nxt = max(nxt, log[-n] + per)  # the slot frees when the n-th most recent call leaves the window
            if nxt - now > WINDOW_MAX_WAIT_S:
                box["full"] = (n, per, nxt - now)
                return st
            st.setdefault("win", {})[rid] = (log + [nxt])[-n:]
        box["wait"] = nxt - now
        st["next"] = nxt + spacing
        return st
    try:
        _host_file(host, upd)
    except OSError:
        return 0.0
    if "cool" in box:
        STATS[f"{host} cooldown"] += 1
        raise RuntimeError(f"{host} asked us to back off; cooling down for {box['cool'] - now:.0f}s more (shared)")
    if "full" in box:
        n, per, w = box["full"]
        STATS[f"{host} window"] += 1
        raise RuntimeError(f"{host}: rate window full ({n} calls per {per:.0f}s); next slot in {w:.0f}s")
    return box["wait"]


def _throttle(host, url=""):
    with _hosts_lock:
        sem = _host_sem.setdefault(host, _th.Semaphore(HOST_CONCURRENCY))
        cool = _host_cool.get(host, 0)
    if cool > time.time():
        STATS[f"{host} cooldown"] += 1
        raise RuntimeError(f"{host} asked us to back off; cooling down for {cool - time.time():.0f}s more")
    sem.acquire()
    try:
        wait = _shared_slot(host, host_spacing(host), _window_rule(url) if url else None)
    except RuntimeError:
        sem.release()
        raise
    if wait > 0:
        time.sleep(min(wait, 30))
    return sem


def _json(b: bytes):
    """JSON from bytes; some feeds (Caltrans D11) send Latin-1, not UTF-8."""
    try:
        return json.loads(b)
    except UnicodeDecodeError:
        return json.loads(b.decode("latin-1"))


# ---------------- data provenance: every upstream read is recorded (source, URL host, when it was fetched) ----------------
# Tools collect these per call (PROV contextvar); subprocess tools write them to $RW_PROV_FILE for the parent to merge.
PROV = contextvars.ContextVar("rw_prov", default=None)
_prov_lock = _prov_th.Lock()
SOURCES = [  # every upstream route-watch reads. MCP data_sources publishes this with live status.
    {"id": "caltrans_cwwp2", "name": "Caltrans CWWP2 (chain controls, closures, CCTV, RWIS)", "hosts": ["cwwp2.dot.ca.gov"],
     "provides": "chain-control checkpoints (R1/R2/R3/held), lane & full closures, camera catalog + images, roadside weather sensors",
     "used_by": "road_conditions, route_status, plan_route, drive_timeline, road_hazards, cameras, alerts", "refresh": "collector every 10 min (trip routes); 5-min HTTP cache",
     "access": "public, keyless", "home": "https://cwwp2.dot.ca.gov/documentation/"},
    {"id": "caltrans_text", "name": "Caltrans highway information report (roads.dot.ca.gov)", "hosts": ["roads.dot.ca.gov"],
     "provides": "official text report per highway: closures, chain requirements, holds, screening", "used_by": "road_conditions, plan_route, alerts",
     "refresh": "collector every 10 min; 5-min HTTP cache", "access": "public, keyless", "home": "https://roads.dot.ca.gov/"},
    {"id": "udot511", "name": "UDOT Traffic 511 (Utah)", "hosts": ["udottraffic.utah.gov", "www.udottraffic.utah.gov"],
     "provides": "events, road conditions, cameras, roadside weather stations", "used_by": "road_conditions, road_hazards, cameras, alerts",
     "refresh": "collector every 10 min", "access": "public, keyless", "home": "https://www.udottraffic.utah.gov/"},
    {"id": "ndot511", "name": "NDOT 511 (nvroads.com)", "hosts": ["nvroads.com", "www.nvroads.com"],
     "provides": "events, road conditions, cameras, roadside weather stations", "used_by": "road_conditions, road_hazards, cameras, alerts",
     "refresh": "collector every 10 min", "access": "public, keyless", "home": "https://www.nvroads.com/"},
    {"id": "other511", "name": "Other state 511 systems (Idaho, Arizona, ...)", "hosts": ["511.idaho.gov", "www.az511.com", "az511.com"],
     "provides": "camera catalogs and images for corridors leaving UT/NV/CA", "used_by": "cameras, search_cameras",
     "refresh": "catalog daily; images on watch schedule", "access": "public, keyless", "home": "https://511.idaho.gov/"},
    {"id": "synoptic", "name": "Synoptic Data / MesoWest station time series", "hosts": ["api.synopticdata.com"],
     "provides": "RWIS pavement temperature, subsurface temperature, surface condition, air temp, precip and gusts from every network Synoptic aggregates; stored per route in sensor_history",
     "used_by": "pavement_history (collector, hourly with hazards)", "refresh": "collector every 30 min; 10-min cache",
     "access": "needs SYNOPTIC_TOKEN (Synoptic open-access account); OFF without it", "home": "https://synopticdata.com/"},
    {"id": "caltrans_cms", "name": "Caltrans changeable message signs (CMS)", "hosts": ["cwwp2.dot.ca.gov"],
     "provides": "what the overhead/roadside message signs say right now (CHAIN CONTROL AHEAD, closures, holds), by location",
     "used_by": "road_weather", "refresh": "on demand, 5-min cache", "access": "public, keyless", "home": "https://cwwp2.dot.ca.gov/documentation/cms/cms.htm"},
    {"id": "noaa_wssi_p", "name": "NOAA WPC probabilistic Winter Storm Severity Index (WSSI-P)", "hosts": [],
     "provides": "probability of Minor/Moderate/Major/Extreme winter-storm impact in 24-h windows (6-h steps) out to ~7 days",
     "used_by": "plan_route / drive_timeline / best_departure scoring and verdict", "refresh": "WPC ~2x daily; 1-h cache",
     "access": "public ArcGIS MapServer, keyless", "home": "https://www.wpc.ncep.noaa.gov/wwd/wssi/wssi.php"},
    {"id": "hrrr_nbm", "name": "NOAA HRRR (3 km) + National Blend of Models probabilities (via Open-Meteo)", "hosts": [],
     "provides": "hourly snowfall / rain / temperature / visibility (HRRR, ~48 h) and P(precip), P(snow), P(freezing rain), P(ice pellets) (NBM, ~5 d), dense near passes, with model run times",
     "used_by": "road_weather models, plan_route verdict + delay sensitivity", "refresh": "hourly model runs; 20-min cache",
     "access": "Open-Meteo free tier, keyless (daily budget guarded)", "home": "https://open-meteo.com/en/docs/gfs-api"},
    {"id": "udot_forecast", "name": "UDOT Forecasted Road Weather Conditions (3-h road-surface forecast)", "hosts": [],
     "provides": "road-segment surface forecast for the next 24 h in 3-hour windows (Wet / Slushy / Areas of road snow-ice / Snow covered / Unknown), issued by UDOT weather operations",
     "used_by": "road_weather, plan_route, drive_timeline, best_departure, alerts", "refresh": "issued ~hourly; 15-min cache",
     "access": "public 511 map layer, keyless", "home": "https://www.udottraffic.utah.gov/list/futuredrivingconditions"},
    {"id": "plows", "name": "Snowplow GPS breadcrumbs (UDOT + NDOT 511 ServiceVehicles)", "hosts": [],
     "provides": "where plows drove in the last ~30 min (time, speed, heading); stored as plow-pass history per route mile",
     "used_by": "road_weather, pavement_history, plan_route evidence", "refresh": "collector every 10 min",
     "access": "public 511 map layer, keyless", "home": "https://www.udottraffic.utah.gov/map"},
    {"id": "chp_cad", "name": "CHP CAD live incident log", "hosts": ["cad.chp.ca.gov"],
     "provides": "live CHP incidents (closures, spinouts, chain control, collisions) with lat/lon and dispatcher log, per comm center",
     "used_by": "road_weather, road_conditions, plan_route vetoes, alerts", "refresh": "collector every 10 min for watched CA routes",
     "access": "public web page, keyless (ASP.NET postback)", "home": "https://cad.chp.ca.gov/"},
    {"id": "nws", "name": "NWS api.weather.gov (forecasts, alerts, gridded NDFD)", "hosts": ["api.weather.gov", "forecast.weather.gov"],
     "provides": "active watches/warnings/advisories, forecast text, hourly + gridded forecast (Open-Meteo fallback, ~7 days)",
     "used_by": "road_conditions, weather_advisories, zip_forecast, plan_route fallback, alerts", "refresh": "collector every 10-30 min",
     "access": "public, keyless (US government)", "home": "https://www.weather.gov/documentation/services-web-api"},
    {"id": "open_meteo", "name": "Open-Meteo forecast API", "hosts": ["api.open-meteo.com"],
     "provides": "hourly snow, rain, gusts, visibility, temperature along routes (up to 16 days); GFS/ECMWF/ICON/GEM/JMA models",
     "used_by": "plan_route, best_departure, drive_timeline, route weather, zip_forecast, model_agreement",
     "refresh": "trip routes every 20 min (7-day horizon), ZIPs every 30 min", "access": "free tier (non-commercial), keyless",
     "home": "https://open-meteo.com/"},
    {"id": "open_meteo_geo", "name": "Open-Meteo geocoder (GeoNames)", "hosts": ["geocoding-api.open-meteo.com"],
     "provides": "place name -> coordinates for origins, stops, overnight towns", "used_by": "plan_route, find_superchargers",
     "refresh": "on demand; cached", "access": "free, keyless", "home": "https://open-meteo.com/en/docs/geocoding-api"},
    {"id": "wssi", "name": "NOAA WPC Winter Storm Severity Index", "hosts": ["mapservices.weather.noaa.gov"],
     "provides": "impact-based winter storm severity (Limited..Extreme), days 1-3, by route mile", "used_by": "road_hazards, plan_route scoring, alerts",
     "refresh": "trip routes every 30 min", "access": "public, keyless (US government)", "home": "https://www.wpc.ncep.noaa.gov/wwd/wssi/wssi.php"},
    {"id": "avalanche", "name": "avalanche.org forecast map layer", "hosts": ["api.avalanche.org"],
     "provides": "avalanche danger where a route crosses a forecast zone", "used_by": "road_hazards, alerts",
     "refresh": "trip routes every 30 min", "access": "public, keyless", "home": "https://avalanche.org/"},
    {"id": "mrms_radar", "name": "NOAA MRMS / NEXRAD radar (NWS GeoServer, RIDGE, IEM)",
     "hosts": ["opengeo.ncep.noaa.gov", "radar.weather.gov", "mesonet.agron.iastate.edu"],
     "provides": "current reflectivity + precipitation type along routes; single-site loops", "used_by": "live_radar, weather_radar",
     "refresh": "on demand (radar updates ~2 min)", "access": "public, keyless", "home": "https://mrms.ncep.noaa.gov/"},
    {"id": "osrm", "name": "OSRM routing (OpenStreetMap)", "hosts": ["router.project-osrm.org"],
     "provides": "route geometry and drive times for configured and ad-hoc routes", "used_by": "all route tools",
     "refresh": "per route; cached until waypoints change", "access": "public demo server, keyless", "home": "https://project-osrm.org/"},
    {"id": "census_states", "name": "US Census state boundaries (bundled)", "hosts": [],
     "provides": "which states a point or drive is in (offline; cb_2023_us_state_5m, simplified)",
     "used_by": "plan_route ad-hoc routes, drive match, upsert_route, config checks", "refresh": "static file (tools/geo)",
     "access": "public domain (US government work)", "home": "https://www.census.gov/geographies/mapping-files/time-series/geo/cartographic-boundary.html"},
    {"id": "nominatim", "name": "OpenStreetMap Nominatim geocoder", "hosts": ["nominatim.openstreetmap.org"],
     "provides": "reverse geocoding for ZIP lookups along routes", "used_by": "route_zips", "refresh": "on demand; cached",
     "access": "public, keyless (1 req/s policy)", "home": "https://nominatim.org/"},
    {"id": "zippopotam", "name": "Zippopotam.us", "hosts": ["api.zippopotam.us"], "provides": "ZIP -> place name and coordinates",
     "used_by": "track_zips, zip_forecast", "refresh": "on demand; cached 30 days", "access": "public, keyless", "home": "https://zippopotam.us/"},
    {"id": "supercharge_info", "name": "supercharge.info", "hosts": ["supercharge.info"], "provides": "Tesla Supercharger locations and status",
     "used_by": "find_superchargers, ev_charge_plan", "refresh": "daily cache", "access": "public, keyless", "home": "https://supercharge.info/"},
    {"id": "usgs_basemap", "name": "USGS National Map basemap", "hosts": ["basemap.nationalmap.gov"], "provides": "map tiles for radar/route images",
     "used_by": "weather_radar", "refresh": "on demand", "access": "public, keyless", "home": "https://www.usgs.gov/programs/national-geospatial-program/national-map"},
    {"id": "windshield", "name": "Windshield Weather MCP", "hosts": ["mcp.windshieldweather.com"], "provides": "third-party road-weather cross-check (optional)",
     "used_by": "tools/windshield.py (optional CLI)", "refresh": "on demand", "access": "public MCP", "home": "https://windshieldweather.com/"},
]
SOURCE_NAMES = {}
for _s in SOURCES:  # a host shared by several entries is named after the first (primary) one; paths refine it below
    for _h in _s["hosts"]:
        SOURCE_NAMES.setdefault(_h, _s["name"])
PATH_NAMES = [("cwwp2.dot.ca.gov", "/cms/", "caltrans_cms")]


def source_name(host: str) -> str:
    return SOURCE_NAMES.get(host, host)


def _iso(ts) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else "unknown"


def prov_add(rec: dict):
    lst = PROV.get()
    if lst is not None:
        lst.append(rec)
    f = os.environ.get("RW_PROV_FILE")
    if f:
        try:
            with _prov_lock, open(f, "a") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError:
            pass


def _prov_fetch(url, via, fetched_at, err=None):
    host = _host(url)
    path = urllib.parse.urlsplit(url).path
    name = next((s["name"] for h, frag, sid in PATH_NAMES if h == host and frag in path for s in SOURCES if s["id"] == sid), None)
    rec = {"source": name or source_name(host), "host": host, "via": via, "fetched_at": fetched_at, "path": urllib.parse.urlsplit(url).path[:80]}
    if err is not None:
        rec["error"] = f"{type(err).__name__}: {str(err)[:120]}"
    prov_add(rec)


def prov_start() -> list:
    lst = []
    PROV.set(lst)
    return lst


def prov_stored(label: str, ts, upstream=None, oldest=None):
    """A tool answered from route-watch's own store: label what, when it was collected, and its upstream sources."""
    rec = {"source": f"route-watch store: {label}", "via": "stored", "fetched_at": ts}
    if oldest and oldest != ts:
        rec["oldest"] = oldest
    if upstream:
        rec["upstream"] = upstream
    prov_add(rec)


def prov_summary(recs: list) -> list:
    """Group raw records by source: newest/oldest fetch time, how (network/cache/stored), count, errors."""
    groups = {}
    for r in recs:
        if r.get("via") == "stored":
            k = ("stored", r["source"])
        else:
            k = ("fetch", r.get("source"))
        g = groups.setdefault(k, {"source": r["source"], "via": set(), "n": 0, "newest": None, "oldest": None, "errors": []})
        g["n"] += 1
        g["via"].add(r.get("via"))
        for t in (r.get("fetched_at"), r.get("oldest")):
            if t:
                g["newest"] = max(g["newest"] or t, t)
                g["oldest"] = min(g["oldest"] or t, t)
        if r.get("error") and len(g["errors"]) < 3:
            g["errors"].append(r["error"])
        if r.get("upstream"):
            g["upstream"] = r["upstream"]
    out = []
    for g in groups.values():
        d = {"source": g["source"], "via": "/".join(sorted(v for v in g["via"] if v)), "requests": g["n"],
             "fetched_at": _iso(g["newest"])}
        if g["oldest"] and g["newest"] and g["newest"] - g["oldest"] > 60:
            d["oldest_fetched_at"] = _iso(g["oldest"])
        if g["errors"]:
            d["errors"] = g["errors"]
        if g.get("upstream"):
            d["upstream"] = g["upstream"]
        out.append(d)
    return sorted(out, key=lambda d: d["source"])


def _age(iso: str, now=None) -> str:
    try:
        t = time.mktime(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except (ValueError, TypeError):
        return ""
    m = ((now or time.time()) - t) / 60
    return f"{m:.0f} min ago" if m < 120 else f"{m / 60:.1f} h ago"


def prov_footer(summary: list) -> str:
    if not summary:
        return ""
    lines = ["", "---", "Data provenance (UTC; age when this answer was built):"]
    for d in summary:
        rng = f'{d["oldest_fetched_at"]} to {d["fetched_at"]}' if d.get("oldest_fetched_at") else d["fetched_at"]
        lines.append(f'- {d["source"]}: {d["via"] or "?"}, {d["requests"]}x, fetched {rng} ({_age(d["fetched_at"])})')
        for u in d.get("upstream") or []:
            lines.append(f'    - upstream {u["source"]}: {u.get("via", "")} fetched {u["fetched_at"]} ({_age(u["fetched_at"])})'
                         + (f' ERRORS: {"; ".join(u["errors"])}' if u.get("errors") else ""))
        if d.get("errors"):
            lines.append(f'    - ERRORS: {"; ".join(d["errors"])}')
    return "\n".join(lines)


OM_DAILY_BUDGET = int(os.environ.get("RW_OM_DAILY_BUDGET", "9000"))  # free tier: 10k weighted calls/day per IP
OM_HOUR_BUDGET = int(os.environ.get("RW_OM_HOUR_BUDGET", "4000"))  # free tier: 5k/hour
OM_MINUTE_BUDGET = int(os.environ.get("RW_OM_MINUTE_BUDGET", "450"))  # free tier: 600/minute (one dense compare can exceed it)
OM_BACKGROUND_SHARE = 0.7  # the collector may use at most 70% of the day (counted on its own share)
# interactive / public tool calls get their own, smaller daily cap, counted separately, so a burst of public traffic can
# never eat into the collector's share (and the collector can never starve tool calls either)
OM_INTERACTIVE_BUDGET = int(os.environ.get("RW_OM_INTERACTIVE_BUDGET", "2500"))
OM_MAX_WAIT_S = 20  # wait at most this long for the minute window; beyond that, fail fast so callers use stale/NWS fallbacks


def om_weight(url: str) -> float:
    """Open-Meteo's own accounting: each location is a call; >10 variables or >14 days count proportionally more."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    locs = max(1, q.get("latitude", [""])[0].count(",") + 1)
    nvars = sum(len([v for v in q.get(k, [""])[0].split(",") if v]) for k in ("hourly", "daily", "current", "minutely_15"))
    days = float(q.get("forecast_days", ["7"])[0] or 7) + float(q.get("past_days", ["0"])[0] or 0)
    return locs * max(1.0, nvars / 10) * max(1.0, days / 14)


def _om_role() -> str:
    return os.environ.get("RW_OM_ROLE", "interactive")


def om_budget(add: float = 0, now: float | None = None) -> float:
    """Open-Meteo weighted calls used today (UTC) on this host, shared by every process via a small locked file, with
    minute and hour windows. add>0 reserves that many; it waits up to OM_MAX_WAIT_S for the minute window, and raises
    RuntimeError if a window or the daily budget (the collector's share of it, for background jobs) would be exceeded,
    so callers fall back (NWS, or a labelled stale cache) instead of drawing a 429."""
    import fcntl
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, "om_budget.json")
    deadline = time.time() + OM_MAX_WAIT_S
    while True:
        t = now or time.time()
        day = time.strftime("%Y-%m-%d", time.gmtime(t))
        with open(p, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                d = json.loads(f.read() or "{}")
            except ValueError:
                d = {}
            used = float(d.get(day, 0))
            if not add:
                return used
            role = _om_role()
            log = [x for x in d.get("log", []) if t - x[0] < 3600]
            minute = sum(x[1] for x in log if t - x[0] < 60)
            hour = sum(x[1] for x in log)
            by = d.get("by", {}) if d.get("by_day") == day else {}
            bucket = "background" if role == "background" else "interactive"
            mine = float(by.get(bucket, 0)) if bucket == "background" else sum(float(v) for k, v in by.items() if k != "background")
            cap = OM_DAILY_BUDGET * OM_BACKGROUND_SHARE if bucket == "background" else min(OM_INTERACTIVE_BUDGET, OM_DAILY_BUDGET)
            if mine + add > cap:
                raise RuntimeError(f"Open-Meteo daily budget reached ({mine:.0f}/{cap:.0f} weighted calls today for {bucket}); using fallbacks")
            if used + add > OM_DAILY_BUDGET:
                raise RuntimeError(f"Open-Meteo daily budget reached ({used:.0f}/{OM_DAILY_BUDGET} weighted calls today); using fallbacks")
            if hour + add > OM_HOUR_BUDGET:
                raise RuntimeError(f"Open-Meteo hourly budget reached ({hour:.0f}/{OM_HOUR_BUDGET}); using fallbacks")
            if minute + add <= OM_MINUTE_BUDGET or (minute == 0 and add > OM_MINUTE_BUDGET):
                log.append([round(t, 1), round(add, 2)])
                by[role] = round(by.get(role, 0) + add, 1)
                f.seek(0)
                f.truncate()
                f.write(json.dumps({day: round(used + add, 1), "log": log, "by": by, "by_day": day}))
                return used + add
        if now is not None or time.time() + 3 > deadline:
            raise RuntimeError(f"Open-Meteo minute budget busy ({minute:.0f}+{add:.0f} > {OM_MINUTE_BUDGET}/min); using fallbacks")
        time.sleep(3)


FAIL_FORGET_S = 2 * 3600  # two hours past its back-off window with no new failure, a URL starts over
FAIL_MAX_S = 3600  # back-off cap for an endpoint that keeps failing (dead upstream feeds get polled at most hourly)


def _fail_read(p):
    """.fail file -> (consecutive failures, message). Old files hold only the message (count 1)."""
    try:
        txt = open(p).read()
    except OSError:
        return 1, "recent failure"
    head, _, rest = txt.partition("\t")
    return (int(head), rest) if head.isdigit() else (1, txt)


def fail_window(n: int) -> int:
    """Seconds to skip a URL after n consecutive failures: 2, 4, 8, 16, 32 min, then hourly."""
    return min(FAIL_TTL_S * 2 ** max(n - 1, 0), FAIL_MAX_S)


def _disk_fail(url, any_age=False, ttl=None):
    """(until_ts, error) if another process recorded a 5xx/timeout for this URL in the last FAIL_TTL_S (or, with any_age,
    in the last FAIL_FORGET_S), else None. Only cached URLs (ttl > 0) keep failure state."""
    ttl = _ttl_for(url) if ttl is None else ttl
    if not ttl:
        return None
    p = _cache_path(url) + ".fail"
    try:
        m = os.path.getmtime(p)
    except OSError:
        return None
    age = time.time() - m
    n, msg = _fail_read(p)
    win = fail_window(n)
    if any_age:
        return (m + win, None) if age < win + FAIL_FORGET_S else None
    if age >= win:
        return None
    return (m + win, RuntimeError(f"{msg} ({n} consecutive failure(s), shared across processes; retry after {round(win - age)} s)"))


# ---------------- usage + throttling ledger (per upstream host, per UTC day; shared by every process) ----------------
# .cache/usage/YYYY-MM-DD.json under a file lock: {host: {requests, cache, refused, bytes, s2xx, s3xx, s4xx, s5xx, s403,
# s429, neterr, backoff, backoff_until, deny_ts, alerts, last_alert}}. Network requests are written through (they are
# few and need cross-process daily caps); cache hits and refusals are buffered and flushed every LEDGER_FLUSH_S.
# Alerts (telemetry + Slack incoming webhook RW_SLACK_WEBHOOK, at most 1 per host per hour) when a host's daily cap is
# at ALERT_PCT, when it enters a back-off, or when it answers 403/429 DENY_ALERT_N times within an hour.
LEDGER_FLUSH_S = 30
ALERT_PCT = 0.8
DENY_ALERT_N = 3
ALERT_EVERY_S = 3600
LEDGER_KEEP_DAYS = 35
_led_lock = _th.Lock()
_led_buf: dict = {}
_led_flushed = [time.time()]


def _day(t=None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t if t is not None else time.time()))


def _locked_json(path, update=None):
    """Read (and optionally update in place) a small JSON file under an exclusive file lock."""
    import fcntl
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            d = json.loads(f.read() or "{}")
        except ValueError:
            d = {}
        if update:
            d = update(d)
            f.seek(0)
            f.truncate()
            f.write(json.dumps(d, separators=(",", ":")))
        return d


def _ledger_path(day):
    return os.path.join(CACHE, "usage", f"{day}.json")


def _merge(entry: dict, inc: dict):
    for k, v in inc.items():
        if k in ("backoff_until",):
            entry[k] = max(entry.get(k, 0), v)
        elif k == "deny_ts":
            entry[k] = (entry.get(k, []) + v)[-10:]
        else:
            entry[k] = entry.get(k, 0) + v


def _ledger_write(day, incs: dict, path: str | None = None) -> dict:
    """incs = {host: {field: increment}} -> merged into the day's file; returns the updated day dict."""
    def upd(d):
        for h, inc in incs.items():
            _merge(d.setdefault(h, {}), inc)
        return d
    try:
        return _locked_json(path or _ledger_path(day), upd)
    except OSError:
        return {}


def ledger_flush(force=True):
    """Write buffered cache-hit/refusal counts (called on a timer from get(), from usage_report and at exit)."""
    with _led_lock:
        if not _led_buf or (not force and time.time() - _led_flushed[0] < LEDGER_FLUSH_S):
            return
        buf = dict(_led_buf)
        _led_buf.clear()
        _led_flushed[0] = time.time()
    for path, incs in buf.items():  # keyed by file path, so counts land in the CACHE that was current when they happened
        _ledger_write(None, incs, path=path)


def _ledger(host, now=None, write=False, **inc) -> dict | None:
    """Count one event for host. write=True writes through and returns the host's updated day entry."""
    day = _day(now)
    if write:
        return _ledger_write(day, {host: inc}).get(host, {})
    with _led_lock:
        _merge(_led_buf.setdefault(_ledger_path(day), {}).setdefault(host, {}), inc)
    ledger_flush(force=False)
    return None


import atexit as _atexit  # noqa: E402
_atexit.register(lambda: ledger_flush(True))


def slack_alert(key: str, text: str, min_interval_s: float = ALERT_EVERY_S, now: float | None = None,
                props: dict | None = None, sync: bool = False) -> bool:
    """Operational alert, rate-limited per key across processes (.cache/alerts.json): a telemetry event and, when
    RW_SLACK_WEBHOOK (a Slack incoming-webhook URL) is set, a Slack message (sent on a daemon thread, 5 s timeout, never
    through get() so it is not counted or throttled). Returns True if the alert fired, False if rate-limited."""
    now = now if now is not None else time.time()
    box = {}

    def upd(d):
        if key in d and now - float(d[key]) < min_interval_s:
            return d
        box["fire"] = True
        d[key] = now
        return {k: v for k, v in d.items() if now - float(v) < 7 * 86400}
    try:
        _locked_json(os.path.join(CACHE, "alerts.json"), upd)
    except OSError:
        box["fire"] = True
    if not box:
        return False
    try:
        import telemetry  # service/telemetry.py when running inside the collector/server; optional for CLI tools
        telemetry.capture("ops_alert", {"key": key, "text": text[:300], **(props or {})})
    except Exception:  # noqa: BLE001
        pass
    url = os.environ.get("RW_SLACK_WEBHOOK")
    if url:
        def send():
            try:
                body = json.dumps({"text": f"[Scout] {text}"[:3000]}).encode()
                urllib.request.urlopen(urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=5).read()
            except Exception:  # noqa: BLE001
                STATS["slack err"] += 1
        if sync:
            send()
        else:
            _th.Thread(target=send, daemon=True, name="slack-alert").start()
    return True


def _usage_alerts(host, e: dict, now=None, event: str = ""):
    """Decide whether this host's ledger entry needs an alert; rate-limited to one per host per hour."""
    now = now if now is not None else time.time()
    why = []
    cap = host_daily_cap(host)
    used = om_budget() if host == "api.open-meteo.com" else e.get("requests", 0)
    if host == "api.open-meteo.com":
        cap = OM_DAILY_BUDGET
    if cap and used >= ALERT_PCT * cap:
        why.append(f"daily cap {used:.0f}/{cap} ({100 * used / cap:.0f}%)")
    if event == "backoff":
        why.append(f"entered back-off until {time.strftime('%H:%M:%SZ', time.gmtime(e.get('backoff_until', now)))}")
    denies = [t for t in e.get("deny_ts", []) if now - t < 3600]
    if event == "deny" and len(denies) >= DENY_ALERT_N:
        why.append(f"{len(denies)} x 403/429 in the last hour (today: 403={e.get('s403', 0)}, 429={e.get('s429', 0)})")
    if not why:
        return False
    fired = slack_alert(f"upstream:{host}", f"upstream {host}: " + "; ".join(why), now=now,
                        props={"host": host, "requests": e.get("requests", 0), "cap": cap})
    if fired:
        _ledger(host, now=now, write=True, alerts=1)
    return fired


def _note_response(host, now, *, ok=False, code=None, nbytes=0, until=None):
    """Write-through ledger entry for one network attempt, then alert checks."""
    inc = {"requests": 1}
    event = ""
    if ok:
        inc.update(s2xx=1, bytes=nbytes)
    elif code:
        inc[f"s{code // 100}xx"] = 1
        if code in (403, 429):
            inc[f"s{code}"] = 1
            inc["deny_ts"] = [round(now, 1)]
            event = "deny"
    else:
        inc["neterr"] = 1
    if until:
        inc.update(backoff=1, backoff_until=until)
        event = "backoff"
    e = _ledger(host, now=now, write=True, **inc) or {}
    try:
        _usage_alerts(host, e, now, event)
    except Exception:  # noqa: BLE001  (accounting must never break a fetch)
        pass
    if not ok:
        try:  # product analytics (service/analytics.py, when importable): host + status only, throttled per host
            import analytics  # noqa: PLC0415
            analytics.upstream(host, code)
        except Exception:  # noqa: BLE001
            pass


def _cap_check(host, now=None):
    """Raise before a network request if the host's daily request cap is used up (Open-Meteo: om_budget does this)."""
    cap = host_daily_cap(host)
    if not cap or host == "api.open-meteo.com":
        return
    try:
        n = _locked_json(_ledger_path(_day(now))).get(host, {}).get("requests", 0)
    except OSError:
        return
    if n >= cap:
        STATS[f"{host} capped"] += 1
        raise RuntimeError(f"{host}: daily request cap reached ({n}/{cap}, config/upstreams.json); using cached data")


def usage_report(days: int = 1, now: float | None = None) -> dict:
    """Per-upstream usage and throttling, for the admin MCP tool and machine_health.

    Returns {"days": [day, ...] (newest first), "hosts": {host: {requests, cache, refused, bytes, s2xx, s3xx, s4xx, s5xx,
    s403, s429, neterr, backoff (events), backoff_until (iso or None), backing_off (bool), spacing_s, daily_cap,
    cap_used_pct (today), window ("10/60s" or None), alerts}}, "open_meteo": {used_weighted, budget, pct},
    "totals": {...}}. Counts are summed over `days` UTC days; caps and back-off state are for now/today."""
    now = now if now is not None else time.time()
    ledger_flush(True)
    days_l = [_day(now - i * 86400) for i in range(max(1, days))]
    hosts: dict = {}
    for i, d in enumerate(days_l):
        try:
            data = _locked_json(_ledger_path(d)) if os.path.exists(_ledger_path(d)) else {}
        except OSError:
            data = {}
        for h, e in data.items():
            agg = hosts.setdefault(h, {})
            for k, v in e.items():
                if k in ("deny_ts",):
                    continue
                if k == "backoff_until":
                    agg[k] = max(agg.get(k, 0), v)
                elif isinstance(v, (int, float)):
                    agg[k] = agg.get(k, 0) + v
            if i == 0:
                agg["_today"] = e.get("requests", 0)
    out = {}
    for h, e in sorted(hosts.items(), key=lambda kv: -kv[1].get("requests", 0)):
        try:
            st = _host_file(h)
        except OSError:
            st = {}
        until = max(float(st.get("cool", 0) or 0), float(e.get("backoff_until", 0) or 0))
        cap = OM_DAILY_BUDGET if h == "api.open-meteo.com" else host_daily_cap(h)
        today = om_budget(now=now) if h == "api.open-meteo.com" else e.pop("_today", 0)
        e.pop("_today", None)
        w = _host_cfg(h).get("window")
        out[h] = {**{k: round(v) if isinstance(v, float) else v for k, v in e.items() if k != "backoff_until"},
                  "backoff_until": _iso(until) if until > now else None, "backing_off": until > now,
                  "spacing_s": host_spacing(h), "daily_cap": cap,
                  "cap_used_pct": round(100 * today / cap, 1) if cap else None,
                  "window": f"{w[0]}/{w[1]}s" if w else None}
    tot = {k: sum(e.get(k, 0) for e in out.values()) for k in ("requests", "cache", "refused", "bytes", "s4xx", "s5xx", "s429", "backoff")}
    om_used = om_budget(now=now)
    return {"days": days_l, "hosts": out, "totals": tot,
            "open_meteo": {"used_weighted": round(om_used), "budget": OM_DAILY_BUDGET, "pct": round(100 * om_used / OM_DAILY_BUDGET, 1)},
            "rules": [{"id": r.get("id"), "match": r.get("match"), "window": r.get("window")} for r in upstreams().get("rules") or []]}


def usage_text(days: int = 1) -> str:
    """usage_report() as a compact plain-text table (for MCP tools)."""
    r = usage_report(days)
    lines = [f"Upstream usage {r['days'][-1]}..{r['days'][0]} (UTC): {r['totals']['requests']} requests, {r['totals']['cache']} cache hits, "
             f"{r['totals']['refused']} refused locally, {r['totals']['s429']} x 429, {r['totals']['backoff']} back-offs; "
             f"Open-Meteo {r['open_meteo']['used_weighted']}/{r['open_meteo']['budget']} weighted ({r['open_meteo']['pct']}%)"]
    for h, e in r["hosts"].items():
        flags = [f"BACKING OFF until {e['backoff_until']}"] if e["backing_off"] else []
        if e.get("cap_used_pct") is not None and e["cap_used_pct"] >= 100 * ALERT_PCT:
            flags.append(f"cap {e['cap_used_pct']}%")
        lines.append(f"- {h}: {e.get('requests', 0)} req, {e.get('cache', 0)} cache, {e.get('refused', 0)} refused, "
                     f"{e.get('bytes', 0) / 1e6:.1f} MB, 2xx {e.get('s2xx', 0)} 4xx {e.get('s4xx', 0)} 5xx {e.get('s5xx', 0)} "
                     f"429 {e.get('s429', 0)} err {e.get('neterr', 0)}; spacing {e['spacing_s']}s"
                     + (f", cap {e['daily_cap']}/day ({e['cap_used_pct']}%)" if e["daily_cap"] else "")
                     + (f", window {e['window']}" if e["window"] else "") + (f" [{'; '.join(flags)}]" if flags else ""))
    return "\n".join(lines)


def prune_usage(keep_days: int = LEDGER_KEEP_DAYS) -> int:
    d = os.path.join(CACHE, "usage")
    n = 0
    if os.path.isdir(d):
        cutoff = _day(time.time() - keep_days * 86400)
        for f in os.listdir(d):
            if f.endswith(".json") and f[:-5] < cutoff:
                try:
                    os.remove(os.path.join(d, f))
                    n += 1
                except OSError:
                    pass
    return n


# A host that answers 403 DENY_BLOCK_N times in a row (no success between, counted across processes in .cache/hosts)
# is refusing this server: back off from the whole host for DENY_BASE_S, doubling on every refused re-check up to
# DENY_MAX_S, so one probe per day at most. Never retried with another identity: blocked means blocked.
DENY_BLOCK_N = int(os.environ.get("RW_DENY_BLOCK_N", "3"))
DENY_BASE_S = int(os.environ.get("RW_DENY_BASE_S", "3600"))
DENY_MAX_S = int(os.environ.get("RW_DENY_MAX_S", str(24 * 3600)))
_denied: set = set()


def _note_deny(host, now=None):
    """Count a 403 for host; returns the back-off end (ts) once the streak reaches DENY_BLOCK_N, else None."""
    now = now or time.time()
    _denied.add(host)
    box = {}

    def upd(st):
        n = int(st.get("deny_n", 0)) + 1
        st["deny_n"] = n
        if n >= DENY_BLOCK_N:
            box["until"] = st["cool"] = max(float(st.get("cool", 0) or 0), now + min(DENY_BASE_S * 2 ** (n - DENY_BLOCK_N), DENY_MAX_S))
        return st
    try:
        _host_file(host, upd)
    except OSError:
        return None
    return box.get("until")


def _clear_deny(host):
    _denied.discard(host)
    try:
        _host_file(host, lambda st: {k: v for k, v in st.items() if k != "deny_n"})
    except OSError:
        pass


_SECRET_Q = _re.compile(r"((?:key|token|secret|apikey|api_key|access_token|sig|signature)=)[^&]*", _re.I)
FAIL_LOG_KEEP_DAYS = 7


def _fail_log(url, code, err):
    """Append one failed upstream attempt to .cache/failures/YYYY-MM-DD.jsonl (secrets in the query string redacted),
    the raw material for ops/request_backlog.py. Never raises."""
    try:
        kind = str(code) if code else ("timeout" if "timed out" in str(err).lower() or isinstance(err, TimeoutError)
                                       else type(err).__name__)
        d = os.path.join(CACHE, "failures")
        os.makedirs(d, exist_ok=True)
        rec = {"ts": round(time.time(), 1), "host": _host(url), "url": _SECRET_Q.sub(r"\1REDACTED", url)[:300],
               "kind": kind, "err": f"{type(err).__name__}: {str(err)[:160]}", "pid": os.getpid()}
        with open(os.path.join(d, _day() + ".jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
        if not _fail_log.__dict__.get("pruned"):
            _fail_log.pruned = True
            cutoff = _day(time.time() - FAIL_LOG_KEEP_DAYS * 86400)
            for fn in os.listdir(d):
                if fn.endswith(".jsonl") and fn[:-6] < cutoff:
                    os.remove(os.path.join(d, fn))
    except Exception:  # noqa: BLE001
        pass


def get(url: str, timeout: int = 40, raw: bool = False, retries: int = 2, ttl: int | None = None):
    """GET with shared disk cache (TTL by URL rule unless ttl given; 0 = no cache), per-host throttling and cooldown."""
    ttl = _ttl_for(url) if ttl is None else ttl
    host = _host(url)
    cp = _cache_path(url) if ttl else None
    if cp and os.path.exists(cp) and time.time() - os.path.getmtime(cp) < ttl:
        STATS[f"{host} cache"] += 1
        _ledger(host, cache=1)
        _prov_fetch(url, "cache", os.path.getmtime(cp))
        b = open(cp, "rb").read()
        return b if raw else _json(b)
    f = _url_fail.get(url) or _disk_fail(url, ttl=ttl)
    if f and f[0] > time.time():
        STATS[f"{host} negcache"] += 1
        _ledger(host, refused=1)
        _prov_fetch(url, "error", time.time(), f[1])
        raise f[1]
    if host == "api.open-meteo.com" and "/v1/forecast" in url:
        try:
            used = om_budget(om_weight(url))
        except RuntimeError as e:
            _ledger(host, refused=1)
            _prov_fetch(url, "error", time.time(), e)
            raise
        if used >= ALERT_PCT * OM_DAILY_BUDGET:
            _usage_alerts(host, {}, event="cap")
    else:
        try:
            _cap_check(host)
        except RuntimeError as e:
            _ledger(host, refused=1)
            _prov_fetch(url, "error", time.time(), e)
            raise
    if _disk_fail(url, any_age=True, ttl=ttl):  # failed recently (even if the window expired): one attempt, no retry storm
        retries = 0
    last = None
    for i in range(retries + 1):
        try:
            sem = _throttle(host, url)
        except RuntimeError:
            _ledger(host, refused=1)
            raise
        noted = False
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                b = r.read()
            if b[:2] == b"\x1f\x8b":  # some 511 servers gzip even when not asked
                import gzip
                b = gzip.decompress(b)
            STATS[f"{host} net"] += 1
            _note_response(host, time.time(), ok=True, nbytes=len(b))
            noted = True
            if host in _denied:  # a good answer ends a refusal streak
                _clear_deny(host)
            _prov_fetch(url, "network", time.time())
            out = b if raw else _json(b)
            if cp and os.path.exists(cp + ".fail"):
                try:
                    os.remove(cp + ".fail")
                except OSError:
                    pass
            if cp:
                os.makedirs(os.path.dirname(cp), exist_ok=True)
                tmp = f"{cp}.{os.getpid()}.tmp"
                with open(tmp, "wb") as f:
                    f.write(b)
                os.replace(tmp, cp)
            return out
        except Exception as e:  # noqa: BLE001
            last = e
            STATS[f"{host} err"] += 1
            code = getattr(e, "code", None)
            code = code if isinstance(code, int) else None
            until = None
            if code in (429, 503):
                ra = 0
                try:
                    ra = int(e.headers.get("Retry-After") or 0)
                except (TypeError, ValueError, AttributeError):
                    pass
                until = time.time() + max(60, min(ra, 1800))
                with _hosts_lock:
                    _host_cool[host] = until
                try:
                    _host_file(host, lambda st: {**st, "cool": until})
                except OSError:
                    pass
                _note_response(host, time.time(), code=code, until=until)
                _prov_fetch(url, "error", time.time(), e)
                raise
            _fail_log(url, code, e)
            if code == 403:  # a refusal: after DENY_BLOCK_N in a row, stop asking the whole host for hours
                until = _note_deny(host)
                if until:
                    with _hosts_lock:
                        _host_cool[host] = until
            if not noted:  # (a decode error after a good response was already counted)
                _note_response(host, time.time(), code=code, until=until)
            if code and 400 <= code < 500:
                break  # a 4xx won't get better by retrying; cached feeds get a negative cache below
        finally:
            sem.release()
        time.sleep(1.5 * (i + 1))
    if ttl:  # only cached feeds get a negative cache; live camera grabs stay as asked
        prev = _disk_fail(url, any_age=True, ttl=ttl)
        n = (_fail_read(cp + ".fail")[0] + 1) if prev else 1
        _url_fail[url] = (time.time() + fail_window(n), last)
        try:  # shared with every other process (tool subprocesses, collector)
            os.makedirs(os.path.dirname(cp), exist_ok=True)
            with open(cp + ".fail", "w") as fh:
                fh.write(f"{n}\t{type(last).__name__}: {last}"[:300])
        except OSError:
            pass
    _prov_fetch(url, "error", time.time(), last)
    raise last


def prune_http_cache(max_age_s: int = 2 * 86400):
    d = os.path.join(CACHE, "http")
    if not os.path.isdir(d):
        return 0
    n = 0
    for f in os.listdir(d):
        p = os.path.join(d, f)
        try:
            if time.time() - os.path.getmtime(p) > max_age_s:
                os.remove(p)
                n += 1
        except OSError:
            pass
    return n


def cached(name: str, url: str, max_age_s: int):
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, name)
    if os.path.exists(p) and time.time() - os.path.getmtime(p) < max_age_s:
        _prov_fetch(url, "cache", os.path.getmtime(p))
        return json.load(open(p))
    d = get(url, timeout=90, ttl=max_age_s)  # (a ttl also gives the URL a shared negative cache when it fails)
    json.dump(d, open(p, "w"))
    return d


def hav(a, b) -> float:
    """Great-circle miles between (lon,lat) points."""
    R = 3958.8
    la1, lo1, la2, lo2 = map(math.radians, (a[1], a[0], b[1], b[0]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


# There is no default route: every caller names the road or trip it means. Tools say this when nothing was given.
ASK_ROUTE = ("Tell me the road or the trip, e.g. 'Sacramento to Reno', 'Donner Pass', 'Snoqualmie', 'I-70 Eisenhower' or "
             "'Denver to Vail'. Give a route key or highway (list_routes shows them), a pass name, a region or state, or "
             "origin + destination towns.")


def route_waypoints(meta: dict, key: str = "") -> list[tuple]:
    """[start, *via, end] as (lon, lat) for a route config. Every route declares its own start, end and via;
    a route missing any of them is a config error (there is no default to fall back to)."""
    miss = [f for f in ("start", "end") if not (meta.get(f) or {}).get("lonlat")] + ([] if "via" in meta else ["via"])
    if miss:
        raise ValueError(f"route {key or '?'} is missing {', '.join(miss)} (every route declares its own start/end lonlat and via)")
    return [tuple(meta["start"]["lonlat"]), *[tuple(v) for v in meta["via"]], tuple(meta["end"]["lonlat"])]


# ---------- US state lookup (offline) ----------
STATE_NAMES = {"DC": "District of Columbia", "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
               "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
               "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
               "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
               "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
               "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
               "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
               "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
               "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
               "WI": "Wisconsin", "WY": "Wyoming"}

# tools/geo/us_states.json: Census 2023 cartographic boundaries (public domain), simplified; see tools/geo/README.md.
_STATES = None


def _states_index():
    """[(ST, (minx, miny, maxx, maxy), [(ring, bbox), ...])] in 1e-4 degree integers, loaded once."""
    global _STATES
    if _STATES is None:
        d = json.load(open(os.path.join(HERE, "geo", "us_states.json")))
        idx = []
        for st, rings in d["states"].items():
            rs = []
            for r in rings:
                xs, ys = r[0::2], r[1::2]
                rs.append((r, (min(xs), min(ys), max(xs), max(ys))))
            idx.append((st, (min(b[0] for _, b in rs), min(b[1] for _, b in rs), max(b[2] for _, b in rs), max(b[3] for _, b in rs)), rs))
        _STATES = idx
    return _STATES


def _in_ring(x: int, y: int, r: list) -> bool:
    inside, n = False, len(r)
    jx, jy = r[n - 2], r[n - 1]
    for i in range(0, n, 2):
        ix, iy = r[i], r[i + 1]
        if (iy > y) != (jy > y) and x < (jx - ix) * (y - iy) / (jy - iy) + ix:
            inside = not inside
        jx, jy = ix, iy
    return inside


def _seg_d2(x, y, ax, ay, bx, by, k):
    """Squared distance (x scaled by k = cos(lat)) from (x, y) to segment a-b."""
    ax, bx, x = ax * k, bx * k, x * k
    dx, dy = bx - ax, by - ay
    t = 0.0 if not (dx or dy) else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
    px, py = ax + t * dx - x, ay + t * dy - y
    return px * px + py * py


@functools.lru_cache(maxsize=65536)  # timelines ask for the same route points over and over
def state_at(lon: float, lat: float, max_off_mi: float = 5.0) -> str | None:
    """Two-letter US state (50 states + DC) at a point, offline: bbox prefilter, then even-odd point-in-polygon.
    Points just outside every polygon (on a bridge, in a bay, a simplification sliver at a border) take the nearest
    state within max_off_mi; None beyond that (ocean, Canada, Mexico)."""
    x, y = int(round(lon * 1e4)), int(round(lat * 1e4))
    idx = _states_index()
    for st, (a, b, c, d), rings in idx:
        if a <= x <= c and b <= y <= d:
            inside = False
            for r, (ra, rb, rc, rd) in rings:
                if ra <= x <= rc and rb <= y <= rd and _in_ring(x, y, r):
                    inside = not inside
            if inside:
                return st
    if max_off_mi <= 0:
        return None
    m = max_off_mi / 69.0 * 1e4  # degrees of latitude, scaled
    k = math.cos(math.radians(lat))
    best, best_d = None, (m * m)
    for st, (a, b, c, d), rings in idx:
        if not (a - m / max(k, 0.2) <= x <= c + m / max(k, 0.2) and b - m <= y <= d + m):
            continue
        for r, _ in rings:
            n = len(r)
            for i in range(0, n, 2):
                j = (i + 2) % n
                d2 = _seg_d2(x, y, r[i], r[i + 1], r[j], r[j + 1], k)
                if d2 < best_d:
                    best, best_d = st, d2
    return best


def states_along(pts: list, cum: list | None = None, every_mi: float = 5.0) -> list[str]:
    """States a polyline [(lon, lat), ...] passes through, in travel order, sampled every ~every_mi miles (plus both
    ends). cum = cumulative miles per point (lib.Route.cum); computed when omitted."""
    if not pts:
        return []
    if cum is None:
        cum = [0.0]
        for i in range(1, len(pts)):
            cum.append(cum[-1] + hav(pts[i - 1], pts[i]))
    out, nxt = [], 0.0
    for i, (p, m) in enumerate(zip(pts, cum)):
        if m >= nxt or i == len(pts) - 1:
            st = state_at(p[0], p[1])
            if st and st not in out:
                out.append(st)
            nxt = m + every_mi
    return out


def undeclared_states(meta: dict, border_mi: float = 2.0) -> list[str]:
    """Config check without network: states a route's own waypoints (start, via, end) are in that its `states` list
    misses. A waypoint within border_mi of a declared state counts as declared (routes often end on a state line).
    upsert_route checks the full geometry (lib.route_states) instead."""
    have, out = set(meta.get("states") or []), []
    d = border_mi / 69.0
    for lon, lat in route_waypoints(meta):
        st = state_at(lon, lat)
        if not st or st in have or st in out:
            continue
        k = max(math.cos(math.radians(lat)), 0.2)
        near = {state_at(lon + dx / k, lat + dy, 0) for dx, dy in ((d, 0), (-d, 0), (0, d), (0, -d))}
        if not near & have:
            out.append(st)
    return out


def route_states(route) -> list[str]:
    """States a lib.Route passes through, from its geometry (every ~5 mi), in travel order."""
    return states_along(route.pts, route.cum)


def tz_name(lon: float, lat: float) -> str:
    """IANA timezone for a (lon, lat) in the US (offline; approximate boundaries, good to a county or so near a
    line). Pacific, Mountain (Arizona without DST, the Navajo Nation with it), Central, Eastern, Alaska, Hawaii."""
    if lat < 23.5 and lon < -154:
        return "Pacific/Honolulu"
    if lon < -129.9 and lat > 51:
        return "America/Anchorage"  # Alaska incl. the panhandle (Juneau/Haines/Skagway keep Alaska time)
    # Arizona: no DST, except the Navajo Nation in the northeast
    az_west = -114.05 if lat >= 36.2 else -114.6 if lat >= 35.0 else -114.63
    if 31.3 <= lat <= 37.0 and az_west < lon <= -109.045:
        return "America/Denver" if (lat > 35.6 and lon > -111.3) else "America/Phoenix"
    # Pacific / Mountain line
    if lat >= 49.0:
        pac = lon < -115.5
    elif lat >= 45.5:  # Idaho panhandle is Pacific up to the Montana line (Bitterroots)
        pac = lon < -116.05 + (49.0 - lat) * 0.45
    elif lat >= 42.0:  # Oregon/Idaho line; most of Malheur County, OR is Mountain
        pac = lon < -117.0 and not (lon > -118.2 and lat < 44.5)
    else:  # Nevada/California vs Utah/Arizona; West Wendover, NV keeps Mountain time
        pac = lon < -114.05 and not (lon >= -114.1 and 40.6 <= lat <= 40.8)
    if pac:
        return "America/Los_Angeles"
    # Mountain / Central line (Dakotas, Nebraska, Kansas, west Texas)
    mc = -101.5 if lat >= 37.0 else -103.05 if lat > 32.0 else -104.5
    if lon < mc:
        return "America/Denver"
    # Central / Eastern line (Michigan, Indiana, Kentucky, Tennessee, Georgia/Alabama, Florida panhandle)
    ce = -87.6 if lat >= 42.0 else -86.8 if lat >= 41.0 else -87.3 if lat >= 37.8 else -85.8 if lat >= 36.6 else -85.1
    return "America/Chicago" if lon < ce else "America/New_York"


def route_tz(meta: dict) -> tuple[str, str]:
    """(start timezone, end timezone) for a route config, from its own start/end coordinates."""
    s, *_, e = route_waypoints(meta)
    return tz_name(*s), tz_name(*e)


class Route:
    def __init__(self, key: str, meta: dict | None = None):
        """A configured route by key, or an ad-hoc route when `meta` is given (start/end/via like routes.json)."""
        self.key = key
        if meta is None:
            routes = load_routes()
            if key not in routes:
                raise KeyError(f"unknown route {key!r}; known: {', '.join(routes)}")
            meta = routes[key]
        self.meta = meta
        wps = route_waypoints(self.meta, key)
        coords = ";".join(f"{x:.5f},{y:.5f}" for x, y in wps)
        tag = hashlib.sha1(coords.encode()).hexdigest()[:8]  # editing a route's waypoints invalidates its cached geometry
        self._coords, self._tag = coords, tag
        d = cached(f"route_{key}_{tag}.json",
                   f"https://router.project-osrm.org/route/v1/driving/{coords}?overview=full&geometries=geojson",
                   7 * 86400)
        r = d["routes"][0]
        self.pts = r["geometry"]["coordinates"]
        self.miles = r["distance"] / 1609.34
        self.hours = r["duration"] / 3600
        self.cum = [0.0]
        for i in range(1, len(self.pts)):
            self.cum.append(self.cum[-1] + hav(self.pts[i - 1], self.pts[i]))

    def locate(self, p, stride: int = 2):
        """(miles off route, route mile) for a (lon,lat) point. Coarse-to-fine: a fast planar pass over ~400 evenly
        spaced route points picks the 3 nearest regions, then exact great-circle distances are taken around each
        (same answer as a full scan, ~20x faster; statewide feeds locate thousands of records per call)."""
        n = len(self.pts)
        step = getattr(self, "_step", None)
        if step is None:
            step = self._step = max(1, n // 400)
            self._coarse = list(range(0, n, step))
        kx = math.cos(math.radians(p[1]))
        near = sorted(self._coarse, key=lambda i: ((p[0] - self.pts[i][0]) * kx) ** 2 + (p[1] - self.pts[i][1]) ** 2)[:3]
        best_d, best_i = 1e9, 0
        for c in near:
            for i in range(max(0, c - step), min(n, c + step + 1), stride if step > stride else 1):
                d = hav(p, self.pts[i])
                if d < best_d:
                    best_d, best_i = d, i
        return best_d, self.cum[best_i]

    def roads(self) -> list[str] | None:
        """Ordered highway refs the router actually uses ('I 15', 'I 210', 'I 5', ...), from OSRM steps (cached 7 days
        with the geometry). None if unavailable: callers must then not filter anything out by road."""
        if hasattr(self, "_roads"):
            return self._roads
        self._roads = None
        try:
            d = cached(f"route_{self.key}_{self._tag}_steps.json",
                       f"https://router.project-osrm.org/route/v1/driving/{self._coords}?overview=false&steps=true", 7 * 86400)
            out = []
            for leg in d["routes"][0]["legs"]:
                for st in leg["steps"]:
                    if st.get("distance", 0) < 800:
                        continue  # ramps and short connectors
                    for ref in str(st.get("ref") or "").split(";"):
                        ref = ref.strip()
                        if ref and (not out or out[-1] != ref):
                            out.append(ref)
            self._roads = out
        except Exception:  # noqa: BLE001
            pass
        return self._roads

    def bearing_at(self, mi: float, span: float = 1.0) -> float | None:
        """Compass bearing (0 = north, 90 = east) of travel at route mile mi, over +/- span miles."""
        import bisect
        if not self.cum:
            return None
        i = max(0, bisect.bisect_left(self.cum, mi - span) - 1)
        j = min(len(self.pts) - 1, bisect.bisect_left(self.cum, mi + span))
        if i == j:
            return None
        (x0, y0), (x1, y1) = self.pts[i][:2], self.pts[j][:2]
        dx = (x1 - x0) * math.cos(math.radians((y0 + y1) / 2))
        return math.degrees(math.atan2(dx, y1 - y0)) % 360

    def sample(self, every_mi: float):
        """[(route_mile, (lon,lat))] roughly every N miles, including the end."""
        out, nxt = [], 0.0
        for m, p in zip(self.cum, self.pts):
            if m >= nxt:
                out.append((m, tuple(p)))
                nxt = m + every_mi
        out.append((self.cum[-1], tuple(self.pts[-1])))
        return out


class KeylessIterisDisallowed(RuntimeError):
    """The keyless Iteris 511 '/List/GetData/<layer>' path was requested. Every Iteris 511 site's robots.txt disallows
    /list/getdata/, so Scout never fetches it; use the keyed developer API (providers type 'ibi_api') instead."""


def ibi_list(base: str, layer: str, page: int = 100):
    """Retired: Iteris 511 'List/GetData/<layer>' (keyless) is disallowed by robots.txt on every Iteris site. Raises
    KeylessIterisDisallowed before any request. Kept so old callers fail loudly (tests monkeypatch it with fixtures)."""
    raise KeylessIterisDisallowed(f"{base}/List/GetData/{layer}: disallowed by robots.txt; use the keyed ibi_api provider")


def wkt_point(rec):
    try:
        w = rec["latLng"]["geography"]["wellKnownText"]
        lo, la = map(float, w[w.index("(") + 1:-1].split())
        return lo, la
    except Exception:  # noqa: BLE001
        return None


UDOT = "https://www.udottraffic.utah.gov"
NDOT = "https://www.nvroads.com"


# Feeds Caltrans does not publish (checked 2026-12-27: JSON and CSV both answer a permanent nginx 500 while every
# other district's file is 200): no chain-control program in D4/D5/D12, no RWIS in D4/D5/D7/D11/D12. Asking anyway
# only produced ~25 errors/hour. RW_CALTRANS_ASK_ALL=1 re-checks them (e.g. after Caltrans adds a district).
CALTRANS_ABSENT = {("cc", 4), ("cc", 5), ("cc", 12), ("rwis", 4), ("rwis", 5), ("rwis", 7), ("rwis", 11), ("rwis", 12)}


def caltrans(kind: str, district: int):
    """kind: cctv | rwis | cc (chain control) | lcs (lane closures). Returns list of inner records.
    RAISES on failure: a missing feed must never look like 'no chain controls' (callers decide how to report it).
    A feed Caltrans does not publish at all (CALTRANS_ABSENT) is [] without a request: there is nothing to miss."""
    if kind not in ("cctv", "rwis", "cc", "lcs"):
        raise ValueError(kind)
    if (kind, int(district)) in CALTRANS_ABSENT and os.environ.get("RW_CALTRANS_ASK_ALL") != "1":
        return []
    url = f"https://cwwp2.dot.ca.gov/data/d{district}/{kind}/{kind}StatusD{district:02d}.json"
    try:
        return [x[kind] for x in get(url, timeout=60)["data"]]
    except Exception as e:  # noqa: BLE001  (the JSON feed is the flakiest; the same data is published as CSV)
        if kind != "cc":
            raise
        try:
            return _caltrans_cc_csv(get(url[:-5] + ".csv", timeout=60, raw=True))
        except Exception:  # noqa: BLE001
            raise e from None


LOC_KEYS = ("district", "locationName", "nearbyPlace", "longitude", "latitude", "elevation", "direction", "county", "route",
            "routeSuffix", "postmilePrefix", "postmile", "alignment", "milepost")


def _caltrans_cc_csv(raw: bytes) -> list[dict]:
    """Caltrans chain-control CSV -> the same nested records as the JSON feed."""
    import csv
    import io
    out = []
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig", "replace"))):
        out.append({"index": r.get("index"), "recordTimestamp": {"recordDate": r.get("recordDate"), "recordTime": r.get("recordTime")},
                    "location": {k: r.get(k, "") for k in LOC_KEYS}, "inService": r.get("inService"),
                    "statusData": {"statusTimestamp": {"statusDate": r.get("statusDate"), "statusTime": r.get("statusTime")},
                                   "status": r.get("status"), "statusDescription": r.get("statusDescription")}})
    if not out:
        raise ValueError("empty Caltrans CSV")
    return out


def caltrans_cms(district: int) -> list[dict]:
    """Caltrans changeable message signs: [{name, route, direction, lon, lat, text, msg_time}] (in service, non-blank)."""
    d = get(f"https://cwwp2.dot.ca.gov/data/d{district}/cms/cmsStatusD{district:02d}.json", timeout=60, ttl=300)
    out = []
    for x in d.get("data", []):
        c = x.get("cms", {})
        loc, m = c.get("location", {}), c.get("message", {})
        if str(c.get("inService", "")).lower() != "true":
            continue
        lines = []
        for ph in ("phase1", "phase2"):
            p = m.get(ph) or {}
            lines += [p.get(f"{ph}Line{i}", "").strip() for i in (1, 2, 3)]
        text = " / ".join(x for x in lines if x and x != "Not Reported")
        if not text:
            continue
        mt = m.get("messageTimestamp", {})
        try:
            lon, lat = float(loc["longitude"]), float(loc["latitude"])
        except (KeyError, ValueError):
            continue
        out.append({"name": loc.get("locationName", ""), "route": loc.get("route", ""), "direction": loc.get("direction", ""),
                    "lon": lon, "lat": lat, "text": text, "msg_time": f'{mt.get("messageDate", "")} {mt.get("messageTime", "")}'.strip()})
    return out


def ct_epoch(rec) -> float | None:
    """Epoch seconds for a Caltrans recordTimestamp (Pacific local time)."""
    ts = rec.get("recordTimestamp", {})
    if ts.get("recordEpoch"):
        return float(ts["recordEpoch"])
    try:
        import datetime as dt
        from zoneinfo import ZoneInfo
        t = dt.datetime.strptime(f'{ts["recordDate"]} {ts["recordTime"]}', "%Y-%m-%d %H:%M:%S")
        return t.replace(tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()
    except Exception:  # noqa: BLE001
        return None


def superchargers():
    return cached("superchargers.json", "https://supercharge.info/service/supercharge/allSites", 86400)


def nws(url: str):
    return get(url if url.startswith("http") else f"https://api.weather.gov{url}", timeout=40)


# ---------- NWS gridded forecast (free, official, no key): drop-in for Open-Meteo's hourly format ----------
def _iso_dur_hours(s: str) -> int:
    m = _re.match(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?)?", s)
    return (int(m.group(1) or 0) * 24 + int(m.group(2) or 0)) if m else 1


def nws_grid_hourly(lat: float, lon: float) -> dict:
    """NWS NDFD gridpoint forecast (~7 days) as an Open-Meteo-style dict:
    {"elevation": m, "hourly": {"time": [UTC 'YYYY-MM-DDTHH:00'], temperature_2m (F), snowfall (in/h), precipitation (in/h),
    rain (in/h, liquid when > 33F), wind_gusts_10m (mph), visibility (m)}}. Period totals are spread evenly per hour."""
    import datetime as _dt
    pt = nws(f"/points/{lat:.4f},{lon:.4f}")
    grid = get(pt["properties"]["forecastGridData"], timeout=40, ttl=3600)
    p = grid["properties"]
    series = {}

    def expand(name, conv, total=False):
        out = {}
        for v in (p.get(name) or {}).get("values", []):
            if v["value"] is None:
                continue
            start, dur = v["validTime"].split("/")
            t0 = _dt.datetime.fromisoformat(start).astimezone(_dt.timezone.utc)
            n = max(1, _iso_dur_hours(dur))
            val = conv(v["value"]) / (n if total else 1)
            for h in range(n):
                out[(t0 + _dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00")] = val
        series[name] = out

    expand("temperature", lambda c: c * 9 / 5 + 32)
    expand("snowfallAmount", lambda mm: mm / 25.4, total=True)
    expand("quantitativePrecipitation", lambda mm: mm / 25.4, total=True)
    expand("windGust", lambda kmh: kmh * 0.621371)
    expand("visibility", lambda m: m)
    times = sorted(series["temperature"])
    g = lambda k, t, d=0: series.get(k, {}).get(t, d)  # noqa: E731
    temp = [g("temperature", t) for t in times]
    snow = [g("snowfallAmount", t) for t in times]
    prcp = [g("quantitativePrecipitation", t) for t in times]
    return {"elevation": (p.get("elevation") or {}).get("value") or 0, "source": "nws",
            "hourly": {"time": times, "temperature_2m": temp, "snowfall": snow, "precipitation": prcp,
                       "rain": [pr if tp > 33 else 0 for pr, tp in zip(prcp, temp)],
                       "wind_gusts_10m": [g("windGust", t) for t in times],
                       "visibility": [g("visibility", t, None) for t in times]}}

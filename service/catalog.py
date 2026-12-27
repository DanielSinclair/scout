"""Camera catalog: every DOT camera in every configured state, plus config/cameras.json extras.

Providers come from config/providers.json; each type is an adapter in tools/providers/ (ibi = Iteris 511 used by UT, NV,
ID, AZ, ...; caltrans = CWWP2; wsdot, tripcheck, cars511x, atis, wydot, nmroads for the rest of the West).
Route-to-camera matching is cached in route_cameras, keyed by a hash of the route geometry.
"""
from __future__ import annotations

import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import lib  # noqa: E402

import store  # noqa: E402

import providers  # noqa: E402  (tools/providers: one adapter per data platform)

CALTRANS_DISTRICTS = providers.adapter("caltrans").DISTRICTS


def _ibi(state, base):
    return providers.adapter("ibi").cameras(state, {"base": base})


def _caltrans():
    return providers.adapter("caltrans").cameras("CA", {})


def refresh(c, force: bool = False) -> dict:
    """Pull provider camera lists into the catalog. Cameras missing from a feed are marked inactive, never deleted.

    Conservative toward upstreams: a provider is skipped (its existing cameras kept as they are) when it is disabled,
    blocked_from_server (NDOT 403: stored camera URLs still load for viewers), missing its key, a stub, or when its own
    limits.catalog_every_h has not elapsed since its last successful pull (force=True ignores that interval only)."""
    now, counts, seen = time.time(), {}, set()
    cams = []
    skipped = {}
    ok_states = set()
    for st, pv in lib.providers().items():
        if st.startswith("_") or not isinstance(pv, dict):
            continue
        why = providers.skip_reason(pv)
        if why:
            skipped[st] = why
            continue
        if "cameras" not in providers.capabilities(pv):
            continue  # this provider has no camera layer (conditions-only, or stream-only cameras)
        every_h = float((pv.get("limits") or {}).get("catalog_every_h") or 0)
        last = float(store.kv_get(c, f"catalog_refreshed:{st}", 0) or 0)
        if every_h and not force and now - last < every_h * 3600:
            skipped[st] = f"fresh ({(now - last) / 3600:.0f} h old, every {every_h:g} h)"
            continue
        try:
            got = providers.cameras(st, pv)
        except Exception as e:  # noqa: BLE001
            store.event(c, "error", "catalog", f"{st}: {e}")
            continue
        counts[st] = len(got)
        for x in got:  # a multi-state site (New England 511 under VT) also reports NH/ME, as the collector asks per state
            if x["state"] != st:
                counts[x["state"]] = counts.get(x["state"], 0) + 1
        cams += got
        if got:
            store.kv_set(c, f"catalog_refreshed:{st}", now)
            ok_states |= set(providers.states_of(st, pv)) | {x["state"] for x in got}
    for x in lib.extra_cameras():
        cams.append({"id": x.get("id") or f"X-{hashlib.sha1(x['url'].encode()).hexdigest()[:10]}", "state": x.get("state", "X"),
                     "src": x.get("src", "X"), "name": x["name"], "road": x.get("road", ""), "lon": x["lonlat"][0],
                     "lat": x["lonlat"][1], "url": x["url"], "elevation_ft": x.get("elevation_ft")})
    counts["extra"] = len(lib.extra_cameras())
    for x in cams:
        seen.add(x["id"])
        c.execute("""INSERT INTO cameras (id,state,src,name,road,lon,lat,url,elevation_ft,active,first_seen,last_seen)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET name=excluded.name, road=excluded.road, lon=excluded.lon, lat=excluded.lat,
                       url=excluded.url, elevation_ft=excluded.elevation_ft, active=excluded.active, last_seen=excluded.last_seen""",
                  (x["id"], x["state"], x["src"], x["name"], x["road"], x["lon"], x["lat"], x["url"], x["elevation_ft"],
                   int(x.get("_active", True)), now, now))
    # only deactivate cameras from providers that answered this time (every state a multi-state site serves)
    ok_states = sorted(ok_states)
    if ok_states:
        q = ",".join("?" * len(ok_states))
        c.execute(f"UPDATE cameras SET active=0 WHERE state IN ({q}) AND last_seen < ?", (*ok_states, now - 1))
    c.commit()
    store.kv_set(c, "catalog_refreshed", now)
    store.event(c, "info", "catalog", f"refreshed: {counts}" + (f"; skipped: {skipped}" if skipped else ""))
    return counts


def route_cameras(c, key: str, max_off: float = 1.0, kinds: tuple = ("route", "nearby")) -> list[dict]:
    """Cameras that belong to a route (service/routematch.py: on its highway(s) within a tight buffer = 'route', town
    street cameras within ~1 mi = 'nearby'), sorted by route mile, within max_off miles. Cached until the route geometry,
    the catalog or the matching rules change."""
    import routematch
    r = lib.Route(key)
    geom = hashlib.sha1((str(r.pts[:: max(1, len(r.pts) // 200)]) + routematch.VERSION
                         + str(sorted((r.meta.get("highways") or {}).items())) + str(r.meta.get("name"))).encode()).hexdigest()[:12]
    have = c.execute("SELECT COUNT(*) n FROM route_cameras WHERE route=? AND geom=?", (key, geom)).fetchone()["n"]
    stale = c.execute("SELECT 1 FROM kv WHERE k='catalog_refreshed'").fetchone() and \
        store.kv_get(c, f"route_cams_built:{key}", 0) < store.kv_get(c, "catalog_refreshed", 0)
    if not have or stale:
        c.execute("DELETE FROM route_cameras WHERE route=?", (key,))
        xs = [p[0] for p in r.pts]
        ys = [p[1] for p in r.pts]
        pad = 0.05
        cand = c.execute("SELECT id, lon, lat, road, name, state, src FROM cameras WHERE active=1 AND lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?",
                         (min(xs) - pad, max(xs) + pad, min(ys) - pad, max(ys) + pad)).fetchall()
        hw = routematch.route_highways(r.meta)
        for cam in cand:
            p = (cam["lon"], cam["lat"])
            off, mi = r.locate(p, stride=3)
            kind = routematch.classify(dict(cam), off, hw)
            if kind and not routematch.past_ends(r, p, mi):
                c.execute("INSERT OR REPLACE INTO route_cameras (route, geom, cam_id, mi, off_mi, kind) VALUES (?,?,?,?,?,?)",
                          (key, geom, cam["id"], mi, off, kind))
        c.commit()
        store.kv_set(c, f"route_cams_built:{key}", time.time())
    rows = store.rows(c.execute(f"""SELECT rc.mi, rc.off_mi, COALESCE(rc.kind, 'route') kind, cam.* FROM route_cameras rc
                                    JOIN cameras cam ON cam.id = rc.cam_id
                                    WHERE rc.route=? AND rc.off_mi<=? AND cam.active=1
                                    AND COALESCE(rc.kind, 'route') IN ({",".join("?" * len(kinds))}) ORDER BY rc.mi""",
                                 (key, max_off, *kinds)))
    for x in rows:
        x["on_route"] = x["kind"] == "route"
    return rows


def search(c, text: str = "", state: str = "", near: tuple | None = None, radius_mi: float = 15, limit: int = 50) -> list[dict]:
    q, args = "SELECT * FROM cameras WHERE active=1", []
    if state:
        q += " AND state=?"
        args.append(state.upper())
    for w in text.split():
        q += " AND (name LIKE ? OR road LIKE ? OR id = ?)"
        args += [f"%{w}%", f"%{w}%", w]
    if near:
        lon, lat = near
        d = radius_mi / 55
        q += " AND lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?"
        args += [lon - d * 1.3, lon + d * 1.3, lat - d, lat + d]
    out = store.rows(c.execute(q + " LIMIT 2000", args))
    if near:
        for x in out:
            x["dist_mi"] = round(lib.hav(near, (x["lon"], x["lat"])), 1)
        out = sorted([x for x in out if x["dist_mi"] <= radius_mi], key=lambda x: x["dist_mi"])
    return out[:limit]

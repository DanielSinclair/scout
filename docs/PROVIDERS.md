# Data providers (regions)

Scout gets cameras, road conditions, chain controls and incidents from each state's DOT. Every entry in
`config/providers.json` names a `type`, and each type is a small adapter module in `tools/providers/`.

**Nothing is polled just because it is configured.** A route's conditions are fetched only when that route is checked
(someone asks, a watch, or the collector's storm/demand queue). Camera lists are pulled at most every
`limits.catalog_every_h` hours per provider. The new corridors (Northeast, Appalachians, Cascades, NorCal, ID, AK) are
`kind: corridor` with `track: false`: configured, not on a schedule.

**Which states a route uses** comes from its driven geometry: `lib.route_states` samples the OSRM line every ~5 mi
against bundled US Census state boundaries (`tools/geo/us_states.json`, 2023 cartographic boundary file
`cb_2023_us_state_5m`, public domain, simplified to ~0.5 km; details and rebuild recipe in `tools/geo/README.md`).
Ad-hoc plans, the Worker drive match and `upsert_route` (when `states` is empty, or to warn about a missing state) use it.

## What works today (checked 2026-12-26)

| State(s) | Type | Key | Cameras | Conditions | Chain / traction | Incidents | Status from the server |
|---|---|---|---|---|---|---|---|
| CA | `caltrans` | none | yes | text report | checkpoints R-0..R-3 | lane closures | ok |
| UT | `ibi` (Iteris 511) | none | yes | yes | in conditions | yes | ok |
| NV | `ibi` | none | catalog kept | - | - | - | **blocked_from_server** (403) |
| AZ, ID | `ibi_api` (Iteris developer API) | **`AZ511_KEY`, `ID511_KEY`** | yes | - | - | events | skipped until the key is set |
| WA | `wsdot` | optional `WSDOT_ACCESS_CODE` | pass cameras (all with a key) | mountain passes | per pass and direction | - | ok |
| OR | `tripcheck` | none | yes (~1,100) | road & weather reports | per snow zone | yes | ok |
| CO | `cars511x` (COtrip) | none | yes (~1,200 views) | winter driving segments | traction / chain laws | closures | ok |
| MT | `atis` (511mt) | none | yes | - (map tiles only) | chain requirements | events | ok |
| WY | `wydot` | none | - | route reports by highway | in conditions | - | ok |
| NM | `nmroads` (WZDx) | none | yes | fair / difficult / severe | - | closures, roadwork | ok |
| NY | `cars511x` (511NY) | none | yes (~2,900) | winterDriving segments | - | closures | not yet checked from the server |
| PA | `ibi` (511PA) | none | yes (~1,590) | - (RoadConditions 500s) | - | yes | not yet checked from the server |
| VT, NH, ME | `ibi` (New England 511, key `VT`) | none | yes (~370, state from `areaId`) | - (WinterRoads stale) | - | yes | not yet checked from the server |
| NC | `ibi` (DriveNC) | none | yes (~1,020) | yes | in conditions | yes | not yet checked from the server |
| CT, GA, AK | `ibi` | none | yes (350 / 4,330 / 170) | - | - | yes | not yet checked from the server |
| MD | `chart` (CHART) | none | - (video only) | - | - | incidents, closures | not yet checked from the server |
| DE | `deldot` | none | - (video only) | - | - | advisories, closures | not yet checked from the server |
| VA | `vdot` (SmarterRoads) | **`VDOT_SMARTERROADS_KEY`** | stub | stub | - | stub | skipped (needs key, adapter stub) |
| MN | `cars511x` (511MN) | none | yes (~1,970 stills) | winterDriving segments | - | closures | added 2026-12-26, not yet checked from the server |
| KS, IN, NE | `carsapi` (KanDrive, Indiana 511, Nebraska 511) | none | yes (610 / 789 / 1,110) | - | - | - | added 2026-12-26, not yet checked from the server |
| IA | `arcgis` (Iowa DOT open data, CC0) | none | yes (1,236) | - | - | - | added 2026-12-26, not yet checked from the server |
| WI, LA | `ibi_api` (Iteris developer API) | **`WI511_KEY`, `LA511_KEY`** | yes | - | - | events | skipped until the key is set |
| IL | `arcgis` (IDOT layer, Lake County PASSAGE images only) | none | yes (1,581) | - | - | - | added 2026-12-26, not yet checked from the server |
| TX | `arcgis` (City of Austin, city intersections only) | none | yes (826) | - | - | - | added 2026-12-26, not yet checked from the server |
| OH | `ohgo` (OHGO public API) | **`OHGO_KEY`** | yes | - | - | - | skipped until the key is set |
| SD | `atis` (SD511) | none | - | - | - | - | **disabled**: CDN files truncated on 2026-12-26; rechecked weekly |

Not covered (see `docs/CAMERA_SOURCES.md` for what was checked): WV (wv511 cameras are stream-only, low value, skipped), NJ (511nj.org needs an NJDOT/TRANSCOM data
agreement), MA, RI, TN, DC (no feed identified), and the Yukon/BC sides of the Alaska highways. Routes there still get
NWS alerts and weather.

Chain rules from every state are mapped to the Caltrans codes the rest of Scout uses (R-1 chains or snow tires,
R-2 chains unless AWD/4WD, R-3 chains on all, HT held or closed, MIN trucks only). If a chain feed is down, that
state shows as UNKNOWN, not clear.

## Per-source status in every route snapshot

`conditions.report()` isolates each provider and each layer. One state failing never fails a multi-state route
(I-80 used to fail outright when NDOT returned 403). The snapshot carries `sources`:

```json
[{"provider": "UT", "states": ["UT"], "label": "UDOT", "type": "ibi", "status": "partial",
  "layers": {"conditions": {"status": "error", "error": "HTTPError: HTTP Error 500"}, "incidents": {"status": "ok", "n": 2}}},
 {"provider": "NV", "states": ["NV"], "label": "NDOT", "type": "ibi", "status": "blocked_from_server", "layers": {}},
 {"provider": null, "states": ["NJ"], "status": "no_provider", "layers": {}}]
```

Status codes: `ok`, `partial`, `error`, `blocked_from_server`, `needs_key:<ENV>`, `disabled`, `adapter_stub`,
`no_provider`. A layer can also be `rate_limited` (own budget spent) or `skipped` (e.g. no highways configured).
The markdown report adds a "Data sources with gaps" section listing anything that isn't `ok`. A failed condition layer
still shows a visible `FEED UNAVAILABLE` row and a failed chain layer a `FEED_DOWN` (UNKNOWN) row, as before.

## Config fields

```json
"NY": {"type": "cars511x", "base": "https://api-511x-nysdot.carsprogram.org", "label": "511NY", "states": ["NY"],
       "needs_key": false, "key_env": null, "enabled": true, "supplies": ["cameras", "conditions", "incidents"],
       "limits": {"calls_per_min": 4, "daily_cap": 400, "events_ttl_s": 900, "catalog_every_h": 24}}
```

- `states`: every state the entry serves. New England 511 serves VT/NH/ME under the `VT` key. A route with NH
  resolves to it, and a VT+NH route asks it once.
- `supplies`: the layers to use. A layer left out is never requested, e.g. 511PA's broken RoadConditions.
- `blocked_from_server: true`: the upstream refuses this server. Conditions, incidents and camera-list pulls are
  skipped quietly. Cameras already in the catalog stay active, and viewers' browsers can still load their images.
  `RW_IGNORE_BLOCKED=1` tries anyway (e.g. from a home connection).
- `limits`:
  - `calls_per_min` and `daily_cap` are each provider's own budget. The `ibi_api`, `cars511x`, `chart` and `deldot`
    adapters enforce them before every real upstream request (a fresh cache hit is free), with counters in
    `.cache/limits/<label>.json` shared by all processes. For the others they are declared for the usage ledger.
  - `events_ttl_s` sets how long one event download is reused.
  - `catalog_every_h` is the minimum gap between camera-list pulls (`catalog.refresh(c, force=True)` overrides it).

## Keys (all free)

- **AZ511_KEY**: register at https://www.az511.com/my511/register, then request the key at
  https://www.az511.com/developers/doc. The limit is 10 calls per 60 s; Scout uses at most 8/min and 1,500/day, one
  `cameras` call per hour and one `event` call per 5 min while an AZ route is warm.
- **ID511_KEY**: https://511.idaho.gov/my511/register, then https://511.idaho.gov/developers/doc. Same terms.
- **WI511_KEY**: https://511wi.gov/my511/register, then https://511wi.gov/developers/doc. Same Iteris terms (10 calls
  per 60 s); Scout uses at most 8/min and 1,500/day. 511wi.gov's robots.txt disallows the keyless `/list/getdata/`, so
  Wisconsin is only reachable through this key.
- **LA511_KEY**: https://www.511la.org/my511/register, then https://www.511la.org/developers/doc. Same terms and reason.
- **OHGO_KEY**: https://publicapi.ohgo.com/docs/registration. Adds Ohio statewide (ODOT) cameras; Scout pulls the camera
  list once a day at most and stores the full-size `largeUrl` stills.
- **VDOT_SMARTERROADS_KEY**: https://smarterroads.vdot.virginia.gov/. The adapter is a stub (`tools/providers/vdot.py`
  lists the steps to finish it once the feed formats can be seen).
- **WSDOT_ACCESS_CODE** (optional): https://wsdot.wa.gov/traffic/api/. Adds every Washington camera, including the
  SR-410, SR-542 and SR-706 approaches.
- **NV: no key available.** https://www.nvroads.com/developers/doc says developer keys are not being approved while
  NDOT reviews the API. Contact NDOT through nvroads.com (Contact Us) and ask them either to allowlist the server's IP
  for the public List/GetData feed or to issue a developer key. With a key, switch NV to `"type": "ibi_api"`,
  `"key_env": "NV511_KEY"`, set `needs_key: true` and remove `blocked_from_server`.

Set keys in the service environment (e.g. the systemd unit's `EnvironmentFile`) and restart the collector and server
so they see them. No config edit is needed: the providers are already enabled and switch on once the variable is set.

## Source terms and robots.txt (checked 2026-12-26)

Every source is official (state DOT, 511 system or a DOT open-data portal) and fetched with Scout's normal User-Agent.
The running log of every source looked at, including the rejected ones, is `docs/CAMERA_SOURCES.md`.

| Provider | Data host | Terms | Summary | robots.txt |
|---|---|---|---|---|
| MN | api-511x-mn.carsprogram.org | https://www.dot.state.mn.us/information/disclaimer.html | MnDOT: provided as is, use at own risk; no reuse restriction | no robots.txt on the data host |
| KS | kstg.carsprogram.org | https://www.kandrive.gov/help/tou.html | KDOT: as available, no warranty; no reuse or access restriction | kandrive.gov disallows only /images/; data host has none |
| IN | intg.carsprogram.org | https://511in.org/help/tou.html | INDOT: same disclaimer as KanDrive | 511in.org disallows only /images/; data host has none |
| NE | netg.carsprogram.org | https://dot.nebraska.gov/policies-and-disclaimers/ | NDOT allows use of the information at the user's risk; camera images for transportation purposes | 511.nebraska.gov disallows only /images/; data host has none |
| IA | services.arcgis.com (Iowa DOT data portal) | https://www.arcgis.com/home/item.html?id=c4063f200a7b4da5826e2ac86c677cf5 | CC0 1.0 public domain; Iowa DOT's 511 data-feeds page names this layer as the credential-free camera feed | ArcGIS REST, no robots restriction |
| IL | services2.arcgis.com (IDOTAdmin) | https://www.arcgis.com/home/item.html?id=8a885da23dfb46caaa1827ad920fb5b1 | CC BY-SA 2.0, credit IDOT | lakecountypassage.com has no robots.txt; cctv.travelmidwest.com is `Disallow: /`, so its 2,272 images are filtered out |
| TX | services.arcgis.com (City of Austin) | https://www.arcgis.com/home/item.html?id=52f2b5e51b9a4b5e918b0be5646f27b2 | city open data; informational-use disclaimer only | image host has no robots.txt |
| OH | publicapi.ohgo.com | https://publicapi.ohgo.com/docs/terms-of-use | key on every request, as is; nothing on redistribution | none |
| WI, LA | 511wi.gov, www.511la.org `/api/v2` | `/developers/doc` on each site | documented developer API, free key, 10 calls/60 s | `/list/getdata/` disallowed (so keyless use is rejected) |

**Robots finding for the existing Iteris (`ibi`) providers.** On 2026-12-26 the robots.txt of every Iteris 511 site
checked (udottraffic.utah.gov, 511pa.com, newengland511.org, drivenc.gov, ctroads.org, 511ga.org, 511.alaska.gov, and
511wi.gov / 511la.org) has `Disallow: /list/getdata/`, the keyless endpoint the old `ibi` adapter used. Since
2026-12-26 nothing fetches it: `lib.ibi_list` raises before any request and the registry skips type `ibi` even if an
entry enables it. UT (`UT511_KEY`), NC (`NC511_KEY`), CT (`CT511_KEY`), AK (`AK511_KEY`) and GA (`GA511_KEY`, key
pending) moved to the keyed `/api/v2/get/<layer>?key=` API (`ibi_api`); without the key each is skipped as `needs_key`
and makes no request. Camera images still load from `/map/Cctv/<id>`, which robots.txt allows. PA (511pa.com) and New
England 511 have no public developer API (`/developers/doc` is 404), so their keyless sources are disabled. UT and NC
road conditions (keyless RoadConditions layer) and the Iteris roadside weather stations are no longer used.

## Add a state on a platform Scout already supports

Copy an entry and change `base`, `label` and `states`. Or, as admin, call the MCP tool `add_provider(state, type,
base_url)` (type `ibi` is refused). Then run `refresh_camera_catalog` and add the state code to a route's `states` list. Check one request
from the server first, because several sites return 403 to cloud IPs.

Iteris-511 sites disallow the keyless `/list/getdata/` in robots.txt, so add new ones as `ibi_api` with a key (WI, LA).
Castle Rock "next-gen" sites (React map on the 511 domain) publish their camera list at
`https://<xx>tg.carsprogram.org/cameras_v1/api/cameras`: use `carsapi` with that base. State open-data camera layers on
ArcGIS use `arcgis` with the layer URL and a `fields` map. NY is not Iteris
any more. Other Castle Rock "511x" sites can use `cars511x` with their own `api-511x-<xx>.carsprogram.org` base, and
other Iteris ATIS "SafeTravel" sites can use `atis` with their own `<xx>.cdn.iteris-atis.com` base.

## Add a new platform

1. Create `tools/providers/<name>.py` with any of these functions:
   - `cameras(state, pv)`, which returns `_util.camera(...)` records (still images only; stream-only cameras can't be
     catalogued)
   - `conditions(state, pv, route, roads)`, which returns `_util.condition_row(...)`
   - `chain_controls(state, pv, route)`, which returns `_util.chain_row(...)` and uses `_util.chain_status(text)` for the code
   - `incidents(state, pv, route)`, which returns `{mi, type, road, desc}`

   Leave out what the source doesn't have. Use `route.locate((lon, lat))` to place records on the route. Fetch with
   `_util.fetch_limited(pv, name, url, ttl)`, which enforces the entry's `limits` and shares the cache, per-site
   throttle and back-off. Keep TTLs at 300 s or more for events and 3600 s for camera lists.
2. Register it in `TYPES` in `tools/providers/__init__.py`. Set `STUB = True` while it is a placeholder.
3. If it needs a key, set `"needs_key": true, "key_env": "MY_ENV_VAR"`. Without the key, Scout skips the provider cleanly.
4. Add a parser test with a tiny fixture (`tests/test_providers_coverage.py` has inline examples;
   `tests/fixtures/` holds trimmed real captures).

Be polite to the public feeds: use cached fetches only, and never poll faster than the site's own map does.

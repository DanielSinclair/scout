# Camera sources log

A running log of every camera source checked for Scout: added, waiting for a key, or rejected, and why. Append one row
per source per check; never delete rows (a later row supersedes an earlier one for the same source). Rules every source
must meet are in `docs/PROVIDERS.md` (official sources only, terms and robots.txt allow it, Scout's normal
User-Agent, declared limits, demand-driven polling, native-resolution images).

`ops/camera_discovery.py` reads this table every week (see "Weekly check" below). Keep the column order:
date | source | state | cameras | terms | status | notes. Status is one of `added`, `needs key (<signup URL>)`,
`rejected`, `disabled`, `deferred`.

| Date | Source | State | Cameras | Terms | Status | Notes |
|---|---|---|---|---|---|---|
| 2026-12-26 | 511MN (api-511x-mn.carsprogram.org, `cars511x`) | MN | 1,548 sites / ~1,970 stills | MnDOT disclaimer: as is, own risk; no reuse limit | added | Config only. Also winterDriving (417 segments, ~4 MB, 15 min TTL) and closures. |
| 2026-12-26 | KanDrive (kstg.carsprogram.org, `carsapi`) | KS | 610 | https://www.kandrive.gov/help/tou.html: disclaimer only | added | New `carsapi` adapter; one ~330 KB call per 24 h. robots: only /images/ disallowed on kandrive.gov. |
| 2026-12-26 | Indiana 511 (intg.carsprogram.org, `carsapi`) | IN | 789 | https://511in.org/help/tou.html: disclaimer only | added | Snapshot stills (videoPreviewUrl) of INDOT video cameras. |
| 2026-12-26 | Nebraska 511 (netg.carsprogram.org, `carsapi`) | NE | 356 sites / 1,110 views | https://dot.nebraska.gov/policies-and-disclaimers/: use at own risk; camera images for transportation purposes | added | Views named by direction get the site name prefixed. |
| 2026-12-26 | Iowa DOT open data "Traffic Cameras" (ArcGIS, `arcgis`) | IA | 1,236 | CC0 1.0 (item c4063f200a7b4da5826e2ac86c677cf5) | added | The Iowa DOT 511 data-feeds page names this layer as the credential-free camera feed. iowadot.gov site terms forbid bots on the website itself, so 511ia.org's map JSON was not used. Ids derived from the image URL (object ids are renumbered). |
| 2026-12-26 | Iowa 511 CARS-Hub XML (ia.carsprogram.org/hub) | IA | - | CARS-Hub terms | rejected | Needs a login from the Castle Rock request form (an agreement, not a free key). The open-data layer above covers cameras. |
| 2026-12-26 | 511WI developer API (`ibi_api`) | WI | - | documented API, 10 calls/60 s | needs key (https://511wi.gov/developers/doc) | Env `WI511_KEY`. Provider configured, skipped until set. |
| 2026-12-26 | 511WI List/GetData (keyless) | WI | - | - | rejected | robots.txt disallows /list/getdata/. |
| 2026-12-26 | 511LA developer API (`ibi_api`) | LA | - | documented API, 10 calls/60 s | needs key (https://www.511la.org/developers/doc) | Env `LA511_KEY`. |
| 2026-12-26 | 511LA List/GetData (keyless) | LA | - | - | rejected | robots.txt disallows /list/getdata/. |
| 2026-12-26 | SD511 ATIS CDN (sd.cdn.iteris-atis.com, `atis`) | SD | ~130 expected | sd511.org | disabled | icons.rwis/icons.cameras JSON truncated at 4 KB boundaries on the CDN (3 tries), icons.events 403. `recheck: true`: the weekly check tests it again. |
| 2026-12-26 | sdtg.carsprogram.org | SD | 130 | - | rejected | Despite the name it serves Caltrans (cwwp2) cameras, not South Dakota. |
| 2026-12-26 | Mass511 (matg.carsprogram.org) | MA | 313 views | not yet found (SPA) | deferred | 287 of 313 views are TrafficLand-delivered MJPEG streams (commercial licensing); only 26 MassDOT stills would qualify, mostly Boston tunnel ramps. Revisit after reading MassDOT terms. |
| 2026-12-26 | Iteris 511 List/GetData on existing providers (UT, PA, VT/NH/ME, NC, CT, GA, AK) | - | - | - | deferred | robots.txt on every one disallows /list/getdata/. Left unchanged (added earlier, owner's call); migrate to `ibi_api` with one free key per site. |
| 2026-12-26 | ITD GIS "Closed-Circuit Television (CCTV)" layer (gisp.itd.idaho.gov) | ID | 82 locations | ITD spatial data disclaimer | rejected | Locations only, no image URLs; images exist only on 511.idaho.gov, which refuses the server. |
| 2026-12-26 | NDOT open data ITS_ATM (services1.arcgis.com, OpenData_NDOT) | NV | - | - | rejected | Planning inventory (existing devices, gantries), no image URLs. |
| 2026-12-26 | City of Phoenix STR_CCTV_Devices (maps.phoenix.gov) | AZ | 547 poles | - | rejected | Device inventory only, no image URLs. |
| 2026-12-26 | Lake Havasu City AreaCams (lhcgis.lhcaz.gov) | AZ | 6 | - | rejected | Links point back to az511.gov camera pages (same blocked host). |
| 2026-12-26 | RTC Southern Nevada FAST (rtcsnv.com) | NV | - | - | rejected | Camera page answers 403 to Scout's User-Agent; not worked around. |
| 2026-12-26 | City of Henderson traffic info | NV | - | - | rejected | 403 to Scout's User-Agent; not worked around. |
| 2026-12-26 | NPS webcams API (developer.nps.gov /webcams) | AZ, NV, ID | 43 listed | public domain; free api.data.gov key | rejected | The API's `images` are static thumbnails for nearly all webcams; live images load through /media/webcam/loader.cfm, which nps.gov/robots.txt disallows. Useful cams (Grand Canyon SR-64, Flagstaff I-40, Jacob Lake) would need NPS to publish direct image URLs. |
| 2026-12-26 | FAA WeatherCams (weathercams.faa.gov) | AZ, NV, ID | - | none published for data reuse | rejected | No documented public API or reuse terms; many hosted cameras are third-party owned. Ask WCAMExp@faa.gov. |
| 2026-12-26 | NWS Boise webcam page | ID | 14 | - | rejected | Links to eye-n-sky.net, a private network. |
| 2026-12-26 | WYDOT cameras (wyoroad.info) | WY | - | - | rejected | Camera feeds are deliberately obfuscated and list no coordinates; ask WYDOT for its 511 data feed. |
| 2026-12-26 | UDOT TOC_Devices "UDOT Traffic Cameras" (central.udot.utah.gov ArcGIS) | UT | 482 | - | rejected | Checked as a robots-compliant replacement for UT List/GetData: image URLs are retired commuterlink.utah.gov paths that redirect to the home page. |
| 2026-12-26 | IDOT TrafficCamerasTM_Public (ArcGIS, `arcgis`), Lake County PASSAGE images | IL | 1,581 | CC BY-SA 2.0, credit IDOT | added | `where` keeps only lakecountypassage.com snapshots (no robots.txt). |
| 2026-12-26 | IDOT TrafficCamerasTM_Public, IDOT images on cctv.travelmidwest.com | IL | 2,272 | CC BY-SA 2.0 | rejected | Image host robots.txt is `Disallow: /`; the server would fetch them. |
| 2026-12-26 | City of Austin TRANSPORTATION_traffic_cameras (ArcGIS, `arcgis`) | TX | 826 | city open data, informational disclaimer | added | City intersection cameras; TxDOT publishes no statewide still-image feed (video via TrafficLand). |
| 2026-12-26 | OHGO public API (`ohgo`) | OH | unknown until keyed | https://publicapi.ohgo.com/docs/terms-of-use | needs key (https://publicapi.ohgo.com/docs/registration) | Env `OHGO_KEY`; adapter stores `largeUrl` (full size). |
| 2026-12-26 | KYTC trafficCamerasCur_Prd (ArcGIS) | KY | 256 | warranty disclaimer only | rejected | 250 of 256 images on www.trimarc.org, robots.txt `Disallow: /`. |
| 2026-12-26 | ALGO Traffic API (api.algotraffic.com, ALDOT/ALEA app backend) | AL | 613 public | none published | deferred | Undocumented app backend with no published terms; ask ALDOT/UA CAPS before use. |
| 2026-12-26 | NDOT HighwayCamerasDOT (giscat.ne.gov ArcGIS) | NE | 841 | public item, acknowledge NDOT | deferred | Official alternative to the Nebraska 511 camera list already added (same dot511.nebraska.gov images); switch if the CARS list goes away. |
| 2026-12-26 | MnDOT IRIS camera_pub (data.dot.state.mn.us) | MN | 1,580 published | MnDOT disclaimer | deferred | Alternative to 511MN (already added); Greater MN image URL pattern unknown. |
| 2026-12-26 | FL511 developer API / FDOT FL511_Cameras layer | FL | - | - | rejected | fl511.com/developers/doc 404 today; the FDOT layer is stale (2025-01) with dead image host. |
| 2026-12-26 | MoDOT NWSDATA camera layer | MO | 824 | - | rejected | Video (HLS) links only, no stills. |
| 2026-12-26 | IDrive Arkansas | AR | - | images owned by TV station, all rights reserved | rejected | Terms forbid reuse. |
| 2026-12-26 | NDDOT web services | ND | - | REST/GeoJSON only for NDDOT-hosted applications | rejected | Terms. |
| 2026-12-26 | MI, WV, TN, OK, RI, SC, MS, HI, DC, NJ | - | - | - | rejected | No official still-image feed found (TN SmartWay and MS stream video under vendor agreements; NJ needs a TRANSCOM agreement; DC layers are inventory or RTSP only). |
| 2026-12-26 | UDOT Traffic developer API (`ibi_api`, www.udottraffic.utah.gov) | UT | same cameras as before | documented API, 10 calls/60 s | needs key (https://www.udottraffic.utah.gov/developers/doc) | Key approved; env `UT511_KEY` on the droplet. Replaces keyless List/GetData (robots.txt disallows it). Road conditions and roadside weather stations are no longer requested (keyless/map paths); images still from `/map/Cctv/<id>`. |
| 2026-12-26 | DriveNC developer API (`ibi_api`, www.drivenc.gov) | NC | same cameras as before | documented API, 10 calls/60 s | needs key (https://www.drivenc.gov/developers/doc) | Key approved; env `NC511_KEY`. Replaces keyless List/GetData; RoadConditions no longer requested. |
| 2026-12-26 | CTroads developer API (`ibi_api`, ctroads.org) | CT | same cameras as before | documented API, 10 calls/60 s | needs key (https://ctroads.org/developers/doc) | Key approved; env `CT511_KEY`. Replaces keyless List/GetData. |
| 2026-12-26 | Alaska 511 developer API (`ibi_api`, 511.alaska.gov) | AK | same cameras as before | documented API, 10 calls/60 s | needs key (https://511.alaska.gov/developers/doc) | Key approved; env `AK511_KEY`. Replaces keyless List/GetData. |
| 2026-12-26 | 511GA developer API (`ibi_api`, 511ga.org) | GA | same cameras as before | documented API, 10 calls/60 s | needs key (https://511ga.org/developers/doc) | Key pending (requested, not issued); env `GA511_KEY`. Skipped until set. Replaces keyless List/GetData. |
| 2026-12-26 | 511PA List/GetData (keyless, `ibi`) | PA | ~1,590 | - | disabled | robots.txt disallows /list/getdata; no public developer API (511pa.com/developers/doc is 404). Existing catalog cameras kept, no longer refreshed. |
| 2026-12-26 | New England 511 List/GetData (keyless, `ibi`) | VT, NH, ME | ~370 | - | disabled | robots.txt disallows /list/getdata; no public developer API (newengland511.org/developers/doc is 404). |
| 2026-12-26 | Iteris keyed developer API status for NV, AZ, ID, WI, LA | - | - | documented API | deferred | NV `NV511_KEY`: key pending. ID `ID511_KEY`, WI `WI511_KEY`: approved. AZ `AZ511_KEY`, LA `LA511_KEY`: not requested yet. (Status note only; each state has its own row.) Supersedes the 2026-12-26 "deferred" Iteris row above: no keyless List/GetData is fetched anywhere now. |

## Weekly check (ops/camera_discovery.py)

`deploy/route-watch-discovery.timer` runs `ops/camera_discovery.py` every Monday (15:20 UTC, randomised by 20 min). It is
**installed but not enabled** by `deploy/deploy.sh`. To turn it on, on the droplet:

```sh
systemctl enable --now route-watch-discovery.timer
systemctl start route-watch-discovery.service   # one run now; output in: journalctl -u route-watch-discovery
```

Each run:

1. Diffs the camera catalog per state against last week's snapshot (new and removed cameras). No upstream requests:
   the collector's own catalog refresh, which honours `catalog_every_h`, keeps the catalog current.
2. Flags dead providers: usable providers whose last successful camera pull is older than max(3 x `catalog_every_h`,
   72 h), or that have no active cameras.
3. For each `needs_key` provider whose key has appeared since the last run, makes one budgeted camera call to confirm
   it works. Providers still waiting are listed with their env var.
4. For each disabled provider with `"recheck": true` (SD today), makes one budgeted camera call and reports whether the
   feed works again. It never enables anything itself.
5. Counts this log's rows by status and warns when a source marked added / needs key here has no provider in
   `config/providers.json`.

It posts a short summary to Slack through `RW_SLACK_WEBHOOK` (the same `lib.slack_alert` mechanism as the other ops
alerts), records it in the events table, and writes `$RW_DATA/camera_discovery.json` (report) and
`camera_discovery_state.json` (last snapshot and key state). `--dry-run` prints only; `--no-probe` makes no upstream
requests at all.

Finding new sources is still a person's (or agent's) job: verify the terms and robots.txt, add the provider with
limits, add a fixture test, and append a row here.

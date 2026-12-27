# Coverage research: 18 uncovered states, plus PA, VT/NH/ME and SD re-checks (2026-12-27)

This is research only. No repo file was edited, nothing was registered or submitted, and nothing was deployed.
Probes ran from the MacBook with the honest UA `Scout/1.0 (+https://scout.danielsinclair.me; open-source winter road
conditions service)`, about 09:00–09:45 UTC. Each probe fetched robots.txt, a docs page, or one small sample per
endpoint. **None were run from the DigitalOcean server.** Check one request from the server before enabling anything,
because NV, AZ and ID return 403 to it.

This builds on `docs/CAMERA_SOURCES.md` (2026-12-26, cameras only). Where that log already rejected a source and
nothing has changed, this file says so. New findings are marked **NEW**.

"No robots.txt" means the host returns 404 at /robots.txt, or returns its SPA's HTML there. Either way, no path is
disallowed.

## Summary table

| State | Platform | API / feed | Key? | Layers | robots / terms | Recommendation |
|---|---|---|---|---|---|---|
| **SD** (re-check) | Iteris ATIS SafeTravel (sd511.org) | `sd.cdn.iteris-atis.com/geojson/icons/metadata/icons.{cameras,rwis,road-work,obstructions,restriction,incidents-accidents,disturbances,disasters,scheduled-events}.geojson` | no | cameras: 173 views on camera sites plus 556 views on RWIS sites, all JPEG `latest.jpg`. RWIS surface data. Closures (obstructions, e.g. "ROAD CLOSED FOR THE SEASON"), restrictions, road work. Road-condition colours are map tiles only. | CDN has no robots.txt (S3 403). Disclaimer is at sd.gov KB0010221, a JS page that could not be read. | **Existing `atis` adapter works again.** **NEW:** the JSON is complete today (43 KB and 242 KB parse cleanly). `icons.events` is not broken: it was split into the layers listed here. Re-enable SD and point incidents/closures at the new layer names (small change). |
| **RI** | RIDOT custom pages, plus a RIDOT ArcGIS layer | `https://dotgis.risegis.us/hosting/rest/services/VueWorks/TMC_ITS_Assets/MapServer/2` (RIDOT's own camera map uses it) | no | cameras: 158 with lat/lon, JPEG stills at `www.dot.ri.gov/img/travel/camimages/*.jpg`; the sample image was 1 min old. Advisories exist as HTML only. | No robots.txt on dot.ri.gov or risegis.us. No terms page published. | **NEW. Existing `arcgis` adapter works**, with fields `{id: EquipmentID, name: Description, url: CCVEWebURL}` and `where: Enabled=1`. Strip trailing whitespace from URLs and URL-encode spaces. |
| **VT/NH/ME** (re-check) | Iteris 511 site (newengland511.org), fed by the NE Compass ATMS | **NEW: NE Compass Developer Portal** `https://nec-por.ne-compass.com/NEC.XmlDataPortal/api/c2c?networks={Vermont,NewHampshire,Maine}&dataTypes=…` (TMDD/C2C XML) | **no** | cctvStatusData: lat/lon, e.g. 89 VT cameras. cctvSnapshotData: base64 JPEG plus timestamp (NH: 182 images, 5.4 MB, fresh). incidentData, laneClosureData, essData (RWIS), dmsData, trafficCondData. | nec-por has no robots.txt. Terms grant "non-exclusive, limited, and revocable rights to use, reproduce, and redistribute the Data" with attribution to MaineDOT/NHDOT/VTrans. No logos, no claim of ownership or affiliation. | **Needs a new adapter (`necompass`), keyless.** Best-value new source: three states, explicit redistribution licence. Snapshots arrive inline, so Scout must decode and store the JPEGs and serve them itself. Pull snapshots at most every 10–15 min per state. |
| **MO** | MoDOT Traveler Information Map (custom, ArcGIS Server) | `https://mappingsit2ext.modot.mo.gov/arcgis/rest/services/TravelerInformation/RoadConditions/MapServer/{0-4}` (winter road condition polylines, `ROAD_COND_CODE` = CLEAR / MOSTLY CLEAR / PARTLY COVERED / COVERED / CLOSED) and `…/TravelerInformationData/MapServer` (Incident / Work Zone / **Winter Closed** / Flood points and lines) | no | conditions (winter), closures, incidents, floods. Cameras are HLS only (rejected 12-26). | No robots.txt on the GIS host. No MoDOT data terms found. | **NEW. Needs a small new adapter**: ArcGIS line conditions plus closures. Build one generic `arcgis_conditions` adapter for MO and OK together. |
| **OK** | OKRoads, an ArcGIS Experience app (okroads.org); OKTraffic, an Angular SPA | `https://services.arcgis.com/268FQVIBhnf3Eunr/arcgis/rest/services/Prod_OKRoadsRoadways_2024_ViewLayer/FeatureServer/0` (1,205 highway segments: STATUS, SNOWPACKED, ICE, BLOWINGSNOW, FLOODED…), `RoadClosureViewLayer/FeatureServer/0`, `HighwayCamera_prod_ViewLayer/FeatureServer/0` | no | conditions (winter), closures. The camera layer exists but had 0 rows today; it is probably filled during winter events. | ArcGIS Online items are `public`, owner `udsd651` ("OKRoads_Public"). No licence text. | **NEW. Needs the same small `arcgis_conditions` adapter as MO.** Re-check the camera layer during a storm. |
| **MA** | Castle Rock CARS next-gen (mass511.com) | `https://matg.carsprogram.org/cameras_v1/api/cameras` (311 cameras). Events are GraphQL only (`cms_v1/api/graphql`), undocumented. | no | cameras: 287 are TrafficLand MJPEG with `videoPreviewUrl` JPEGs on public.carsprogram.org, 26 are MassDOT stills. | mass511.com robots disallows only /images/; matg has no robots.txt. mass.gov's developer page returned 403 to our fetch. Search snippets say MassDOT camera access goes through TrafficLand by request. | **Existing `carsapi` works technically.** Licensing is unclear, so it stays deferred (as on 12-26). Ask MassDOT whether the preview JPEGs may be shown; otherwise limit to the 26 MassDOT stills. |
| **PA** (re-check) | Iteris 511 (511pa.com) | **NEW:** PennDOT data feeds by request: RCRS (incidents, roadwork, **winter road conditions**), plus camera streams under a video-sharing licence. `511pa.com/api/v2/get/cameras` exists ("Invalid Key") but has no public signup. | **yes (request form)** | events, winter conditions, closures. Cameras are streams (stills unconfirmed). | robots disallows /list/getdata/ but not /api/. Terms PDF plus video licence. PennDOT must be credited in public apps. | **Needs key: submit the PennDOT Data Feed Request Form** (below). Then decide `ibi_api` (if they issue an /api/v2 key) or a new RCRS adapter. |
| **SC** | Iteris ATIS SafeTravel (511sc.org) | `sc.cdn.iteris-atis.com/geojson/icons/metadata/icons.{cameras,incident,construction,…}.geojson` | no | cameras: 797 with `image_url` PNG thumbnails (scdotsnap.skyvdn.com). Incidents and construction. rwis and events are 403. | CDN has no robots.txt. **511SC disclaimer forbids publishing, transmitting or displaying any content without SCDOT's written permission.** | **Not feasible without permission.** Technically `atis` plus a small tweak, since SC cameras are flat `image_url` features. Ask SCDOT for written permission. |
| **TN** | TDOT SmartWay (Angular SPA) | **NEW:** the TDOT open-data API `https://www.tdot.tn.gov/opendata/api/public/{RoadwayCameras,RoadwayIncidents,RoadwayOperations,RoadwayWeather,RoadwaySevereImpact,…}` exists. SmartWay calls it with its own embedded app key. | **yes, no public signup** | cameras, incidents, construction, weather, severe impact | smartway.tn.gov robots is allow-only; tdot.tn.gov has no robots.txt. No API terms published. | **Needs a key from TDOT.** Do not reuse the SmartWay app key. Ask TDOT for a developer key, then write a small new adapter. |
| **FL** | Iteris 511 (fl511.com) | `fl511.com/api/v2/get/…` exists ("Invalid Key"), but `/developers/doc` is 404 and `/developers` redirects to /notfound. FDOT also has an FL-ATIS "Third Party Data Feed" (agreement). | **yes, no public signup** | cameras, events, closures (if keyed) | robots disallows /list/getdata/ but not /api/. No data terms on /about. | **Needs a key: ask FDOT** via fl511.com/contact. Then `ibi_api` works unchanged. Low winter value. |
| **MI** | Mi Drive (MDOT custom) | MDOT RIDE (Real-Time Data Exchange) via a MiLogin for Business account. Listed datasets are DMS and truck parking. MDOT has a WZDx feed (registry endpoint was down today). | yes (account) | RIDE: DMS, truck parking. No camera or condition feed is published. | michigan.gov returned 403 to our fetch (not retried or worked around). | **Not feasible for cameras/conditions yet.** Email MDOT-ITS-Data@Michigan.gov to ask whether Mi Drive camera stills or conditions can be offered. Optional: MiLogin plus RIDE. |
| **KY** | GoKY (custom Google Maps), SnowKY | KYTC `Ky_WebCams_WGS84WM/MapServer/0`: 226 cameras, of which 220 have images on trimarc.org and 6 on trafficwise.org. No public conditions or closures feed found. | no | cameras only (restricted) | **trimarc.org robots.txt `Disallow: /`** (rejected 12-26; unchanged) | **Not feasible.** Ask KYTC/TRIMARC for permission or a feed. The 6 Indiana TrafficWise cameras are already Indiana's. |
| **AL** | ALGO Traffic (ALDOT/ALEA, UA CAPS; React SPA behind Incapsula) | api.algotraffic.com (undocumented app backend) | ? | cameras (~613), events | No published terms. The site is behind an Incapsula bot wall. | **Not feasible without permission** (deferred 12-26). Ask ALDOT/CAPS. |
| **AR** | IDrive Arkansas (custom) | none public | – | – | **Acceptable-use policy: ARDOT data is copyrighted, and third-party apps (paid or free) are not authorised.** Camera images belong to TV partners. | **Not feasible (terms).** ARDOT PIO offers "custom solutions"; ask if wanted. |
| **ND** | NDDOT Travel Info (travel.dot.nd.gov, custom ArcGIS) | NDDOT REST/GeoJSON services | – | conditions, closures, work zones | **Terms: the services are for NDDOT-hosted applications only; work-zone GeoJSON is "not to be consumed directly in any public-facing application"; other use needs written consent.** | **Not feasible (terms).** Ask NDDOT for written consent. |
| **MS** | MDOTtraffic (custom; `api.mdottraffic.com` requires login) | none public | – | cameras are Wowza streams | – | **Not feasible.** Contact MDOT. |
| **NJ** | 511NJ (TRANSCOM) | List/GetData 403, `/api/client/*` 401 (12-26) | agreement | – | 511nj.org robots `Allow: /`, but the data needs an NJDOT/TRANSCOM agreement | **Not feasible without a data agreement.** |
| **WV** | WV511 (custom ASP.NET) | `wv511.org/wsvc/gmap.asmx/buildCamerasJSONjs` (12-26), undocumented | no | 132 cameras, stream-only. Events exist on the map. | No robots.txt. No terms found. | **Low value.** Would need a new adapter for incidents only. Skip unless asked. |
| **HI** | GoAkamai (ICx, custom) | none public (data.gov camera list is stale) | – | cameras on Oahu/Maui | no robots.txt | **Not feasible / low winter value.** Contact HDOT if ever wanted. |

## Per-state notes and sources

### SD (re-check of the disabled `atis` provider)
- Site: https://www.sd511.org (Iteris ATIS SafeTravel 4). The page references `sd.cdn.iteris-atis.com/geojson/icons/metadata/`.
- Today `icons.cameras.geojson` (42,975 B, 40 sites, 173 views) and `icons.rwis.geojson` (241,850 B, 140 sites, 556
  views) both parse completely. The 4 KB truncation seen on 12-26 is gone. Images are
  `https://sd.cdn.iteris-atis.com/camera_images/<site>/<n>/latest.jpg`.
- The current site JS names the event layers `icons.road-work`, `icons.incidents-accidents`, `icons.restriction`,
  `icons.disturbances`, `icons.disasters`, `icons.obstructions` and `icons.scheduled-events`. `icons.events` (what
  `atis.py` reads) and `icons.road_conditions` return 403 because they no longer exist. Today `obstructions` held 3
  closures, `restriction` 5 and `road-work` 22.
- `sdtg.carsprogram.org` has robots `Disallow: /` and serves Caltrans cameras, so it stays rejected.
- Disclaimer link: https://www.sd.gov/cs?id=kb_article_view&sysparm_article=KB0010221 (JS-rendered; could not be read).
- Action: set `enabled: true`. Optionally add an `event_layers` list to the provider entry, read by `atis.incidents`,
  so SD uses the new names while MT keeps `events`. SD has no chain law.

### RI
- Traveler page: https://www.dot.ri.gov/travel/ ; camera map: https://www.dot.ri.gov/travel/traffic_camera_map/
- The map loads `https://dotgis.risegis.us/hosting/rest/services/VueWorks/TMC_ITS_Assets/MapServer/2` ("RIDOT
  Cameras", 158 records). Fields: EquipmentID, Description, Latitude, Longitude, Direction, Enabled, CCVEWebURL (JPEG).
  Some URLs have a trailing tab and use `http://`. HEAD on one image returned 200 image/jpeg, 59 KB, Last-Modified 1 min
  before the request.
- Advisories: https://www.dot.ri.gov/travel/traveladvisories.php (HTML only). Winter: https://www.dot.ri.gov/travel/winter.php
- No robots.txt (dot.ri.gov redirects /robots.txt to the home page; risegis.us returns 404). No terms page.

### VT / NH / ME (New England 511 re-check)
- newengland511.org is Iteris. Its robots.txt disallows /list/getdata/, and `/developers/doc` is 404. `/api/v2/get/cameras`
  answers "Invalid Key", but there is no public way to get a key.
- **The site footer links the NE Compass Developer Portal:** http://nec-por.ne-compass.com/DeveloperPortal
  - Feeds per network (Maine, NewHampshire, Vermont): cctvSnapshotData, cctvStatusData, dmsData, essData,
    incidentData, laneClosureData (Maine also has ferry and no-ferry variants), networkData, trafficCondData,
    tvtStatusData, WazeIncidentData. The format is C2C/TMDD XML; schemas are in "Compass C2C Schemas.zip" on the portal.
  - Terms: http://nec-por.ne-compass.com/DeveloperPortal/Home/Terms ; data sharing principles: /DeveloperPortal/Home/DataSharing
  - Samples: VT cctvStatusData was 39.5 KB with 89 cameras (lat/lon in micro-degrees, roadway, direction). VT
    incidentData was 10 KB with start/end lat/lon, roadway, lane detail and description. NH cctvSnapshotData was 5.4 MB
    with 182 base64 JPEGs, each timestamped about 5 min earlier.
- Adapter sketch: cameras from cctvStatusData (positions), plus a snapshot pull that decodes each JPEG into Scout's
  image store. Incidents from incidentData plus laneClosureData. Pavement state from essData. Attribution line:
  "Data: MaineDOT, NHDOT, VTrans (Tri-State)".

### MO
- Map: https://traveler.modot.org/map/ (MoDOT custom, ArcGIS Server backend).
- `https://mappingsit2ext.modot.mo.gov/arcgis/rest/services/TravelerInformation?f=pjson` lists RoadConditions,
  TravelerInformationData, NWSDATA and others.
- RoadConditions layers 0–4 ("WRC Level 1–5") had 377/376/206/… features. Fields: DATA_ID, LEVEL_NO, ROAD_COND_CODE.
  The renderer values are CLEAR, MOSTLY CLEAR, PARTLY COVERED, COVERED and CLOSED.
- TravelerInformationData has Incident Closed (layer 21: 9 today), Work Zone Closed, **Winter Closed** (23 point / 30
  line), and Flood layers. Fields: ROUTE, DIRECTION, COUNTY_NAME, STATUS_CODE, TYPE_CODE, START_DATE/END_DATE and others.
- NWSDATA cameras are HLS only (rejected 12-26). No robots.txt on the GIS host. No MoDOT data-reuse terms found
  (modot.org has privacy and social-media pages only).

### OK
- okroads.org redirects to an ArcGIS Experience (item dbfe5818150b4ab0ab9d67f997026710), whose web map
  (item 8b022c1b8b164015a3d8e3939585f4ba, "OKRoads_Public", public) uses:
  - `…/Prod_OKRoadsRoadways_2024_ViewLayer/FeatureServer/0`: 1,205 highway segments. Fields: ROUTE, CO_NAME,
    STATUS (e.g. CLEAR), SNOWLEVEL, SNOWPACKED, ICE, BLOWINGSNOW, FLOODED, FOG, COMMENT. Edited minutes before the probe.
  - `…/RoadClosureViewLayer/FeatureServer/0`: 4 closures (ROADWAY, DESC_, STATUS).
  - `…/HighwayCamera_prod_ViewLayer/FeatureServer/0`: 0 rows today. ODOT says okroads shows about 596 snowplow cameras
    during events.
  - Also `Prod_WeatherCounty_ViewLayer` (county and local road conditions) and `MATT_view_layer` (truck images).
- OKTraffic (https://oktraffic.org) is an Angular SPA with no documented API. The ODOT pages say the same.

### MA
- mass511.com is Castle Rock next-gen. Its JS references `https://matg.carsprogram.org`, `cms_v1/api/graphql`,
  `traveltimes_v1`, `avl_v2/api/images` and `public.carsprogram.org/ma/prod`.
- `matg…/cameras_v1/api/cameras`: 311 cameras (178 KB). Of these, 287 are MJPEG views whose stream URL is api.trafficland.com
  (carrying a Castle Rock key), each with a `videoPreviewUrl` JPEG. The other 26 are STILL_IMAGE.
- MassDOT developer page: https://www.mass.gov/info-details/highway-data-for-developers. It returned 403 to WebFetch and
  was not retried. Search snippets say the camera API (1 frame / 120 s) is by email to TrafficLand, and the work-zone API
  needs a free MassDOT portal key.
- Status unchanged from 12-26: deferred on camera licensing. Events would need an undocumented GraphQL call, so skip.

### PA (re-check)
- 511pa.com is Iteris. robots.txt disallows /list/getdata/, and `/developers/doc` is 404. `/api/v2/get/cameras` answers
  "Invalid Key".
- **PennDOT data feeds:** https://www.pa.gov/en/services/penndot/request-access-to-transportation-related-data-feeds.html
  - RCRS: real-time incidents, roadwork, winter road conditions and other events. Docs:
    https://www.pa.gov/agencies/penndot/programs-and-doing-business/online-services/developer-resources-documentation-api.html
  - Cameras: streaming video from 950+ cameras under a Non-Exclusive Video Sharing License Agreement.
  - Request form: https://paiedprod.powerappsportals.us/DataFeedRequestForm/ ; questions: penndotdata@pa.gov
  - Free. PennDOT must be credited as the source in public apps.

### SC
- 511sc.org is Iteris ATIS SafeTravel 4. CDN `sc.cdn.iteris-atis.com`: `icons.cameras` is 664 KB with 797 cameras,
  each with `image_url` (PNG thumbnail on scdotsnap.us-east-1.skyvdn.com) plus HLS. `icons.incident` was empty today.
  rwis and events return 403.
- Disclaimer https://www.511sc.org/static/disclaimer.html: "You may not modify, publish, transmit, display … any of the
  content … without the express written permission of SCDOT." That rules SC out until SCDOT grants permission.
  Contact: https://www.511sc.org/static/contact_us.html

### TN
- smartway.tn.gov loads `config/config.prod.json`, which gives `apiBaseUrl: https://www.tdot.tn.gov/opendata/api/public/`
  with layers RoadwayIncidents, RoadwayOperations, RoadwayCameras, RoadwayMessageSigns, RoadwaySpecialEvents,
  RoadwayWeather, RoadwayCountyWideWeather and RoadwaySevereImpact. It also gives an `apiKey` belonging to the SmartWay
  app, plus a Waze ArcGIS layer.
- **That key is SmartWay's, not ours.** Using it would be piggybacking, so it was not used, and no API call was made.
  There are no public API docs or signup (`/opendata/swagger` and `/opendata/help` are 404).
- `tntg.carsprogram.org` resolves, but `/cameras_v1/api/cameras` returns 404.
- Ask TDOT (Traffic Operations Division, https://www.tn.gov/tdot/traffic-operations-division.html) for a developer key.
  Then write a small adapter.

### FL
- fl511.com is Iteris. robots.txt disallows /list/getdata/. `/developers/doc` is 404 and `/developers` redirects to
  /notfound. `/api/v2/get/cameras` answers "Invalid Key".
- FDOT documents an "FL-ATIS Third Party Data Feed" (User's Guide v1.1, 2010, FDOT document library
  https://fdot.gov/truckparking/documents). The FDOT FL511_Cameras ArcGIS layer is stale (rejected 12-26).
- Ask via https://fl511.com/contact for an /api/v2 developer key (then `ibi_api`) or third-party feed access.

### MI
- Mi Drive: https://www.michigan.gov/midrive. MDOT RIDE (ITS data) needs a MiLogin for Business account ("MDOT Real-Time
  Data Exchange" under Discover Online Services). Its listed datasets are DMS and truck parking. Contact
  MDOT-ITS-Data@Michigan.gov. The page is https://www.michigan.gov/mdot/travel/safety/efforts/its/its-data (403 to our
  fetch; content from search snippets).
- No published camera-still or road-condition feed.

### KY
- `https://kygisserver.ky.gov/arcgis/rest/services/WGS84WM_Services/Ky_WebCams_WGS84WM/MapServer/0`: 226 cameras.
  220 images are on www.trimarc.org (robots `Disallow: /`) and 6 on pws.trafficwise.org (Indiana).
- GoKY (https://goky.ky.gov) is a Google Maps app with no documented feed. SnowKY (https://transportation.ky.gov/sites/snowky)
  is informational. There is no public conditions or closures layer on kygisserver.

### AL, AR, ND, MS, NJ, WV, HI
- AL: https://algotraffic.com is an ALDOT/ALEA app built by UA CAPS (https://www.caps.ua.edu/?p=3296). The backend is
  undocumented and behind an Incapsula bot wall.
- AR: https://www.idrivearkansas.com ; acceptable use: https://site.idrivearkansas.com/index.php/policies/acceptable-use ;
  camera terms: https://site.idrivearkansas.com/index.php/policies/camera-terms-of-use/
- ND: https://travel.dot.nd.gov (robots empty); terms: https://www.dot.nd.gov/node/5736 (services are for NDDOT-hosted
  apps only; written consent is needed for other uses).
- MS: https://www.mdottraffic.com (app API at api.mdottraffic.com needs a login).
- NJ: https://511nj.org (robots `Allow: /`). Data needs an NJDOT/TRANSCOM agreement (12-26).
- WV: https://www.wv511.org (no robots.txt). The cameras are stream-only (12-26).
- HI: https://goakamai.org (ICx; no robots.txt). The data.gov camera list is stale.

## Ranked easiest wins

1. **SD: re-enable `atis`** (config flip). Cameras and RWIS work today; ~729 camera views. Optionally make the event
   layer names configurable for closures and restrictions. Effort: minutes to an hour.
2. **RI: `arcgis` config entry.** 158 RIDOT cameras with fresh JPEG stills, keyless. Effort: config plus a fixture test
   (watch for the trailing whitespace and spaces in URLs).
3. **VT/NH/ME: new `necompass` adapter.** Keyless, explicit redistribution licence. Cameras (inline JPEGs), incidents,
   lane closures and RWIS for three states, replacing the disabled New England 511 entry. Effort: one C2C XML adapter plus
   image storage for decoded snapshots. Highest value of the new work.
4. **MO + OK: one new generic `arcgis_conditions` adapter.** Official winter road conditions (MO: CLEAR→COVERED→CLOSED;
   OK: STATUS / SNOWPACKED / ICE) plus closures. Both keyless public ArcGIS. Effort: one adapter used by both states.
5. **MA: `carsapi` config** once licensing is settled. Technically done today; 26 MassDOT stills are the safe subset.
6. **PA, TN, FL: key or agreement requests** (below). PA and FL can use `ibi_api` unchanged if they issue /api/v2 keys.
   TN needs a small adapter after its key.
7. **SC: permission request.** With written permission, `atis` plus a small tweak gives 797 cameras.

Not feasible without the agency's consent: AR, ND (terms), KY (TRIMARC robots), AL (undocumented, bot wall), MS, NJ,
MI (no feed). Low value: WV, HI.

## Developer-key and permission requests for the user to submit

Each needs a person to submit it. Nothing was sent.

| State | Where | What to say |
|---|---|---|
| PA | PennDOT Data Feed Request Form: https://paiedprod.powerappsportals.us/DataFeedRequestForm/ (questions: penndotdata@pa.gov) | Scout is a free, open-source, read-only winter road-conditions service (https://scout.danielsinclair.me). Request RCRS events, including winter road conditions and closures, and camera snapshot stills if available; streams are not needed. Ask whether a 511PA `/api/v2` developer key can be issued instead. Scout polls at most every 5 min for events and every few hours for cameras, and will credit PennDOT/511PA. |
| TN | TDOT Traffic Operations Division: https://www.tn.gov/tdot/traffic-operations-division.html (no form found; use the TDOT contact or SmartWay feedback) | Ask for a developer key for `https://www.tdot.tn.gov/opendata/api/public/` (RoadwayCameras, RoadwayIncidents, RoadwayOperations, RoadwayWeather) and its terms. Same project description and polling budget. Say explicitly that Scout will not reuse the SmartWay web app's key. |
| FL | https://fl511.com/contact | Ask for an FL511 `/api/v2` developer key (the endpoint exists; `/developers/doc` is 404) or access to the FL-ATIS third-party data feed. Low priority for winter. |
| SC | https://www.511sc.org/static/contact_us.html (SCDOT) | Ask for written permission to display 511SC camera thumbnails and incident data, with attribution, in a free non-commercial service. Same polling budget. |
| MA | MassDOT (https://www.mass.gov/info-details/highway-data-for-developers); TrafficLand for camera API access | Ask whether Mass511's public camera preview JPEGs (public.carsprogram.org) may be shown in a free open-source service, or whether TrafficLand access is required. Also ask about the MassDOT work-zone API key. |
| MI | MDOT-ITS-Data@Michigan.gov (RIDE needs a MiLogin for Business account) | Ask whether Mi Drive camera stills, lane closures or road conditions are available through RIDE or another feed for a free public service. |
| KY | KYTC / TRIMARC | Ask for permission to display TRIMARC camera stills (trimarc.org robots.txt disallows everything) or for a GoKY data feed. |
| ND | NDDOT (terms page https://www.dot.nd.gov/node/5736) | Ask for written consent to use the travel-map REST services in a public, non-commercial app. |
| AL | ALDOT / UA CAPS (ALGO Traffic) | Ask for permission and documentation to use the ALGO Traffic camera/event API. |
| AR | ARDOT Public Information Office | Ask about the "custom solution" their camera terms mention. The acceptable-use policy otherwise forbids third-party apps. |
| NJ | NJDOT Mobility Innovation and Support / TRANSCOM | Ask about a 511NJ data agreement. |

No request is needed for SD, RI, VT/NH/ME (NE Compass), MO or OK. All are keyless official sources. NE Compass
requires attribution to MaineDOT/NHDOT/VTrans.

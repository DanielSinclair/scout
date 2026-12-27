# Data sources: current (free) and paid upgrades worth considering

## What we use now (all free or public)
The live, authoritative list is the MCP tool `data_sources` (`format=json` for machines). It shows each source's newest fetch, error counts and recent errors. Every tool answer ends with a provenance block naming its sources and fetch times.

- **Official road status:**
  - Caltrans CWWP2: chain controls, lane closures, CCTV and RWIS.
  - UDOT and NDOT 511 (Iteris): events, cameras, road conditions.
  - NWS api.weather.gov: alerts, forecasts and hourly forecasts.
- **Radar:** NOAA MRMS through the NWS GeoServer.
  - Base reflectivity, ~1 km, every ~2 min, plus the precipitation-type flag.
  - NEXRAD single-site super-resolution.
  - This is the same national mosaic most paid radar products start from.
- **Forecast numbers:** Open-Meteo.
  - GFS, ECMWF, ICON, GEM and JMA blends.
  - Hourly snow, gusts and visibility; elevation.
- **Hazard layers (added 2026-12-04, all keyless):**
  - Roadside weather stations: UDOT and NDOT 511 (air and pavement temperature, surface status, precipitation, gusts) plus Caltrans RWIS.
  - NOAA/WPC Winter Storm Severity Index, days 1–3, impact-based; also used in `plan_route` scoring.
  - avalanche.org danger ratings (Sierra, Utah, Eastside and other centers).
- **Other:** Supercharger locations, OSRM routing, USGS basemap, zippopotam.us and Nominatim for ZIP lookup.

## Gaps the free stack can't close
1. **Road surface state between sensors.** Roadside stations now measure the pavement at about 50 points on I-80, and cameras add more. Nothing free *forecasts* pavement condition hour by hour along the whole route.
2. **Forecast reliability under load.** Open-Meteo's free tier rate-limits by IP (429s seen 2026-12-03) and sometimes times out. This is now covered by the free NWS gridded forecast as an automatic fallback (see the decision below).
3. **Live traffic and incidents across all three states in one feed:** crashes, spin-outs, slowdowns and holds that DOT feeds post late.

## Paid options, in order of value for this use

Verify current pricing and terms before buying. Nothing has been purchased.

| Priority | Source | What it adds | Fit |
|---|---|---|---|
| 2 | **Road-weather / pavement forecast API**: Xweather (Vaisala) Road Weather, DTN road-weather, or Baron road conditions | Forecast road-surface state (dry, wet, slush, snow, ice), pavement temperature and travel risk along a route, hour by hour | Fills gap 1. Would feed `drive_timeline` and `best_departure` scores and a new `road_surface_forecast` tool. Most offer trials or developer tiers |
| 3 | **Traffic incidents and flow**: HERE Traffic API or TomTom Traffic (both have free or developer tiers); INRIX for enterprise | Crashes, closures and slowdowns in near real time on every interstate in UT, NV and CA | Fills gap 3. Becomes a new `traffic` alert kind in `get_alerts` |
| 4 | Tomorrow.io (weather + road risk) or The Weather Company | Alternative to 2, with a proprietary nowcast | Pick one of 2 or 4, not both |
| 5 | Tesla Fleet API (pay per use) | Live state of charge and range from the car, for real charge plans | Nice to have. Needs OAuth on your Tesla account |

**Decision 2026-12-04:** the Open-Meteo paid tier was rejected as too expensive. Reliability now comes from free sources instead:
- The official **NWS gridded forecast** (api.weather.gov, ~7 days, no key) is a full backup for route forecasts. It is used by `plan_route`, `best_departure`, `drive_timeline`, the trip-route weather job and the ZIP forecasts.
- Missing forecast is scored as UNKNOWN (penalised), never clear.
- Interstate-corridor weather refreshes every 3 h at 60-mi spacing, which keeps the free Open-Meteo use well under its daily limit.

**Recommendation:** if anything is bought, trial **one** pavement-forecast provider from #2 for the trip window, because it adds the information we lack most. Add #3 (free tiers) if you want crash and slowdown alerts.

Agents can file further asks with `request_data_source`. Review them with `list_requests`.

---
name: scout
description: Live winter road conditions for US mountain routes from Scout (official chain controls and closures, NWS winter alerts, pass forecasts and live road cameras). Use when someone asks whether a road or pass is open, whether chains are needed, what the roads look like right now, or when to drive in winter weather.
metadata:
  version: "1.0"
  homepage: {BASE}
---
# Scout: winter road conditions

Scout is free, read-only and needs no key. Use the MCP server if your client has it connected (`{BASE}/mcp`); otherwise call the REST API directly. The full API is described in the OpenAPI spec: `{BASE}/api/v1/openapi.json`.

## How to answer

1. Find the route or pass. `GET {BASE}/api/v1/routes` lists every route key (for example `i80`, `us50`, `i70co`). Free-text places work with `GET {BASE}/api/search?q=<place>`.
2. Get the official status first: `GET {BASE}/api/v1/routes/<key>`. Official chain controls, closures and NWS alerts are the answer. If the status is unknown or the data is stale, say it is unknown. Never call it clear.
3. Add what the cameras show: `GET {BASE}/api/v1/regions/<region>/live` (for example `sierra-tahoe`) returns recent camera images with their age. Describe the newest images and give their age. Camera images never override an official control.
4. For "when should I leave", use the route's forecast and storm timing from the same responses, and say which hours look worst.
5. Fuel and charging: `GET {BASE}/api/v1/gas-stations?route=<key>` or `?near=<town>` (open now, drivers' reports) and `GET {BASE}/api/v1/superchargers?route=<key>`. When the driver says a station is closed, out of fuel, or a charger is offline or full, `POST {BASE}/api/v1/station-reports` with `{"station_id": "<id from the list>", "status": "closed|no_fuel|no_diesel|open|offline|partly_down|full|working"}` and offer the share link it returns. Only report what the driver saw.
6. Missing coverage: `POST {BASE}/api/v1/route-requests` (`origin`, `destination`) for a new drive, `POST {BASE}/api/v1/camera-requests` (`where`) for traffic cameras.

## How to reply

- Lead with the answer in one sentence: open or closed, chains or not, which direction.
- Then the one or two facts that matter (where the control starts, what is required, snow level, timing).
- Give data age when it is more than a few minutes old.
- Keep it short and spoken-friendly when used in a car (Grok in Tesla): no tables or links read aloud. Offer the live camera page `{BASE}/cams?route=<key>` for the screen.
- Chain codes (California): R-1 chains or snow tires; R-2 chains unless 4WD/AWD with snow tires on all four; R-3 chains on all vehicles.

## Pages to show

- Live cameras along a route: `{BASE}/cams?route=<key>`
- Live map: `{BASE}/map?route=<key>` or `{BASE}/map?region=<region>`
- Every route at a glance: `{BASE}/routes`

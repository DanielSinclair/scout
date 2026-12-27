---
name: route-safety-briefing
description: Produce a go/no-go road-safety briefing for a drive using Scout (chain controls, closures, weather timeline, cameras, two-day plans). Use when someone asks whether, when, or which way to drive in possibly unsafe winter conditions.
metadata:
  version: "1.0"
---
# Route safety briefing

Use the Scout tools in this order. Never skip step 2.

1. **Service health:** call `machine_health`. If the collector heartbeat is older than 10 minutes or recent errors mention a feed, say so up front. Stale data must not be presented as current.
2. **Official status first:** call `route_status <route>` for each candidate route (`list_routes`).
   - Official chain controls, closures and NWS alerts are the ground truth.
   - `UNKNOWN` (feed down) is **not** clear. Report it as unknown.
   Before the briefing, call `refresh_now` for the route so every layer is fresh. Weather covers 7 days ahead, so it works for future departures too.
3. **Hazard layers:** call `road_hazards` for the route. Then `road_weather` (UDOT road forecasts + Road Weather Alert, plows, CHP incidents, Caltrans signs, HRRR/NBM at the ETA) and, for a Utah or Nevada pass, `pavement_history` for the last 12-24 h. Lead the briefing with the plan_route VERDICT and its evidence; a plow pass is supporting evidence only. If your client does not list `road_weather` or `pavement_history`, its tool list is stale (refresh the connector); meanwhile use `road_hazards` + `road_conditions` and say which layers you could not check. When the worst status disagrees with the checkpoint list, quote `worst_reason`: the Caltrans text report (e.g. a directional closure for spinouts) is often ahead of the checkpoint feed.
   - Road sensors measure the pavement now. Ice, snow or freezing pavement with precipitation is a no-go signal for that stretch.
   - WSSI Moderate means expect travel disruption; Major or Extreme means avoid travel on those days and miles.
   - Avalanche danger High or Extreme means highway avalanche control and holds are likely.
4. **Timing:** call `plan_route`. WSSI is already part of its scoring.
   - It plans any number of days and handles overnight towns, 8 h rest, daylight only and arrive-by.
   - The user can fix overnight cities, add candidate towns, or add midway stops with dwell time.
   - Leave `days=0` to get the fewest days that fit, plus one extra day for comparison.
   - Compare routes by calling it per route, or with `origin`/`destination`/`via` for an ad-hoc path.
   - `best_departure` remains a quick single-day check.
5. **Eyes on the road:** call `camera_snapshot` for the mountain passes (high-elevation miles in the timeline). Describe the lanes yourself.
   - **Images may only make the report worse, never better.** If a picture looks clear but official controls say R2/R3, report the controls.
   - Night glare, fog or a placeholder means "unknown". Do not guess.
   - Classifier labels (`surface`) are advisory. They come from a model that passed a 27-frame safety eval.
6. **Answer with:**
   - first, one short sentence that works read aloud (the user may be listening by voice in a car), e.g. "Chains are required on US-50 at Echo Summit; I-80 is open with no controls."
   - a recommendation (route, depart, arrive, overnight if any)
   - the top 3 risks, each with its route mile and time
   - what would change the call
   - a backup route

## Hard rules
- See [references/decision-rules.md](references/decision-rules.md) for go/no-go thresholds.
- For a rear-wheel-drive car without chains, any **R2 or higher** on the route at the ETA is a **no-go**.
- Prefer daylight for any segment above 4,500 ft.
- Forecast confidence drops after about 3 days. Tell the user to rerun the night before.

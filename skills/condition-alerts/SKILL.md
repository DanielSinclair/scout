---
name: condition-alerts
description: Set up and read live condition alerts in Scout (route watches, per-camera subscriptions, the condition_events feed / MCP Events extension, push notifications). Use when someone wants to be told when roads change, or wants to monitor specific cameras.
---
# Condition alerts

**Watch a route section:**
```
watch_route route=i80 from_mi=500 to_mi=600 interval_min=10 hours=48
```
- Every camera on that section is polled, and conditions and weather are collected.
- `sticky=true` never expires.

**Subscribe to one camera:**
```
search_cameras text="Donner"
subscribe_camera cam_id=<id> interval_min=5
```
- The camera is polled even outside watched routes.
- The owner gets a push whenever its lane surface (dry/wet/slush/snow_covered) or feed status changes.

**Read changes:**
- `condition_events since_minutes=120`, or pass the returned cursor next time to get only new events.
- Kinds:
  - `chain_control`: official level changed
  - `camera_surface`: classifier lane label changed
  - `camera_feed`: subscribed camera usable/unusable
  - `rain`: rain started or stopped, with route miles, heavy or near freezing
- Severity 3 means dangerous: worse chain controls, snow, freezing rain.
- Clients with the MCP Events extension can call `events/poll` with name `route.conditions_changed` (filter by `route`, `kinds`, `min_severity`) or `camera.changed` (`cam_id`).

Pushes go to the owner's phone automatically:
- chain-control changes
- worsening to slush or snow
- subscribed-camera changes
- rain start/stop

Do not create watches nobody asked for: each one adds polling load on public DOT servers.

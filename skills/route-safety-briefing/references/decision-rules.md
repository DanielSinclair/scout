# Go / no-go rules

| Signal | Rule |
|---|---|
| R1 chain control | Go only with snow tires (M+S/3PMSF) or chains carried. |
| R2 chain control | **No-go** for 2WD without chains, including RWD Teslas. AWD/4WD with snow tires may pass. |
| R3 chain control or traffic held | **No-go** for everyone. Wait or reroute. |
| Feed UNKNOWN in a chain-control district | Treat as R1 at least. Recheck before committing. |
| Full closure at the ETA | No-go for that departure. Shift the time or the route. |
| Freezing rain (rain at or below 33°F) | No-go. Highest-risk condition. |
| Heavy rain (>= 0.25 in/h) | Caution: hydroplaning and visibility. Slow down and add time. |
| Gusts >= 55 mph | No-go for high-profile vehicles, caution for cars (Nevada I-80 crosswinds). |
| Visibility < 1 mi | Caution. No-go if combined with snow. |
| Mountain driving in the dark | Avoid. Use `plan_two_day` with daylight_only. |

Scores from `best_departure` and `plan_two_day` only rank options. Each **No-go** row above overrides any score.

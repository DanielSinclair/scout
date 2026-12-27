# US state boundaries (offline point-to-state lookup)

`us_states.json` backs `lib.state_at(lon, lat)`, `lib.states_along(points)` and `lib.route_states(route)`: which US
state (50 states + DC) a point is in, and which states a drive crosses (sampled every ~5 mi along the driven
geometry, in travel order). The planner's ad-hoc routes, the Worker drive match (`/internal/resolve`) and
`upsert_route` derive their state lists from it; the config test checks `config/routes.json` and `config/regions.json`
against it.

- **Source:** US Census Bureau, 2023 Cartographic Boundary File, States, 1:5,000,000 (`cb_2023_us_state_5m`),
  <https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_state_5m.zip>.
- **Licence:** public domain (a work of the US federal government, 17 U.S.C. 105). No attribution required; we credit
  the Census Bureau anyway.
- **Processing:** territories dropped (PR, VI, GU, AS, MP), islands under ~20 km² dropped, each ring simplified with
  Douglas-Peucker at 0.005° (~0.5 km), coordinates stored as integers of 1e-4°. About 22,000 points, ~340 KB.
- **Accuracy:** about half a kilometre at a border. Census polygons stop at the shoreline, so a point on a bridge or
  in a bay takes the nearest state within 5 mi (`max_off_mi`); farther out (ocean, Canada, Mexico) is `None`.

Rebuild (needs `pyshp`):

```sh
curl -sSfLO https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_state_5m.zip && unzip cb_2023_us_state_5m.zip
uv run --with pyshp python tools/geo/build_states.py cb_2023_us_state_5m.shp tools/geo/us_states.json 0.005
```

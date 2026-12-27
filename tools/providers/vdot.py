"""Virginia VDOT SmarterRoads (https://smarterroads.vdot.virginia.gov/), keyed: STUB until the owner's free account is
approved and the feed formats can be checked.

What is known: SmarterRoads is a data portal; after sign-up a token (VDOT_SMARTERROADS_KEY) unlocks per-dataset feeds,
including CCTV camera inventory with snapshot URLs, incidents/events and road conditions. 511.vdot.virginia.gov itself is
an Angular SPA with no keyless feed.

To finish it once a key exists:
  1. In the portal, subscribe to the CCTV, Incident and Road Condition datasets; note each dataset's URL and format.
  2. Implement cameras(state, pv) -> [_util.camera(...)] and incidents(state, pv, route) here (see chart.py for a small
     incident adapter, ibi_api.py for keyed fetching through _util.fetch_limited so the config 'limits' are enforced).
  3. Remove STUB, fill 'supplies' in config/providers.json, add a fixture test.

While STUB is True the registry skips this provider (status 'adapter_stub', or 'needs_key:VDOT_SMARTERROADS_KEY' when
the key is missing): VA routes get NWS alerts and weather only.
"""
NEEDS_KEY = True
STUB = True

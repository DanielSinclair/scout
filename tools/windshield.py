# /// script
# requires-python = ">=3.11"
# ///
"""Arrival-timed drive forecasts from the Windshield Weather MCP server (no key), called over plain HTTP.

  uv run tools/windshield.py --from "Denver" --to "Vail" --depart 2026-12-07T08:00 2026-12-08T08:00
  uv run tools/windshield.py --from "Sacramento" --to "Reno" --depart 2026-12-08T09:00
  uv run tools/windshield.py --highway I-80 --region California

Departure times are local time at the origin. Caveat found in testing: its text labels can say
"rain, mild" where NWS forecasts inches of snow on the passes. Use it to compare departure windows, and
check NWS (conditions.py) and chain controls before trusting a single label.
"""
import argparse
import json
import urllib.request

URL = "https://mcp.windshieldweather.com/mcp"
SKIP = ("construction", "lane_restriction", "Weather:", "Place names", "Directions", "Official")


def call(tool, args):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}).encode()
    req = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json",
                                                          "Accept": "application/json, text/event-stream",
                                                          "MCP-Protocol-Version": "2025-06-18",
                                                          "User-Agent": "slc-planner/1.0"})  # default urllib UA gets a 403
    raw = urllib.request.urlopen(req, timeout=120).read().decode()
    for line in raw.splitlines():
        if line.startswith("data: "):
            d = json.loads(line[6:])
            if "error" in d:
                return f"ERROR {d['error']}"
            return "\n".join(c.get("text", "") for c in d["result"].get("content", []))
    return raw


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="origin", help="start town (required unless --highway)")
    ap.add_argument("--to", dest="dest", help="destination town (required unless --highway)")
    ap.add_argument("--depart", nargs="*", default=["now"])
    ap.add_argument("--highway")
    ap.add_argument("--region")
    ap.add_argument("--full", action="store_true", help="don't hide construction/traffic lines")
    a = ap.parse_args()
    if a.highway:
        args = {"highway": a.highway, **({"region": a.region} if a.region else {})}
        print(call("get_highway_weather", args))
        return
    if not (a.origin and a.dest):
        ap.error("give --from and --to (towns), or --highway; there is no default trip")
    for dep in a.depart:
        t = call("get_drive_weather", {"origin": a.origin, "destination": a.dest, "departure": dep, "units": "imperial"})
        print(f"======== depart {dep}")
        print("\n".join(ln for ln in t.splitlines() if a.full or not ln.startswith(SKIP)))


if __name__ == "__main__":
    main()

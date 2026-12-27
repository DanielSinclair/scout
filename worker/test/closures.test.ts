// Closures and directions from the real Dec 26 2026 storm (parity with tests/test_pass_closures.py).
// Regression: "chains required ... eastbound and northbound and southbound and westbound" (SR-89 / SR-267 at Truckee
// leaked into I-80) and closures with no place; the Worker also ignored Caltrans text-report closures entirely.
import { describe, expect, it } from "vitest";
import { axisDirs, closurePhrase, dir1, hwyClosures, passReport, routeClosedNow, routeSpeakable } from "../src/status";
import type { PassInfo, Route, Snapshot } from "../src/types";
import storm from "./fixtures/storm_20261226.json";
import { freshSnapshot } from "./helpers";

function setup(edit?: (r: Route[]) => void): { snap: Snapshot; donner: PassInfo; echo: PassInfo } {
  const snap = freshSnapshot();
  const routes = structuredClone(storm.routes) as unknown as Route[];
  const now = Date.now() / 1000 - 240;
  for (const r of routes) r.checked_ts = now;
  edit?.(routes);
  snap.routes = routes;
  const passes = structuredClone(storm.passes) as unknown as PassInfo[];
  snap.passes = passes;
  return { snap, donner: passes[0], echo: passes[1] };
}

describe("closures with direction and place", () => {
  it("Donner: both directions closed, each with its place; chains only on I-80's axis", () => {
    const { snap, donner } = setup();
    const s = passReport(donner, snap, false).speakable;
    expect(s.startsWith("Donner Pass, I-80: CLOSED in both directions: eastbound at Colfax (42 mi from the summit, spinouts)")).toBe(true);
    expect(s).toContain("westbound in Truckee (7 mi from the summit, spinouts)");
    expect(s).toContain("chains required (4WD with snow tires exempt) both directions");
    expect(s).not.toMatch(/northbound|southbound|Donner Summit Canyon/);
  });

  it("one direction closed: the other is 'no closure reported', never 'open'", () => {
    const { snap, donner } = setup((rs) => {
      const r = rs[0];
      r.closures = r.closures.filter((c) => !(c.source && dir1(c.dir) === "westbound"));
      r.chain_controls = r.chain_controls.filter((x) => !(x.status === "CLOSED" && dir1(x.dir) === "westbound"));
    });
    const s = passReport(donner, snap, false).speakable;
    expect(s).toContain("CLOSED eastbound at Colfax (42 mi from the summit, spinouts) and at Drum; no westbound closure reported");
    expect(s.toLowerCase()).not.toContain("westbound is open");
  });

  it("closure with no direction is unclear + QuickMap", () => {
    const cl = [{ dir: null, place: "from Kingvale to Truckee", reason: "snow removal", mi: null, source: "Caltrans highway report" }];
    expect(closurePhrase(cl, "I-80", 554)).toBe("CLOSED (direction unclear) from Kingvale to Truckee (snow removal); check QuickMap");
  });

  it("Echo Summit: chains both directions, no SR-89 southbound, no closure", () => {
    const { snap, echo } = setup();
    const s = passReport(echo, snap, false).speakable;
    expect(s.startsWith("Echo Summit, US-50: chains required (4WD with snow tires exempt) both directions")).toBe(true);
    expect(s).not.toMatch(/CLOSED|southbound/);
  });

  it("a US-50 closure in the Caltrans text report is detected", () => {
    const { snap, echo } = setup((rs) => {
      rs[1].closures.push({
        type: "CLOSED", full: true, active_now: true, mi: null, road: "US-50", location: "3 mi east of Kyburz to Meyers",
        place: "from 3 mi east of Kyburz to Meyers", reason: "heavy snow", dir: "", source: "Caltrans highway report", mountain: false,
        text: "Is closed from 3 mi east of Kyburz to Meyers (El Dorado Co) - Due to heavy snow",
      });
    });
    expect(passReport(echo, snap, false).speakable).toContain("CLOSED (direction unclear) from 3 mi east of Kyburz to Meyers (heavy snow)");
  });

  it("route_status line and helpers", () => {
    const { snap } = setup();
    const i80 = snap.routes[0];
    expect(routeClosedNow(i80)[0]).toMatch(/^I-80: CLOSED in both directions: eastbound at Colfax \(route mile 596, spinouts\)/);
    expect(routeSpeakable(i80, false, snap)).toContain("I-80 over Donner Pass: I-80: CLOSED in both directions");
    expect(routeClosedNow(snap.routes[1])).toEqual([]);
    expect(hwyClosures(i80, "I-80", 554.1).map((o) => o.dir)).toEqual(["eastbound", "westbound", "westbound", "eastbound"]);
    expect(axisDirs([{ dir: "East" }, { dir: "North" }], "I-80")).toBe("eastbound");
    expect(dir1("East / West")).toBe("both");
  });
});

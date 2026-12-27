import { describe, expect, it } from "vitest";
import { officialNear, routeSpeakable, STALE_OFFICIAL_S, worstOf } from "../src/status";
import type { Route } from "../src/types";
import { freshSnapshot } from "./helpers";

// A route whose collection froze (i80 sat 3 weeks on a Dec 6 snapshot) must read as unknown, never "no chain controls".
function clearRoute(ageS: number): { r: Route; snap: ReturnType<typeof freshSnapshot> } {
  const snap = freshSnapshot();
  const r = structuredClone(snap.routes.find((x) => x.official)!) as Route;
  r.worst = "none";
  r.chain_controls = [];
  r.closures = [];
  r.feed_down = false;
  r.checked_ts = Date.now() / 1000 - ageS;
  return { r, snap };
}

describe("stale official data", () => {
  it("fresh 'none' is an all-clear", () => {
    const { r, snap } = clearRoute(60);
    expect(worstOf([r])?.status).toBe("none");
    expect(routeSpeakable(r, false, snap)).toContain("no chain controls");
  });
  it("old 'none' is unknown everywhere", () => {
    const { r, snap } = clearRoute(STALE_OFFICIAL_S + 3600);
    expect(worstOf([r])).toBeNull();
    expect(routeSpeakable(r, false, snap)).not.toContain("no chain controls");
    expect(routeSpeakable(r, false, snap)).toContain("unknown");
    expect(officialNear(r, 10)).toContain("UNKNOWN");
  });
});

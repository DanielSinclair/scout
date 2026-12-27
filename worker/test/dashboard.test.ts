// The map page's pure helpers (service/dashboard.html, served by both the Worker and the droplet): the camera card's
// subtitle road and the 30-minute freshness threshold.
import { expect, it } from "vitest";
import dashboard from "../../service/dashboard.html";

function fn(name: string): string {
  const m = dashboard.match(new RegExp(`function ${name}\\([^)]*\\) \\{[\\s\\S]*?\\n\\}`));
  if (!m) throw new Error(`no ${name} in dashboard.html`);
  return m[0];
}

it("subtitles a camera with its own road, never the configured route's long name", () => {
  const roadOf = new Function(`${fn("roadOf")}; return roadOf;`)() as (c: object, info: object) => string;
  expect(roadOf({ name: "I-80 at Leisure Town Rd" }, { road: "I-80 over Donner Pass" })).toBe("I-80");
  expect(roadOf({ name: "US-50 at Echo Summit Junction" }, {})).toBe("US-50");
  expect(roadOf({ name: "Broadway at Vesey St", road: "NY-9A" }, {})).toBe("NY-9A");
  expect(dashboard).toContain("road+' near '+town");
  expect(dashboard).not.toContain("'Mile '+mile : 'Mileage unavailable'"); // mileposts moved to the pinned detail line
});

it("warns only when official road data is over 30 minutes old", () => {
  const make = (official: object | undefined) =>
    new Function("data", "fetchedAt", `${fn("officialStale")}; return officialStale();`)({ official, health: { status: "OK" } }, Date.now()) as boolean;
  expect(make({ ts: 1, age_s: 29 * 60, stale_after_s: 1800 })).toBe(false);
  expect(make({ ts: 1, age_s: 31 * 60, stale_after_s: 1800 })).toBe(true);
  expect(make({ ts: null, age_s: null, stale_after_s: 1800 })).toBe(true);
  expect(fn("freshness")).toContain("['Live',false]");
  expect(dashboard).not.toContain("Updates delayed");
});

it("opens on Donner Pass and never prompts for location on load", () => {
  expect(dashboard).toContain("const where = /*WHERE*/null;");
  expect(fn("locateOnLoad")).toContain("state !== 'granted'");
  expect(fn("initialView")).toContain("[-120.33,39.316]");
  expect(fn("locate")).toContain("remember('denied')");
});

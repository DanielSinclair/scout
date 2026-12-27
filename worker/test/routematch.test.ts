// Nearby street cameras (service/routematch.py) come after on-route ones and are labelled; OG tiles are never downscaled.
import { describe, expect, it } from "vitest";
import { buildPayload, pubPath, selectCameras } from "../src/cams";
import { imageSize, ogHtml } from "../src/og";
import { FRAME_B64 } from "./fixtures/frame";
import { freshSnapshot } from "./helpers";

const BASE = "https://scout.test";

describe("nearby street cameras", () => {
  it("sort after on-route cameras in the same stretch and carry their caption", () => {
    const snap = freshSnapshot();
    const r = snap.routes.find((x) => x.key === "i80")!;
    const near = { ...structuredClone(r.cameras[0]), id: "UT-180106", route_mile: r.cameras[0].route_mile! - 0.3, kind: "nearby" as const, on_route: false, caption: "Truckee · Donner Pass Rd at Bridge St" };
    r.cameras.push(near);
    const now = Date.now() / 1000;
    const sel = selectCameras(snap, { route: "i80" }, now, null);
    const p = buildPayload(snap, sel, { route: "i80" }, { base: BASE, frame: (o) => `${BASE}/f/${pubPath(o)}` }, now);
    const i = p.cameras.findIndex((c) => c.on_route === false);
    expect(i).toBeGreaterThan(-1);
    expect(p.cameras[i].name).toBe("Truckee · Donner Pass Rd at Bridge St");
    expect(p.cameras[i].kind).toBe("nearby");
    const onIdx = p.cameras.findIndex((c) => c.id === p.cameras.find((x) => x.on_route && x.mile === r.cameras[0].route_mile)?.id);
    expect(onIdx).toBe(i - 1); // the on-route camera of that stretch comes first even though the street cam has a lower mile
  });
});

describe("og tiles", () => {
  it("reads frame dimensions and centre-crops at native size", () => {
    const jpg = Uint8Array.from(atob(FRAME_B64), (ch) => ch.charCodeAt(0));
    expect(imageSize(jpg)).toEqual({ w: 640, h: 360 });
    const plan = { regionName: "Test", tiles: [{ name: "Kingvale", path: "x.jpg", ts: 0 }], status: null };
    const html = ogHtml(plan, ["data:image/jpeg;base64,AA"], 0, [{ w: 1920, h: 1080 }]);
    expect(html).toContain('width="1920" height="1080"'); // 1:1 pixels, cropped by the tile, not scaled down
    expect(html).not.toContain("object-fit:cover");
  });
});

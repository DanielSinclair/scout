import { afterEach, describe, expect, it, vi } from "vitest";
import { planOg } from "../src/og";
import { call, freshSnapshot, setup } from "./helpers";

afterEach(() => vi.restoreAllMocks());

describe("og", () => {
  it("plans 4 tiles across cameras with the worst official badge; none when no feed", () => {
    const snap = freshSnapshot();
    const site = planOg({ snap, stale: false, source: "memory" }, "site")!;
    expect(site.tiles.length).toBe(4);
    expect(new Set(site.tiles.map((t) => t.name)).size).toBe(4);
    expect(site.status?.status).toBe("CLOSED");
    const ne = planOg({ snap, stale: false, source: "memory" }, "virginia_appalachians")!;
    expect(ne.status).toBeNull();
    expect(ne.tiles.length).toBe(0);
    expect(planOg({ snap, stale: false, source: "memory" }, "nope")).toBeNull();
  });

  it("renders a 1200x630 PNG once per window and serves the edge cache after", async () => {
    const { env, origin } = setup();
    const t0 = performance.now();
    const r1 = await call(env, "/og/sierra-tahoe.png");
    const ms = performance.now() - t0;
    expect(r1.status).toBe(200);
    expect(r1.headers.get("Content-Type")).toBe("image/png");
    const png = new Uint8Array(await r1.arrayBuffer());
    expect(String.fromCharCode(...png.slice(1, 4))).toBe("PNG");
    const dv = new DataView(png.buffer);
    expect([dv.getUint32(16), dv.getUint32(20)]).toEqual([1200, 630]);
    console.log(`og render wall time (local workerd, 4 tiles, incl. frame fetches): ${ms.toFixed(0)} ms, ${png.byteLength} bytes`);
    const frameCalls = origin.calls.filter((c) => c.startsWith("/internal/frame/")).length;
    const t1 = performance.now();
    const r2 = await call(env, "/og/sierra-tahoe.jpg");
    console.log(`og cached wall time: ${(performance.now() - t1).toFixed(0)} ms`);
    expect(r2.headers.get("X-Scout-Cache")).toBe("HIT");
    expect(origin.calls.filter((c) => c.startsWith("/internal/frame/")).length).toBe(frameCalls);
  });

  it("renders a text card for a region with no frames; 404 for unknown", async () => {
    const { env } = setup();
    const t0 = performance.now();
    const r = await call(env, "/og/virginia-appalachians.png");
    console.log(`og text-card wall time: ${(performance.now() - t0).toFixed(0)} ms`);
    expect(r.status).toBe(200);
    expect((await call(env, "/og/unknown-region.png")).status).toBe(404);
  });
});

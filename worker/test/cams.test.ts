// Camera pages on the Worker: URL shapes (no underscores), CORS, latest redirect, variants via the edge cache,
// the drive-view page and its ETag'd feed, and the camera_page tool (payload identical to the droplet's: both
// compare against fixtures/camera_page.golden.json, which tests/test_camera_page.py also checks).
import { afterEach, describe, expect, it, vi } from "vitest";
import { buildPayload, type DriveMatch, parseFramePath, pickFormat, pubPath, selectCameras, snapWidth, variantPath } from "../src/cams";
import golden from "./fixtures/camera_page.golden.json";
import { call, freshSnapshot, rpc, setup } from "./helpers";

afterEach(() => vi.restoreAllMocks());

const VOLATILE = new Set(["age_s", "frame_ts", "data_as_of"]);
// biome-ignore lint: loose JSON
const strip = (o: any): any => (Array.isArray(o) ? o.map(strip) : o && typeof o === "object" ? Object.fromEntries(Object.entries(o).filter(([k]) => !VOLATILE.has(k)).map(([k, v]) => [k, strip(v)])) : o);
const BASE = "https://scout.test";

describe("camera page payload", () => {
  it("matches the golden payloads shared with the droplet", () => {
    for (const c of golden.cases as unknown as { name: string; q: Record<string, string>; tool_max?: number; drive?: DriveMatch; payload: unknown }[]) {
      const snap = freshSnapshot();
      const now = Date.now() / 1000;
      const sel = selectCameras(snap, { ...c.q }, now, c.drive ?? null);
      const p = buildPayload(snap, sel, { ...c.q }, { base: BASE, frame: (o) => `${BASE}/f/${pubPath(o)}` }, now, c.tool_max ?? null);
      expect(strip(JSON.parse(JSON.stringify(p))), c.name).toEqual(c.payload);
    }
  });

  it("parses public frame paths and variants; snaps widths; negotiates formats", () => {
    expect(pubPath("20261227/CA-3f1a9c2e7b_022400.jpg")).toBe("20261227/CA-3f1a9c2e7b-022400.jpg");
    expect(parseFramePath("20261227/CA-3f1a9c2e7b-022400.jpg")).toEqual({ orig: "20261227/CA-3f1a9c2e7b_022400.jpg", w: null, fmt: null });
    // a legacy width suffix still parses, but the width is ignored: images are always native resolution
    expect(parseFramePath("20261227/NY-20930-0-041304.w320.webp")).toEqual({ orig: "20261227/NY-20930-0_041304.jpg", w: null, fmt: "webp" });
    expect(parseFramePath(pubPath("20261227/NV_7_010203.jpg"))!.orig).toBe("20261227/NV_7_010203.jpg");
    for (const bad of ["../x.jpg", "20261227/a.exe", "foo.jpg"]) expect(parseFramePath(bad)).toBeNull();
    expect([1, 200, 1280, 4000].map(snapWidth)).toEqual([null, null, null, null]);
    expect(pickFormat(null, "image/avif,image/webp,*/*")).toBe("original"); // Accept ignored: the agency's bytes
    expect(pickFormat(null, "*/*")).toBe("original");
    expect(variantPath("20261227/a_010203.jpg", snapWidth(320), "webp")).toBe("20261227/a_010203.webp");
    expect(variantPath("20261227/a_010203.jpg", null, "original")).toBe("20261227/a_010203.jpg");
  });
});

describe("camera routes", () => {
  it("/cam/<id>/latest.jpg redirects to the immutable frame, CORS-open, 60 s", async () => {
    const { env } = setup();
    const r = await call(env, "/cam/CA-8b2d4e6f10/latest.jpg", { redirect: "manual" });
    expect(r.status).toBe(302);
    expect(r.headers.get("Access-Control-Allow-Origin")).toBe("*");
    expect(r.headers.get("Cache-Control")).toContain("max-age=60");
    const loc = r.headers.get("Location")!;
    expect(loc.startsWith(`${env.PUBLIC_URL}/f/`)).toBe(true);
    expect(loc.split("/f/")[1]).not.toContain("_");
    const w = await call(env, "/cam/CA-8b2d4e6f10/latest.webp?w=300", { redirect: "manual" });
    expect(w.headers.get("Location")).toMatch(/\.jpg\?format=webp$/); // ?w= is dropped: native resolution only
    expect((await call(env, "/cam/nope/latest.jpg", { redirect: "manual" })).status).toBe(404);
  });

  it("/f/ serves the original bytes to browsers and explicit variants only on request, cached per format", async () => {
    const { env, origin } = setup();
    const pub = "/f/20261227/CA-8b2d4e6f10-022400.jpg";
    const a = await call(env, `${pub}?w=320`, { headers: { Accept: "image/avif,image/webp,*/*" } });
    expect(a.status).toBe(200);
    expect(a.headers.get("Vary")).toBeNull();
    expect(a.headers.get("Access-Control-Allow-Origin")).toBe("*");
    expect(origin.calls).toContain("/internal/frame/20261227/CA-8b2d4e6f10_022400.jpg");
    expect(origin.calls.some((c) => c.endsWith(".avif") || /\.w\d+\./.test(c))).toBe(false); // no re-encode, never resized
    const n = origin.calls.length;
    expect((await call(env, `${pub}?w=300`, { headers: { Accept: "image/avif" } })).headers.get("X-Scout-Cache")).toBe("HIT");
    expect(origin.calls.length).toBe(n);
    await call(env, `${pub}?format=avif`);
    expect(origin.calls).toContain("/internal/frame/20261227/CA-8b2d4e6f10_022400.avif");
    const explicit = await call(env, "/f/20261227/CA-8b2d4e6f10-022400.w640.webp");
    expect(explicit.headers.get("Vary")).toBeNull();
  });

  it("serves the drive-view page and an ETag'd feed (304 when unchanged)", async () => {
    const { env } = setup();
    const page = await call(env, "/cams?pass=donner");
    expect(page.status).toBe(200);
    const html = await page.text();
    expect(html).toContain("/cams.json");
    expect(html).toContain('href="/map"');
    const j = await call(env, "/cams.json?pass=donner");
    expect(j.headers.get("Access-Control-Allow-Origin")).toBe("*");
    const body = (await j.json()) as { cameras: { mile: number; latest_image_url: string }[]; selected: number; page_url: string };
    expect(body.cameras[body.selected].mile).toBe(560.3);
    expect(body.page_url).toBe(`${env.PUBLIC_URL}/cams?pass=donner`);
    for (const c of body.cameras) expect(c.latest_image_url).toMatch(/\/cam\/[A-Za-z0-9-]+\/latest\.jpg$/);
    const r304 = await call(env, "/cams.json?pass=donner", { headers: { "If-None-Match": j.headers.get("ETag")! } });
    expect(r304.status).toBe(304);
  });

  it("from/to drives are matched by the droplet once, then edge-cached", async () => {
    const { env, origin } = setup();
    const f = globalThis.fetch as unknown as { getMockImplementation: () => (i: RequestInfo | URL, init?: RequestInit) => Promise<Response> };
    const inner = f.getMockImplementation();
    vi.mocked(globalThis.fetch).mockImplementation(async (input, init) => {
      const u = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url);
      if (u.pathname === "/internal/drive-match") {
        origin.calls.push(u.pathname);
        return Response.json({ route: "i80", from_mi: 530, to_mi: 552, from_label: "Reno", to_label: "Truckee" });
      }
      return inner(input, init);
    });
    const a = (await (await call(env, "/cams.json?from=Reno%2C+NV&to=Truckee%2C+CA")).json()) as { speakable: string; cameras: { id: string }[] };
    expect(a.speakable).toMatch(/^I found 2 cameras on I-80 over Donner Pass from Reno to Truckee/);
    await call(env, "/cams.json?from=Reno%2C+NV&to=Truckee%2C+CA");
    expect(origin.calls.filter((c) => c === "/internal/drive-match").length).toBe(1);
  });
});

describe("camera_page tool", () => {
  it("is listed read-only with the same arguments as the droplet, speaks first, URLs only by default", async () => {
    const { env } = setup();
    const list = await rpc(env, "tools/list");
    const t = list.body.result.tools.find((x: { name: string }) => x.name === "camera_page");
    expect(t.annotations.readOnlyHint).toBe(true);
    expect(Object.keys(t.inputSchema.properties).sort()).toEqual(["camera_ids", "direction", "from_place", "include_images", "max_cameras", "pass_name", "region", "route", "to_place"]);
    const r = await rpc(env, "tools/call", { name: "camera_page", arguments: { pass_name: "donner" } });
    const res = r.body.result;
    expect(res.content[0].text.split("\n")[0]).toBe(`I found 5 cameras on I-80 near Donner Pass; here's a live page: ${env.PUBLIC_URL}/cams?pass=donner`);
    expect(res.content.some((c: { type: string }) => c.type === "image")).toBe(false);
    expect(res.structuredContent.cameras.length).toBe(5);
    const withImg = await rpc(env, "tools/call", { name: "camera_page", arguments: { route: "i80", include_images: true } });
    expect(withImg.body.result.content.filter((c: { type: string }) => c.type === "image").length).toBe(4);
  });
});

describe("drive lookups (security)", () => {
  it("send the normalized place to the origin, cache failures briefly, and stop at the per-client limiter", async () => {
    const { env, origin } = setup();
    const inner = vi.mocked(globalThis.fetch).getMockImplementation()!;
    const seen: string[] = [];
    vi.mocked(globalThis.fetch).mockImplementation(async (input, init) => {
      const u = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url);
      if (u.pathname === "/internal/drive-match") {
        seen.push(u.search);
        origin.calls.push(u.pathname);
        return Response.json({ error: "no match" }, { status: 404 });
      }
      return inner(input, init);
    });
    const a = (await (await call(env, `/cams.json?from=${encodeURIComponent("  Reno,   NV <script>")}&to=Nowhere`)).json()) as { speakable: string };
    expect(a.speakable).toBe("no match");
    expect(seen[0]).toBe("?from=reno%2C+nv+script&to=nowhere");
    await call(env, "/cams.json?from=reno,%20nv%20script&to=NOWHERE"); // same normalized key: served from cache
    expect(seen.length).toBe(1);
    env.DRIVE_LIMITER = { limit: async () => ({ success: false }) };
    const b = (await (await call(env, "/cams.json?from=Elko&to=Wells")).json()) as { speakable: string };
    expect(b.speakable).toMatch(/^Too many new drive lookups/);
    expect(seen.length).toBe(1);
    const long = await call(env, `/cams.json?from=${"x".repeat(500)}&to=y`);
    expect(long.status).toBe(200);
  });
});

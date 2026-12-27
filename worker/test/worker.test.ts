import { afterEach, describe, expect, it, vi } from "vitest";
import { _resetMemory, stats } from "../src/origin";
import { call, freshSnapshot, INIT, rpc, setup } from "./helpers";

afterEach(() => vi.restoreAllMocks());

const FEEDBACK = new Set(["report_issue", "request_route", "request_data"]);
const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

describe("pages", () => {
  it("renders the ported landing page with the 3D relief hero", async () => {
    const { env } = setup();
    const r = await call(env, "/");
    expect(r.status).toBe(200);
    const h = await r.text();
    expect(h).toContain(`<code id="url">${env.PUBLIC_URL}/mcp</code>`);
    expect(h).toContain(`${env.PUBLIC_URL}/og.jpg`);
    expect(h).toContain("/static/relief.js");
    expect(h).not.toContain("scout.danielsinclair.me");
    expect(r.headers.get("Cache-Control")).toMatch(/max-age=600/);
  });

  it("serves /api/sign from each pass's own route only, worst first, short text", async () => {
    const { env } = setup();
    const r = await call(env, "/api/sign");
    expect(r.headers.get("Cache-Control")).toBe("public, max-age=60");
    const lines = (await r.json()) as { pass: string; route: string; route_key: string; status: string; rank: number; text: string; updated: number; closed: boolean }[];
    const by = Object.fromEntries(lines.map((l) => [l.pass, l]));
    expect(by["Donner Pass"]).toMatchObject({ route: "I-80", route_key: "i80", status: "CLOSED", rank: 5, text: "Closed", closed: true });
    expect(by["Echo Summit"]).toMatchObject({ route_key: "us50tahoe", rank: 5 });
    expect(by["Mt Rose"]).toMatchObject({ status: "R-2", rank: 3, text: "Chains, 4WD exempt" });
    expect(by["Lake Tahoe"]).toBeUndefined(); // no data in the fixture -> left off, never "clear"
    for (const l of lines) expect(l.text.length).toBeLessThanOrEqual(24);
    expect(lines.map((l) => l.rank)).toEqual([...lines.map((l) => l.rank)].sort((a, b) => b - a));
    expect(Math.abs(by["Donner Pass"].updated - Date.now() / 1000)).toBeLessThan(600);
  });

  it("answers 503 (not []) from /api/sign when no pass has official data", async () => {
    const { env, origin } = setup();
    for (const r of origin.snapshot.routes) r.official = false;
    expect((await call(env, "/api/sign")).status).toBe(503);
  });

  it("redirects the old regions index and a region page with cameras via /f/", async () => {
    const { env } = setup();
    const idx = await call(env, "/regions");
    expect(idx.status).toBe(301);
    expect(idx.headers.get("Location")).toBe(env.PUBLIC_URL + "/routes");
    const r = await call(env, "/r/sierra-tahoe");
    expect(r.status).toBe(200);
    const h = await r.text();
    expect(h).toContain("Official chain controls &amp; closures");
    expect(h).toContain('<span class="b s-CLOSED">Closed</span>');
    expect(h).toMatch(new RegExp(`src="${esc(env.PUBLIC_URL)}/f/\\d{8}/CA-`));
    expect((await call(env, "/r/nowhere")).status).toBe(404);
  });

  it("caches pages at the edge (second hit does not refetch the snapshot)", async () => {
    const { env, origin } = setup();
    await call(env, "/r/pacific-northwest");
    _resetMemory();
    const r2 = await call(env, "/r/pacific-northwest?utm=x");
    expect(r2.headers.get("X-Scout-Cache")).toBe("HIT");
    expect(origin.calls.filter((c) => c === "/internal/snapshot.json").length).toBe(1);
  });

  it("serves a coming-soon region without a false all-clear", async () => {
    const { env } = setup();
    const h = await (await call(env, "/r/virginia-appalachians")).text();
    expect(h).toContain("Coming soon");
    expect(h).not.toContain("No chain controls</span>");
  });
});

describe("frames", () => {
  it("serves frames immutable and the second request never reaches origin", async () => {
    const { env, origin } = setup();
    const path = "/f/20261227/CA-8b2d4e6f10-022600.jpg";
    const r1 = await call(env, path);
    expect(r1.status).toBe(200);
    expect(r1.headers.get("Content-Type")).toBe("image/jpeg");
    expect(r1.headers.get("Cache-Control")).toBe("public, max-age=31536000, immutable");
    expect(r1.headers.get("X-Scout-Cache")).toBe("MISS");
    const before = origin.calls.length;
    const r2 = await call(env, `${path}?cachebust=123`);
    expect(r2.status).toBe(200);
    expect(r2.headers.get("X-Scout-Cache")).toBe("HIT");
    expect(origin.calls.length).toBe(before);
    // old signed URLs (/f/<sig>/<path>) share the same cache entry
    const r3 = await call(env, "/f/0123456789abcdef01234567/20261227/CA-8b2d4e6f10-022600.jpg");
    expect(r3.headers.get("X-Scout-Cache")).toBe("HIT");
    expect(origin.calls.filter((c) => c.startsWith("/internal/frame/")).length).toBe(1);
  });

  it("coalesces concurrent misses", async () => {
    const { env, origin } = setup();
    const path = "/f/20261227/NV-1042-022300.jpg";
    await Promise.all([call(env, path), call(env, path), call(env, path)]);
    expect(origin.calls.filter((c) => c.startsWith("/internal/frame/")).length).toBe(1);
  });

  it("rejects paths that are not frame paths", async () => {
    const { env, origin } = setup();
    for (const p of ["/f/..%2Fetc%2Fpasswd", "/f/20261227/..%2F..%2Fx.jpg", "/f/foo.jpg", "/f/20261227/a.exe"]) expect((await call(env, p)).status).toBe(404);
    expect(origin.calls.length).toBe(0);
  });
});

describe("mcp", () => {
  it("initializes and lists read-only tools", async () => {
    const { env } = setup();
    const init = await rpc(env, "initialize", INIT);
    expect(init.status).toBe(200);
    expect(init.body.result.serverInfo.name).toBe("Scout");
    expect(init.body.result.instructions).toMatch(/spoken/i);
    const list = await rpc(env, "tools/list");
    const names = list.body.result.tools.map((t: { name: string }) => t.name).sort();
    expect(names).toEqual([
      "alerts", "camera_page", "data_sources", "find_superchargers", "list_routes", "pass_status", "region_status", "regions",
      "report_issue", "request_data", "request_route", "road_cameras", "route_status", "route_updates", "watch_route",
    ]);
    // read-only except the three feedback tools (non-destructive writes)
    for (const t of list.body.result.tools) expect(t.annotations.readOnlyHint).toBe(!FEEDBACK.has(t.name));
  });

  it("pass_status speaks first", async () => {
    const { env } = setup();
    const r = await rpc(env, "tools/call", { name: "pass_status", arguments: { pass_name: "Donner Summit" } });
    const first: string = r.body.result.content[0].text.split("\n")[0];
    expect(first).toMatch(/^Donner Pass, I-80: CLOSED (in both directions|eastbound|westbound)/);
    expect(first).toContain("snowing, 27°F");
    expect(first).toContain("Winter Storm Warning");
    expect(first.length).toBeLessThan(300); // closures now carry direction + place (Dec 26 2026 regression)
  });

  it("pass_status says when a pass is not covered and points to NWS", async () => {
    const { env } = setup();
    const r = await rpc(env, "tools/call", { name: "pass_status", arguments: { pass_name: "santiam" } });
    expect(r.body.result.content[0].text).toMatch(/Santiam Pass, US-20 is not covered by Scout yet.*weather\.gov/);
  });

  it("warms a cold route via /internal/demand and says so", async () => {
    const { env, origin } = setup();
    const r = await rpc(env, "tools/call", { name: "pass_status", arguments: { pass_name: "deadman pass" } });
    expect(r.body.result.content[0].text).toMatch(/^Scout is just starting to collect conditions for Deadman Pass, I-84/);
    expect(origin.calls).toContain('demand:{"kind":"route","key":"i84or"}');
    const r2 = await rpc(env, "tools/call", { name: "route_status", arguments: { route: "i84or" } });
    expect(r2.body.result.isError).toBeFalsy();
    expect(r2.body.result.content[0].text).toMatch(/just starting to collect/);
  });

  it("road_cameras returns inline images AND public URLs, beside official data, via the edge cache", async () => {
    const { env, origin } = setup();
    const r = await rpc(env, "tools/call", { name: "road_cameras", arguments: { route_or_pass: "donner", limit: 3 } });
    const c = r.body.result.content as { type: string; text?: string; mimeType?: string }[];
    const imgs = c.filter((x) => x.type === "image");
    expect(imgs.length).toBe(3);
    expect(imgs[0].mimeType).toBe("image/jpeg");
    const texts = c
      .filter((x) => x.type === "text")
      .map((x) => x.text)
      .join("\n");
    expect(texts).toContain(`${env.PUBLIC_URL}/f/`);
    expect(texts).toContain("OFFICIAL:");
    expect(texts).toMatch(/OFFICIAL data overrides images/);
    const url = texts.match(new RegExp(`${esc(env.PUBLIC_URL)}(/f/\\S+)`))![1];
    const before = origin.calls.length;
    const f = await call(env, url);
    expect(f.headers.get("X-Scout-Cache")).toBe("HIT");
    expect(origin.calls.length).toBe(before);
  });

  it("route_status, region_status, alerts, superchargers, data_sources answer", async () => {
    const { env } = setup();
    const go = async (name: string, args: Record<string, unknown>) => (await rpc(env, "tools/call", { name, arguments: args })).body.result.content[0].text as string;
    expect(await go("route_status", { route: "I-80" })).toMatch(/^I-80 over Donner Pass: CLOSED/);
    expect(await go("region_status", { region: "tahoe" })).toMatch(/^Sierra Nevada & Lake Tahoe:/);
    expect(await go("region_status", { region: "virginia_appalachians" })).toMatch(/no official chain-control data/);
    expect(await go("alerts", { route_or_region: "sierra_tahoe" })).toContain("Winter Storm Warning");
    expect(await go("find_superchargers", { route: "i80" })).toContain("Truckee, CA");
    expect(await go("data_sources", {})).toContain("National Weather Service");
    expect(await go("list_routes", {})).toContain("i80:");
  });

  it("has no default route: a call that names nothing says how to ask, for MCP and REST alike", async () => {
    const { env } = setup();
    for (const [name, args] of [
      ["route_status", {}], ["pass_status", {}], ["region_status", {}], ["road_cameras", {}], ["alerts", {}], ["find_superchargers", {}], ["camera_page", {}],
    ] as [string, Record<string, unknown>][]) {
      const r = (await rpc(env, "tools/call", { name, arguments: args })).body.result;
      expect(r.isError, name).toBe(true);
      expect(r.content[0].text, name).toMatch(/^Tell me the road or the trip/);
      expect(r.content[0].text, name).not.toMatch(/I-80 over Donner/);
    }
    const rest = await call(env, "/api/v1/tools/route-status");
    expect(JSON.stringify(await rest.json())).toMatch(/Tell me the road or the trip/);
  });

  it("returns a polite 429 when the client is over the limit", async () => {
    const { env } = setup({ limiterOk: false });
    const r = await rpc(env, "tools/list");
    expect(r.status).toBe(429);
    expect(r.body.error.message).toMatch(/rate limit/i);
  });
});

describe("resilience", () => {
  it("serves the last good snapshot when origin is down and says 'data as of'", async () => {
    const { env, origin } = setup();
    origin.snapshot = freshSnapshot(20 * 60); // 20 min old
    await rpc(env, "tools/call", { name: "list_routes", arguments: {} }); // primes memory + last-good copy
    _resetMemory(); // new isolate
    const t = Date.now() + 11 * 60_000; // the colo's copy is now 11 min old: past its 60 s TTL and the 10 min SWR window
    vi.spyOn(Date, "now").mockReturnValue(t);
    origin.up = false;
    const r = await rpc(env, "tools/call", { name: "pass_status", arguments: { pass_name: "echo" } });
    const first: string = r.body.result.content[0].text.split("\n")[0];
    expect(first).toMatch(/^Echo Summit, US-50: CLOSED.*\(data as of \d{1,2}:\d{2} [AP]M PT\)/);
    expect(stats.originSnapshotFetches).toBe(1); // tried origin, fell back
  });
});

describe("admin", () => {
  it("passes /admin/mcp through with Authorization and without the origin key", async () => {
    const { env, origin } = setup();
    const r = await call(env, "/admin/mcp", { method: "POST", body: "{}", headers: { Authorization: "Bearer owner", "Content-Type": "application/json" } });
    expect(await r.json()).toEqual({ echoed: "Bearer owner" });
    expect(origin.calls).toContain("/admin/mcp");
  });
});

describe("feedback tools", () => {
  // Keep in sync with SCHEMAS in tests/test_feedback.py: same names, properties and required on both MCP servers.
  const SCHEMAS: Record<string, [string[], string[]]> = {
    report_issue: [["camera_id", "contact", "kind", "location", "message", "pass_name", "route"], ["kind", "message"]],
    request_route: [["destination", "name", "origin", "why"], ["destination", "origin"]],
    request_data: [["region_or_state", "what", "why"], ["region_or_state", "what"]],
  };

  it("have the same schemas as the droplet and write annotations", async () => {
    const { env } = setup();
    const list = await rpc(env, "tools/list");
    // biome-ignore lint: loose JSON
    const tools = Object.fromEntries(list.body.result.tools.map((t: any) => [t.name, t]));
    for (const [name, [props, req]] of Object.entries(SCHEMAS)) {
      const t = tools[name];
      expect(Object.keys(t.inputSchema.properties).sort()).toEqual(props);
      expect([...(t.inputSchema.required ?? [])].sort()).toEqual(req);
      for (const p of Object.values(t.inputSchema.properties)) expect((p as { description?: string }).description).toBeTruthy();
      expect(t.annotations).toMatchObject({ readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false });
    }
    expect(tools.report_issue.inputSchema.properties.kind.enum).toEqual(["broken", "wrong_data", "missing_data", "suggestion", "other"]);
  });

  it("report_issue forwards to /internal/feedback with the origin key and an anonymous id (no IP)", async () => {
    const { env, origin } = setup();
    const r = await rpc(env, "tools/call", { name: "report_issue", arguments: { kind: "wrong_data", message: "Scout said clear, signs say R2", route: "i80" } });
    expect(r.body.result.isError).toBeFalsy();
    expect(r.body.result.content[0].text).toMatch(/Reference number 7/);
    expect(origin.feedback).toHaveLength(1);
    const b = origin.feedback[0];
    expect(b).toMatchObject({ tool: "report_issue", kind: "wrong_data", message: "Scout said clear, signs say R2", route: "i80", pass_name: "" });
    expect(String(b.anon_id)).toMatch(/^[0-9a-f]{16}$/);
    expect(JSON.stringify(b)).not.toContain("203.0.113.9");
    expect(origin.calls).not.toContain("/internal/snapshot.json"); // writes never need the snapshot
  });

  it("request_route and request_data forward their own fields", async () => {
    const { env, origin } = setup();
    origin.feedbackReply = { status: 201, body: { ok: true, id: 3, text: "Scout already covers that drive: I-80 over Donner Pass (route i80).", matched_routes: ["i80"] } };
    const a = await rpc(env, "tools/call", { name: "request_route", arguments: { origin: "Salt Lake City", destination: "Oakland" } });
    expect(a.body.result.content[0].text).toMatch(/already covers/);
    const d = await rpc(env, "tools/call", { name: "request_data", arguments: { region_or_state: "NV", what: "cameras on US-395" } });
    expect(d.body.result.isError).toBeFalsy();
    expect(origin.feedback.map((b) => b.tool)).toEqual(["request_route", "request_data"]);
    expect(origin.feedback[0]).toMatchObject({ origin: "Salt Lake City", destination: "Oakland", name: "", why: "" });
    expect(origin.feedback[1]).toMatchObject({ region_or_state: "NV", what: "cameras on US-395" });
  });

  it("passes origin validation and per-hour limits through as tool errors", async () => {
    const { env, origin } = setup();
    origin.feedbackReply = { status: 429, body: { error: "You've sent a lot of reports this hour. Thanks! Please try again later." } };
    const r = await rpc(env, "tools/call", { name: "report_issue", arguments: { kind: "broken", message: "map is blank" } });
    expect(r.body.result.isError).toBe(true);
    expect(r.body.result.content[0].text).toMatch(/this hour/);
  });

  it("rejects a bad kind before reaching origin", async () => {
    const { env, origin } = setup();
    const r = await rpc(env, "tools/call", { name: "report_issue", arguments: { kind: "angry", message: "map is blank" } });
    expect(r.body.error ?? r.body.result.isError).toBeTruthy();
    expect(origin.feedback).toHaveLength(0);
  });

  it("is rate-limited at the edge and fails politely when origin is down", async () => {
    const limited = setup({ feedbackLimiterOk: false });
    const r = await rpc(limited.env, "tools/call", { name: "report_issue", arguments: { kind: "broken", message: "map is blank" } });
    expect(r.body.result.isError).toBe(true);
    expect(r.body.result.content[0].text).toMatch(/last minute/);
    expect(limited.origin.feedback).toHaveLength(0);
    vi.restoreAllMocks();
    const down = setup();
    down.origin.up = false;
    const d = await rpc(down.env, "tools/call", { name: "request_data", arguments: { region_or_state: "NV", what: "cameras on US-395" } });
    expect(d.body.result.isError).toBe(true);
    expect(d.body.result.content[0].text).toMatch(/couldn't save that report/);
  });
});

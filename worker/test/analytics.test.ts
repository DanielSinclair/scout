import { afterEach, describe, expect, it, vi } from "vitest";
import { _test, canonicalKey, classifyPath, clientFamily, deviceClass, makeTelemetry, referrerDomain, sanitize, SCHEMA } from "../src/analytics";
import type { Env } from "../src/types";
import { call, freshSnapshot, INIT, rpc, setup } from "./helpers";

afterEach(() => {
  vi.restoreAllMocks();
  _test.reset();
});

type Ev = { event: string; distinct_id?: string; timestamp: string; properties: Record<string, unknown> };

/** setup() with PostHog on; returns the events POSTed to /batch/. */
function withPosthog(extra: Partial<Env> = {}) {
  const s = setup();
  Object.assign(s.env, { POSTHOG_KEY: "phc_test", POSTHOG_HOST: "https://ph.test" }, extra);
  const events: Ev[] = [];
  const prev = (globalThis.fetch as unknown as { getMockImplementation(): typeof fetch }).getMockImplementation();
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.startsWith("https://ph.test/")) {
      const b = JSON.parse(String(init?.body)) as { api_key: string; batch: Ev[] };
      expect(b.api_key).toBe("phc_test");
      events.push(...b.batch);
      return new Response("{}");
    }
    return prev(input, init);
  });
  return { ...s, events };
}

const PERSONAL = /203\.0\.113|Mozilla|donner summit near my house|38\.\d{3,}|-120\.\d{3,}/i;
function assertAnonymous(events: Ev[]) {
  for (const e of events) {
    expect(JSON.stringify(e)).not.toMatch(PERSONAL);
    expect(e.distinct_id).toMatch(/^[0-9a-f]{16}$/);
    expect(e.properties.$process_person_profile).toBe(false);
    for (const k of Object.keys(e.properties)) expect(k).not.toMatch(/^(ip|ua|user_agent|lat|lon|message|contact|query|place|origin|destination)$/);
  }
}

describe("analytics (PostHog, server-side)", () => {
  it("sends nothing and never calls PostHog without POSTHOG_KEY", async () => {
    const { env } = setup();
    const spy = vi.mocked(globalThis.fetch);
    await call(env, "/");
    await rpc(env, "initialize", INIT);
    await rpc(env, "tools/call", { name: "pass_status", arguments: { pass_name: "donner" } });
    expect(spy.mock.calls.some(([u]) => String(typeof u === "string" ? u : (u as Request).url ?? u).includes("posthog"))).toBe(false);
    const a = makeTelemetry(env, { waitUntil() {}, passThroughOnException() {} } as unknown as ExecutionContext, Promise.resolve("x"));
    a.capture("page_view", { path: "/" });
    expect(a.queued).toHaveLength(0);
  });

  it("emits $mcp_tool_call in PostHog MCP Analytics shape with a canonical key, never the raw argument", async () => {
    const { env, events } = withPosthog();
    await rpc(env, "initialize", INIT);
    await call(env, "/mcp", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18", "User-Agent": "Mozilla/5.0 Grok-MCP/1.0" },
      body: JSON.stringify({ jsonrpc: "2.0", id: 9, method: "tools/call", params: { name: "pass_status", arguments: { pass_name: "Donner Pass" } } }),
    });
    const init = events.find((e) => e.event === "$mcp_initialize")!;
    expect(init.properties).toMatchObject({ $mcp_source: "posthog_mcp_analytics", $mcp_server_name: "scout", $mcp_protocol_version: "2025-06-18", surface: "mcp" });
    const call1 = events.find((e) => e.event === "$mcp_tool_call")!;
    expect(call1.properties).toMatchObject({
      $mcp_source: "posthog_mcp_analytics",
      $mcp_tool_name: "pass_status",
      $mcp_is_error: false,
      $mcp_server_name: "scout",
      $mcp_client_name: "grok",
      tool: "pass_status",
      ok: true,
      client_family: "grok",
      surface: "mcp",
      key: "donner",
      key_kind: "pass",
      weight: 1,
    });
    expect(typeof call1.properties.$mcp_duration_ms).toBe("number");
    expect(call1.properties.$session_id).toMatch(/^ses_[0-9a-f]{12,16}$/);
    expect(call1.properties).not.toHaveProperty("$mcp_parameters");
    expect(call1.properties).not.toHaveProperty("$mcp_response");
    assertAnonymous(events);
  });

  it("maps unknown free text to key=other and keeps failed calls unsampled with an error type", async () => {
    const { env, events } = withPosthog({ ANALYTICS_SAMPLE: "mcp_tool_call=0" } as Partial<Env>);
    await rpc(env, "tools/call", { name: "pass_status", arguments: { pass_name: "the road behind 12 Elm St" } });
    await rpc(env, "tools/call", { name: "route_status", arguments: { route: "my secret driveway" } });
    expect(events.filter((e) => e.event === "$mcp_tool_call" && e.properties.ok === true)).toHaveLength(0); // rate 0
    const bad = events.filter((e) => e.event === "$mcp_tool_call");
    expect(bad.length).toBeGreaterThan(0);
    for (const e of bad) {
      expect(e.properties).toMatchObject({ $mcp_is_error: true, ok: false, weight: 1 });
      expect(["Error", "api_5xx", "validation", "internal"]).toContain(e.properties.$mcp_error_type);
      expect(String(e.properties.$mcp_error_message)).toMatch(/^[a-z_]+$/);
      if (e.properties.key) expect(e.properties.key).toBe("other");
    }
    expect(JSON.stringify(events)).not.toMatch(/Elm|driveway/);
  });

  it("counts page views server-side with template, referrer domain, device, car mode and country", async () => {
    const { env, events } = withPosthog({ ANALYTICS_SAMPLE: "page_view=1" } as Partial<Env>);
    _test.setRandom(() => 0);
    await call(env, "/r/sierra-tahoe?car=1&q=my+house", { headers: { Referer: "https://www.x.com/someone/status/123?s=20", "User-Agent": "Mozilla/5.0 (X11; Linux) Chrome/120 Tesla/2026.44" } });
    const pv = events.find((e) => e.event === "page_view")!;
    expect(pv.properties).toMatchObject({ path: "/r/:region", referrer_domain: "x.com", car_mode: true, device: "car", format: "html", status: 200, weight: 1 });
    expect(JSON.stringify(pv)).not.toMatch(/someone|status\/123|my\+house|sierra/);
    assertAnonymous(events);
  });

  it("samples frames and carries weight = 1/rate", async () => {
    const { env, events } = withPosthog({ ANALYTICS_SAMPLE: "frame_served=0.5" } as Partial<Env>);
    let i = 0;
    _test.setRandom(() => (i++ % 2 === 0 ? 0.1 : 0.9));
    const snap = freshSnapshot();
    const frame = snap.routes.flatMap((r) => r.cameras ?? []).find((c) => (c as { frame?: { path?: string } }).frame?.path) as { frame: { path: string } } | undefined;
    const fp = frame ? `/f/${frame.frame.path}` : "/f/20260101/x.jpg";
    for (let k = 0; k < 4; k++) await call(env, fp);
    const fs = events.filter((e) => e.event === "frame_served");
    expect(fs.length).toBe(2);
    for (const e of fs) expect(e.properties).toMatchObject({ kind: "frame", weight: 2 });
  });

  it("caps events per isolate per minute", async () => {
    const { env, events } = withPosthog({ ANALYTICS_SAMPLE: "page_view=1", ANALYTICS_MAX_PER_MIN: "3" } as Partial<Env>);
    _test.setRandom(() => 0);
    for (let k = 0; k < 6; k++) await call(env, "/", { headers: { "User-Agent": "Mozilla/5.0 (Macintosh)" } });
    expect(events.filter((e) => e.event === "page_view")).toHaveLength(3);
    expect(_test.window.dropped).toBeGreaterThanOrEqual(3);
  });

  it("records rate_limited with the limiter label", async () => {
    const s = withPosthog({ ANALYTICS_SAMPLE: "rate_limited=1" } as Partial<Env>);
    s.env.MCP_LIMITER = { limit: async () => ({ success: false }) };
    const r = await call(s.env, "/mcp", { method: "POST", body: "{}" });
    expect(r.status).toBe(429);
    expect(s.events.find((e) => e.event === "rate_limited")?.properties).toMatchObject({ limiter: "mcp", endpoint: "/mcp" });
  });

  it("accepts allowlisted /t click beacons and ignores anything else", async () => {
    const { env, events } = withPosthog();
    const post = (b: unknown) => call(env, "/t", { method: "POST", body: typeof b === "string" ? b : JSON.stringify(b), headers: { "Content-Type": "application/json" } });
    expect((await post({ a: "copy_mcp_url", p: "/" })).status).toBe(204);
    expect((await post({ a: "assistant_tab", v: "grok_bot", p: "/" })).status).toBe(204);
    expect((await post({ a: "assistant_tab", v: "I live at 5 Main St" })).status).toBe(204);
    expect((await post({ a: "steal_cookies" })).status).toBe(204);
    expect((await post("not json")).status).toBe(204);
    expect((await post({ a: "copy_mcp_url", junk: "x".repeat(600) })).status).toBe(204);
    const ui = events.filter((e) => e.event === "ui_click");
    expect(ui.map((e) => [e.properties.action, e.properties.value ?? null])).toEqual([
      ["copy_mcp_url", null],
      ["assistant_tab", "grok_bot"],
      ["assistant_tab", null],
    ]);
    expect(ui[0].properties.path).toBe("/");
    expect(JSON.stringify(events)).not.toMatch(/Main St|steal/);
  });

  it("never throws or blocks when PostHog is down", async () => {
    const { env } = setup();
    Object.assign(env, { POSTHOG_KEY: "phc_test", POSTHOG_HOST: "https://ph.test" });
    const prev = (globalThis.fetch as unknown as { getMockImplementation(): typeof fetch }).getMockImplementation();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.startsWith("https://ph.test/")) throw new Error("posthog down");
      return prev(input, init);
    });
    expect((await call(env, "/")).status).toBe(200);
    const r = await rpc(env, "tools/call", { name: "list_routes", arguments: {} });
    expect(r.status).toBe(200);
  });
});

describe("analytics helpers", () => {
  it("drops non-allowlisted keys and free-text values", () => {
    const p = sanitize("page_view", { path: "/r/:region", message: "hello", referrer_domain: "a b c", lat: 38.123, device: "car", car_mode: true, weight: 2 });
    expect(p).toEqual({ path: "/r/:region", device: "car", car_mode: true, weight: 2 });
    for (const keys of Object.values(SCHEMA)) for (const k of keys) expect(k).not.toMatch(/^(lat|lon|ip|ua|message|contact|text)$/);
  });

  it("classifies paths into templates", () => {
    expect(classifyPath("/r/sierra_tahoe")).toMatchObject({ event: "page_view", template: "/r/:region" });
    expect(classifyPath("/r/sierra_tahoe.md")).toMatchObject({ template: "/r/:region", format: "md" });
    expect(classifyPath("/api/v1/tools/pass-status")).toMatchObject({ event: "rest_request", template: "/api/v1/tools/:tool", tool: "pass-status" });
    expect(classifyPath("/api/v1/passes/donner")).toMatchObject({ template: "/api/v1/passes/:id" });
    expect(classifyPath("/f/20261226/CA-1.jpg")).toMatchObject({ event: "frame_served" });
    expect(classifyPath("/internal/snapshot.json")).toBeNull();
    expect(classifyPath("/admin/mcp")).toBeNull();
  });

  it("labels clients, devices and referrers", () => {
    const r = (ua: string) => new Request("https://x.test/", { headers: { "User-Agent": ua } });
    expect(clientFamily(r("openai-mcp/1.0"))).toBe("chatgpt");
    expect(clientFamily(r("Claude-User"))).toBe("claude");
    expect(clientFamily(r("python-httpx"), undefined, "grok-connector")).toBe("grok");
    expect(clientFamily(r("curl/8"))).toBe("other");
    expect(deviceClass("Mozilla/5.0 (iPhone)")).toBe("mobile");
    expect(deviceClass("Googlebot/2.1")).toBe("bot");
    expect(referrerDomain("https://scout.test/regions", "scout.test")).toBe("internal");
    expect(referrerDomain(null, "scout.test")).toBe("direct");
  });

  it("canonicalizes keys against the snapshot", () => {
    const snap = freshSnapshot();
    expect(canonicalKey("Donner", snap)).toEqual({ key: "donner", key_kind: "pass" });
    expect(canonicalKey("I-80", snap)).toMatchObject({ key_kind: expect.stringMatching(/route|pass/) });
    expect(canonicalKey("trip", snap)).toEqual({ key_kind: "trip" });
    expect(canonicalKey("123 my street", snap)).toEqual({ key: "other" });
    expect(canonicalKey(undefined, snap)).toEqual({});
  });
});

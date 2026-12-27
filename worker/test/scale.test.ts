// Load-shielding behaviour found in the staging scale test (see docs/WORKER.md "Scale test"):
// the droplet must see about one snapshot fetch per colo per minute however many isolates run, made-up frame paths
// must not reach it one by one, and rate limits must not lump all users of an AI platform together.
import { afterEach, describe, expect, it, vi } from "vitest";
import { clientNet, mcpLimited, sharedEgress } from "../src/limits";
import { _dropIsolate, stats } from "../src/origin";
import type { Env } from "../src/types";
import { call, rpc, setup } from "./helpers";

afterEach(() => vi.restoreAllMocks());

const req = (ip: string, ua = "") => new Request("https://scout.test/mcp", { headers: { "CF-Connecting-IP": ip, "User-Agent": ua } });

describe("snapshot refresh under many isolates", () => {
  it("refreshes once per colo when the copy expires, not once per isolate", async () => {
    const { env } = setup();
    await rpc(env, "tools/call", { name: "list_routes", arguments: {} });
    expect(stats.originSnapshotFetches).toBe(1);
    const t = Date.now() + 71_000; // past the 60 s TTL plus the up-to-10 s per-isolate jitter
    vi.spyOn(Date, "now").mockReturnValue(t);
    for (let i = 0; i < 6; i++) {
      _dropIsolate(); // six fresh isolates in the same colo, all due for a refresh
      const r = await rpc(env, "tools/call", { name: "pass_status", arguments: { pass_name: "donner" } });
      expect(r.body.result.content[0].text).toMatch(/^Donner Pass/);
    }
    expect(stats.originSnapshotFetches).toBe(2);
  });

  it("a new isolate reuses the colo copy without going to origin", async () => {
    const { env } = setup();
    await call(env, "/api/sign");
    _dropIsolate();
    await call(env, "/health");
    expect(stats.originSnapshotFetches).toBe(1);
  });
});

describe("frame floods", () => {
  it("caches origin 404s so a made-up path reaches the droplet once", async () => {
    const { env, origin } = setup();
    const fetchMock = vi.mocked(globalThis.fetch);
    const real = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, init) => {
      const u = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (u.includes("_999999.jpg")) {
        origin.calls.push(new URL(u).pathname);
        return new Response("not found", { status: 404 });
      }
      return real(input, init);
    });
    for (let i = 0; i < 3; i++) {
      _dropIsolate();
      expect((await call(env, "/f/20261227/CA-3f1a9c2e7b-999999.jpg")).status).toBe(404);
    }
    expect(origin.calls.filter((c) => c.startsWith("/internal/frame/")).length).toBe(1);
  });

  it("answers 429 instead of fetching origin when the client is over its miss budget; cached frames still serve", async () => {
    const { env, origin } = setup();
    await call(env, "/f/20261227/NV-1042-022300.jpg"); // cached before the limit kicks in
    env.FRAME_LIMITER = { limit: async () => ({ success: false }) };
    const r = await call(env, "/f/20261227/NV-2231-021800.jpg");
    expect(r.status).toBe(429);
    expect(r.headers.get("Retry-After")).toBe("30");
    expect((await call(env, "/f/20261227/NV-1042-022300.jpg")).status).toBe(200);
    expect(origin.calls.filter((c) => c.startsWith("/internal/frame/")).length).toBe(1);
  });
});

describe("rate-limit keys", () => {
  it("keys IPv6 clients by /64 and IPv4 as is", () => {
    expect(clientNet(req("2600:1700:ab18:5600:b0ce:db2e:c774:47de"))).toBe("2600:1700:ab18:5600::/64");
    expect(clientNet(req("2600:1700:ab18:5600::1"))).toBe("2600:1700:ab18:5600::/64");
    expect(clientNet(req("2001:db8::1"))).toBe("2001:db8:0:0::/64");
    expect(clientNet(req("::ffff:198.51.100.7"))).toBe("198.51.100.7");
    expect(clientNet(req("198.51.100.7"))).toBe("198.51.100.7");
  });

  it("puts AI-platform egress in its own large bucket", async () => {
    const used: string[] = [];
    const lim = (name: string) => ({ limit: async () => (used.push(name), { success: name === "shared" }) });
    const env = { MCP_LIMITER: lim("client"), MCP_SHARED_LIMITER: lim("shared"), SHARED_ASNS: "64500", TELEMETRY_SALT: "t" } as unknown as Env;
    // a platform User-Agent alone is spoofable: it never selects the shared bucket
    expect(sharedEgress(req("203.0.113.1", "Grok-MCP/1.0"), env)).toBe(false);
    expect(await mcpLimited(env, req("203.0.113.1", "Grok-MCP/1.0"))).toBe(true);
    const asnReq = new Request("https://scout.test/mcp", { headers: { "CF-Connecting-IP": "203.0.113.2" }, cf: { asn: 64500 } } as RequestInit);
    expect(sharedEgress(asnReq, env)).toBe(true);
    expect(await mcpLimited(env, asnReq)).toBe(false);
    expect(used).toEqual(["client", "shared"]);
  });

  it("MCP_RATE_LIMIT=off disables the limiter (staging only)", async () => {
    const env = { MCP_LIMITER: { limit: async () => ({ success: false }) }, MCP_RATE_LIMIT: "off", TELEMETRY_SALT: "t" } as unknown as Env;
    expect(await mcpLimited(env, req("203.0.113.1"))).toBe(false);
  });
});

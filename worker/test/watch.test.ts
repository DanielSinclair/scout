import { env as cfEnv, runDurableObjectAlarm } from "cloudflare:test";
import { afterEach, describe, expect, it, vi } from "vitest";
import { _resetMemory } from "../src/origin";
import type { Env, Snapshot } from "../src/types";
import { decodeCursor, diffStates, encodeCursor, resolveWatch, tripSegs, watchState, watchUri } from "../src/watch";
import { watchTick } from "../src/watch-cron";
import { _resetWatchMemory, EVENT_NAME, hub, listenBus, watchIndex } from "../src/watch-mcp";
import { call, freshSnapshot, type Origin, rpc, setup } from "./helpers";

afterEach(() => vi.restoreAllMocks());

const DO = cfEnv as unknown as Pick<Env, "ROUTE_HUB" | "WATCH_INDEX">;

/** setup() plus the real Durable Object bindings from wrangler.jsonc. */
function setupDO(opts: Parameters<typeof setup>[0] = {}) {
  _resetWatchMemory();
  const s = setup(opts);
  s.env.ROUTE_HUB = DO.ROUTE_HUB;
  s.env.WATCH_INDEX = DO.WATCH_INDEX;
  return s;
}

/** Change the origin snapshot and drop every cached copy, as if the droplet had collected again. */
async function bump(env: Env, origin: Origin, mutate: (s: Snapshot) => void) {
  mutate(origin.snapshot);
  origin.snapshot.generated_ts += 120;
  _resetMemory();
  // a new public base = a colo with no cached snapshot (cache keys are namespaced by PUBLIC_URL)
  env.PUBLIC_URL = `${env.PUBLIC_URL.replace(/-b\d+\.test$/, ".test").replace(/\.test$/, "")}-b${++bumps}.test`;
}
let bumps = 0;

const route = (s: Snapshot, k: string) => s.routes.find((r) => r.key === k)!;
// biome-ignore lint: loose JSON
const firstText = (r: { body: any }) => r.body.result.content[0].text as string;
const cursorOf = (t: string) => t.match(/since="(c1\.[^"]+)"/)![1];

/** Extra fetch routes on top of setup()'s mocked origin. */
function extraFetch(handle: (url: URL, init?: RequestInit) => Promise<Response> | null) {
  const spy = vi.mocked(globalThis.fetch);
  const prev = spy.getMockImplementation()!;
  spy.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url);
    const r = handle(url, init);
    return r ? await r : prev(input, init);
  });
}

let mid = 0;
const META = {
  "io.modelcontextprotocol/protocolVersion": "2026-07-28",
  "io.modelcontextprotocol/clientCapabilities": { extensions: { "io.modelcontextprotocol/events": {} } },
  "io.modelcontextprotocol/clientInfo": { name: "test", version: "1" },
};
/** A 2026-07-28 (per-request envelope) JSON-RPC call. */
// biome-ignore lint: loose JSON
async function mrpc(env: Env, method: string, params: Record<string, unknown> = {}): Promise<{ status: number; body: any }> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "application/json, text/event-stream",
    "MCP-Protocol-Version": "2026-07-28",
    "Mcp-Method": method,
  };
  const name = (params.name ?? params.uri) as string | undefined;
  if (name) headers["Mcp-Name"] = name;
  const res = await call(env, "/mcp", { method: "POST", headers, body: JSON.stringify({ jsonrpc: "2.0", id: ++mid, method, params: { ...params, _meta: META } }) });
  const t = await res.text();
  const data = t.startsWith("{") ? t : (t.split("\n").filter((l) => l.startsWith("data:")).pop() ?? "data: null").slice(5);
  return { status: res.status, body: JSON.parse(data) };
}

describe("watch core (pure)", () => {
  it("resolves route keys, passes, regions with hyphenated URIs only", () => {
    const s = freshSnapshot();
    expect(watchUri(resolveWatch({ route: "I-80" }, s)!)).toBe("scout://route/i80");
    expect(watchUri(resolveWatch({ route: "donner" }, s)!)).toBe("scout://pass/donner");
    expect(watchUri(resolveWatch({ pass_name: "mt rose" }, s)!)).toBe("scout://pass/mt-rose");
    expect(watchUri(resolveWatch({ region: "sierra tahoe" }, s)!)).toBe("scout://region/sierra-tahoe");
    expect(resolveWatch({ watch: "scout://region/sierra_tahoe" }, s)?.key).toBe("sierra_tahoe"); // underscores still accepted
    expect(resolveWatch({ watch: "scout://route/nowhere" }, s)).toBeNull();
  });

  it("diffs chain controls, closures, alerts, snow and stale official data; ids are stable", async () => {
    const s = freshSnapshot();
    const d = resolveWatch({ route: "i80" }, s)!;
    const a = watchState(d, s);
    const r = route(s, "i80");
    r.chain_controls[0].status = "R-3"; // Colfax R-2 -> R-3
    r.closures = r.closures.filter((c) => c.location !== "Truckee"); // cleared
    r.alerts.push({ event: "Blizzard Warning", ends: "2026-12-28T06:00:00Z", from_mi: 540, to_mi: 600 });
    r.weather!.points[0].now = null; // snow stopped at Truckee
    s.generated_ts += 60;
    const b = watchState(d, s);
    const ev = await diffStates(a, b, d, s);
    const kinds = ev.map((e) => `${e.kind}:${e.new ?? e.old}`);
    expect(kinds).toContain("chain_control:R-3");
    expect(kinds).toContain("incident:CLOSED");
    expect(kinds).toContain("advisory:Blizzard Warning");
    expect(kinds).toContain("rain:snowing");
    expect(ev[0].severity).toBe(3); // most severe first
    expect(ev.find((e) => e.kind === "chain_control")!.message).toMatch(/Colfax \(eastbound, mile 597\): R3 chains on ALL vehicles \(was R2/);
    const again = await diffStates(a, b, d, s);
    expect(again.map((e) => e.eventId)).toEqual(ev.map((e) => e.eventId));
    // official data going stale is reported as UNKNOWN, never clear
    r.checked_ts = s.generated_ts - 3 * 3600;
    const c = watchState(d, s);
    const st = await diffStates(b, c, d, s);
    expect(st.find((e) => e.kind === "service")?.message).toMatch(/treat conditions there as unknown, not clear/);
  });

  it("cursor round-trips, is compact and rejects tampering or another secret", async () => {
    const s = freshSnapshot();
    const st = watchState(resolveWatch({ region: "sierra tahoe" }, s)!, s);
    const c = await encodeCursor(st, "k1");
    expect(c.length).toBeLessThan(1200);
    expect(await decodeCursor(c, "k1")).toEqual(st);
    expect(await decodeCursor(c, "k2")).toBeNull();
    expect(await decodeCursor(`${c.slice(0, 10)}${c[10] === "A" ? "B" : "A"}${c.slice(11)}`, "k1")).toBeNull();
    expect(await decodeCursor("garbage", "k1")).toBeNull();
  });

  it("maps an ad-hoc polyline onto route mile windows", () => {
    const s = freshSnapshot();
    const pts: [number, number][] = [
      [39.33, -120.0],
      [39.328, -120.1833],
      [39.3236, -120.2499],
      [39.34, -120.34],
      [39.0996, -120.9533],
      [38.9, -121.2],
    ];
    const segs = tripSegs(pts, s);
    const i80 = segs.find((x) => x.route === "i80")!;
    expect(i80.from).toBeLessThanOrEqual(549);
    expect(i80.to).toBeGreaterThanOrEqual(597);
    expect(segs.some((x) => x.route === "i90wa")).toBe(false);
  });
});

describe("watch tools (stateless pull)", () => {
  it("watch_route then route_updates(since) reports only what changed, with a new cursor", async () => {
    const { env, origin } = setup(); // no DO bindings: pull still works
    const t = firstText(await rpc(env, "tools/call", { name: "watch_route", arguments: { route: "i80" } }));
    expect(t.split("\n")[0]).toMatch(/^I-80.*closed/i);
    expect(t).toContain("Watch id: scout://route/i80");
    const c1 = cursorOf(t);

    const same = firstText(await rpc(env, "tools/call", { name: "route_updates", arguments: { watch: "scout://route/i80", since: c1 } }));
    expect(same.split("\n")[0]).toMatch(/^No change on .* since \d/);

    await bump(env, origin, (s) => {
      route(s, "i80").chain_controls[0].status = "R-3";
    });
    const u = firstText(await rpc(env, "tools/call", { name: "route_updates", arguments: { since: c1 } })); // watch taken from the cursor
    expect(u.split("\n")[0]).toMatch(/since .*: Chain controls at Colfax .*R3 chains on ALL vehicles/);
    const c2 = cursorOf(u);
    expect(c2).not.toBe(c1);
    const after = firstText(await rpc(env, "tools/call", { name: "route_updates", arguments: { watch: "i80", since: c2 } }));
    expect(after).toMatch(/^No change/);
  });

  it("route_updates rejects a cursor for another watch and restarts cleanly", async () => {
    const { env } = setup();
    const c = cursorOf(firstText(await rpc(env, "tools/call", { name: "watch_route", arguments: { pass_name: "donner" } })));
    const r = firstText(await rpc(env, "tools/call", { name: "route_updates", arguments: { watch: "i90wa", since: c } }));
    expect(r).toMatch(/cursor isn't valid for this watch/);
    expect(r).toMatch(/since="c1\./);
  });

  it("resources: list (hyphens only), templates and read", async () => {
    const { env } = setup();
    const l = await rpc(env, "resources/list");
    const uris: string[] = l.body.result.resources.map((x: { uri: string }) => x.uri);
    expect(uris).toContain("scout://route/i80");
    expect(uris).toContain("scout://pass/mt-rose");
    expect(uris).toContain("scout://region/sierra-tahoe");
    expect(uris.some((u) => u.includes("_"))).toBe(false);
    const t = await rpc(env, "resources/templates/list");
    expect(t.body.result.resourceTemplates.map((x: { uriTemplate: string }) => x.uriTemplate)).toContain("scout://trip/{key}");
    const r = await rpc(env, "resources/read", { uri: "scout://pass/donner" });
    expect(r.body.result.contents[0].text).toMatch(/^Donner Pass, I-80: closed/i);
    expect(JSON.parse(r.body.result.contents[1].text).cursor).toMatch(/^c1\./);
  });
});

describe("MCP Events", () => {
  it("2025-era: initialize advertises events; events/poll matches the droplet's shapes", async () => {
    const { env, origin } = setup();
    const init = await rpc(env, "initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "glance", version: "1" } });
    expect(init.body.result.capabilities.extensions["io.modelcontextprotocol/events"]).toEqual({});
    const list = await rpc(env, "events/list");
    expect(list.body.result.events[0]).toMatchObject({ name: EVENT_NAME, delivery: ["poll"] });

    const first = await rpc(env, "events/poll", { name: EVENT_NAME, arguments: { route: "i80" }, cursor: null });
    expect(first.body.result).toMatchObject({ resultType: "complete", events: [], truncated: false, hasMore: false, nextPollMs: 60000 });
    await bump(env, origin, (s) => {
      route(s, "i80").closures = [];
    });
    const next = await rpc(env, "events/poll", { name: EVENT_NAME, arguments: { route: "i80", kinds: ["incident"] }, cursor: first.body.result.cursor });
    const evs = next.body.result.events;
    expect(evs.length).toBeGreaterThan(0);
    expect(evs[0]).toMatchObject({ name: EVENT_NAME, data: { kind: "incident", severity: 0, old: "CLOSED", new: null, route: "i80", watch: "scout://route/i80" } });
    expect(evs[0].eventId).toMatch(/^sc-/);
    expect(evs.every((e: { data: { kind: string } }) => e.data.kind === "incident")).toBe(true);
    expect((await rpc(env, "events/poll", { name: EVENT_NAME, arguments: {} })).body.error.code).toBe(-32602);
    expect((await rpc(env, "events/stream", { name: EVENT_NAME })).body.error.code).toBe(-32026);
  });

  it("2026-07-28: events/list and events/poll through the SDK extension; no webhook delivery", async () => {
    const { env, origin } = setupDO();
    const list = await mrpc(env, "events/list");
    const ev = list.body.result.events.find((e: { name: string }) => e.name === EVENT_NAME);
    expect(ev.delivery).not.toContain("webhook");
    const p0 = await mrpc(env, "events/poll", { name: EVENT_NAME, arguments: { route: "scout://pass/donner" }, cursor: null });
    expect(p0.body.result.cursor).toMatch(/^c1\./);
    await bump(env, origin, (s) => {
      route(s, "i80").weather!.points[1].now = "freezing rain"; // Donner Summit
    });
    const p1 = await mrpc(env, "events/poll", { name: EVENT_NAME, arguments: { route: "scout://pass/donner" }, cursor: p0.body.result.cursor });
    expect(p1.body.result.events.map((e: { data: { kind: string; new: string } }) => `${e.data.kind}:${e.data.new}`)).toContain("rain:freezing rain");
    const sub = await mrpc(env, "events/subscribe", {
      name: EVENT_NAME,
      arguments: { route: "i80" },
      delivery: { mode: "webhook", url: "https://hooks.example.com/x", secret: `whsec_${btoa("x".repeat(32))}` },
    });
    expect(sub.body.error).toBeTruthy();
  });

  it("2026-07-28: subscriptions/listen over 8 resources is refused", async () => {
    const { env } = setup();
    const uris = Array.from({ length: 9 }, (_, i) => `scout://route/r${i}`);
    const r = await mrpc(env, "subscriptions/listen", { notifications: { resourceSubscriptions: uris } });
    expect(r.body.error.code).toBe(-32602);
  });

  it("2026-07-28: subscriptions/listen acknowledges the scout:// resources it will notify about", async () => {
    const { env } = setup();
    const { createExecutionContext } = await import("cloudflare:test");
    const worker = (await import("../src/index")).default;
    const body = { jsonrpc: "2.0", id: 99, method: "subscriptions/listen", params: { notifications: { resourceSubscriptions: ["scout://route/i80"] }, _meta: META } };
    const ctl = new AbortController();
    const res = await worker.fetch(
      new Request("https://scout.test/mcp", {
        method: "POST",
        signal: ctl.signal,
        headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "subscriptions/listen", "CF-Connecting-IP": "203.0.113.9" },
        body: JSON.stringify(body),
      }),
      env,
      createExecutionContext(),
    );
    expect(res.headers.get("Content-Type")).toContain("text/event-stream");
    const reader = res.body!.getReader();
    let got = "";
    while (!got.includes("acknowledged")) got += new TextDecoder().decode((await reader.read()).value);
    await reader.cancel();
    ctl.abort();
    expect(got).toContain("notifications/subscriptions/acknowledged");
    expect(got).toContain("scout://route/i80"); // honoured: resources.subscribe is advertised
  });

  it("listen bus publishes resources/updated only when the watch changes", async () => {
    const { env, origin } = setup();
    const ctx = { waitUntil() {}, passThroughOnException() {} } as unknown as ExecutionContext;
    const bus = listenBus(env, ctx, ["scout://route/i90wa", "scout://pass/donner"], 20);
    const got: { uri: string; summary: string }[] = [];
    const off = bus.subscribe((e) => {
      if (e.kind === "resource_updated") got.push({ uri: e.uri, summary: (e.params?._meta as Record<string, string>)["scout/summary"] });
    });
    await new Promise((r) => setTimeout(r, 80));
    expect(got).toEqual([]); // nothing changed yet
    await bump(env, origin, (s) => {
      route(s, "i90wa").chain_controls[0].status = "R-3";
    });
    await new Promise((r) => setTimeout(r, 80));
    off();
    expect([...new Set(got.map((g) => g.uri))]).toEqual(["scout://route/i90wa"]);
    expect(got[0].summary).toMatch(/chains required on all vehicles/);
  });
});

describe("RouteHub + cron tick (Durable Objects)", () => {
  it("watch_route seeds the hub; the tick logs changes; route_updates without a cursor reads the shared log", async () => {
    const { env, origin } = setupDO();
    await rpc(env, "tools/call", { name: "watch_route", arguments: { route: "us2wa" } });
    const idx = watchIndex(env)!;
    expect((await idx.active()).map((w) => w.name)).toContain("route/us2wa");

    await bump(env, origin, (s) => {
      route(s, "us2wa").chain_controls[0].status = "R-2";
    });
    const t = await watchTick(env);
    expect(t.changed).toBeGreaterThanOrEqual(1);
    expect(t.events).toBeGreaterThanOrEqual(1);
    const again = await watchTick(env); // unchanged hash: no RouteHub call
    expect(again.changed).toBe(0);

    const h = firstText(await rpc(env, "tools/call", { name: "route_updates", arguments: { watch: "scout://route/us2wa" } }));
    expect(h.split("\n")[0]).toMatch(/last 3 hours: Chain controls at .*R2 chains/);
  });

  it("debounces a second change within 30 s and keeps all state in SQLite (a fresh stub sees it)", async () => {
    const { env } = setupDO();
    const s0 = freshSnapshot();
    const d = resolveWatch({ route: "nv431" }, s0)!;
    await hub(env, "route/nv431")!.touch("route/nv431", d, watchState(d, s0));
    route(s0, "nv431").chain_controls[0].status = "R-3";
    s0.generated_ts += 60;
    expect((await hub(env, "route/nv431")!.publish(watchState(d, s0), d)).applied).toBe(true);
    route(s0, "nv431").chain_controls[0].status = "R-1";
    s0.generated_ts += 60;
    expect(await hub(env, "route/nv431")!.publish(watchState(d, s0), d)).toEqual({ applied: false, events: [] });
    const fresh = env.ROUTE_HUB!.get(env.ROUTE_HUB!.idFromName("route/nv431"));
    expect((await fresh.history(0)).events.map((e) => e.new)).toEqual(["R-3"]);
    expect((await fresh.desc())?.key).toBe("nv431");
  });

  it("the expiry alarm wipes an idle hub and unregisters it", async () => {
    const { env } = setupDO();
    const s0 = freshSnapshot();
    const d = resolveWatch({ route: "ca267" }, s0)!;
    const stub = hub(env, "route/ca267")!;
    await stub.touch("route/ca267", d, watchState(d, s0), 1);
    expect((await watchIndex(env)!.active()).some((w) => w.name === "route/ca267")).toBe(true);
    await new Promise((r) => setTimeout(r, 1100));
    expect(await runDurableObjectAlarm(stub)).toBe(true);
    expect(await stub.desc()).toBeNull();
    expect((await watchIndex(env)!.active()).some((w) => w.name === "route/ca267")).toBe(false);
  });
});

describe("ad-hoc trips", () => {
  it("watch_route(origin, destination) resolves once on the droplet and shares one hub per drive", async () => {
    const { env, origin } = setupDO();
    const resolved: string[] = [];
    extraFetch((url, init) => {
      if (url.pathname !== "/internal/resolve") return null;
      resolved.push(String(init?.body));
      return Promise.resolve(
        Response.json({
          origin: { label: "Reno, Nevada", lat: 39.5296, lon: -119.8138 },
          destination: { label: "Sacramento, California", lat: 38.5816, lon: -121.4944 },
          miles: 132,
          points: [
            [39.5296, -119.8138],
            [39.328, -120.1833],
            [39.3236, -120.2499],
            [39.34, -120.34],
            [39.0996, -120.9533],
            [38.5816, -121.4944],
          ],
          matched_routes: ["i80"],
        }),
      );
    });
    const t = firstText(await rpc(env, "tools/call", { name: "watch_route", arguments: { origin: "Reno, NV", destination: "Sacramento" } }));
    expect(t.split("\n")[0]).toMatch(/^Reno to Sacramento: closed at/);
    const uri = t.match(/Watch id: (scout:\/\/trip\/[0-9a-f]{12})/)![1];
    await rpc(env, "tools/call", { name: "watch_route", arguments: { origin: "reno, nv", destination: "sacramento" } });
    expect(resolved.length).toBe(1); // same words again: cached
    // another isolate (memory and edge cache gone) still finds the trip in its RouteHub
    _resetWatchMemory();
    await (caches as unknown as { default: Cache }).default.delete(`${env.PUBLIC_URL}/__scout/trip/${uri.slice(-12)}`);
    const c = cursorOf(t);
    await bump(env, origin, (s) => {
      route(s, "i80").chain_controls[1].status = "R-3"; // Truckee
    });
    const u = firstText(await rpc(env, "tools/call", { name: "route_updates", arguments: { watch: uri, since: c } }));
    expect(u.split("\n")[0]).toMatch(/^Reno to Sacramento since .*Truckee/);
  });

  it("says plainly when the droplet can't map the drive", async () => {
    const { env } = setupDO();
    extraFetch((url) => (url.pathname === "/internal/resolve" ? Promise.resolve(Response.json({ error: "I couldn't find 'Narnia'." }, { status: 404 })) : null));
    const r = await rpc(env, "tools/call", { name: "watch_route", arguments: { origin: "Narnia", destination: "Reno" } });
    expect(r.body.result.isError).toBe(true);
    expect(firstText(r)).toMatch(/couldn't find 'Narnia'/);
  });
});

describe("/internal/events", () => {
  it("needs the origin key and debounces", async () => {
    const { env } = setupDO();
    expect((await call(env, "/internal/events", { method: "POST" })).status).toBe(404);
    const h = { "X-Scout-Origin-Key": "secret-key" };
    const a = await (await call(env, "/internal/events", { method: "POST", headers: h })).json();
    const b = await (await call(env, "/internal/events", { method: "POST", headers: h })).json();
    expect([a, b]).toEqual([
      { ok: true, ran: true },
      { ok: true, ran: false, reason: "debounced" },
    ]);
  });
});

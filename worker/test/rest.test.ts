import { afterEach, describe, expect, it, vi } from "vitest";
import table from "../../config/rest_api.json";
import { call, freshSnapshot, INIT, rpc, setup } from "./helpers";

afterEach(() => vi.restoreAllMocks());

// biome-ignore lint: loose JSON in tests
type J = any;
const json = async (r: Response): Promise<J> => JSON.parse(await r.text());

async function publicTools(env: Parameters<typeof rpc>[0]): Promise<{ name: string; inputSchema: J; annotations: J }[]> {
  await rpc(env, "initialize", INIT);
  return (await rpc(env, "tools/list")).body.result.tools;
}

describe("REST API v1", () => {
  it("maps every public MCP tool to an endpoint, and no public path has an underscore", async () => {
    const { env } = setup();
    const tools = await publicTools(env);
    const idx = await json(await call(env, "/api/v1"));
    const paths: string[] = idx.endpoints.map((e: J) => e.path);
    const mapped = new Set(idx.endpoints.map((e: J) => e.tool));
    for (const t of tools) {
      const friendly = table.endpoints.some((e) => e.tool === t.name);
      // every tool has a friendly path or, at least, the generic /api/v1/tools/{tool-name}
      if (friendly) expect(mapped.has(t.name)).toBe(true);
      const g = await call(env, `/api/v1/tools/${t.name.replace(/_/g, "-")}`, t.annotations.readOnlyHint ? undefined : { method: "POST", body: "{}" });
      if (g.status === 404) expect((await json(g)).error.message, t.name).not.toMatch(/^No public tool/);
    }
    for (const p of [...paths, ...table.endpoints.map((e) => e.path)]) expect(p.replace(/\{[^}]+\}/g, "")).not.toContain("_");
  });

  it("returns the same text as the MCP tool (parity) with provenance fields", async () => {
    const { env } = setup();
    const cases: [string, Record<string, unknown>, string][] = [
      ["pass_status", { pass_name: "donner" }, "/api/v1/passes/donner"],
      ["route_status", { route: "i80" }, "/api/v1/routes/i80"],
      ["list_routes", {}, "/api/v1/routes"],
      ["regions", {}, "/api/v1/regions"],
      ["region_status", { region: "sierra-tahoe" }, "/api/v1/regions/sierra-tahoe"],
      ["alerts", { route_or_region: "sierra_tahoe" }, "/api/v1/alerts?route_or_region=sierra_tahoe"],
      ["find_superchargers", { route: "i80" }, "/api/v1/superchargers?route=i80"],
      ["data_sources", {}, "/api/v1/sources"],
      ["camera_page", { pass_name: "donner" }, "/api/v1/camera-page?pass_name=donner"],
      ["road_cameras", { route_or_pass: "donner", limit: 2 }, "/api/v1/cameras?route_or_pass=donner&limit=2"],
    ];
    for (const [name, args, path] of cases) {
      const m = await rpc(env, "tools/call", { name, arguments: args });
      const mcpText = m.body.result.content.filter((c: J) => c.type === "text").map((c: J) => c.text);
      const r = await call(env, path);
      expect(r.status, path).toBe(200);
      const b = await json(r);
      expect(b.tool).toBe(name);
      expect(b.content.filter((c: J) => c.type === "text").map((c: J) => c.text)).toEqual(mcpText);
      expect(b.text).toBe(mcpText.join("\n\n"));
      expect(b.stale).toBe(false);
      expect(typeof b.age_s).toBe("number");
      expect(Date.parse(b.generated_at)).toBeGreaterThan(0);
      for (const c of b.content) if (c.type === "image") expect(c.omitted).toBe(true);
      if (name === "camera_page") expect(b.data).toEqual(m.body.result.structuredContent);
      expect(r.headers.get("Access-Control-Allow-Origin")).toBe("*");
    }
  });

  it("uses ETag / 304 and freshness-matched Cache-Control", async () => {
    const { env } = setup();
    const r = await call(env, "/api/v1/routes/i80");
    const etag = r.headers.get("ETag")!;
    expect(etag).toMatch(/^W\/"[0-9a-f]{32}"$/);
    expect(r.headers.get("Cache-Control")).toContain("max-age=60");
    expect(r.headers.get("X-Scout-Stale")).toBe("false");
    const again = await call(env, "/api/v1/routes/i80", { headers: { "If-None-Match": etag } });
    expect(again.status).toBe(304);
  });

  it("flags stale data, warns, shortens caching and never shows a status in /coverage", async () => {
    const { env, origin } = setup();
    origin.snapshot = freshSnapshot(3600);
    const b = await json(await call(env, "/api/v1/routes/i80"));
    expect(b.stale).toBe(true);
    expect(b.warning).toMatch(/UNKNOWN, never as clear/);
    const r = await call(env, "/api/v1/regions");
    expect(r.headers.get("Cache-Control")).toBe("public, max-age=15");
    const cov = await json(await call(env, "/api/v1/coverage"));
    expect(cov.stale).toBe(true);
    for (const reg of cov.regions) expect(reg.worst_official).toBeNull();
  });

  it("answers errors as {error:{code,message}}", async () => {
    const { env } = setup();
    const nf = await call(env, "/api/v1/routes/nowhere-road");
    expect(nf.status).toBe(404);
    expect((await json(nf)).error).toMatchObject({ code: "not_found", message: expect.stringContaining("I don't know a route") });
    const bad = await call(env, "/api/v1/routes?bogus=1");
    expect(bad.status).toBe(400);
    expect((await json(bad)).error.code).toBe("invalid_request");
    const lim = await call(env, "/api/v1/cameras?route_or_pass=donner&limit=99");
    expect(lim.status).toBe(400);
    expect((await call(env, "/api/v1/nope")).status).toBe(404);
    const m = await call(env, "/api/v1/routes", { method: "POST", body: "{}" });
    expect(m.status).toBe(405);
    expect((await json(m)).error.code).toBe("method_not_allowed");
    expect((await call(env, "/api/v1/feedback")).status).toBe(405);
  });

  it("rate limits with 429 and Retry-After", async () => {
    const { env } = setup({ limiterOk: false });
    const r = await call(env, "/api/v1/routes");
    expect(r.status).toBe(429);
    expect(r.headers.get("Retry-After")).toBe("60");
    expect((await json(r)).error.code).toBe("rate_limited");
  });

  it("feedback is POST-only, forwarded like the MCP tool, and FEEDBACK_LIMITED", async () => {
    const { env, origin } = setup();
    const r = await call(env, "/api/v1/feedback", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ kind: "wrong_data", message: "Signs show R-2 at Mt Rose" }) });
    expect(r.status).toBe(201);
    expect((await json(r)).text).toContain("Reference number 7");
    expect(origin.feedback[0]).toMatchObject({ tool: "report_issue", kind: "wrong_data", message: "Signs show R-2 at Mt Rose" });
    expect(r.headers.get("Cache-Control")).toBe("no-store");
    const missing = await call(env, "/api/v1/route-requests", { method: "POST", body: JSON.stringify({ origin: "Reno, NV" }) });
    expect(missing.status).toBe(400);
    const arr = await call(env, "/api/v1/data-requests", { method: "POST", body: "[]" });
    expect(arr.status).toBe(400);
    const { env: env2 } = setup({ feedbackLimiterOk: false });
    const lim = await call(env2, "/api/v1/data-requests", { method: "POST", body: JSON.stringify({ region_or_state: "NV", what: "cameras on US-395" }) });
    expect(lim.status).toBe(429);
  });

  it("serves /api/v1/coverage", async () => {
    const { env } = setup();
    const c = await json(await call(env, "/api/v1/coverage"));
    expect(c.states).toContain("CA");
    expect(c.regions.find((r: J) => r.key === "sierra_tahoe").page).toMatch(/\/r\/sierra-tahoe$/);
    expect(c.data_sources.length).toBeGreaterThan(0);
  });
});

describe("OpenAPI", () => {
  it("is valid 3.1 generated from the tool schemas, one operation per public tool", async () => {
    const { env } = setup();
    const tools = await publicTools(env);
    const spec = await json(await call(env, "/api/v1/openapi.json"));
    expect(spec.openapi).toBe("3.1.0");
    expect(spec.info.title).toBeTruthy();
    const ops: J[] = [];
    for (const [path, item] of Object.entries<J>(spec.paths)) {
      expect(path.startsWith("/api/v1/")).toBe(true);
      expect(path.replace(/\{[^}]+\}/g, "")).not.toContain("_");
      for (const [m, op] of Object.entries<J>(item)) {
        expect(["get", "post"]).toContain(m);
        ops.push(op);
        for (const pm of [...path.matchAll(/\{([^}]+)\}/g)].map((x) => x[1])) expect(op.parameters.some((p: J) => p.in === "path" && p.name === pm && p.required)).toBe(true);
      }
    }
    const ids = ops.map((o) => o.operationId);
    expect(new Set(ids).size).toBe(ids.length);
    // $refs resolve
    const refs = JSON.stringify(spec).match(/"#\/components\/schemas\/[A-Za-z]+"/g) ?? [];
    for (const r of refs) expect(spec.components.schemas[r.slice(22, -1)]).toBeTruthy();
    // schemas match the MCP inputSchema properties exactly
    for (const t of tools) {
      const op = ops.find((o) => o.operationId === t.name || o.operationId === `tool_${t.name}`);
      expect(op, t.name).toBeTruthy();
      const names = op.requestBody ? Object.keys(op.requestBody.content["application/json"].schema.properties) : op.parameters.map((p: J) => p.name);
      expect(names.sort()).toEqual(Object.keys(t.inputSchema.properties ?? {}).sort());
    }
  });
});

describe("docs, Markdown and llms.txt", () => {
  it("documents every public MCP tool and REST endpoint (fails when a tool is undocumented)", async () => {
    const { env } = setup();
    const tools = await publicTools(env);
    const md = await (await call(env, "/docs.md")).text();
    const html = await (await call(env, "/docs")).text();
    for (const t of tools) {
      expect(md, `docs.md is missing ${t.name}`).toContain(`### ${t.name}`);
      expect(html, `docs is missing ${t.name}`).toContain(`id="${t.name.replace(/_/g, "-")}"`);
      for (const p of Object.keys(t.inputSchema.properties ?? {})) expect(md).toContain(`\`${p}\``);
    }
    for (const e of table.endpoints) if (tools.some((t) => t.name === e.tool)) expect(md).toContain(e.path);
    expect(md).toContain("/api/v1/coverage");
    expect(md).toMatch(/Example response \(live, truncated\)/);
    expect(md).toContain("Official chain controls and closures always win");
    expect(html).toContain("--accent:#8ad2c3"); // homepage design tokens
    expect(html).toContain("html.car");
    expect(html.match(/<script>/g)?.length).toBe(2); // car-mode detector + TOC collapse only
  });

  it("serves every page as Markdown via .md and Accept: text/markdown, with Link alternates on HTML", async () => {
    const { env } = setup();
    for (const [html, mdp] of [
      ["/", "/index.md"],
      ["/docs", "/docs.md"],
      ["/routes", "/routes.md"],
      ["/r/sierra-tahoe", "/r/sierra-tahoe.md"],
      ["/map", "/map.md"],
      ["/cams?pass=donner", "/cams.md?pass=donner"],
    ]) {
      const m = await call(env, mdp);
      expect(m.status, mdp).toBe(200);
      expect(m.headers.get("Content-Type")).toBe("text/markdown; charset=utf-8");
      const body = await m.text();
      expect(body.startsWith("# "), mdp).toBe(true);
      expect(body).not.toMatch(/<(div|span|script)\b/);
      const neg = await call(env, html, { headers: { Accept: "text/markdown" } });
      expect(neg.headers.get("Content-Type"), html).toBe("text/markdown; charset=utf-8");
      const h = await call(env, html, { headers: { Accept: "text/html,application/xhtml+xml,*/*;q=0.8" } });
      if ((h.headers.get("Content-Type") || "").includes("text/html")) {
        expect(h.headers.get("Link"), html).toContain(`${mdp.split("?")[0]}`);
        expect(h.headers.get("Link")).toContain('rel="alternate"; type="text/markdown"');
      }
    }
    const region = await (await call(env, "/r/sierra-tahoe.md")).text();
    const tool = await rpc(env, "tools/call", { name: "region_status", arguments: { region: "sierra_tahoe" } });
    expect(region).toContain(tool.body.result.content[0].text.split("\n")[0]);
    expect((await call(env, "/r/nowhere.md")).status).toBe(404);
  });

  it("never shows pass status in Markdown while stale", async () => {
    const { env, origin } = setup();
    origin.snapshot = freshSnapshot(3600);
    const md = await (await call(env, "/index.md")).text();
    expect(md).toContain("hidden while Scout's data is stale");
    expect(md).not.toMatch(/\| Donner Pass \|/);
  });

  it("serves the installable skill at /skill.md", async () => {
    const { env } = setup();
    const r = await call(env, "/skill.md");
    expect(r.status).toBe(200);
    expect(await r.text()).toMatch(/^---\nname: scout/);
  });

  it("has an llms.txt in llmstxt.org format and an llms-full.txt", async () => {
    const { env } = setup();
    const r = await call(env, "/llms.txt");
    expect(r.status).toBe(200);
    const t = await r.text();
    const lines = t.split("\n");
    expect(lines[0]).toBe("# Scout");
    expect(lines.find((l) => l.startsWith(">"))).toBeTruthy();
    expect(t.indexOf("\n> ")).toBeLessThan(t.indexOf("\n## "));
    for (const l of lines.filter((x) => x.startsWith("- "))) expect(l).toMatch(/^- \[[^\]]+\]\([^)]+\)(: .+)?$/);
    expect(t).toContain("## Optional");
    expect(t).toContain("/docs.md");
    expect(t).toContain("/api/v1/openapi.json");
    expect(t).toContain("/mcp");
    const full = await (await call(env, "/llms-full.txt")).text();
    expect(full).toContain("# Scout docs");
    expect(full).toContain("## REST API");
    const robots = await (await call(env, "/robots.txt")).text();
    expect(robots).toContain("Allow: /llms.txt");
    expect(robots).toContain("Disallow: /admin/");
  });

  it("serves an MCP Server Card at <mcp-url>/server-card (SEP-2127)", async () => {
    const { env } = setup();
    const c = await json(await call(env, "/mcp/server-card"));
    expect(c.$schema).toBe("https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json");
    expect(c.name).toMatch(/^[^/]+\/[^/]+$/);
    expect(c.description.length).toBeLessThanOrEqual(100);
    expect(c.remotes[0]).toMatchObject({ type: "streamable-http", url: `${env.PUBLIC_URL}/mcp` });
  });
});

describe("hardening", () => {
  it("refuses JSON-RPC batches on /mcp", async () => {
    const { env } = setup();
    const r = await call(env, "/mcp", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream" },
      body: JSON.stringify([{ jsonrpc: "2.0", id: 1, method: "tools/list" }]),
    });
    expect(r.status).toBe(400);
    expect((await json(r)).error.code).toBe(-32600);
  });

  it("limits /admin/* at the edge", async () => {
    const { env } = setup();
    env.ADMIN_LIMITER = { limit: async () => ({ success: false }) };
    const r = await call(env, "/admin/mcp", { method: "POST", body: "{}", headers: { Authorization: "Bearer guess" } });
    expect(r.status).toBe(429);
  });

  it("fails closed without TELEMETRY_SALT and says why on /health, without leaking internals", async () => {
    const { env } = setup();
    delete env.TELEMETRY_SALT;
    expect((await call(env, "/mcp", { method: "POST", body: "{}" })).status).toBe(503);
    expect((await call(env, "/api/v1/routes")).status).toBeGreaterThanOrEqual(500);
    const { env: e2, origin } = setup();
    origin.up = false;
    const h = await json(await call(e2, "/health"));
    expect(h.ok).toBe(false);
    expect(h.error).not.toMatch(/ECONNREFUSED|origin\.test/);
    expect(h.request_id).toMatch(/^[0-9a-f]{8}$/);
  });
});

describe("Scout home and routes", () => {
  it("links the MCP server card, OpenAPI spec and skill instead of listing every tool", async () => {
    const { env } = setup();
    for (const path of ["/", "/.md"]) {
      const body = await (await call(env,path)).text();
      for (const s of ["For agents and developers","openapi.json","/mcp/server-card","/skill.md"]) expect(body).toContain(s);
    }
  });

  it("ranks closures ahead of chains and serves a conditional, cached live map", async () => {
    const { env, origin } = setup();
    for (const path of ["/routes","/routes.md","/api/v1/regions/sierra-tahoe/live"]) {
      const r = await call(env,path);
      expect(r.status).toBe(200);
      expect(r.headers.get("Cache-Control")).toBe("public, max-age=60");
      if (path.endsWith("/live")) expect((await json(r)).routes[0].segments[0][0]).toBe("CLOSED");
      else {
        const body = await r.text();
        expect(body).toContain("I-80 closed both ways, Colfax to Truckee");
        expect(body.indexOf("I-80 closed")).toBeLessThan(body.indexOf("R-2 chains on US-50 at Echo Summit"));
        expect(body).toContain("/cams?route=i80");
      }
      expect((await call(env,path,{headers:{"If-None-Match":r.headers.get("ETag")!}})).status).toBe(304);
    }
    expect((await json(await call(env,"/api/v1/routes"))).data.routes[0].summary).toBe("Closed");
    expect(origin.calls.filter(p=>p.endsWith("/live"))).toHaveLength(1);
    expect((await call(env,"/api/v1/regions/nowhere/live")).status).toBe(404);
  });
});

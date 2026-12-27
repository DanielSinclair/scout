// Public REST API v1: every public MCP tool, 1:1, as plain HTTP + JSON. Paths come from config/rest_api.json (shared
// with the droplet's service/rest_api.py); arguments and handlers come from the MCP tool registry (toolDefs in
// mcp.ts), so a REST answer is the same function call as the MCP answer, with the same text.
import { conditional, liveData } from "./routeboard";
import areas from "../../config/regions.json";
import { pubKey } from "./cams";
import { z } from "zod";
import table from "../../config/rest_api.json";
import { feedbackKey, restLimited, driveMissAllowed } from "./limits";
import { type Caller, type ToolDef, toolDefs } from "./mcp";
import { getSnapshot, publicBase } from "./origin";
import { LABEL, regionRoutes, worstOf } from "./status";
import { analyticsOf } from "./analytics";
import { anonId, sha256hex, type Telemetry } from "./telemetry";
import type { Env, Loaded } from "./types";

export const API_PREFIX = "/api/v1";
export const FRESH_MAX_AGE_S = 60;
export const STALE_MAX_AGE_S = 15;
export const STALE_NOTE =
  "Scout's data is stale (the origin is unreachable or the collector is behind). Treat every condition as UNKNOWN, never as clear; check the state 511 site and weather.gov.";

export interface Endpoint {
  tool: string;
  method: "GET" | "POST";
  path: string; // template, e.g. /api/v1/routes/{route}
  summary: string;
  pathParams: string[];
}

/** Friendly endpoints for the tools this Worker registers (config/rest_api.json order). */
export function endpoints(defs: ToolDef[]): Endpoint[] {
  const have = new Set(defs.map((d) => d.name));
  return (table.endpoints as Omit<Endpoint, "pathParams">[])
    .filter((e) => have.has(e.tool))
    .map((e) => ({ ...e, pathParams: [...e.path.matchAll(/\{([a-z_]+)\}/g)].map((m) => m[1]) }));
}

/** Tool name -> its generic path segment (underscores become hyphens: public URLs never contain underscores). */
export const toolSlug = (name: string): string => name.replace(/_/g, "-");

export const CORS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Accept, If-None-Match",
  "Access-Control-Expose-Headers": "ETag, Retry-After, X-Scout-Stale, X-Scout-Generated-At",
  "Access-Control-Max-Age": "86400",
};

export function apiError(status: number, code: string, message: string, extra: Record<string, string> = {}): Response {
  return Response.json(
    { error: { code, message } },
    { status, headers: { ...CORS, "Cache-Control": status >= 500 || status === 429 || status === 400 ? "no-store" : "public, max-age=60", ...extra } },
  );
}

// ------------------------------------------------------------------ argument parsing

export type JsonSchema = {
  type?: string | string[];
  description?: string;
  default?: unknown;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  enum?: unknown[];
  minimum?: number;
  maximum?: number;
};

export function inputSchema(def: ToolDef): JsonSchema {
  const s = z.toJSONSchema(def.input, { io: "input", unrepresentable: "any" }) as JsonSchema & { $schema?: string };
  delete s.$schema;
  return s;
}

function coerce(raw: string, s: JsonSchema | undefined): unknown {
  const t = Array.isArray(s?.type) ? s!.type[0] : s?.type;
  if (t === "integer" || t === "number") {
    const n = Number(raw);
    return raw.trim() === "" || Number.isNaN(n) ? raw : n;
  }
  if (t === "boolean") return /^(1|true|yes|on)$/i.test(raw) ? true : /^(0|false|no|off)$/i.test(raw) ? false : raw;
  return raw;
}

/** Path + query (GET) or path + JSON body (POST) -> validated tool arguments, or an error message. */
export async function parseArgs(def: ToolDef, req: Request, url: URL, fromPath: Record<string, string>): Promise<{ args?: Record<string, unknown>; error?: string }> {
  const props = inputSchema(def).properties ?? {};
  const raw: Record<string, unknown> = {};
  if (req.method === "POST") {
    const text = await req.text();
    if (text.length > 16_000) return { error: "request body too large (max 16 KB)" };
    let body: unknown = {};
    if (text.trim()) {
      try {
        body = JSON.parse(text);
      } catch {
        return { error: "body must be a JSON object" };
      }
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) return { error: "body must be a JSON object" };
    for (const k of Object.keys(body)) if (!(k in props)) return { error: `unknown field "${k}". Fields: ${Object.keys(props).join(", ")}` };
    Object.assign(raw, body);
  } else {
    for (const [k, v] of url.searchParams) {
      if (!(k in props)) return { error: `unknown parameter "${k}". Parameters: ${Object.keys(props).join(", ") || "none"}` };
      raw[k] = coerce(v.slice(0, 2000), props[k]);
    }
  }
  for (const [k, v] of Object.entries(fromPath)) raw[k] = coerce(v, props[k]);
  const r = def.input.safeParse(raw);
  if (!r.success) return { error: r.error.issues.map((i) => `${i.path.join(".") || "input"}: ${i.message}`).join("; ") };
  return { args: r.data as Record<string, unknown> };
}

// ------------------------------------------------------------------ results

export interface ApiResult {
  tool: string;
  ok: boolean;
  /** the tool's text content, exactly as /mcp returns it (text items joined with blank lines) */
  text: string;
  /** MCP content items; image bytes are omitted (the text carries each image's public URL) */
  content: ({ type: "text"; text: string } | { type: "image"; mimeType: string; omitted: true })[];
  /** MCP structuredContent when the tool has one (camera_page), else null */
  data: Record<string, unknown> | null;
  generated_at: string;
  age_s: number;
  stale: boolean;
  source: string;
  warning?: string;
}

export function toResult(name: string, res: Awaited<ReturnType<ToolDef["run"]>>, l: Loaded | null): ApiResult {
  const content = res.content.map((c) => (c.type === "text" ? { type: "text" as const, text: c.text } : { type: "image" as const, mimeType: c.mimeType, omitted: true as const }));
  const stale = l ? l.stale : true;
  return {
    tool: name,
    ok: !res.isError,
    text: content
      .filter((c) => c.type === "text")
      .map((c) => (c as { text: string }).text)
      .join("\n\n"),
    content,
    data: res.structuredContent ?? null,
    generated_at: l ? l.snap.generated_at : new Date(0).toISOString(),
    age_s: l ? Math.max(0, Math.round(Date.now() / 1000 - l.snap.generated_ts)) : -1,
    stale,
    source: l?.source ?? "none",
    ...(stale ? { warning: STALE_NOTE } : {}),
  };
}

/** HTTP status for a tool answer with isError. Feedback tools: 429 limiter, 503 save failed, else 400. */
function errorStatus(def: ToolDef, text: string): [number, string] {
  if (/^Scout could not load/.test(text)) return [503, "unavailable"];
  if (def.write) {
    if (/in the last minute|too many|per hour/i.test(text)) return [429, "rate_limited"];
    if (/couldn't save that report/i.test(text)) return [503, "unavailable"];
    return [400, "invalid_request"];
  }
  return [404, "not_found"];
}

async function etagOf(r: ApiResult): Promise<string> {
  const { age_s: _a, source: _s, ...stable } = r;
  return `W/"${(await sha256hex(JSON.stringify(stable))).slice(0, 32)}"`;
}

export async function jsonResult(req: Request, def: ToolDef, r: ApiResult): Promise<Response> {
  const h: Record<string, string> = { ...CORS, "X-Scout-Stale": String(r.stale), "X-Scout-Generated-At": r.generated_at };
  if (!r.ok) {
    const [status, code] = errorStatus(def, r.text);
    return Response.json(
      { error: { code, message: r.text }, ...r },
      { status, headers: { ...h, "Cache-Control": status === 404 ? "public, max-age=60" : "no-store", ...(status === 429 ? { "Retry-After": "60" } : {}) } },
    );
  }
  if (def.write || req.method === "POST") return Response.json(r, { status: def.write ? 201 : 200, headers: { ...h, "Cache-Control": "no-store" } });
  const etag = await etagOf(r);
  h.ETag = etag;
  // fresh: a minute (the snapshot refreshes about once a minute); stale: short, so recovery shows quickly
  h["Cache-Control"] = r.stale ? `public, max-age=${STALE_MAX_AGE_S}` : `public, max-age=${FRESH_MAX_AGE_S}, stale-while-revalidate=30`;
  const inm = req.headers.get("If-None-Match");
  if (inm && inm.split(/\s*,\s*/).includes(etag)) return new Response(null, { status: 304, headers: h });
  return Response.json(r, { headers: h });
}

// ------------------------------------------------------------------ coverage (REST only: no MCP tool)

export function coverage(l: Loaded, base: string) {
  return {
    states: [...new Set(l.snap.routes.flatMap((r) => r.states))].sort(),
    regions: l.snap.regions
      .filter((r) => r.active !== false)
      .map((r) => {
        const w = worstOf(regionRoutes(r, l.snap));
        return {
          key: r.key,
          name: r.name,
          states: r.states ?? [],
          coverage: r.covered === true ? "covered" : r.covered === "partial" ? "partial" : "coming-soon",
          routes: r.routes ?? [],
          // never a status from stale data: null means unknown
          worst_official: w && !l.stale ? LABEL[w.status] : null,
          page: `${base}/r/${pubKey(r.key)}`,
        };
      }),
    routes: l.snap.routes.map((r) => ({
      key: r.key,
      label: r.label,
      states: r.states,
      official: !!r.official,
      cameras: r.cameras.length,
      superchargers: (r.superchargers ?? []).length,
      checked_at: r.checked_ts ? new Date(r.checked_ts * 1000).toISOString() : null,
    })),
    warming: (l.snap.cold ?? []).map((c) => ({ key: c.key, label: c.label, states: c.states ?? [] })),
    data_sources: l.snap.data_sources,
    attribution: l.snap.attribution,
    generated_at: l.snap.generated_at,
    age_s: Math.max(0, Math.round(Date.now() / 1000 - l.snap.generated_ts)),
    stale: l.stale,
    source: l.source,
    ...(l.stale ? { warning: STALE_NOTE } : {}),
  };
}

// ------------------------------------------------------------------ router

function caller(req: Request, env: Env): Caller {
  let memo: Caller | undefined;
  const make = (): Caller => (memo ??= { anon: anonId(req, env), limitKey: feedbackKey(env, req) });
  return {
    driveOk: () => driveMissAllowed(env, req),
    get anon() {
      return make().anon;
    },
    get limitKey() {
      return make().limitKey;
    },
  };
}

function match(eps: Endpoint[], method: string, p: string): { ep: Endpoint; params: Record<string, string> } | "method" | null {
  let wrongMethod = false;
  for (const ep of eps) {
    const m = p.match(new RegExp(`^${ep.path.replace(/\{[a-z_]+\}/g, "([^/]+)")}/?$`));
    if (!m) continue;
    if (ep.method !== method && !(ep.method === "GET" && method === "HEAD")) {
      wrongMethod = true;
      continue;
    }
    const params: Record<string, string> = {};
    try {
      ep.pathParams.forEach((k, i) => (params[k] = decodeURIComponent(m[i + 1]).slice(0, 200)));
    } catch {
      return null;
    }
    return { ep, params };
  }
  return wrongMethod ? "method" : null;
}

/** Everything the REST index and docs list, in order. */
export function apiIndex(defs: ToolDef[], base: string) {
  return {
    name: "Scout REST API",
    version: "v1",
    openapi: `${base}${API_PREFIX}/openapi.json`,
    docs: `${base}/docs`,
    mcp: `${base}/mcp`,
    endpoints: [
      ...endpoints(defs).map((e) => ({ method: e.method, path: e.path, tool: e.tool as string | null, summary: e.summary })),
      { method: "GET", path: "/api/v1/regions/{key}/live", tool: null, summary: "Road segments, cameras and current weather by region" },
      { method: "GET", path: `${API_PREFIX}/coverage`, tool: null, summary: "Coverage: states, regions, routes, data sources" },
      { method: "GET | POST", path: `${API_PREFIX}/tools/{tool-name}`, tool: "*", summary: "Any public MCP tool by name (underscores become hyphens)" },
    ],
  };
}

/** /api/v1/*: returns null for paths it does not own (openapi.json is served by docs.ts). */
export async function restFetch(req: Request, env: Env, ctx: ExecutionContext, url: URL, tel?: Telemetry): Promise<Response | null> {
  const p = url.pathname;
  if (p !== API_PREFIX && !p.startsWith(`${API_PREFIX}/`)) return null;
  if (p === `${API_PREFIX}/openapi.json`) return null;
  if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
  if (!["GET", "HEAD", "POST"].includes(req.method)) return apiError(405, "method_not_allowed", "Use GET for reads and POST for feedback.", { Allow: "GET, HEAD, POST, OPTIONS" });
  if (await restLimited(env, req)) return apiError(429, "rate_limited", "Scout rate limit reached. Please wait a minute and try again.", { "Retry-After": "60" });

  const t = tel ?? analyticsOf(req, env, ctx, { surface: "rest" });
  const defs = toolDefs(env, ctx, t, caller(req, env));
  const base = publicBase(env);
  try {
    if (p === API_PREFIX || p === `${API_PREFIX}/`) return Response.json(apiIndex(defs, base), { headers: { ...CORS, "Cache-Control": "public, max-age=300" } });
    const live = p.match(/^\/api\/v1\/regions\/([a-z0-9-]{1,64})\/live\/?$/);
    if (live) {
      if (req.method === "POST") return apiError(405, "method_not_allowed", "GET only.");
      if (!areas.regions.some(r => pubKey(r.key) === live[1])) return apiError(404,"not_found","Unknown region.");
      return conditional(req,await liveData(env,ctx,p.replace(/\/$/,"")));
    }
    if (p === `${API_PREFIX}/coverage` || p === `${API_PREFIX}/coverage/`) {
      if (req.method === "POST") return apiError(405, "method_not_allowed", "GET only.", { Allow: "GET, HEAD" });
      const l = await getSnapshot(env, ctx);
      return Response.json(coverage(l, base), {
        headers: { ...CORS, "X-Scout-Stale": String(l.stale), "Cache-Control": l.stale ? `public, max-age=${STALE_MAX_AGE_S}` : "public, max-age=300" },
      });
    }

    let def: ToolDef | undefined;
    let params: Record<string, string> = {};
    const gm = p.match(/^\/api\/v1\/tools\/([a-z0-9-]{1,64})\/?$/);
    if (gm) {
      def = defs.find((d) => toolSlug(d.name) === gm[1]);
      if (!def) return apiError(404, "not_found", `No public tool "${gm[1]}". See ${base}/docs#mcp-tools.`);
      if (def.write !== (req.method === "POST"))
        return apiError(405, "method_not_allowed", def.write ? "This tool writes: use POST with a JSON body." : "This tool is read-only: use GET with query parameters.", {
          Allow: def.write ? "POST" : "GET, HEAD",
        });
    } else {
      const m = match(endpoints(defs), req.method, p);
      if (m === "method") return apiError(405, "method_not_allowed", "Wrong method for this endpoint. Reads are GET; feedback is POST.");
      if (!m) return apiError(404, "not_found", `No endpoint ${p}. See ${base}${API_PREFIX}/openapi.json or ${base}/docs.`);
      def = defs.find((d) => d.name === m.ep.tool)!;
      params = m.params;
    }
    const parsed = await parseArgs(def, req, url, params);
    if (parsed.error) return apiError(400, "invalid_request", parsed.error);
    const res = await def.run(parsed.args!);
    const l = await getSnapshot(env, ctx).catch(() => null);
    const result = toResult(def.name, res, l);
    if (p === "/api/v1/routes" && l && !l.stale) {
      const board = await liveData(env, ctx).catch(() => null);
      if (board?.ok) result.data = await board.json();
    }
    return await jsonResult(req, def, result);
  } finally {
    if (!tel) t.flush();
  }
}

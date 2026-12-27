// Scout public front end on Cloudflare Workers. The DigitalOcean droplet (ORIGIN_URL) is only the back office:
// it is called for /internal/snapshot.json (about once a minute per colo), camera frames on first sight (then cached
// for a year), the /map dashboard JSON (cached 60 s) and the owner-only /admin/* pass-through.
import { CAMS_HTML, camsJson, latest, serveFrame } from "./camroutes";
import { pubKey } from "./cams";
import { canonicalUrl } from "./urls";
import { mapPage, search } from "./map";
import { mcpFetch } from "./mcp";
import { handleOg } from "./og";
import { adminLimited, frameMissAllowed, mcpLimited } from "./limits";
import { demand, FrameBusy, frameHeaders, framePath, getFrame, getSnapshot, originFetch, publicBase } from "./origin";
import { ConfigError } from "./config";
import { analyticsOf, withAnalytics } from "./analytics";
import { signLines } from "./sign";
import { restFetch } from "./rest";
import { siteFetch, withMarkdownLink } from "./site";
import { renderError, renderRegion } from "./templates/region";
import type { Env } from "./types";
import { internalEvents, watchTick } from "./watch-http-internal";

export { RouteHub, WatchIndex } from "./hub";

const PAGE_TTL_S = 180;
const cache = (): Cache => (caches as unknown as { default: Cache }).default;

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Accept, Authorization, Mcp-Session-Id, MCP-Protocol-Version, Last-Event-ID",
  "Access-Control-Expose-Headers": "Mcp-Session-Id, MCP-Protocol-Version",
  "Access-Control-Max-Age": "86400",
};

function html(body: string, ttl = PAGE_TTL_S, status = 200): Response {
  return new Response(body, {
    status,
    headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": `public, max-age=${ttl}, stale-while-revalidate=300`, "X-Content-Type-Options": "nosniff" },
  });
}

/** Serve from the edge cache under a normalized key (path only: query strings never fragment the cache). */
async function edgeCached(req: Request, env: Env, ctx: ExecutionContext, make: () => Promise<Response>): Promise<Response> {
  const url = new URL(req.url);
  const key = `${publicBase(env)}${url.pathname}`;
  const hit = await cache().match(key);
  if (hit) {
    const r = new Response(hit.body, hit);
    r.headers.set("X-Scout-Cache", "HIT");
    return r;
  }
  const res = await make();
  if (res.status === 200) ctx.waitUntil(cache().put(key, res.clone()));
  const out = new Response(res.body, res);
  out.headers.set("X-Scout-Cache", "MISS");
  return out;
}

async function proxyCached(req: Request, env: Env, ctx: ExecutionContext, path: string, ttl: number, type: string): Promise<Response> {
  return edgeCached(req, env, ctx, async () => {
    const r = await originFetch(env, path, { headers: { Accept: type } });
    if (!r.ok) return new Response("temporarily unavailable", { status: 503, headers: { "Retry-After": "30" } });
    return new Response(r.body, { headers: { "Content-Type": r.headers.get("Content-Type") || type, "Cache-Control": `public, max-age=${ttl}` } });
  });
}

async function adminProxy(req: Request, env: Env, url: URL): Promise<Response> {
  const h = new Headers();
  for (const k of ["Authorization", "Content-Type", "Accept", "Mcp-Session-Id", "MCP-Protocol-Version", "Last-Event-ID"]) {
    const v = req.headers.get(k);
    if (v) h.set(k, v);
  }
  const ip = req.headers.get("CF-Connecting-IP");
  if (ip) h.set("X-Forwarded-For", ip);
  h.set("User-Agent", "scout-worker/1");
  // No X-Scout-Origin-Key here: the owner's bearer token is the only credential /admin/* needs, so a leaked or
  // brute-forced admin path never rides on the Worker's origin secret.
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort("origin timeout"), 120_000);
  let r: Response;
  try {
    r = await fetch(`${env.ORIGIN_URL.replace(/\/+$/, "")}${url.pathname}${url.search}`, {
      method: req.method,
      headers: h,
      body: ["GET", "HEAD"].includes(req.method) ? undefined : req.body,
      signal: ctl.signal,
    });
  } finally {
    clearTimeout(t);
  }
  const out = new Response(r.body, r);
  out.headers.set("Cache-Control", "no-store");
  return out;
}

function tooMany(isMcp: boolean): Response {
  const msg = "Scout rate limit reached. Please wait a minute and try again.";
  const body = isMcp ? { jsonrpc: "2.0", id: null, error: { code: -32000, message: msg } } : { error: msg };
  return new Response(JSON.stringify(body), { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "60", ...CORS } });
}

async function handle(req: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(req.url);
    const p = url.pathname;
    if (req.method === "GET" || req.method === "HEAD") {
      const target = canonicalUrl(url);
      if (target) return Response.redirect(target, 301);
    }
    const base = publicBase(env);
    const load = () => getSnapshot(env, ctx);

    try {
      if (p === "/mcp" || p === "/mcp/") {
        if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
        if (await mcpLimited(env, req)) return tooMany(true);
        if (req.method === "POST") {
          // JSON-RPC batches (arrays) would let one rate-limited request carry up to 100 calls: refuse them
          const body = await req.text();
          if (/^\s*\[/.test(body))
            return Response.json({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "Batch requests are not supported; send one JSON-RPC message per request." } }, { status: 400, headers: CORS });
          req = new Request(req, { body });
        }
        const tel = analyticsOf(req, env, ctx, { surface: "mcp" }); // src/analytics.ts: one batch per request, sent after the response
        tel.observeMcp(req); // initialize -> $mcp_initialize
        const r = await mcpFetch(p === "/mcp/" ? new Request(new URL("/mcp", url), req) : req, env, ctx, tel);
        tel.flush();
        const out = new Response(tel.tap(r.body), r); // SSE: tool calls can finish after the headers; flush again at the end
        for (const [k, v] of Object.entries(CORS)) out.headers.set(k, v);
        out.headers.set("Cache-Control", "no-store");
        return out;
      }

      if (p === "/internal/events") return internalEvents(req, env, ctx); // droplet -> Worker: conditions changed, run the watch tick
      if (p === "/admin" || p.startsWith("/admin/")) {
        // every admin request counts (ADMIN_LIMITER, per client network): caps bearer-token guessing at the edge
        if (await adminLimited(env, req)) return tooMany(false);
        return adminProxy(req, env, url);
      }

      // REST API v1 (src/rest.ts), then docs / Markdown / llms.txt / OpenAPI / server card (src/site.ts)
      const api = await restFetch(req, env, ctx, url);
      if (api) return api;
      const site = await siteFetch(req, env, ctx, url);
      if (site) return site;

      if (req.method !== "GET" && req.method !== "HEAD") return new Response("method not allowed", { status: 405 });

      if (p.startsWith("/f/")) {
        try {
          return await serveFrame(req, env, ctx, url, p.slice(3), () => frameMissAllowed(env, req));
        } catch (e) {
          if (!(e instanceof FrameBusy)) throw e;
          return new Response("busy, retry shortly", { status: 429, headers: { "Retry-After": "30", "Cache-Control": "no-store" } });
        }
      }
      const cl = p.match(/^\/cam\/([A-Za-z0-9.~@:+-]{1,120})\/latest(?:\.(jpe?g|webp|avif|png))?$/);
      if (cl) return latest(env, ctx, url, cl[1], (cl[2] || "").toLowerCase());
      if (p === "/cams" || p === "/cams/") return edgeCached(req, env, ctx, async () => html(CAMS_HTML, 300));
      if (p === "/cams.json") return camsJson(req, env, ctx, url);

      if (p === "/og.png" || p === "/og.jpg") return handleOg(env, ctx, "site", load);
      const og = p.match(/^\/og\/([a-z0-9_-]{1,64})\.(?:png|jpe?g)$/);
      if (og) return handleOg(env, ctx, og[1], load);

      const rm = p.match(/^\/r\/([a-z0-9_-]{1,64})\/?$/);
      if (rm)
        return edgeCached(req, env, ctx, async () => {
          const l = await load();
          const reg = l.snap.regions.find((r) => pubKey(r.key) === rm[1]);
          if (reg && (reg.routes ?? []).some((k) => (l.snap.cold ?? []).some((c) => c.key === k))) demand(env, ctx, "region", reg.key);
          if (!reg) return html(renderError(base), 60, 404);
          return html(renderRegion(l.snap, reg, base, l.stale), l.stale ? 60 : PAGE_TTL_S);
        });

      if (p === "/map") return mapPage(req);
      if (p === "/api/search") return search(req, url, env, ctx);
      if (p === "/api/coverage") return proxyCached(req, env, ctx, p, 300, "application/json");
      if (["/static/scout.css","/static/relief.js","/static/sierra.webp"].includes(p)) return proxyCached(req,env,ctx,p,3600,"*/*");
      // Self-hosted, version-pinned MapLibre (immutable path; the LICENSE.txt sits beside it).
      if (/^\/static\/vendor\/maplibre-gl-5\.6\.2\/(maplibre-gl\.(js|css)|LICENSE\.txt)$/.test(p)) return proxyCached(req, env, ctx, p, 2592000, "*/*");
      if (/^\/static\/(demo|logos|brand)\/[a-zA-Z0-9.-]+$/.test(p))
        return proxyCached(req, env, ctx, p, 3600, "*/*");
      if (p === "/api/sign")
        return edgeCached(req, env, ctx, async () => {
          const l = await load();
          const lines = signLines(l.snap);
          // [] would read as "no chain controls" on the page: with no official data at all, say unavailable instead
          if (!lines.length) return Response.json({ error: "no official pass data right now" }, { status: 503, headers: { "Cache-Control": "no-store", "Retry-After": "60" } });
          return Response.json(lines, { headers: { "Cache-Control": "public, max-age=60", "Access-Control-Allow-Origin": "*" } });
        });
      if (p === "/api/state") return proxyCached(req, env, ctx, "/api/state", 60, "application/json");
      if (p === "/api/chain-controls") return proxyCached(req, env, ctx, "/api/chain-controls", 60, "application/json");

      if (p === "/health") {
        try {
          const l = await load();
          const age = Math.round(Date.now() / 1000 - l.snap.generated_ts);
          return Response.json({ ok: !l.stale, snapshot_age_s: age, source: l.source }, { headers: { "Cache-Control": "no-store" } });
        } catch (e) {
          const id = crypto.randomUUID().slice(0, 8);
          console.error("health", id, (e as Error).stack || e);
          const config = e instanceof ConfigError; // e.g. TELEMETRY_SALT missing: name it, it is not a secret
          return Response.json({ ok: false, error: config ? (e as Error).message : "snapshot unavailable", request_id: id }, { status: 503, headers: { "Cache-Control": "no-store" } });
        }
      }
      if (p === "/favicon.ico") return new Response(null, { status: 204, headers: { "Cache-Control": "public, max-age=86400" } });
      return html(renderError(base), 60, 404);
    } catch (e) {
      console.error("scout", p, (e as Error).stack || e);
      if (p.startsWith("/mcp")) return Response.json({ jsonrpc: "2.0", id: null, error: { code: -32603, message: "Scout is temporarily unavailable." } }, { status: 503 });
      return html(renderError(base, true), 30, 503);
    }
}

// withAnalytics (src/analytics.ts): counts page views / REST / frames / 429s after the response and serves POST /t
export default withAnalytics({
  async fetch(req: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    // HTML pages advertise their Markdown twin (Link rel=alternate) without touching the page markup
    return withMarkdownLink(req, await handle(req, env, ctx), env);
  },
  // route watches: diff active watches and deliver MCP Events webhooks (src/watch-cron.ts)
  async scheduled(_c: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil(watchTick(env, ctx).catch((e: Error) => console.warn("watch tick", e.message)));
  },
} satisfies ExportedHandler<Env>);

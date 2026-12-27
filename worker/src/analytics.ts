// Product analytics (PostHog), server-side only. The ONE place the Worker builds analytics events: other modules
// call analyticsOf(req, env, ctx).capture(...) / .tool(...). Same schema as service/analytics.py (docs/ANALYTICS.md).
//
// Privacy (owner rule, enforced here, not by callers):
// - anonymous only: distinct_id = sha256(salt|ip|ua|UTC date)[:16], so it rotates daily; raw IP / UA never leave
// - every event has a property allowlist (SCHEMA); other keys are dropped. String values must be short tokens
//   (/^[a-z0-9_.:/-]{1,64}$/i, i.e. keys, enums, path templates, domains): free text never passes. No coordinates.
// - no cookies, no client-side PostHog script: pages are counted here; the landing page beacons a few clicks to /t.
//
// Cost (PostHog free tier: 1M events/month): events are sampled per type (RATES; ANALYTICS_SAMPLE overrides) and
// carry `weight` = 1/rate, so sum(weight) estimates the true count. Failed tool calls are always kept. Each isolate
// also stops after ANALYTICS_MAX_PER_MIN events a minute, so a traffic spike cannot blow the budget.
//
// Degrades to a no-op without POSTHOG_KEY. Never throws, never delays a response: one /batch/ POST per request,
// after the response, through ctx.waitUntil.
import { resolvePass } from "./passes";
import { salt } from "./config";
import { resolveRegion, resolveRoute } from "./status";
import type { Env, Snapshot } from "./types";

export type EventName =
  | "mcp_tool_call"
  | "mcp_session_start"
  | "rest_request"
  | "page_view"
  | "frame_served"
  | "feedback_submitted"
  | "rate_limited"
  | "ui_click"
  | "route_watch";

export type Props = Record<string, unknown>;

/** Allowed properties per event. Shared properties (COMMON) are allowed on every event. */
export const COMMON = ["surface", "client_family", "country", "colo", "session", "weight"] as const;
export const SCHEMA: Record<EventName, readonly string[]> = {
  mcp_tool_call: ["tool", "ok", "error_code", "latency_ms", "cache_hit", "snapshot", "stale", "key", "key_kind"],
  mcp_session_start: ["protocol"],
  rest_request: ["endpoint", "method", "status", "latency_ms", "tool", "cache_hit"],
  page_view: ["path", "format", "status", "referrer_domain", "car_mode", "device", "cache_hit"],
  frame_served: ["kind", "status", "cache_hit", "format", "width"],
  feedback_submitted: ["kind", "tool", "via"],
  rate_limited: ["limiter", "endpoint"],
  ui_click: ["action", "value", "path"],
  route_watch: ["action", "watch_kind", "ok"],
};

/** Default sample rates (fraction kept). Volume estimate in docs/ANALYTICS.md. */
export const RATES: Record<EventName, number> = {
  mcp_tool_call: 1, // unsampled so PostHog's MCP Analytics counts are exact (it does not read `weight`)
  mcp_session_start: 1,
  rest_request: 0.25,
  page_view: 0.5,
  frame_served: 0.01,
  feedback_submitted: 1,
  rate_limited: 0.1,
  ui_click: 1,
  route_watch: 1,
};
const BOT_FACTOR = 0.1; // crawler page views are kept at a tenth of the page_view rate
const DEFAULT_MAX_PER_MIN = 600;

const TOKEN = /^[a-z0-9_.:/-]{1,64}$/i;
export type ClientFamily = "grok" | "chatgpt" | "claude" | "other";

export interface Analytics {
  /** Queue one event (sampled, allowlisted). Unknown events / properties are dropped. */
  capture(event: EventName, props?: Props): void;
  /** One MCP/REST tool call. Raw tool arguments are never sent: pass `key` from canonicalKey(), not user text. */
  tool(name: string, props: Props): void;
  /** Legacy alias of capture() for callers of the old telemetry.ts. */
  event(name: string, props: Props): void;
  /** Merge shared properties (e.g. {surface: "rest"}) into every later event of this request. */
  extend(base: Props): void;
  /** Peek at an /mcp POST body (clone) for `initialize` → mcp_session_start; resolved before flush. */
  observeMcp(req: Request): void;
  /** Classify a finished request: page_view / rest_request / frame_served / rate_limited. */
  observe(req: Request, res: Response, latencyMs: number): void;
  /** Send everything queued so far (ctx.waitUntil). Safe to call more than once. */
  flush(): void;
  /** Wrap a streamed (SSE) response body: flushes again when it ends, for tool calls that finish mid-stream. */
  tap(body: ReadableStream | null): ReadableStream | null;
  /** For tests. */
  readonly queued: readonly { event: string; properties: Props }[];
}

// ------------------------------------------------------------------ helpers (exported for tests and other modules)

export async function sha256hex(s: string): Promise<string> {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** Anonymous, daily-rotating id. The raw IP and user agent are only hashed. */
export async function anonId(req: Request, env: Env): Promise<string> {
  const ip = req.headers.get("CF-Connecting-IP") || "0";
  const ua = req.headers.get("User-Agent") || "";
  const day = new Date().toISOString().slice(0, 10);
  return (await sha256hex(`${salt(env)}|${ip}|${ua}|${day}`)).slice(0, 16);
}

/** Old fine-grained UA label (limits.ts uses it for the AI-platform bucket). */
export function clientName(req: Request): string {
  const ua = (req.headers.get("User-Agent") || "").toLowerCase();
  for (const k of ["grok", "openai", "chatgpt", "claude", "anthropic", "cursor", "python", "node", "curl"]) if (ua.includes(k)) return k;
  return "other";
}

/** grok / chatgpt / claude / other, from the User-Agent, an MCP clientInfo.name, or CLIENT_ASNS ("grok=1234,chatgpt=5678"). Label only. */
export function clientFamily(req: Request | null, env?: Env, clientInfoName?: string): ClientFamily {
  const s = `${req?.headers.get("User-Agent") || ""} ${clientInfoName || ""}`.toLowerCase();
  if (/grok|xai\b|x\.ai/.test(s)) return "grok";
  if (/openai|chatgpt/.test(s)) return "chatgpt";
  if (/claude|anthropic/.test(s)) return "claude";
  const asn = (req as { cf?: { asn?: number } } | null)?.cf?.asn;
  const map = (env as { CLIENT_ASNS?: string } | undefined)?.CLIENT_ASNS;
  if (asn && map)
    for (const part of map.split(",")) {
      const [fam, n] = part.split("=").map((x) => x.trim());
      if (n === String(asn) && (fam === "grok" || fam === "chatgpt" || fam === "claude")) return fam;
    }
  return "other";
}

export function deviceClass(ua: string): "car" | "bot" | "mobile" | "tablet" | "desktop" {
  if (/tesla|qtcarbrowser/i.test(ua)) return "car";
  if (!ua || /bot|crawl|spider|slurp|preview|facebookexternalhit|curl|wget|python|httpx|node-fetch|go-http|headless/i.test(ua)) return "bot";
  if (/ipad|tablet/i.test(ua)) return "tablet";
  if (/mobi|iphone|android/i.test(ua)) return "mobile";
  return "desktop";
}

/** Referrer host only ("x.com"), "internal" for our own pages, "direct" when absent. Never the path or query. */
export function referrerDomain(ref: string | null, ownHost: string): string {
  if (!ref) return "direct";
  try {
    const h = new URL(ref).hostname.toLowerCase().replace(/^www\./, "");
    if (!h) return "direct";
    if (h === ownHost.toLowerCase().replace(/^www\./, "")) return "internal";
    return TOKEN.test(h) ? h : "other";
  } catch {
    return "other";
  }
}

const KIND_WORDS = new Set(["trip", "pass", "region", "route", "cursor", "history", "camera", "list"]);
/** Map a tool's route/pass/region argument to its configured key (or a kind word); anything else is "other".
 * This is what keeps free text (places, typos, sentences) out of analytics. */
export function canonicalKey(raw: string | undefined | null, snap: Snapshot | null | undefined): { key?: string; key_kind?: string } {
  if (!raw) return {};
  const q = String(raw).trim().toLowerCase();
  if (KIND_WORDS.has(q)) return { key_kind: q };
  if (!snap) return { key: "other" };
  try {
    const p = resolvePass(q, snap);
    if (p) return { key: p.key, key_kind: "pass" };
    const r = resolveRoute(q, snap);
    if (r) return { key: r.key, key_kind: "route" };
    const cold = (snap.cold ?? []).find((c) => c.key.toLowerCase() === q);
    if (cold) return { key: cold.key, key_kind: "route" };
    const g = resolveRegion(q, snap);
    if (g) return { key: g.key, key_kind: "region" };
  } catch {
    /* fall through */
  }
  return { key: "other" };
}

/** Path → analytics template, or null for paths we do not count (internal, admin, assets, probes). */
export function classifyPath(path: string): { event: "page_view" | "rest_request" | "frame_served"; template: string; format?: string; tool?: string } | null {
  let p = path.replace(/\/+$/, "") || "/";
  let format: string | undefined;
  if (p.endsWith(".md") && !p.startsWith("/api/")) {
    format = "md";
    p = p.slice(0, -3) || "/";
    if (p === "/index") p = "/";
  }
  if (p.startsWith("/f/")) return { event: "frame_served", template: "/f/:frame" };
  if (/^\/cam\/[^/]+\/latest/.test(p)) return { event: "frame_served", template: "/cam/:id/latest" };
  if (p === "/api/v1/openapi.json") return { event: "rest_request", template: p };
  const tm = p.match(/^\/api\/v1\/tools\/([a-z0-9-]{1,64})$/);
  if (tm) return { event: "rest_request", template: "/api/v1/tools/:tool", tool: tm[1] };
  if (p.startsWith("/api/v1")) {
    const seg = p.split("/").slice(1); // api, v1, resource, id...
    const t = seg.slice(0, 3).filter((s) => TOKEN.test(s));
    return { event: "rest_request", template: `/${t.join("/")}${seg.length > 3 ? "/:id" : ""}` };
  }
  if (["/api/sign", "/api/state", "/api/search", "/api/chain-controls", "/cams.json", "/api/coverage", "/api/changelog"].includes(p))
    return { event: "rest_request", template: p };
  if (p === "/" || p === "/routes" || p === "/map" || p === "/cams" || p === "/docs" || p === "/llms.txt" || p === "/llms-full.txt") return { event: "page_view", template: p, format };
  if (/^\/r\/[a-z0-9_-]{1,64}$/.test(p)) return { event: "page_view", template: "/r/:region", format };
  if (/^\/docs\/[a-z0-9_-]{1,64}$/.test(p)) return { event: "page_view", template: "/docs/:page", format };
  if (/^\/cam\/[a-z0-9.~@:+-]{1,120}$/i.test(p)) return { event: "page_view", template: "/cam/:id", format };
  return null;
}

/** Which limiter a 429 on this path came from (labels only). */
export function limiterFor(path: string): string {
  if (path.startsWith("/mcp")) return "mcp";
  if (path.startsWith("/api/v1")) return "rest";
  if (path.startsWith("/f/") || path.startsWith("/cam/")) return "frame";
  if (path.startsWith("/cams.json")) return "drive";
  if (path.startsWith("/admin")) return "admin";
  return "other";
}

function parseRates(env: Env): Record<string, number> {
  const out: Record<string, number> = { ...RATES };
  const legacy = Number((env as { TELEMETRY_SAMPLE?: string }).TELEMETRY_SAMPLE);
  if ((env as { TELEMETRY_SAMPLE?: string }).TELEMETRY_SAMPLE && Number.isFinite(legacy)) out.mcp_tool_call = legacy;
  for (const part of ((env as { ANALYTICS_SAMPLE?: string }).ANALYTICS_SAMPLE || "").split(",")) {
    const [k, v] = part.split("=").map((x) => x.trim());
    const n = Number(v);
    if (k && k in RATES && v !== "" && Number.isFinite(n)) out[k] = n;
  }
  for (const k of Object.keys(out)) out[k] = Math.min(1, Math.max(0, out[k]));
  return out;
}

/** Keep only allowlisted keys with safe values. Exported for tests. */
export function sanitize(event: EventName, props: Props): Props {
  const allowed = new Set<string>([...COMMON, ...SCHEMA[event]]);
  const out: Props = {};
  for (const [k, v] of Object.entries(props)) {
    if (!allowed.has(k) || v === undefined || v === null) continue;
    if (typeof v === "boolean") out[k] = v;
    else if (typeof v === "number") {
      if (Number.isFinite(v)) out[k] = Math.round(v * 100) / 100;
    } else if (typeof v === "string") {
      const s = v.trim();
      if (TOKEN.test(s)) out[k] = s;
    }
  }
  return out;
}

// ------------------------------------------------------------------ per-isolate state (cap + test hooks)

let rand: () => number = Math.random;
const win = { minute: 0, n: 0, dropped: 0 };
export const _test = {
  setRandom(f: () => number) {
    rand = f;
  },
  reset() {
    rand = Math.random;
    win.minute = 0;
    win.n = 0;
    win.dropped = 0;
  },
  get window() {
    return { ...win };
  },
};

function underCap(env: Env): boolean {
  const max = Number((env as { ANALYTICS_MAX_PER_MIN?: string }).ANALYTICS_MAX_PER_MIN) || DEFAULT_MAX_PER_MIN;
  const m = Math.floor(Date.now() / 60000);
  if (m !== win.minute) {
    win.minute = m;
    win.n = 0;
  }
  if (win.n >= max) {
    win.dropped++;
    return false;
  }
  win.n++;
  return true;
}

// PostHog MCP Analytics (posthog.com/docs/mcp-analytics) reads $mcp_tool_call / $mcp_initialize with $mcp_* properties.
// Tool calls and session starts go out under those names, carrying both its properties and ours. Never sent:
// $mcp_parameters, $mcp_response, $mcp_intent (arguments / answers) or $mcp_client_user_agent (raw UA).
export const MCP_SERVER_NAME = "scout";
export const MCP_SERVER_VERSION = "1";
const MCP_ERROR_TYPES = new Set(["validation", "permission", "missing_context", "timeout", "rate_limited", "api_4xx", "api_5xx", "cancelled", "input_required", "internal"]);
/** Our error_code -> MCP Analytics' low-cardinality $mcp_error_type. */
export function mcpErrorType(code: unknown): string {
  const c = String(code ?? "");
  if (MCP_ERROR_TYPES.has(c)) return c;
  if (c === "unavailable" || c === "upstream") return "api_5xx";
  if (c === "not_found" || c === "invalid_request") return "validation";
  return "Error";
}

export function toWire(event: EventName, p: Props): { event: string; properties: Props } {
  if (event !== "mcp_tool_call" && event !== "mcp_session_start") return { event, properties: p };
  const base: Props = {
    ...p,
    $mcp_source: "posthog_mcp_analytics",
    $mcp_server_name: MCP_SERVER_NAME,
    $mcp_server_version: MCP_SERVER_VERSION,
    $mcp_client_name: p.client_family ?? "other", // family label only (grok/chatgpt/claude/other)
    $session_id: `ses_${typeof p.session === "string" ? p.session : "none"}`, // replaced at flush when a session is known
  };
  if (event === "mcp_session_start") return { event: "$mcp_initialize", properties: { ...base, $mcp_protocol_version: p.protocol } };
  const err = p.ok === false;
  return {
    event: "$mcp_tool_call",
    properties: {
      ...base,
      $mcp_tool_name: p.tool,
      $mcp_resource_name: p.tool,
      $mcp_is_error: err,
      $mcp_duration_ms: typeof p.latency_ms === "number" ? p.latency_ms : 0,
      ...(err ? { $mcp_error_type: mcpErrorType(p.error_code), $mcp_error_message: String(p.error_code ?? "tool_error") } : {}),
    },
  };
}

const KNOWN = new Set(Object.keys(SCHEMA));
const NOOP_QUEUE: readonly { event: string; properties: Props }[] = [];

// ------------------------------------------------------------------ the collector

export function makeTelemetry(env: Env, ctx: ExecutionContext, distinctId: Promise<string>, base: Props = {}, session?: Promise<string | undefined>): Analytics {
  const on = !!env.POSTHOG_KEY;
  const rates = on ? parseRates(env) : RATES;
  const batch: { event: string; properties: Props; timestamp: string }[] = [];
  const pending: Promise<unknown>[] = [];
  const legacyBase: Props = { ...base };
  if (legacyBase.client === "rest") legacyBase.surface = "rest"; // old rest.ts call
  delete legacyBase.client;

  const capture = (event: EventName, props: Props = {}, force = false) => {
    if (!on) return;
    try {
      if (!KNOWN.has(event)) return;
      let rate = rates[event] ?? 1;
      if (event === "page_view" && props.device === "bot") rate *= BOT_FACTOR;
      if (force) rate = 1;
      if (rate <= 0 || rand() >= rate) return;
      if (!underCap(env)) return;
      const properties = sanitize(event, { surface: "web", ...legacyBase, ...props, weight: Math.round((1 / rate) * 100) / 100 });
      const wire = toWire(event, properties);
      const started = event === "mcp_tool_call" && typeof properties.latency_ms === "number" ? Date.now() - properties.latency_ms : Date.now();
      batch.push({ event: wire.event, properties: { ...wire.properties, $process_person_profile: false }, timestamp: new Date(started).toISOString() });
    } catch {
      /* analytics never throws */
    }
  };

  const api: Analytics = {
    capture: (e, p) => capture(e, p),
    tool(name, props) {
      const ok = props.ok !== false;
      const src = typeof props.snapshot === "string" ? props.snapshot : undefined;
      // `scope` (raw argument text from the old telemetry API) is deliberately ignored: only canonical keys go out
      capture(
        "mcp_tool_call",
        {
          tool: name,
          ok,
          error_code: ok ? undefined : (props.error_code ?? "tool_error"),
          latency_ms: props.latency_ms ?? props.ms,
          snapshot: src,
          cache_hit: props.cache_hit ?? (src ? src !== "origin" : undefined),
          stale: props.stale,
          key: props.key,
          key_kind: props.key_kind,
        },
        !ok, // failures are rare and the thing we most need to see: never sampled away
      );
    },
    event: (name, props) => capture(name as EventName, props),
    extend(more) {
      Object.assign(legacyBase, more);
    },
    observeMcp(req) {
      if (!on || req.method !== "POST") return;
      const len = Number(req.headers.get("Content-Length") || "0");
      if (len > 65536) return;
      pending.push(
        req
          .clone()
          .text()
          .then((t) => {
            const j = JSON.parse(t) as unknown;
            for (const m of Array.isArray(j) ? j : [j]) {
              const msg = m as { method?: string; params?: { protocolVersion?: string; clientInfo?: { name?: string } } };
              if (msg?.method !== "initialize") continue;
              const fam = clientFamily(req, env, msg.params?.clientInfo?.name);
              const proto = msg.params?.protocolVersion;
              capture("mcp_session_start", { client_family: fam, protocol: typeof proto === "string" ? proto : undefined });
              if (fam !== "other") legacyBase.client_family = fam;
            }
          })
          .catch(() => undefined),
      );
    },
    observe(req, res, latencyMs) {
      if (!on) return;
      try {
        const url = new URL(req.url);
        const p = url.pathname;
        if (res.status === 429) {
          capture("rate_limited", { limiter: limiterFor(p), endpoint: classifyPath(p)?.template ?? (p.startsWith("/mcp") ? "/mcp" : "other") });
          return;
        }
        if (p.startsWith("/mcp")) return; // tool calls are counted per call
        const c = classifyPath(p);
        if (!c) return;
        const cacheHdr = res.headers.get("X-Scout-Cache") || res.headers.get("CF-Cache-Status") || "";
        const cache_hit = cacheHdr ? /hit/i.test(cacheHdr) : undefined;
        if (c.event === "page_view") {
          if (!(res.status < 300 || res.status === 304 || res.status === 404) || req.method === "HEAD") return; // redirects: the target is counted
          const ua = req.headers.get("User-Agent") || "";
          const device = deviceClass(ua);
          capture("page_view", {
            path: c.template,
            format: c.format ?? ((req.headers.get("Accept") || "").includes("text/markdown") ? "md" : "html"),
            status: res.status,
            referrer_domain: referrerDomain(req.headers.get("Referer"), url.hostname),
            car_mode: device === "car" || url.searchParams.get("car") === "1",
            device,
            cache_hit,
          });
        } else if (c.event === "rest_request") {
          capture("rest_request", { endpoint: c.template, method: req.method, status: res.status, latency_ms: latencyMs, tool: c.tool, cache_hit });
        } else {
          const ext = (p.match(/\.(jpe?g|webp|avif|png)$/i)?.[1] || (res.headers.get("Content-Type") || "").split("/")[1] || "").toLowerCase().replace("jpeg", "jpg");
          const w = Number(url.searchParams.get("w") || url.searchParams.get("width") || "");
          capture("frame_served", { kind: c.template === "/f/:frame" ? "frame" : "latest", status: res.status, cache_hit, format: ext || undefined, width: Number.isFinite(w) && w > 0 ? Math.min(4096, Math.round(w)) : undefined });
        }
      } catch {
        /* never throws */
      }
    },
    flush() {
      if (!on || (!batch.length && !pending.length)) return;
      const host = (env.POSTHOG_HOST || "https://us.i.posthog.com").replace(/\/+$/, "");
      const waits = pending.splice(0);
      const send = Promise.allSettled(waits)
        .then(() => Promise.all([distinctId, session?.catch(() => undefined)]))
        .then(([id, sess]) => {
          const out = batch.splice(0);
          if (!out.length) return;
          for (const e of out) {
            if (sess) e.properties.session ??= sess;
            // MCP Analytics needs a non-empty $session_id: the MCP session hash, else the (daily) anonymous id
            if (e.properties.$session_id === "ses_none") e.properties.$session_id = `ses_${sess ?? id}`;
          }
          return fetch(`${host}/batch/`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ api_key: env.POSTHOG_KEY, batch: out.map((e) => ({ ...e, distinct_id: id, properties: { ...e.properties, distinct_id: id } })) }),
          }).then((r) => r.body?.cancel());
        })
        .catch(() => undefined);
      try {
        ctx.waitUntil(send);
      } catch {
        /* no ctx (tests / scripts) */
      }
    },
    tap(body) {
      if (!on || !body) return body;
      return body.pipeThrough(new TransformStream({ flush: () => api.flush() }));
    },
    get queued() {
      return on ? batch : NOOP_QUEUE;
    },
  };
  return api;
}

/** @deprecated name kept for older imports */
export type Telemetry = Analytics;

const perRequest = new WeakMap<Request, Analytics>();

/** The request's collector (one batch, one POST per request). Created by withAnalytics, or on first use; `base`
 * (e.g. {surface: "rest"}) is merged into later events. */
export function analyticsOf(req: Request, env: Env, ctx: ExecutionContext, base: Props = {}): Analytics {
  let a = perRequest.get(req);
  if (a) {
    if (Object.keys(base).length) a.extend(base);
    return a;
  }
  const cf = (req as { cf?: { country?: string; colo?: string } }).cf;
  const sid = req.headers.get("Mcp-Session-Id");
  // a salted hash of the MCP session id groups one assistant conversation's calls, nothing more
  const session = sid && env.POSTHOG_KEY && env.TELEMETRY_SALT ? sha256hex(`${salt(env)}|sid|${sid}`).then((h) => h.slice(0, 12)) : undefined;
  const id = anonId(req, env);
  id.catch(() => undefined); // no salt: nothing is sent (flush swallows it), and never an unhandled rejection
  a = makeTelemetry(env, ctx, id, { client_family: clientFamily(req, env), country: cf?.country, colo: cf?.colo, ...base }, session);
  perRequest.set(req, a);
  return a;
}

// ------------------------------------------------------------------ /t: first-party click beacons from our pages

const UI_ACTIONS: Record<string, Set<string> | null> = {
  copy_mcp_url: null,
  copy_cc_cmd: null,
  open_map: null,
  open_docs: null,
  open_cams: null,
  assistant_tab: new Set(["grok", "grok_bot", "grok_web", "chatgpt", "claude", "claude_code", "mcp_client", "other"]),
};

/** POST /t {a: action, v?: value, p?: path}. Always 204; unknown actions are ignored. */
export async function handleBeacon(req: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
  const done = new Response(null, { status: 204, headers: { "Cache-Control": "no-store" } });
  if (req.method !== "POST" || !env.POSTHOG_KEY) return done;
  try {
    if (Number(req.headers.get("Content-Length") || "0") > 512) return done;
    const t = await req.text();
    if (t.length > 512) return done;
    const j = JSON.parse(t) as { a?: unknown; v?: unknown; p?: unknown };
    const action = typeof j.a === "string" ? j.a : "";
    if (!(action in UI_ACTIONS)) return done;
    const vals = UI_ACTIONS[action];
    const value = vals && typeof j.v === "string" && vals.has(j.v) ? j.v : undefined;
    const page = typeof j.p === "string" ? classifyPath(j.p.slice(0, 200)) : null;
    const a = analyticsOf(req, env, ctx);
    a.capture("ui_click", { action, value, path: page?.event === "page_view" ? page.template : undefined });
    a.flush();
  } catch {
    /* ignore */
  }
  return done;
}

/** Wrap the Worker: counts every request after the response (page views, REST, frames, 429s) and serves /t. */
export function withAnalytics<H extends ExportedHandler<Env>>(handler: H): H {
  const inner = handler.fetch!;
  return {
    ...handler,
    async fetch(req: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
      if (new URL(req.url).pathname === "/t") return handleBeacon(req, env, ctx);
      const t0 = Date.now();
      const a = env.POSTHOG_KEY ? analyticsOf(req, env, ctx) : null;
      const res = await (inner as (r: Request, e: Env, c: ExecutionContext) => Promise<Response>)(req, env, ctx);
      if (a) {
        a.observe(req, res, Date.now() - t0);
        a.flush();
      }
      return res;
    },
  } as H;
}

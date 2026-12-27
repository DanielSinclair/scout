// Rate-limit keys and tiers (Workers Rate Limiting bindings: free, per colo, approximate).
//
// Who calls /mcp: mostly AI platforms (Grok, ChatGPT, Claude), from THEIR servers, not from the user's car or phone.
// Thousands of drivers asking Grok in a Tesla therefore arrive from a handful of xAI egress IPs. A plain per-IP limit
// of 60/min would throttle every Grok user together, so platform traffic gets its own, much larger bucket
// (MCP_SHARED_LIMITER), still keyed per egress address. The platform check uses ONLY the ASNs listed in
// SHARED_ASNS (request.cf.asn): a User-Agent is trivially spoofable, so it only labels telemetry. IPv6 clients are keyed by
// their /64, since anyone can rotate addresses inside it.
import { salt } from "./config";
import { sha256hex } from "./telemetry";
import type { Env, RateLimit } from "./types";


/** Rate-limit identity of the client address: IPv4 as is, IPv6 reduced to its /64. */
export function clientNet(req: Request): string {
  const ip = (req.headers.get("CF-Connecting-IP") || "unknown").trim().toLowerCase();
  if (!ip.includes(":")) return ip;
  const v4 = ip.match(/^::ffff:(\d+\.\d+\.\d+\.\d+)$/); // IPv4-mapped
  if (v4) return v4[1];
  const [head, tail] = ip.split("::");
  const h = head ? head.split(":") : [];
  const t = tail ? tail.split(":") : [];
  const full = tail === undefined ? h : [...h, ...Array(Math.max(0, 8 - h.length - t.length)).fill("0"), ...t];
  return `${full
    .slice(0, 4)
    .map((x) => x.replace(/^0+(?=.)/, "") || "0")
    .join(":")}::/64`;
}

/** True when the caller is an AI platform's shared egress (many end users behind one address). */
export function sharedEgress(req: Request, env: Env): boolean {
  // ASN only: a User-Agent is trivially spoofable, so it may label telemetry but never pick the large bucket
  const asn = (req as { cf?: { asn?: number } }).cf?.asn;
  if (!asn || !env.SHARED_ASNS) return false;
  return env.SHARED_ASNS.split(",").some((s) => s.trim() === String(asn));
}

async function over(limiter: RateLimit | undefined, key: string): Promise<boolean> {
  if (!limiter) return false;
  try {
    return !(await limiter.limit({ key })).success;
  } catch {
    return false; // never fail closed on the limiter itself
  }
}

async function key(env: Env, kind: string, req: Request): Promise<string> {
  return (await sha256hex(`${salt(env)}|${kind}|${clientNet(req)}`)).slice(0, 24);
}

/** /mcp: true when this caller is over its bucket. MCP_RATE_LIMIT="off" disables it (staging load tests only). */
export async function mcpLimited(env: Env, req: Request): Promise<boolean> {
  if (env.MCP_RATE_LIMIT === "off") return false;
  if (sharedEgress(req, env) && env.MCP_SHARED_LIMITER) return over(env.MCP_SHARED_LIMITER, await key(env, "mcp-shared", req));
  return over(env.MCP_LIMITER, await key(env, "mcp", req));
}

/** /f/: may this caller cause an origin fetch? Only cache MISSES are counted, so normal viewing never hits it. */
export async function frameMissAllowed(env: Env, req: Request): Promise<boolean> {
  return !(await over(env.FRAME_LIMITER, await key(env, "frame-miss", req)));
}

/** from/to drive lookups that miss the cache (each costs the droplet a geocode): may this caller start one? */
export async function driveMissAllowed(env: Env, req: Request): Promise<boolean> {
  return !(await over(env.DRIVE_LIMITER, await key(env, sharedEgress(req, env) ? "drive-shared" : "drive", req)));
}

/** /api/v1 (REST): AI-platform egress shares MCP_SHARED_LIMITER (per address); everyone else gets REST_LIMITER
 * (falls back to MCP_LIMITER when the binding is absent), keyed by clientNet. */
export async function restLimited(env: Env, req: Request): Promise<boolean> {
  if (env.MCP_RATE_LIMIT === "off") return false;
  if (sharedEgress(req, env) && env.MCP_SHARED_LIMITER) return over(env.MCP_SHARED_LIMITER, await key(env, "rest-shared", req));
  return over(env.REST_LIMITER ?? env.MCP_LIMITER, await key(env, "rest", req));
}

/** FEEDBACK_LIMITER key: one bucket per client network (IPv6 by /64) across /mcp and /api/v1 feedback. */
export function feedbackKey(env: Env, req: Request): Promise<string> {
  return key(env, "fb", req);
}

/** /admin/*: every request counts against ADMIN_LIMITER (per client network), so bearer guessing is capped at the edge. */
export async function adminLimited(env: Env, req: Request): Promise<boolean> {
  return over(env.ADMIN_LIMITER, await key(env, "admin", req));
}

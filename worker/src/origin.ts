// Everything that talks to the droplet, behind the edge cache. The droplet must never see per-user traffic:
// frames are immutable and cached for a year under a normalized key; the snapshot is fetched at most about once
// a minute per colo, with concurrent misses coalesced inside an isolate.
import { pubPath } from "./cams";
import type { Env, Loaded, Snapshot } from "./types";

export const FRAME_TTL_S = 31536000;
export const SNAPSHOT_TTL_S = 60;
export const STALE_AFTER_S = 300; // data older than this is announced as "data as of HH:MM"
const LAST_GOOD_TTL_S = 7 * 86400;
const ORIGIN_TIMEOUT_MS = 8000;
const MAX_FRAME_BYTES = 3_000_000;

// frame path as written by service/collector.py: YYYYMMDD/<cam_id>_HHMMSS.jpg
const FRAME_RE = /^\d{8}\/[A-Za-z0-9._~@:+-]{1,120}\.(?:jpe?g|png)$/;
const LEGACY_SIG_RE = /^[0-9a-f]{24}\//; // old signed /f/<sig>/<path> URLs from the droplet

/** Normalize a /f/ request path (with or without the legacy signature) to the stored frame path, or null. */
export function framePath(raw: string): string | null {
  let p = raw.replace(/^\/+/, "");
  try {
    p = decodeURIComponent(p);
  } catch {
    return null;
  }
  if (LEGACY_SIG_RE.test(p)) p = p.slice(25);
  return FRAME_RE.test(p) && !p.includes("..") ? p : null;
}

export function publicBase(env: Env): string {
  return (env.PUBLIC_URL || "https://scout.danielsinclair.me").replace(/\/+$/, "");
}

export function frameUrl(env: Env, path: string): string {
  return `${publicBase(env)}/f/${pubPath(path)}`;
}

function originHeaders(env: Env, extra?: HeadersInit): Headers {
  const h = new Headers(extra);
  if (env.ORIGIN_KEY) h.set("X-Scout-Origin-Key", env.ORIGIN_KEY);
  h.set("User-Agent", "scout-worker/1");
  return h;
}

export async function originFetch(env: Env, path: string, init: RequestInit = {}, timeoutMs = ORIGIN_TIMEOUT_MS): Promise<Response> {
  const url = `${env.ORIGIN_URL.replace(/\/+$/, "")}${path}`;
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort("origin timeout"), timeoutMs);
  try {
    return await fetch(url, { ...init, headers: originHeaders(env, init.headers), signal: ctl.signal });
  } finally {
    clearTimeout(t);
  }
}

const cache = (): Cache => (caches as unknown as { default: Cache }).default;

// ------------------------------------------------------------------ frames

export interface FrameBytes {
  body: ArrayBuffer;
  type: string;
  hit: boolean;
}

const inflightFrames = new Map<string, Promise<FrameBytes | null>>();
export const stats = { originFrameFetches: 0, originSnapshotFetches: 0 };
const NEG_TTL_S = 600; // a path the origin 404'd is not asked for again for 10 min (per colo)
const MAX_FRAME_FETCHES = 24; // concurrent origin frame fetches per isolate
let frameFetches = 0;

/** Thrown when a frame needs the origin but this caller (or this isolate) is over its budget. */
export class FrameBusy extends Error {}

const negKey = (env: Env, path: string) => `${publicBase(env)}/__scout/frame-404/${path}`;

/**
 * Frame bytes from the edge cache, else from origin (coalesced), stored immutable for a year. null = not found.
 * Made-up paths must not reach the droplet one by one: origin 404s are cached for NEG_TTL_S, `mayFetch` (the
 * per-client miss limiter for public /f/ requests) is asked before any origin fetch, and each isolate runs at most
 * MAX_FRAME_FETCHES origin fetches at once. Over budget -> FrameBusy.
 */
export function getFrame(env: Env, path: string, ctx?: ExecutionContext, mayFetch?: () => Promise<boolean>, negotiated = false): Promise<FrameBytes | null> {
  const key = frameUrl(env, path); // one normalized key for every user and for MCP inline images
  const running = inflightFrames.get(key);
  if (running) return running;
  const p = (async (): Promise<FrameBytes | null> => {
    const hit = await cache().match(key);
    if (hit) return { body: await hit.arrayBuffer(), type: hit.headers.get("Content-Type") || "image/jpeg", hit: true };
    if (await cache().match(negKey(env, path))) return null;
    if (mayFetch && !(await mayFetch())) throw new FrameBusy("frame miss limit");
    if (frameFetches >= MAX_FRAME_FETCHES) throw new FrameBusy("origin busy");
    frameFetches++;
    let r: Response;
    try {
      stats.originFrameFetches++;
      r = await originFetch(env, `/internal/frame/${path}${negotiated ? "?negotiated=1" : ""}`);
    } finally {
      frameFetches--;
    }
    if (!r.ok) {
      await r.body?.cancel();
      if (r.status === 404) {
        const neg = cache().put(negKey(env, path), new Response(null, { headers: { "Cache-Control": `public, max-age=${NEG_TTL_S}` } }));
        if (ctx) ctx.waitUntil(neg);
        else await neg;
      }
      return null;
    }
    const body = await r.arrayBuffer();
    if (body.byteLength > MAX_FRAME_BYTES) return null;
    const type = r.headers.get("Content-Type")?.startsWith("image/") ? r.headers.get("Content-Type")! : path.endsWith(".png") ? "image/png" : "image/jpeg";
    const stored = new Response(body, { headers: frameHeaders(type) });
    const put = cache().put(key, stored);
    if (ctx) ctx.waitUntil(put);
    else await put;
    return { body, type, hit: false };
  })().finally(() => inflightFrames.delete(key));
  inflightFrames.set(key, p);
  return p;
}

export function frameHeaders(type: string): Headers {
  return new Headers({
    "Content-Type": type,
    "Cache-Control": `public, max-age=${FRAME_TTL_S}, immutable`,
    "Access-Control-Allow-Origin": "*",
    "X-Content-Type-Options": "nosniff",
  });
}

// ------------------------------------------------------------------ snapshot

// due = fetchedAt + SNAPSHOT_TTL_S + jitter: isolates that read the same colo copy must not all fall due (and race
// for the refresh lock) in the same millisecond. The first one due refreshes; the rest find the new copy.
let mem: { snap: Snapshot; fetchedAt: number; checkedAt: number; jitter: number } | null = null;
const JITTER_MS = 10_000;
const jitter = () => Math.random() * JITTER_MS;
const demanded = new Map<string, number>();
let inflightSnap: Promise<Snapshot> | null = null;
const RECHECK_MS = 5000; // a due isolate looks at the colo copy at most this often
const SWR_MS = 600_000; // up to this age, answer from memory while one isolate refreshes in the background
const LOCK_S = 20; // colo-wide "someone is refreshing" marker; also the retry interval while origin is down

// One colo-wide copy, kept 7 days as the last-good fallback; X-Scout-Fetched-At says how fresh it is.
const SNAP_KEY = (env: Env) => `${publicBase(env)}/__scout/snapshot/v2`;
const LOCK_KEY = (env: Env) => `${publicBase(env)}/__scout/snapshot/refreshing`;

/** test hook: a brand-new isolate (memory gone; the colo's edge cache stays) */
export function _dropIsolate(): void {
  mem = null;
  inflightSnap = null;
  inflightFrames.clear();
  demanded.clear();
  frameFetches = 0;
}

/** test hook */
export function _resetMemory(): void {
  _dropIsolate();
  stats.originFrameFetches = 0;
  stats.originSnapshotFetches = 0;
}

async function fromOrigin(env: Env, ctx?: ExecutionContext): Promise<Snapshot> {
  if (inflightSnap) return inflightSnap;
  inflightSnap = (async () => {
    stats.originSnapshotFetches++;
    const r = await originFetch(env, "/internal/snapshot.json", { headers: { Accept: "application/json" } });
    if (!r.ok) {
      await r.body?.cancel();
      throw new Error(`origin snapshot HTTP ${r.status}`);
    }
    const text = await r.text();
    const snap = JSON.parse(text) as Snapshot;
    if (!snap || !Array.isArray(snap.routes) || typeof snap.generated_ts !== "number") throw new Error("origin snapshot malformed");
    const now = Date.now();
    mem = { snap, fetchedAt: now, checkedAt: now, jitter: jitter() };
    const put = cache().put(
      SNAP_KEY(env),
      new Response(text, { headers: { "Content-Type": "application/json", "Cache-Control": `public, max-age=${LAST_GOOD_TTL_S}`, "X-Scout-Fetched-At": String(now) } }),
    );
    if (ctx) ctx.waitUntil(put);
    else await put;
    return snap;
  })().finally(() => {
    inflightSnap = null;
  });
  return inflightSnap;
}

/** Best-effort colo-wide lock through the Cache API (not atomic, but narrows N isolates refreshing to about one). */
async function takeLock(env: Env): Promise<boolean> {
  if (inflightSnap) return false;
  if (await cache().match(LOCK_KEY(env))) return false;
  await cache().put(LOCK_KEY(env), new Response("1", { headers: { "Cache-Control": `public, max-age=${LOCK_S}` } }));
  return true;
}

function isStale(snap: Snapshot): boolean {
  return Date.now() / 1000 - snap.generated_ts > STALE_AFTER_S;
}

/**
 * The current snapshot. Order: isolate memory (< 60 s old) -> the colo's edge copy (< 60 s old) -> origin.
 * Only one isolate per colo refreshes from origin (LOCK_KEY); the others keep answering from their copy. While the
 * copy is < 10 min old the refresh runs in the background (stale-while-revalidate). If origin is down, the last good
 * copy (memory or the 7-day edge entry) is served and flagged stale, and origin is retried about every LOCK_S.
 * The JSON is parsed once per isolate per refresh, never per request.
 */
export async function getSnapshot(env: Env, ctx?: ExecutionContext): Promise<Loaded> {
  const now = Date.now();
  const ttl = SNAPSHOT_TTL_S * 1000;
  if (mem && (now - mem.fetchedAt < ttl + mem.jitter || now - mem.checkedAt < RECHECK_MS)) return { snap: mem.snap, stale: isStale(mem.snap), source: "memory" };
  const hit = await cache().match(SNAP_KEY(env));
  if (hit) {
    const at = Number(hit.headers.get("X-Scout-Fetched-At")) || 0;
    if (!mem || at > mem.fetchedAt) mem = { snap: (await hit.json()) as Snapshot, fetchedAt: at, checkedAt: now, jitter: jitter() };
    else await hit.body?.cancel();
    if (now - at < ttl + mem.jitter) {
      mem.checkedAt = now;
      return { snap: mem.snap, stale: isStale(mem.snap), source: "edge" };
    }
  }
  if (mem) {
    mem.checkedAt = now;
    if (now - mem.fetchedAt < SWR_MS) {
      const bg = takeLock(env)
        .then((mine) => (mine ? fromOrigin(env, ctx).then(() => undefined) : undefined))
        .catch(() => undefined);
      if (ctx) ctx.waitUntil(bg);
      return { snap: mem.snap, stale: isStale(mem.snap), source: "memory" };
    }
    // older than 10 min: origin has been failing. Try it ourselves unless another isolate is already on it.
    if (!(await takeLock(env).catch(() => true))) return { snap: mem.snap, stale: true, source: "last-good" };
    try {
      const snap = await fromOrigin(env, ctx);
      return { snap, stale: isStale(snap), source: "origin" };
    } catch {
      return { snap: mem.snap, stale: true, source: "last-good" };
    }
  }
  const snap = await fromOrigin(env, ctx); // nothing to serve at all (new colo and origin): wait for origin
  return { snap, stale: isStale(snap), source: "origin" };
}

// ------------------------------------------------------------------ demand


/** Ask the droplet to warm a cold route/region/pass (POST /internal/demand). At most once per 5 min per key per isolate. */
export function demand(env: Env, ctx: ExecutionContext | undefined, kind: "route" | "region" | "pass" | "camera", key: string): void {
  const k = `${kind}:${key}`;
  const now = Date.now();
  if ((demanded.get(k) ?? 0) > now - 300_000) return;
  demanded.set(k, now);
  if (demanded.size > 1000) demanded.clear();
  const p = originFetch(env, "/internal/demand", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ kind, key }) }, 5000)
    .then((r) => r.body?.cancel())
    .catch(() => undefined);
  if (ctx) ctx.waitUntil(p);
}

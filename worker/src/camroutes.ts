// HTTP side of the camera pages: /f/<frame> variants (format only; always native resolution), /cam/<id>/latest.<ext>, /cams, /cams.json.
import camsHtml from "../../service/static/cams.html";
import { buildPayload, type CamQuery, type DriveMatch, internalIds, parseFramePath, payloadEtag, pickFormat, pubPath, selectCameras, variantPath } from "./cams";
import { driveMissAllowed } from "./limits";
import { demand, frameHeaders, getFrame, getSnapshot, originFetch, publicBase } from "./origin";
import { goodFrame } from "./status";
import type { Env, Snapshot } from "./types";

const cache = (): Cache => (caches as unknown as { default: Cache }).default;
const LEGACY_SIG = /^[0-9a-f]{24}\//;
const LATEST_TTL_S = 60;

export const CAMS_HTML: string = camsHtml;

/** GET /f/<path>[?w=&format=]: the stored frame, or a re-encoded variant at native resolution made once on the droplet (?w= ignored). */
export async function serveFrame(req: Request, env: Env, ctx: ExecutionContext, url: URL, raw: string, mayFetch?: () => Promise<boolean>): Promise<Response> {
  let p = raw.replace(/^\/+/, "");
  try {
    p = decodeURIComponent(p);
  } catch {
    return new Response("not found", { status: 404 });
  }
  if (LEGACY_SIG.test(p)) p = p.slice(25);
  const ref = parseFramePath(p);
  if (!ref) return new Response("not found", { status: 404 });
  const qf = url.searchParams.get("format");
  const negotiated = !ref.fmt && !qf;
  const fmt = ref.fmt ?? pickFormat(qf, req.headers.get("Accept"));
  const vpath = variantPath(ref.orig, null, fmt); // never resized: ?w= and .wNNN are accepted and ignored
  // negotiated: the origin may answer with the original when the re-encode would be bigger (same cache key, Vary: Accept)
  let f = await getFrame(env, vpath, ctx, mayFetch, negotiated && vpath !== ref.orig);
  if (!f && vpath !== ref.orig) f = await getFrame(env, ref.orig, ctx, mayFetch); // origin without variant support: serve the original
  if (!f) return new Response("not found", { status: 404, headers: { "Cache-Control": "public, max-age=60", "Access-Control-Allow-Origin": "*" } });
  const h = frameHeaders(f.type);
  h.set("X-Scout-Cache", f.hit ? "HIT" : "MISS");
  return new Response(f.body, { headers: h });
}

export function findCamera(snap: Snapshot, pid: string) {
  const want = internalIds(pid);
  for (const r of snap.routes) {
    const cam = r.cameras.find((c) => want.includes(c.id));
    if (cam) return { cam, route: r };
  }
  return null;
}

/** GET /cam/<id>/latest.<jpg|webp|avif|png>: 302 to the newest usable immutable frame (60 s), CORS-open for <img>. */
export async function latest(env: Env, ctx: ExecutionContext, url: URL, pid: string, ext: string): Promise<Response> {
  const cors = { "Access-Control-Allow-Origin": "*", "Cache-Control": `public, max-age=${LATEST_TTL_S}` };
  const l = await getSnapshot(env, ctx);
  const hit = findCamera(l.snap, pid);
  const f = hit ? goodFrame(hit.cam) : null;
  // someone wants this camera: the droplet's camera queue fetches viewed cameras first (rate-limited to 1 per 5 min
  // per isolate; the origin only accepts ids in its catalog)
  demand(env, ctx, "camera", hit?.cam.id ?? internalIds(pid)[internalIds(pid).length - 1]);
  if (!f) return new Response("no recent usable image for this camera", { status: 404, headers: cors });
  const q = new URLSearchParams();
  const fmt = url.searchParams.get("format") || (ext && ext !== "jpg" && ext !== "jpeg" ? ext : "");
  if (fmt) q.set("format", fmt);
  const loc = `${publicBase(env)}/f/${pubPath(f.path)}${q.size ? `?${q}` : ""}`;
  return new Response(null, { status: 302, headers: { ...cors, Location: loc } });
}

export function camQuery(url: URL): CamQuery {
  const g = (k: string) => (url.searchParams.get(k) || "").slice(0, 120) || undefined;
  return { route: g("route"), pass: g("pass"), region: g("region"), ids: url.searchParams.get("ids")?.slice(0, 2000) || undefined, from: url.searchParams.get("from")?.slice(0, PLACE_MAX) || undefined, to: url.searchParams.get("to")?.slice(0, PLACE_MAX) || undefined, dir: g("dir"), max: Number(url.searchParams.get("max")) || undefined };
}

export const PLACE_MAX = 80;
/** One normalized form for the cache key AND the origin request (so one malformed input can't poison other keys). */
export const normPlace = (s: string) =>
  s.toLowerCase().replace(/[^a-z0-9,]+/g, " ").replace(/\s*,\s*/g, ", ").replace(/\s+/g, " ").trim().slice(0, PLACE_MAX);
const DRIVE_BUSY = "Too many new drive lookups from here right now; try again in a minute, or ask by route or pass name.";

/** from/to place names -> configured route + miles, matched (and geocoded if needed) by the droplet. Matches are
 * edge-cached a day, failures 60 s. Cache misses need `mayFetch` (per-client DRIVE_LIMITER): each costs a geocode. */
export async function driveMatch(env: Env, ctx: ExecutionContext, from: string, to: string, mayFetch?: () => Promise<boolean>): Promise<DriveMatch | { error: string }> {
  const f = normPlace(from);
  const t = normPlace(to);
  if (f.length < 2 || t.length < 2) return { error: "Give a start and an end town, e.g. from 'Reno, NV' to 'Truckee, CA'." };
  const key = `${publicBase(env)}/__scout/drive/${encodeURIComponent(f)}/${encodeURIComponent(t)}`;
  const hit = await cache().match(key);
  if (hit) return (await hit.json()) as DriveMatch | { error: string };
  if (mayFetch && !(await mayFetch())) return { error: DRIVE_BUSY };
  try {
    const r = await originFetch(env, `/internal/drive-match?${new URLSearchParams({ from: f, to: t })}`, {}, 15000);
    const j = (await r.json()) as DriveMatch | { error: string };
    if (r.ok || r.status === 404) ctx.waitUntil(cache().put(key, Response.json(j, { headers: { "Cache-Control": `public, max-age=${r.ok ? 86400 : 60}` } })));
    return r.ok || r.status === 404 ? j : { error: "Scout couldn't match that drive right now; try a route or pass name." };
  } catch {
    return { error: "Scout couldn't match that drive right now; try a route or pass name." };
  }
}

export async function camsPayload(env: Env, ctx: ExecutionContext, q: CamQuery, toolMax: number | null = null, mayFetch?: () => Promise<boolean>) {
  const l = await getSnapshot(env, ctx);
  let drive: DriveMatch | null = null;
  let driveError: string | null = null;
  if (q.from && q.to && !q.ids) {
    const m = await driveMatch(env, ctx, q.from, q.to, mayFetch);
    if ("error" in m) driveError = m.error;
    else drive = m;
  }
  const now = Date.now() / 1000;
  const sel = driveError
    ? { kind: "drive" as const, key: "", title: `${q.from} to ${q.to}`, where: "", picks: [], center: null, direction: null, error: driveError }
    : selectCameras(l.snap, q, now, drive);
  if (sel.warming) demand(env, ctx, sel.warming.kind, sel.warming.key);
  const base = publicBase(env);
  return buildPayload(l.snap, sel, q, { base, frame: (orig) => `${base}/f/${pubPath(orig)}` }, now, toolMax);
}

/** GET /cams.json: the drive view's feed. Small, ETag'd: the page polls it with If-None-Match and gets 304s. */
export async function camsJson(req: Request, env: Env, ctx: ExecutionContext, url: URL): Promise<Response> {
  const p = await camsPayload(env, ctx, camQuery(url), null, () => driveMissAllowed(env, req));
  const etag = await payloadEtag(p);
  const h = { ETag: etag, "Cache-Control": "public, max-age=30", "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "ETag" };
  if ((req.headers.get("If-None-Match") || "").split(/\s*,\s*/).includes(etag)) return new Response(null, { status: 304, headers: h });
  return Response.json(p, { headers: h });
}

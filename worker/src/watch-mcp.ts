// Route watches on the public /mcp: resources (scout://route|pass|region|trip/<key>), the pull tools watch_route and
// route_updates, the MCP Events extension (poll + push stream for 2026-07-28 clients; no webhooks), a
// droplet-compatible events/poll for 2025-era clients, and the subscriptions/listen bus.
//
// Who keeps state (CONTRACT.md "Route watches"):
// - the agent: its cursor (a signed, deflated snapshot of what it last saw). route_updates and events/poll diff the
//   current snapshot against it, so pulling needs no server state at all;
// - the Worker request: push streams (subscriptions/listen, events/stream) re-check the colo-cached snapshot every
//   minute inside the open request, then forget everything when the client disconnects;
// - Durable Objects (hub.ts): the active-watch list for the cron, trip descriptors and a short shared change log
//   per watch. No per-user rows.
import { ConfigError } from "./config";
import type { McpServer, ServerEvent, ServerEventBus } from "@modelcontextprotocol/server";
import { ResourceTemplate } from "@modelcontextprotocol/server";
import { EventsError, EventsExtension } from "@modelcontextprotocol/server/ext/events";
import { z } from "zod";
import { INTEREST_TTL_S } from "./hub";
import { demand, getSnapshot, originFetch, publicBase } from "./origin";
import { allPasses } from "./passes";
import { ptTime } from "./status";
import type { Env, Loaded, Snapshot } from "./types";
import {
  coldRoutes,
  currentLine,
  decodeCursor,
  diffStates,
  encodeCursor,
  EVENT_KINDS,
  parseWatch,
  type Place,
  resolveWatch,
  slug,
  stateHash,
  summarize,
  tripId,
  tripSegs,
  type WatchDesc,
  type WatchEvent,
  watchName,
  watchState,
  watchUri,
  type WState,
} from "./watch";

export const EVENTS_EXT = "io.modelcontextprotocol/events";
export const EVENT_NAME = "route.conditions_changed"; // same name and payload as the droplet's feed (Glance)
export const NEXT_POLL_MS = 60_000;
export const PUSH_CHECK_MS = 60_000; // the snapshot itself refreshes about once a minute per colo
export const MAX_LISTEN_URIS = 8;
const HISTORY_S = 3 * 3600;

type Text = { content: { type: "text"; text: string }[]; isError?: boolean };
const text = (t: string): Text => ({ content: [{ type: "text", text: t }] });
const fail = (t: string): Text => ({ content: [{ type: "text", text: t }], isError: true });

/** CURSOR_SECRET signs watch cursors. Required (no public or shared fallback): missing -> the watch tools fail closed. */
export const cursorSecret = (env: Env): string => {
  if (!env.CURSOR_SECRET) throw new ConfigError("CURSOR_SECRET is not set");
  return env.CURSOR_SECRET;
};

export function hub(env: Env, name: string) {
  return env.ROUTE_HUB?.get(env.ROUTE_HUB.idFromName(name));
}
export function watchIndex(env: Env) {
  return env.WATCH_INDEX?.get(env.WATCH_INDEX.idFromName("index"));
}

// ------------------------------------------------------------------ descriptors (trips need the droplet + a hub)

const tripMem = new Map<string, WatchDesc>();
const cache = (): Cache => (caches as unknown as { default: Cache }).default;
const tripKey = (env: Env, id: string) => `${publicBase(env)}/__scout/trip/${id}`;
const tripQueryKey = (env: Env, h: string) => `${publicBase(env)}/__scout/trip-q/${h}`;

function remember(env: Env, ctx: ExecutionContext | undefined, d: WatchDesc): void {
  if (tripMem.size > 500) tripMem.clear();
  tripMem.set(d.key, d);
  const p = cache().put(tripKey(env, d.key), Response.json(d, { headers: { "Cache-Control": "public, max-age=604800" } }));
  if (ctx) ctx.waitUntil(p);
}

/** test hook */
export function _resetWatchMemory(): void {
  tripMem.clear();
}

async function loadTrip(env: Env, id: string): Promise<WatchDesc | null> {
  const m = tripMem.get(id);
  if (m) return m;
  const hit = await cache().match(tripKey(env, id));
  if (hit) {
    const d = (await hit.json()) as WatchDesc;
    tripMem.set(id, d);
    return d;
  }
  const d = (await hub(env, `trip/${id}`)?.desc()) ?? null;
  if (d) tripMem.set(id, d);
  return d;
}

/** Full descriptor for a spec (route/pass/region names, watch URIs, or a cursor's watch name). */
export async function descFor(env: Env, spec: { watch?: string; route?: string; pass_name?: string; region?: string }, snap: Snapshot): Promise<WatchDesc | null> {
  const d = resolveWatch(spec, snap);
  if (d?.kind === "trip") return loadTrip(env, d.key);
  return d;
}

interface ResolveReply {
  origin: Place;
  destination: Place;
  miles?: number;
  points: [number, number][];
  matched_routes?: string[];
}

/**
 * An ad-hoc drive: the droplet geocodes both ends and routes it once (POST /internal/resolve, cached there); the
 * Worker reduces the line to mile windows on the snapshot's routes and caches the descriptor for 7 days.
 */
export async function resolveTrip(env: Env, ctx: ExecutionContext | undefined, origin: string, destination: string, snap: Snapshot): Promise<WatchDesc | string> {
  const q = `${origin.trim().toLowerCase().replace(/\s+/g, " ")}|${destination.trim().toLowerCase().replace(/\s+/g, " ")}`;
  const qh = (await sha(q)).slice(0, 24);
  const hit = await cache().match(tripQueryKey(env, qh));
  if (hit) return (await hit.json()) as WatchDesc;
  let r: Response;
  try {
    r = await originFetch(env, "/internal/resolve", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ origin, destination }) }, 12_000);
  } catch {
    return "Scout couldn't map that drive right now. Try a highway, pass or region name, or ask again in a minute.";
  }
  const j = (await r.json().catch(() => null)) as (ResolveReply & { error?: string }) | null;
  if (!r.ok || !j?.origin || !Array.isArray(j.points)) {
    return j?.error ? `${j.error} Try a town with its state, e.g. "Reno, NV".` : "Scout couldn't map that drive right now. Try a highway, pass or region name.";
  }
  const id = await tripId(j.origin, j.destination);
  const known = new Set([...snap.routes.map((x) => x.key), ...(snap.cold ?? []).map((x) => x.key)]);
  const segs = tripSegs(j.points.slice(0, 2000), snap);
  for (const k of j.matched_routes ?? []) if (known.has(k) && !segs.some((s) => s.route === k)) segs.push({ route: k });
  const d: WatchDesc = {
    kind: "trip",
    key: id,
    label: `${j.origin.label.split(",")[0]} to ${j.destination.label.split(",")[0]}`,
    o: j.origin,
    d: j.destination,
    segs: segs.slice(0, 12),
    match: (j.matched_routes ?? []).filter((k) => known.has(k)).slice(0, 6),
  };
  remember(env, ctx, d);
  const put = cache().put(tripQueryKey(env, qh), Response.json(d, { headers: { "Cache-Control": "public, max-age=604800" } }));
  if (ctx) ctx.waitUntil(put);
  return d;
}

function warm(env: Env, ctx: ExecutionContext | undefined, d: WatchDesc, snap: Snapshot): string[] {
  const cold = coldRoutes(d, snap);
  for (const k of cold.slice(0, 4)) demand(env, ctx, "route", k);
  if (d.kind === "pass" && cold.length) demand(env, ctx, "pass", d.key);
  return cold;
}

/** Keep the hub's descriptor and baseline; fire-and-forget (a missing DO binding only loses shared history). */
function touch(env: Env, ctx: ExecutionContext | undefined, d: WatchDesc, st: WState): Promise<unknown> {
  const p = hub(env, watchName(d))?.touch(watchName(d), d, st, INTEREST_TTL_S).catch((e: Error) => console.warn("hub touch", e.message)) ?? Promise.resolve();
  if (ctx) ctx.waitUntil(p);
  return p;
}

// ------------------------------------------------------------------ tools

export const WATCH_TOOL = {
  name: "watch_route",
  description:
    "Start watching a drive for changes (chain controls, closures, NWS alerts, snow starting, camera surfaces). Give ONE of: route (key or highway, e.g. i80, 'US 50'), pass_name (donner), region (sierra tahoe, NV), or origin + destination (towns or 'lat,lon', any drive). First line is the current status, ready to speak. Returns a watch id and a cursor: later call route_updates(watch, since=cursor) to hear only what changed. Scout keeps no account for you; keep the cursor.",
  schema: z.object({
    route: z.string().describe("route key or highway, e.g. i80 or 'US 50'").default(""),
    pass_name: z.string().describe("pass as spoken, e.g. donner").default(""),
    region: z.string().describe("region or state, e.g. 'sierra tahoe' or NV").default(""),
    origin: z.string().describe("start town or 'lat,lon' for any drive, e.g. 'Reno, NV'").default(""),
    destination: z.string().describe("end town or 'lat,lon', e.g. 'Sacramento, CA'").default(""),
  }),
};

export const UPDATES_TOOL = {
  name: "route_updates",
  description:
    "What changed on a watched drive. watch = the id from watch_route (scout://...), or a route, pass or region name. since = the cursor from the last watch_route/route_updates call: you get only the changes since then, plus a new cursor to use next time. Without since: changes Scout logged in the last 3 hours (if anyone watched it) and the current status. First line is speakable.",
  schema: z.object({
    watch: z.string().describe("watch id from watch_route, or a route/pass/region name").default(""),
    since: z.string().describe("cursor from the previous call; empty for recent history").default(""),
  }),
};

function eventLines(evs: WatchEvent[], n = 12): string[] {
  return evs.slice(0, n).map((e) => `- [${e.kind}${e.severity >= 3 ? ", important" : ""}] ${e.message}`);
}

export async function watchRoute(env: Env, ctx: ExecutionContext, a: z.infer<typeof WATCH_TOOL.schema>, l: Loaded): Promise<Text> {
  let d: WatchDesc | null = null;
  if (a.origin.trim() || a.destination.trim()) {
    if (!a.origin.trim() || !a.destination.trim()) return fail("For a drive, give both origin and destination (towns, e.g. 'Reno, NV' and 'Sacramento, CA').");
    const r = await resolveTrip(env, ctx, a.origin, a.destination, l.snap);
    if (typeof r === "string") return fail(r);
    d = r;
  } else {
    d = resolveWatch({ route: a.route, pass_name: a.pass_name, region: a.region }, l.snap);
    if (!d) {
      const q = a.route || a.pass_name || a.region;
      return fail(q ? `Scout doesn't know "${q}". Try a highway (I-80), a pass (Donner), a region (Sierra Tahoe), or origin and destination towns.` : "Tell me what to watch: a route, a pass, a region, or origin and destination.");
    }
  }
  const st = watchState(d, l.snap);
  const cursor = await encodeCursor(st, cursorSecret(env));
  const cold = warm(env, ctx, d, l.snap);
  touch(env, ctx, d, st);
  const uri = watchUri(d);
  const lines = [currentLine(d, l.snap, l.stale, st)];
  if (cold.length) lines.push(`- ${cold.length === 1 ? "One route on this drive is" : `${cold.length} routes on this drive are`} just starting to collect (${cold.join(", ")}); updates will fill in over the next few minutes.`);
  if (d.kind === "trip" && !(d.segs ?? []).length) lines.push("- Scout doesn't cover any road on this drive yet; offer request_route so the Scout team can add it.");
  lines.push(`- Watching ${d.label}. Watch id: ${uri}`);
  lines.push(`- To hear what changed later, call route_updates with watch="${uri}" and since="${cursor}".`);
  lines.push(`- Clients with MCP subscriptions can subscribe to the resource ${uri} or the MCP Events type ${EVENT_NAME} with {"route": "${uri}"}.`);
  return text(lines.join("\n"));
}

export async function routeUpdates(env: Env, ctx: ExecutionContext, a: z.infer<typeof UPDATES_TOOL.schema>, l: Loaded): Promise<Text> {
  const secret = cursorSecret(env);
  const old = a.since.trim() ? await decodeCursor(a.since, secret) : null;
  const d = await descFor(env, { watch: a.watch.trim() || old?.w || "" }, l.snap);
  if (!d) {
    if (!a.watch.trim() && !old) return fail("Give the watch id from watch_route (or a route, pass or region name) and the cursor from your last call.");
    const p = parseWatch(a.watch);
    return fail(
      p?.kind === "trip"
        ? "Scout no longer has that trip. Call watch_route again with the origin and destination."
        : `Scout doesn't know "${a.watch}". Call watch_route first (a route, pass, region, or origin and destination).`,
    );
  }
  const st = watchState(d, l.snap);
  const next = await encodeCursor(st, secret);
  const now = currentLine(d, l.snap, l.stale, st);
  const tail = (lines: string[]) => [...lines, `- Next time: route_updates(watch="${watchUri(d)}", since="${next}").`].join("\n");
  warm(env, ctx, d, l.snap);

  if (a.since.trim() && (!old || old.w !== watchName(d))) {
    return text(tail([`${now}`, "- That cursor isn't valid for this watch (it may be from another watch, or too old), so this is the current status; use the new cursor from now on."]));
  }
  if (old) {
    const evs = await diffStates(old, st, d, l.snap);
    return text(tail([summarize(d, evs, old.t, now), ...eventLines(evs), ...(evs.length ? [`- Now: ${now}`] : [])]));
  }
  // no cursor: shared history from the hub, if anyone has been watching
  touch(env, ctx, d, st);
  const h = await hub(env, watchName(d))
    ?.history(Date.now() / 1000 - HISTORY_S)
    .catch(() => null);
  const evs = (h?.events ?? []).slice().reverse();
  if (!evs.length) {
    const since = h?.since && h.since > Date.now() / 1000 - HISTORY_S ? ` since Scout started watching it at ${ptTime(h.since)}` : " in the last 3 hours";
    return text(tail([`No changes logged on ${d.label}${since}. ${now}`]));
  }
  const top = evs.slice(0, 3).map((e) => e.message.replace(/\.$/, ""));
  return text(tail([`${d.label}, last 3 hours: ${top.join("; ")}.`, ...eventLines(evs).map((x, i) => `${x} (${ptTime(evs[i].ts)})`), `- Now: ${now}`]));
}

// ------------------------------------------------------------------ resources

function resourceList(snap: Snapshot) {
  const out: { uri: string; name: string; title?: string; mimeType: string }[] = [];
  for (const r of snap.routes) out.push({ uri: `scout://route/${slug(r.key)}`, name: `route-${slug(r.key)}`, title: r.label, mimeType: "text/plain" });
  for (const r of snap.cold ?? []) out.push({ uri: `scout://route/${slug(r.key)}`, name: `route-${slug(r.key)}`, title: r.label, mimeType: "text/plain" });
  for (const p of allPasses(snap).filter((x) => x.routes.length)) out.push({ uri: `scout://pass/${slug(p.key)}`, name: `pass-${slug(p.key)}`, title: p.name, mimeType: "text/plain" });
  for (const r of snap.regions.filter((x) => x.active !== false)) out.push({ uri: `scout://region/${slug(r.key)}`, name: `region-${slug(r.key)}`, title: r.name, mimeType: "text/plain" });
  return out;
}

export async function readWatch(env: Env, uri: string, l: Loaded) {
  const d = await descFor(env, { watch: uri }, l.snap);
  if (!d) return null;
  const st = watchState(d, l.snap);
  const cursor = await encodeCursor(st, cursorSecret(env));
  const json = { watch: watchUri(d), kind: d.kind, label: d.label, as_of: l.snap.generated_at, stale: l.stale, state: st, cursor, segments: d.kind === "trip" ? d.segs : undefined };
  return {
    contents: [
      { uri, mimeType: "text/plain", text: `${currentLine(d, l.snap, l.stale, st)}\nroute_updates(watch="${watchUri(d)}", since="${cursor}") gives only what changed since now.` },
      { uri, mimeType: "application/json", text: JSON.stringify(json) },
    ],
  };
}

export function registerWatchResources(server: McpServer, env: Env, ctx: ExecutionContext): void {
  const load = () => getSnapshot(env, ctx);
  let listed = false; // every template's list callback would repeat the whole list; serve it once
  for (const kind of ["route", "pass", "region", "trip"] as const) {
    server.registerResource(
      `scout-${kind}`,
      new ResourceTemplate(`scout://${kind}/{key}`, {
        list: async () => {
          if (listed || kind !== "route") return { resources: [] };
          listed = true;
          return { resources: resourceList((await load()).snap) };
        },
      }),
      {
        title: `Scout ${kind} conditions`,
        description:
          kind === "trip"
            ? "An ad-hoc drive from watch_route(origin, destination). Subscribe for change notifications."
            : `Live official conditions for a ${kind}. Subscribe for change notifications (resources/updated).`,
        mimeType: "text/plain",
      },
      async (uri) => {
        const r = await readWatch(env, uri.href, await load());
        if (!r) throw new Error(`Scout doesn't know ${uri.href}. resources/list shows what it covers; watch_route maps any drive.`);
        return r;
      },
    );
  }
}

// ------------------------------------------------------------------ subscriptions/listen (2026-07-28)

/**
 * The listen streams' change bus for one request: every PUSH_CHECK_MS it re-reads the colo-cached snapshot and
 * publishes resources/updated for each subscribed watch whose state changed. All state lives in this open request.
 */
export function listenBus(env: Env, ctx: ExecutionContext, uris: string[], intervalMs = PUSH_CHECK_MS): ServerEventBus {
  const listeners = new Set<(e: ServerEvent) => void>();
  const last = new Map<string, string>();
  let timer: ReturnType<typeof setInterval> | undefined;
  const publish = (e: ServerEvent) => {
    for (const f of [...listeners]) {
      try {
        f(e);
      } catch (err) {
        console.warn("listen", (err as Error).message);
      }
    }
  };
  const check = async (seed: boolean) => {
    const l = await getSnapshot(env, ctx).catch(() => null);
    if (!l) return;
    for (const uri of uris) {
      const d = await descFor(env, { watch: uri }, l.snap).catch(() => null);
      if (!d) continue;
      const st = watchState(d, l.snap);
      const h = await stateHash(st);
      const prev = last.get(uri);
      last.set(uri, h);
      if (seed || prev === undefined || prev === h) continue;
      publish({ kind: "resource_updated", uri, params: { _meta: { "scout/summary": currentLine(d, l.snap, l.stale, st) } } });
    }
  };
  return {
    publish,
    subscribe(listener) {
      listeners.add(listener);
      if (!timer) {
        void check(true);
        timer = setInterval(() => void check(false), intervalMs);
      }
      return () => {
        listeners.delete(listener);
        if (!listeners.size && timer) {
          clearInterval(timer);
          timer = undefined;
        }
      };
    },
  };
}

// ------------------------------------------------------------------ MCP Events extension

const PAYLOAD = z.object({
  kind: z.enum(EVENT_KINDS),
  severity: z.number().int().min(0).max(3).describe("0 = improving/info, 1 = minor, 2 = notable, 3 = dangerous (worse chain controls, closure, snow, freezing rain)"),
  message: z.string().describe("one speakable sentence"),
  route: z.string().nullable(),
  cam_id: z.string().nullable(),
  mi: z.number().nullable(),
  old: z.string().nullable(),
  new: z.string().nullable(),
  watch: z.string().describe("scout:// watch URI"),
});
const ARGS = z.object({
  route: z.string().describe("watch id from watch_route (scout://...), or a route key, pass or region name"),
  kinds: z.array(z.enum(EVENT_KINDS)).optional(),
  min_severity: z.number().int().min(0).max(3).default(0),
});

const payload = (e: WatchEvent) => ({ kind: e.kind, severity: e.severity, message: e.message, route: e.route, cam_id: e.cam_id, mi: e.mi, old: e.old, new: e.new, watch: e.watch });
const occurrence = (e: WatchEvent) => ({ eventId: e.eventId, timestamp: new Date(e.ts * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"), data: payload(e) });
const keep = (args: { kinds?: string[]; min_severity?: number }) => (e: WatchEvent) => (!args.kinds?.length || args.kinds.includes(e.kind)) && e.severity >= (args.min_severity ?? 0);

/**
 * events/poll and events/stream: the client's cursor is a Scout state cursor; each check diffs the current snapshot
 * against it. null cursor = "from now" (empty events, current cursor). An unreadable cursor restarts from now with
 * truncated=true.
 */
export async function checkEvents(env: Env, ctx: ExecutionContext | undefined, args: z.infer<typeof ARGS>, cursor: string | null, maxEvents = 100) {
  const l = await getSnapshot(env, ctx);
  const d = await descFor(env, { watch: args.route }, l.snap);
  if (!d) throw new EventsError("notFound", `Scout doesn't know "${args.route}". Call watch_route first, or use a route key from list_routes.`);
  const st = watchState(d, l.snap);
  const next = await encodeCursor(st, cursorSecret(env));
  if (cursor === null) return { events: [], cursor: next, nextPollMs: NEXT_POLL_MS };
  const old = await decodeCursor(cursor, cursorSecret(env));
  if (!old || old.w !== watchName(d)) return { events: [], cursor: next, truncated: true, nextPollMs: NEXT_POLL_MS };
  const evs = (await diffStates(old, st, d, l.snap)).filter(keep(args));
  return { events: evs.slice(0, maxEvents).map(occurrence), cursor: next, hasMore: false, nextPollMs: NEXT_POLL_MS };
}

export interface EventsDeps {
  env: Env;
  ctx?: ExecutionContext;
}

/**
 * The Events extension for one server instance: poll and push (events/stream) only. Webhook delivery is deliberately
 * off: it would make Scout store third-party callback URLs and POST to them, and the owner wants state to live in
 * the user's agent. Webhook-only clients (ChatGPT) use watch_route / route_updates instead.
 */
export function buildEvents({ env, ctx }: EventsDeps) {
  const ext = new EventsExtension({
    heartbeatMs: 30_000,
    checkIntervalMs: PUSH_CHECK_MS,
    defaultNextPollMs: NEXT_POLL_MS,
    pollSubscriptionTtlMs: 10 * 60_000,
    maxSubscriptions: 64, // per request (each request builds its own server)
    onerror: (e) => console.warn("events", e.message),
  });
  ext.registerEvent(EVENT_NAME, {
    description:
      "Road conditions changed on a watched drive (official chain controls, closures, NWS alerts, snow or rain starting/stopping, camera surface guesses, official data going stale). arguments.route: a watch id from watch_route (any drive) or a route/pass/region name. The cursor is opaque; keep it.",
    inputSchema: ARGS,
    payloadSchema: PAYLOAD,
    delivery: { webhook: false },
    check: (c, args, cursor) => checkEvents(env, ctx, args, cursor, c.maxEvents),
  });
  return { ext };
}

// ------------------------------------------------------------------ 2025-era events/* (droplet-compatible poll)

/** events/list + events/poll for 2025-era clients, same shapes as service/mcp_events.py. */
export async function legacyEvents(env: Env, ctx: ExecutionContext, method: string, params: Record<string, unknown> | undefined) {
  if (method === "events/list") {
    return {
      resultType: "complete",
      events: [
        {
          name: EVENT_NAME,
          description: "Road conditions changed on a watched drive (see watch_route). arguments.route is required on Scout's public server.",
          delivery: ["poll"],
          inputSchema: z.toJSONSchema(ARGS),
          payloadSchema: z.toJSONSchema(PAYLOAD),
        },
      ],
    };
  }
  if (method === "events/poll") {
    if (params?.name !== EVENT_NAME) throw new RpcError(-32023, `unknown event ${JSON.stringify(params?.name)}`, { kind: "event" });
    const parsed = ARGS.safeParse(params?.arguments ?? {});
    if (!parsed.success) throw new RpcError(-32602, "arguments.route is required (a watch id from watch_route, or a route key)");
    const maxEvents = Math.max(1, Math.min(Number(params?.maxEvents) || 100, 500));
    try {
      const r = await checkEvents(env, ctx, parsed.data, typeof params?.cursor === "string" ? params.cursor : null, maxEvents);
      return {
        resultType: "complete",
        events: r.events.map((e) => ({ ...e, name: EVENT_NAME, cursor: r.cursor })),
        cursor: r.cursor,
        truncated: !!r.truncated,
        hasMore: false,
        nextPollMs: NEXT_POLL_MS,
      };
    } catch (e) {
      if (e instanceof EventsError) throw new RpcError(-32023, e.message, { kind: "event" });
      throw e;
    }
  }
  throw new RpcError(-32026, `${method} is not supported for this protocol version: use events/poll, or protocol 2026-07-28 for push (events/stream)`, { supported: ["poll"] });
}

export class RpcError extends Error {
  constructor(
    public code: number,
    message: string,
    public data?: Record<string, unknown>,
  ) {
    super(message);
  }
}

async function sha(s: string): Promise<string> {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

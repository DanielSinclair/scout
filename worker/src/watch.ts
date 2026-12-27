// Route watches: the pure, stateless core shared by the watch tools, MCP resources, the Events extension, the
// RouteHub Durable Object and the cron tick.
//
// A watch is any drive Scout can describe: a configured route key, a pass, a region, or an ad-hoc trip (origin ->
// destination, resolved once on the droplet and reduced to mile windows on configured routes). Its identity is a
// deterministic URI (scout://route/i80, scout://pass/donner, scout://region/sierra-tahoe, scout://trip/<hash>), so
// every agent watching the same drive shares one RouteHub.
//
// State model (the agent holds the state, not the server): watchState() reduces the snapshot to the few facts a
// driver cares about along that watch (car-relevant chain controls, active closures, NWS alerts, precipitation now,
// camera surface guesses, whether official data is fresh). The state is packed into a signed, deflated cursor. An
// agent hands the cursor back and diffStates() tells it what changed since, with no per-agent storage anywhere.
import { pubKey } from "./cams";
import { allPasses, resolvePass } from "./passes";
import {
  CAR_RELEVANT,
  CC_LONG,
  goodFrame,
  officialFresh,
  PASS_RADIUS_MI,
  passReport,
  ptTime,
  RANK,
  normStatus,
  resolveCold,
  resolveRegion,
  resolveRoute,
  routeSpeakable,
  warmingText,
} from "./status";
import type { Route, Snapshot } from "./types";

export type WatchKind = "route" | "pass" | "region" | "trip";
export interface Place {
  label: string;
  lat: number;
  lon: number;
}
/** A mile window on one configured route; no from/to = the whole route. */
export interface Seg {
  route: string;
  from?: number;
  to?: number;
}
export interface WatchDesc {
  kind: WatchKind;
  key: string; // route / pass / region key as configured (may contain "_"), or the trip hash
  label: string;
  o?: Place; // trip only
  d?: Place;
  segs?: Seg[]; // trip only: mile windows on configured routes along the drive
  match?: string[]; // trip only: configured routes the droplet matched by name (warmed on demand)
}

/** Compact per-watch state; every field is small and capped so the cursor stays short. */
export interface WState {
  v: 1;
  w: string; // watch name, e.g. "route/i80"
  t: number; // snapshot generated_ts
  cc: Record<string, string>; // "route|mi|dir|location" -> car-relevant checkpoint status
  cl: string[]; // active closures "route|mi|dir|location|F(ull)/L(ane)"
  al: string[]; // NWS alerts "event|ends(ISO to the hour)"
  wx: Record<string, string>; // "route|mi|place" -> precipitation now (snowing / raining / freezing rain)
  cam: Record<string, string>; // camera id -> server surface guess (recent usable frames only)
  of: Record<string, number>; // route -> 1 when official data is fresh, 0 when it is stale or the feed is down
}

export const EVENT_KINDS = ["chain_control", "incident", "advisory", "rain", "camera_surface", "service"] as const;
export type EventKind = (typeof EVENT_KINDS)[number];

/** Same payload shape as the droplet's MCP Events feed (service/mcp_events.py), plus `watch`. */
export interface WatchEvent {
  eventId: string;
  kind: EventKind;
  severity: number; // 0 improving/info, 1 minor, 2 notable, 3 dangerous
  message: string; // one speakable sentence
  route: string | null;
  cam_id: string | null;
  mi: number | null;
  old: string | null;
  new: string | null;
  watch: string; // scout:// URI
  ts: number; // snapshot time of the new state
}

const CAPS = { cc: 40, cl: 20, al: 10, wx: 12, cam: 24 };
export const MAX_SEGS = 12;

// ------------------------------------------------------------------ identity

/** URL-safe slug: configured keys may contain "_" but Scout URIs use hyphens only. */
export const slug = (key: string) => pubKey(key.toLowerCase());
const same = (a: string, b: string) => slug(a).replace(/-/g, "") === slug(b).replace(/-/g, "");

export const watchName = (d: Pick<WatchDesc, "kind" | "key">) => `${d.kind}/${slug(d.key)}`;
export const watchUri = (d: Pick<WatchDesc, "kind" | "key">) => `scout://${watchName(d)}`;

/** "scout://route/i80" | "route/i80" -> {kind, slug}; anything else -> null. */
export function parseWatch(s: string): { kind: WatchKind; slug: string } | null {
  const m = (s || "").trim().toLowerCase().match(/^(?:scout:\/\/)?(route|pass|region|trip)\/([a-z0-9_-]{1,64})\/?$/);
  return m ? { kind: m[1] as WatchKind, slug: m[2] } : null;
}

export interface WatchSpec {
  watch?: string;
  route?: string;
  pass_name?: string;
  region?: string;
}

/**
 * Resolve everything except ad-hoc trips (those need the droplet: see resolveTrip in watch-mcp.ts). A trip URI
 * returns a stub {kind: "trip", key} whose segments the caller loads from the RouteHub.
 */
export function resolveWatch(spec: WatchSpec, snap: Snapshot): WatchDesc | null {
  const w = spec.watch?.trim();
  if (w) {
    const p = parseWatch(w);
    if (p) return byKey(p.kind, p.slug, snap);
    return resolveWatch({ route: w }, snap);
  }
  if (spec.pass_name?.trim()) {
    const p = resolvePass(spec.pass_name, snap);
    return p ? { kind: "pass", key: p.key, label: p.hwy ? `${p.name}, ${p.hwy}` : p.name } : null;
  }
  if (spec.region?.trim()) {
    const r = resolveRegion(spec.region, snap);
    return r ? { kind: "region", key: r.key, label: r.name } : null;
  }
  const q = spec.route?.trim();
  if (!q) return null;
  const direct = parseWatch(q);
  if (direct) return byKey(direct.kind, direct.slug, snap);
  const r = resolveRoute(q, snap);
  if (r) {
    const p = resolvePass(q, snap); // "donner" names a pass: watch the pass, not all of I-80
    const highway = /^\s*(i|us|ca|sr|nv|or|wa|co|ut|wy|hwy|highway|interstate|route)[\s-]*\d/i.test(q);
    if (p && p.routes[0]?.route === r.key && !same(q, r.key) && !highway) return { kind: "pass", key: p.key, label: p.hwy ? `${p.name}, ${p.hwy}` : p.name };
    return { kind: "route", key: r.key, label: r.label };
  }
  const c = resolveCold(q, snap);
  if (c) return { kind: "route", key: c.key, label: c.label };
  const p = resolvePass(q, snap);
  if (p) return { kind: "pass", key: p.key, label: p.hwy ? `${p.name}, ${p.hwy}` : p.name };
  const reg = resolveRegion(q, snap);
  return reg && same(q, reg.key) ? { kind: "region", key: reg.key, label: reg.name } : null;
}

function byKey(kind: WatchKind, s: string, snap: Snapshot): WatchDesc | null {
  if (kind === "trip") return /^[0-9a-f]{12}$/.test(s) ? { kind, key: s, label: "your trip" } : null;
  if (kind === "route") {
    const r = snap.routes.find((x) => same(x.key, s)) ?? snap.cold?.find((x) => same(x.key, s));
    return r ? { kind, key: r.key, label: r.label } : null;
  }
  if (kind === "pass") {
    const p = allPasses(snap).find((x) => same(x.key, s));
    return p ? { kind, key: p.key, label: p.hwy ? `${p.name}, ${p.hwy}` : p.name } : null;
  }
  const r = snap.regions.find((x) => same(x.key, s));
  return r ? { kind, key: r.key, label: r.name } : null;
}

/** Mile windows the watch covers. */
export function segsOf(d: WatchDesc, snap: Snapshot): Seg[] {
  if (d.kind === "route") return [{ route: d.key }];
  if (d.kind === "trip") return (d.segs ?? []).slice(0, MAX_SEGS);
  if (d.kind === "pass") {
    const p = allPasses(snap).find((x) => x.key === d.key);
    const pr = p?.routes.find((x) => snap.routes.some((r) => r.key === x.route)) ?? p?.routes[0];
    return pr ? [{ route: pr.route, from: pr.mi - PASS_RADIUS_MI, to: pr.mi + PASS_RADIUS_MI }] : [];
  }
  const reg = snap.regions.find((r) => r.key === d.key);
  return (reg?.routes ?? []).slice(0, 24).map((route) => ({ route }));
}

/** Configured routes this watch needs that the collector is not refreshing (POST /internal/demand warms them). */
export function coldRoutes(d: WatchDesc, snap: Snapshot): string[] {
  const cold = new Set((snap.cold ?? []).map((c) => c.key));
  const keys = [...segsOf(d, snap).map((s) => s.route), ...(d.match ?? [])];
  return [...new Set(keys.filter((k) => cold.has(k)))];
}

// ------------------------------------------------------------------ state

const DIR1 = (d: string | null | undefined) => {
  const t = (d || "").trim().toLowerCase();
  return t.startsWith("both") ? "B" : t ? t[0].toUpperCase() : "";
};
const DIR_WORD: Record<string, string> = { E: "eastbound", W: "westbound", N: "northbound", S: "southbound", B: "both directions" };
const short = (s: string | null | undefined, n = 28) => (s || "").replace(/[|]/g, "/").replace(/\s+/g, " ").trim().slice(0, n);

function inSeg(seg: Seg, mi: number | null | undefined, toMi?: number | null): boolean {
  if (seg.from == null && seg.to == null) return true;
  if (mi == null) return false;
  const lo = Math.min(mi, toMi ?? mi);
  const hi = Math.max(mi, toMi ?? mi);
  return hi >= (seg.from ?? -1e9) && lo <= (seg.to ?? 1e9);
}

const SURF_OK = new Set(["dry", "wet", "slush", "snow", "snow_covered", "ice", "icy", "partly_covered"]);

export function watchState(d: WatchDesc, snap: Snapshot, nowS = Date.now() / 1000): WState {
  const s: WState = { v: 1, w: watchName(d), t: snap.generated_ts, cc: {}, cl: [], al: [], wx: {}, cam: {}, of: {} };
  const cams: { id: string; mi: number; surf: string }[] = [];
  for (const seg of segsOf(d, snap)) {
    const r = snap.routes.find((x) => x.key === seg.route);
    if (!r) continue;
    if (r.official) s.of[r.key] = officialFresh(r, nowS) && !r.feed_down ? 1 : 0;
    for (const x of r.chain_controls) {
      if (!(CAR_RELEVANT.has(x.status) || x.status === "FEED_DOWN") || !inSeg(seg, x.mi)) continue;
      s.cc[`${r.key}|${x.mi == null ? "" : x.mi.toFixed(1)}|${DIR1(x.dir)}|${short(x.location)}`] = x.status;
    }
    for (const c of r.closures) {
      if (!c.active_now || !inSeg(seg, c.mi, c.to_mi)) continue;
      s.cl.push(`${r.key}|${c.mi == null ? "" : Math.round(c.mi)}|${DIR1(c.dir)}|${short(c.location)}|${c.full ? "F" : "L"}`);
    }
    for (const a of r.alerts) {
      if (seg.from != null && a.from_mi != null && a.to_mi != null && (a.to_mi < seg.from || a.from_mi > (seg.to ?? 1e9))) continue;
      s.al.push(`${short(a.event, 48)}|${(a.ends ?? "").slice(0, 13)}`);
    }
    for (const p of r.weather?.points ?? []) {
      if (!p.now || !inSeg(seg, p.mi)) continue;
      s.wx[`${r.key}|${Math.round(p.mi)}|${short(p.name, 24)}`] = p.now;
    }
    for (const c of r.cameras) {
      const f = goodFrame(c);
      if (!f || nowS - f.ts > 3 * 3600 || !inSeg(seg, c.route_mile)) continue;
      const surf = (f.surface || "").toLowerCase();
      if (SURF_OK.has(surf)) cams.push({ id: c.id, mi: c.route_mile ?? 0, surf });
    }
  }
  s.cl = [...new Set(s.cl)].sort().slice(0, CAPS.cl);
  s.al = [...new Set(s.al)].sort().slice(0, CAPS.al);
  s.cc = capObj(s.cc, CAPS.cc, (k, v) => -(RANK[normStatus(v)] ?? (v === "FEED_DOWN" ? 2 : 0)));
  s.wx = capObj(s.wx, CAPS.wx);
  // cameras: spread evenly along the watch when there are too many
  cams.sort((a, b) => a.mi - b.mi);
  const step = cams.length > CAPS.cam ? cams.length / CAPS.cam : 1;
  for (let i = 0; i < Math.min(cams.length, CAPS.cam); i++) {
    const c = cams[Math.floor(i * step)];
    s.cam[c.id] = c.surf;
  }
  s.cam = capObj(s.cam, CAPS.cam);
  s.of = capObj(s.of, 24);
  return s;
}

function capObj<V>(o: Record<string, V>, n: number, rank?: (k: string, v: V) => number): Record<string, V> {
  let e = Object.entries(o);
  if (rank && e.length > n) e = e.sort((a, b) => rank(a[0], a[1]) - rank(b[0], b[1])).slice(0, n);
  return Object.fromEntries(e.slice(0, n).sort((a, b) => (a[0] < b[0] ? -1 : 1)));
}

/** Stable JSON of the state without its timestamp: equal strings = nothing changed for this watch. */
export function stateKey(s: WState): string {
  return JSON.stringify([s.w, s.cc, s.cl, s.al, s.wx, s.cam, s.of]);
}

export async function stateHash(s: WState): Promise<string> {
  return (await sha256hex(stateKey(s))).slice(0, 16);
}

// ------------------------------------------------------------------ diff

const SURF_WORD: Record<string, string> = { snow: "snow-covered", snow_covered: "snow-covered", partly_covered: "partly snow-covered", ice: "icy", icy: "icy" };
const SURF_BAD = new Set(["snow", "snow_covered", "ice", "icy", "slush", "partly_covered"]);

function where(key: string): { route: string; mi: number | null; text: string } {
  const [route, mi, dir, loc] = key.split("|");
  const m = mi === "" || mi == null ? null : Number(mi);
  const bits = [DIR_WORD[dir] ?? "", m != null ? `mile ${Math.round(m)}` : ""].filter(Boolean).join(", ");
  return { route, mi: m, text: `${loc || route}${bits ? ` (${bits})` : ""}` };
}

function ccRank(s: string | undefined): number {
  if (!s) return 0;
  if (s === "FEED_DOWN") return 2.5;
  return RANK[normStatus(s)] ?? 0;
}

/**
 * What changed from `a` to `b`, most severe first. eventIds are stable for a given (old state, change), so replaying
 * the same cursor gives the same ids, while the same change on another day gets a new id.
 */
export async function diffStates(a: WState, b: WState, d: WatchDesc, snap?: Snapshot): Promise<WatchEvent[]> {
  const uri = watchUri(d);
  const raw: Omit<WatchEvent, "eventId" | "watch" | "ts">[] = [];
  const camName = (id: string) => {
    for (const r of snap?.routes ?? []) {
      const c = r.cameras.find((x) => x.id === id);
      if (c) return { name: c.name, route: r.key, mi: c.route_mile };
    }
    return { name: "a road camera", route: null, mi: null };
  };

  for (const k of new Set([...Object.keys(a.cc), ...Object.keys(b.cc)])) {
    const o = a.cc[k];
    const n = b.cc[k];
    if (o === n) continue;
    const w = where(k);
    const worse = ccRank(n) > ccRank(o);
    const sev = n === "FEED_DOWN" ? 2 : worse ? (ccRank(n) >= 2 ? 3 : 2) : 0;
    const msg = n
      ? n === "FEED_DOWN"
        ? `Chain-control status at ${w.text} is now unknown (official feed down); do not assume clear`
        : `Chain controls at ${w.text}: ${CC_LONG[n] ?? n}${o ? ` (was ${CC_LONG[o] ?? o})` : ""}`
      : `Chain controls lifted at ${w.text} (was ${CC_LONG[o!] ?? o})`;
    raw.push({ kind: "chain_control", severity: sev, message: `${msg}.`, route: w.route, cam_id: null, mi: w.mi, old: o ?? null, new: n ?? null });
  }

  const ca = new Set(a.cl);
  const cb = new Set(b.cl);
  for (const k of cb) {
    if (ca.has(k)) continue;
    const w = where(k);
    const full = k.endsWith("|F");
    raw.push({ kind: "incident", severity: full ? 3 : 2, message: `${full ? "Road closed" : "Lane closure"} at ${w.text}.`, route: w.route, cam_id: null, mi: w.mi, old: null, new: full ? "CLOSED" : "LANE_CLOSED" });
  }
  for (const k of ca) {
    if (cb.has(k)) continue;
    const w = where(k);
    raw.push({ kind: "incident", severity: 0, message: `${k.endsWith("|F") ? "Closure" : "Lane closure"} at ${w.text} has cleared.`, route: w.route, cam_id: null, mi: w.mi, old: k.endsWith("|F") ? "CLOSED" : "LANE_CLOSED", new: null });
  }

  const evName = (k: string) => k.split("|")[0];
  const aa = new Set(a.al.map(evName));
  const ab = new Set(b.al.map(evName));
  for (const e of ab) {
    if (aa.has(e)) continue;
    const sev = /warning|blizzard|ice storm/i.test(e) ? 3 : /watch/i.test(e) ? 2 : 1;
    raw.push({ kind: "advisory", severity: sev, message: `New NWS alert: ${e}.`, route: null, cam_id: null, mi: null, old: null, new: e });
  }
  for (const e of aa) if (!ab.has(e)) raw.push({ kind: "advisory", severity: 0, message: `The ${e} has ended.`, route: null, cam_id: null, mi: null, old: e, new: null });

  for (const k of new Set([...Object.keys(a.wx), ...Object.keys(b.wx)])) {
    const o = a.wx[k];
    const n = b.wx[k];
    if (o === n) continue;
    const [route, mi, place] = k.split("|");
    const at = place || `mile ${mi}`;
    const sev = n === "snowing" || n === "freezing rain" ? 3 : n ? 1 : 0;
    const msg = n ? `${n === "snowing" ? "Snow" : n === "freezing rain" ? "Freezing rain" : "Rain"} ${o ? `(instead of ${o}) ` : ""}now falling at ${at}` : `${o === "snowing" ? "Snow" : "Precipitation"} has stopped at ${at}`;
    raw.push({ kind: "rain", severity: sev, message: `${msg}.`, route, cam_id: null, mi: Number(mi), old: o ?? null, new: n ?? null });
  }

  for (const id of Object.keys(b.cam)) {
    const o = a.cam[id];
    const n = b.cam[id];
    if (!o || o === n) continue; // a camera coming back online is not a road change
    const c = camName(id);
    const sev = SURF_BAD.has(n) ? 2 : n === "wet" ? 1 : 0;
    raw.push({
      kind: "camera_surface",
      severity: sev,
      message: `Camera ${c.name} now looks ${SURF_WORD[n] ?? n} (was ${SURF_WORD[o] ?? o}); a camera guess never overrides official controls.`,
      route: c.route,
      cam_id: id,
      mi: c.mi ?? null,
      old: o,
      new: n,
    });
  }

  for (const r of new Set([...Object.keys(a.of), ...Object.keys(b.of)])) {
    const o = a.of[r];
    const n = b.of[r];
    if (o === n || o == null || n == null) continue;
    raw.push(
      n
        ? { kind: "service", severity: 0, message: `Official chain-control data for ${r} is current again.`, route: r, cam_id: null, mi: null, old: "stale", new: "fresh" }
        : { kind: "service", severity: 2, message: `Official chain-control data for ${r} is not current right now; treat conditions there as unknown, not clear.`, route: r, cam_id: null, mi: null, old: "fresh", new: "stale" },
    );
  }

  raw.sort((x, y) => y.severity - x.severity || EVENT_KINDS.indexOf(x.kind) - EVENT_KINDS.indexOf(y.kind));
  return Promise.all(
    raw.map(async (e) => ({
      ...e,
      watch: uri,
      ts: b.t,
      eventId: `sc-${(await sha256hex(`${uri}|${a.t}|${e.kind}|${e.route}|${e.cam_id}|${e.mi}|${e.old}|${e.new}`)).slice(0, 20)}`,
    })),
  );
}

// ------------------------------------------------------------------ speakable

/** One spoken sentence for the watch right now. */
export function currentLine(d: WatchDesc, snap: Snapshot, stale: boolean, state?: WState): string {
  if (d.kind === "route") {
    const r = snap.routes.find((x) => x.key === d.key);
    return r ? routeSpeakable(r, stale, snap) : warmingText(d.label);
  }
  if (d.kind === "pass") {
    const p = allPasses(snap).find((x) => x.key === d.key);
    return p ? passReport(p, snap, stale).speakable : `${d.label}: Scout has no data for it.`;
  }
  const st = state ?? watchState(d, snap);
  if (d.kind === "region") {
    const routes = segsOf(d, snap)
      .map((s) => snap.routes.find((r) => r.key === s.route))
      .filter((r): r is Route => !!r && r.official && r.worst != null && normStatus(r.worst) !== "none");
    if (routes.length) return `${d.label}: ${routes.slice(0, 3).map((r) => routeSpeakable(r, false, snap).replace(/\.$/, "")).join(". ")}.`;
  }
  const fresh = Object.values(st.of).some((x) => x === 1);
  const closed = st.cl.filter((k) => k.endsWith("|F")).map((k) => where(k).text);
  const cc = Object.entries(st.cc).sort((x, y) => ccRank(y[1]) - ccRank(x[1]));
  const parts: string[] = [];
  if (closed.length) parts.push(`closed at ${closed.slice(0, 2).join(" and ")}`);
  if (cc.length) parts.push(`${cc[0][1] === "FEED_DOWN" ? "chain-control status unknown" : (CC_LONG[cc[0][1]] ?? cc[0][1])} at ${where(cc[0][0]).text}`);
  const wx = Object.entries(st.wx).find(([, v]) => v === "snowing" || v === "freezing rain");
  if (wx) parts.push(`${wx[1]} at ${wx[0].split("|")[2] || `mile ${wx[0].split("|")[1]}`}`);
  if (st.al.length) parts.push(st.al.map((k) => k.split("|")[0])[0]);
  if (!parts.length) {
    const segs = segsOf(d, snap);
    if (!segs.length) return `${d.label}: Scout does not cover any part of this yet. Check the state 511 site and weather.gov.`;
    return fresh
      ? `${d.label}: no closures or chain controls on the official feeds Scout tracks along the way.`
      : `${d.label}: Scout has no current official chain-control data here, so treat conditions as unknown. Check the state 511 site.`;
  }
  return `${d.label}: ${parts.join("; ")}.`;
}

/** Speakable first line for a set of changes since `sinceTs`. */
export function summarize(d: WatchDesc, events: WatchEvent[], sinceTs: number, now: string): string {
  if (!events.length) return `No change on ${d.label} since ${ptTime(sinceTs)}. ${now}`;
  const top = events.slice(0, 3).map((e) => e.message.replace(/\.$/, ""));
  const more = events.length > 3 ? ` (${events.length - 3} more below)` : "";
  return `${d.label} since ${ptTime(sinceTs)}: ${top.join("; ")}.${more}`;
}

// ------------------------------------------------------------------ cursor

const b64u = (bytes: Uint8Array) => {
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
};
const unb64u = (s: string) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));

async function pipe(bytes: Uint8Array, t: CompressionStream | DecompressionStream): Promise<Uint8Array> {
  const out = new Response(new Blob([bytes]).stream().pipeThrough(t));
  return new Uint8Array(await out.arrayBuffer());
}

const keys = new Map<string, Promise<CryptoKey>>();
function hmacKey(secret: string): Promise<CryptoKey> {
  let k = keys.get(secret);
  if (!k) {
    k = crypto.subtle.importKey("raw", new TextEncoder().encode(`scout-cursor|${secret}`), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    keys.set(secret, k);
  }
  return k;
}
async function sign(secret: string, payload: string): Promise<string> {
  const sig = await crypto.subtle.sign("HMAC", await hmacKey(secret), new TextEncoder().encode(payload));
  return b64u(new Uint8Array(sig).subarray(0, 12));
}

/** Opaque cursor: "c1.<deflated state, base64url>.<HMAC tag>". Not a secret, just tamper-evident and compact. */
export async function encodeCursor(s: WState, secret: string): Promise<string> {
  const body = b64u(await pipe(new TextEncoder().encode(JSON.stringify(s)), new CompressionStream("deflate-raw")));
  return `c1.${body}.${await sign(secret, body)}`;
}

export async function decodeCursor(c: string, secret: string): Promise<WState | null> {
  const m = (c || "").trim().match(/^c1\.([A-Za-z0-9_-]{4,8000})\.([A-Za-z0-9_-]{16})$/);
  if (!m || (await sign(secret, m[1])) !== m[2]) return null;
  try {
    const s = JSON.parse(new TextDecoder().decode(await pipe(unb64u(m[1]), new DecompressionStream("deflate-raw")))) as WState;
    return s && s.v === 1 && typeof s.w === "string" && typeof s.t === "number" ? s : null;
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------ trips

/** Miles between two lat/lon points (equirectangular; fine at these distances). */
function mi(aLat: number, aLon: number, bLat: number, bLon: number): number {
  const k = Math.cos(((aLat + bLat) / 2) * (Math.PI / 180));
  const dx = (aLon - bLon) * k * 69.17;
  const dy = (aLat - bLat) * 69.17;
  return Math.sqrt(dx * dx + dy * dy);
}

/** Distance in miles from a point to a polyline [[lat, lon], ...]. */
function toLine(lat: number, lon: number, pts: [number, number][]): number {
  let best = 1e9;
  const k = Math.cos(lat * (Math.PI / 180)) * 69.17;
  for (let i = 0; i < pts.length - 1; i++) {
    const [aLat, aLon] = pts[i];
    const [bLat, bLon] = pts[i + 1];
    const ax = (aLon - lon) * k;
    const ay = (aLat - lat) * 69.17;
    const bx = (bLon - lon) * k;
    const by = (bLat - lat) * 69.17;
    const dx = bx - ax;
    const dy = by - ay;
    const L = dx * dx + dy * dy;
    const t = L ? Math.max(0, Math.min(1, -(ax * dx + ay * dy) / L)) : 0;
    const d = Math.hypot(ax + t * dx, ay + t * dy);
    if (d < best) best = d;
  }
  if (pts.length === 1) best = mi(lat, lon, pts[0][0], pts[0][1]);
  return best;
}

/**
 * Mile windows on the snapshot's routes that a trip polyline follows: anchors with both a position and a route mile
 * (checkpoints, cameras, weather points, passes) within 2 mi of the line. Two anchors (or one pass) make a window.
 */
export function tripSegs(points: [number, number][], snap: Snapshot): Seg[] {
  if (points.length < 2) return [];
  let [s, w, n, e] = [90, 180, -90, -180];
  for (const [lat, lon] of points) [s, w, n, e] = [Math.min(s, lat), Math.min(w, lon), Math.max(n, lat), Math.max(e, lon)];
  const pad = 0.1;
  const near = (lat?: number | null, lon?: number | null) =>
    lat != null && lon != null && lat >= s - pad && lat <= n + pad && lon >= w - pad && lon <= e + pad && toLine(lat, lon, points) <= 2;
  const out: { seg: Seg; n: number }[] = [];
  for (const r of snap.routes) {
    const hits: number[] = [];
    let pass = false;
    for (const x of r.chain_controls) if (x.mi != null && near(x.lat, x.lon)) hits.push(x.mi);
    for (const c of r.cameras) if (c.route_mile != null && near(c.lat, c.lon)) hits.push(c.route_mile);
    for (const p of r.weather?.points ?? []) if (near(p.lat, p.lon)) hits.push(p.mi);
    for (const p of snap.passes ?? [])
      for (const pr of p.routes ?? [])
        if (pr.route === r.key && near(p.lat, p.lon)) {
          hits.push(pr.mi);
          pass = true;
        }
    if (hits.length >= 2 || pass) out.push({ seg: { route: r.key, from: Math.floor(Math.min(...hits) - 3), to: Math.ceil(Math.max(...hits) + 3) }, n: hits.length });
  }
  return out
    .sort((a, b) => b.n - a.n)
    .slice(0, MAX_SEGS)
    .map((x) => x.seg);
}

/** Deterministic trip id: endpoints rounded to ~1 km, so "Reno" and "Reno, NV" share one hub. */
export async function tripId(o: Place, d: Place): Promise<string> {
  return (await sha256hex(`${o.lat.toFixed(2)},${o.lon.toFixed(2)}|${d.lat.toFixed(2)},${d.lon.toFixed(2)}`)).slice(0, 12);
}

async function sha256hex(s: string): Promise<string> {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

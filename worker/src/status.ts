// Pure functions over the snapshot: status ranking, route/region resolution, speakable sentences.
import { norm, resolvePass } from "./passes";
/** Scout has no default route: a call that names no road, pass, region or trip gets this instead of a guess. */
export const ASK_ROUTE =
  "Tell me the road or the trip, e.g. 'Sacramento to Reno', 'Donner Pass', 'Snoqualmie', 'I-70 Eisenhower' or 'Denver to Vail'. " +
  "Give a route key or highway, a pass name, a region or state, or origin + destination towns; list_routes shows every route Scout covers.";

import type { Camera, ChainControl, ColdRoute, Frame, PassInfo, Region, Route, Snapshot, Status, WeatherPoint } from "./types";

export const RANK: Record<Status, number> = { none: 0, "R-1": 1, "R-2": 2, "R-3": 3, HT: 4, CLOSED: 5 };
export const LABEL: Record<Status, string> = {
  none: "No chain controls",
  "R-1": "R-1 chains (snow tires OK)",
  "R-2": "R-2 chains (4WD w/ snow tires OK)",
  "R-3": "R-3 chains on all vehicles",
  HT: "Traffic held",
  CLOSED: "Closed",
};
export const SHORT_CC: Record<string, string> = {
  "R-1": "chains or snow tires required",
  "R-2": "chains required (4WD with snow tires exempt)",
  "R-3": "chains required on all vehicles",
  HT: "traffic held",
  CLOSED: "closed",
};
export const CC_LONG: Record<string, string> = {
  "R-0": "no controls",
  "R-1": "R1 chains or snow tires",
  "R-2": "R2 chains unless 4WD/AWD + snow tires",
  "R-3": "R3 chains on ALL vehicles",
  HT: "TRAFFIC HELD",
  CLOSED: "CLOSED",
  FEED_DOWN: "STATUS UNKNOWN (feed unavailable)",
};
export const CAR_RELEVANT = new Set(["R-1", "R-2", "R-3", "HT", "CLOSED"]);
const CAM_BAD_FLAGS = new Set(["frozen_feed", "stale_timestamp", "fetch_error", "blank", "placeholder"]);
export const PASS_RADIUS_MI = 15;

/** True when a point (or a closed segment mi..to_mi) lies within r route-miles of `mi`. */
export function within(x: { mi?: number | null; to_mi?: number | null }, mi: number, r: number): boolean {
  if (x.mi == null) return false;
  const lo = Math.min(x.mi, x.to_mi ?? x.mi);
  const hi = Math.max(x.mi, x.to_mi ?? x.mi);
  return mi >= lo - r && mi <= hi + r;
}

export function normStatus(s: string | null | undefined): Status {
  const t = (s || "none").trim();
  if (t.toUpperCase().startsWith("CLOSED")) return "CLOSED";
  return (t in RANK ? t : "none") as Status;
}

const ptFmt = new Intl.DateTimeFormat("en-US", { timeZone: "America/Los_Angeles", hour: "numeric", minute: "2-digit" });
const ptDayFmt = new Intl.DateTimeFormat("en-US", { timeZone: "America/Los_Angeles", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

/** "3:12 PM PT" */
export function ptTime(ts: number): string {
  return `${ptFmt.format(new Date(ts * 1000))} PT`;
}
export function ptDay(ts: number): string {
  return `${ptDayFmt.format(new Date(ts * 1000))} PT`;
}

export function ago(ts: number | null | undefined, now = Date.now() / 1000): string {
  if (!ts) return "unknown";
  const m = Math.max(0, Math.round((now - ts) / 60));
  return m < 1 ? "just now" : m < 90 ? `${m} min ago` : `${(m / 60).toFixed(m < 600 ? 1 : 0)} h ago`;
}

function compact(s: string): string {
  return norm(s).replace(/ /g, "");
}

/** Route by key, label or highway-ish words ("i-80", "I 80 donner", "us50"); passes resolve to their best route. */
export function resolveRoute(q: string, snap: Snapshot): Route | null {
  if (!q) return null;
  const routes = snap.routes;
  const cq = compact(q);
  const exact = routes.find((r) => r.key.toLowerCase() === q.toLowerCase() || compact(r.key) === cq);
  if (exact) return exact;
  const byLabel = routes.find((r) => compact(r.label) === cq);
  if (byLabel) return byLabel;
  const p = resolvePass(q, snap);
  if (p && p.routes.length) return routes.find((r) => r.key === p.routes[0].route) ?? null;
  // every query word appears in the label (hyphens ignored): "i-80 wyoming" -> i80wy
  const words = norm(q.replace(/-/g, ""), true).split(" ").filter(Boolean);
  if (words.length) {
    const hits = routes.filter((r) => {
      const lw = norm(`${r.key} ${r.label.replace(/-/g, "")}`).split(" ");
      return words.every((w) => lw.includes(w));
    });
    if (hits.length) return hits.sort((a, b) => (a.kind === "corridor" ? 1 : 0) - (b.kind === "corridor" ? 1 : 0))[0];
  }
  return null;
}

/** A configured-but-cold route matching the query (key, label or all words), or null. */
export function resolveCold(q: string, snap: Snapshot): ColdRoute | null {
  const cold = snap.cold ?? [];
  if (!q || !cold.length) return null;
  const cq = compact(q);
  const hit = cold.find((r) => compact(r.key) === cq || compact(r.label) === cq);
  if (hit) return hit;
  const p = resolvePass(q, snap);
  if (p && p.routes.length) {
    const c = cold.find((r) => r.key === p.routes[0].route);
    if (c) return c;
  }
  const words = norm(q.replace(/-/g, ""), true).split(" ").filter(Boolean);
  return words.length ? (cold.find((r) => words.every((w) => norm(`${r.key} ${r.label.replace(/-/g, "")}`).split(" ").includes(w))) ?? null) : null;
}

export function warmingText(label: string): string {
  return `Scout is just starting to collect conditions for ${label}; ask again in a few minutes. Until then, check the state 511 site and weather.gov.`;
}

export function resolveRegion(q: string, snap: Snapshot): Region | null {
  if (!q) return null;
  const cq = compact(q);
  const regs = snap.regions;
  const direct = regs.find((r) => compact(r.key) === cq || compact(r.name) === cq);
  if (direct) return direct;
  const words = norm(q, true).split(" ").filter((w) => w.length > 2);
  const scored = regs
    .map((r) => {
      const hay = norm(`${r.key.replace(/_/g, " ")} ${r.name} ${r.blurb ?? ""} ${(r.states ?? []).join(" ")}`);
      return { r, n: words.filter((w) => hay.split(" ").includes(w)).length };
    })
    .filter((x) => x.n > 0)
    .sort((a, b) => b.n - a.n);
  if (scored.length) return scored[0].r;
  const st = q.trim().toUpperCase();
  return regs.find((r) => (r.states ?? []).includes(st)) ?? null;
}

export function regionRoutes(region: Region, snap: Snapshot): Route[] {
  const keys = new Set(region.routes ?? []);
  return snap.routes.filter((r) => keys.has(r.key));
}

/** Official data older than this cannot support "no chain controls" (same limit as the server's RW_PASS_STALE_MIN):
 * a route whose collection froze must read as unknown, never as clear. */
export const STALE_OFFICIAL_S = 45 * 60;
export function officialFresh(r: Route, nowS = Date.now() / 1000): boolean {
  return !!r.checked_ts && nowS - r.checked_ts <= STALE_OFFICIAL_S;
}

/** Worst official status across routes with official data; null when none has any (never a false all-clear). */
export function worstOf(routes: Route[]): { status: Status; route: Route } | null {
  let best: { status: Status; route: Route } | null = null;
  for (const r of routes) {
    if (!r.official || r.worst == null) continue;
    const s = normStatus(r.worst);
    if (s === "none" && !officialFresh(r)) continue; // a stale "none" proves nothing
    if (!best || RANK[s] > RANK[best.status]) best = { status: s, route: r };
  }
  return best;
}

export function dirs(xs: { dir?: string | null }[]): string {
  const d = new Set<string>();
  for (const x of xs) {
    const t = (x.dir || "").trim().toLowerCase();
    if (t.startsWith("both")) {
      d.add("both");
      continue;
    }
    for (const full of ["northbound", "southbound", "eastbound", "westbound"]) {
      if (t && (t === full[0] || t === `${full[0]}b` || t.startsWith(full.slice(0, 4)))) d.add(full);
    }
  }
  const has = (a: string, b: string) => d.size === 2 && d.has(a) && d.has(b);
  if (d.has("both") || has("eastbound", "westbound") || has("northbound", "southbound")) return "both directions";
  return [...d].sort().join(" and ");
}

// ---- closures and directions for one highway (mirrors service/server.py _hwy_closures / _closure_phrase) ----
// Regression (Dec 26 2026): Donner read "chains required ... eastbound and northbound and southbound and westbound"
// (SR-89 / SR-267 checkpoints at Truckee leaked into I-80) and closures carried no place or direction.
export const CLOSURE_RADIUS_MI = 50;
const DIR_ORDER = ["eastbound", "westbound", "northbound", "southbound"] as const;

/** "East" / "EB" / "eastbound" -> "eastbound"; "Both" / "East / West" -> "both"; blank or unknown -> null. */
export function dir1(s: string | null | undefined): string | null {
  const t = (s || "").trim().toLowerCase();
  if (!t) return null;
  if (t.startsWith("both") || /(east|west)\w*\s*[/&]\s*(east|west)|(north|south)\w*\s*[/&]\s*(north|south)/.test(t)) return "both";
  for (const full of DIR_ORDER) if (t === full[0] || t === `${full[0]}b` || t.startsWith(full.slice(0, 4))) return full;
  return null;
}

export function hwyNum(s: string | null | undefined): string {
  return /\d+/.exec(s || "")?.[0] ?? "";
}

/** Signed directions of an Interstate / US route by number parity (even = east-west); null for state routes. */
export function hwyAxis(hwy: string | null | undefined): [string, string] | null {
  const n = hwyNum(hwy);
  if (!n || !/^\s*(I|US|Interstate)\b/i.test(hwy || "")) return null;
  return Number(n) % 2 === 0 ? ["eastbound", "westbound"] : ["northbound", "southbound"];
}

/** Record on this highway's mainline by route number; records without a number are kept (never drop a hazard). */
export function onHwy(x: { road?: string | null }, hwy: string | null | undefined): boolean {
  const n = hwyNum(hwy);
  const rn = hwyNum(x.road);
  return !n || !rn || n === rn;
}

/** Speakable directions limited to the highway's axis ("both directions" only when both are present). */
export function axisDirs(xs: { dir?: string | null }[], hwy: string | null | undefined): string {
  const axis = hwyAxis(hwy);
  const d = new Set(xs.map((x) => dir1(x.dir)).filter((x): x is string => !!x));
  const two = (a: string, b: string) => d.size === 2 && d.has(a) && d.has(b);
  if (d.has("both") || (axis && d.has(axis[0]) && d.has(axis[1])) || two("eastbound", "westbound") || two("northbound", "southbound"))
    return "both directions";
  return DIR_ORDER.filter((x) => d.has(x) && (!axis || axis.includes(x))).join(" and ");
}

const cmp = (s: string | null | undefined) => (s || "").toLowerCase().replace(/[^a-z0-9]/g, "");

export interface ClosedItem {
  dir: string | null;
  place: string;
  reason: string;
  mi: number | null;
  source: string;
}

/** Full closures on one highway: Caltrans text-report closures, CLOSED checkpoints (deduped against the text), and
 * full lane-system closures in place. mi = null means the whole route (no radius, no keyword gate). */
export function hwyClosures(route: Route, hwy: string | null | undefined, mi: number | null, radius = CLOSURE_RADIUS_MI, keywords: string[] = []): ClosedItem[] {
  const near = (x: { mi?: number | null }) => mi == null || (x.mi != null && Math.abs(x.mi - mi) <= radius);
  const kw = keywords.map((k) => k.toLowerCase());
  const out: ClosedItem[] = [];
  for (const c of route.closures) {
    if (c.source !== "Caltrans highway report" || !onHwy(c, hwy)) continue;
    if (mi != null && kw.length && !c.mountain && !kw.some((k) => (c.text || "").toLowerCase().includes(k))) continue;
    out.push({ dir: dir1(c.dir), place: c.place || `at ${c.location}`, reason: c.reason || "", mi: c.mi, source: c.source });
  }
  for (const x of route.chain_controls) {
    if (x.status !== "CLOSED" || x.mi == null || !onHwy(x, hwy) || !near(x)) continue;
    const dr = dir1(x.dir);
    const w = cmp(x.location);
    const dup = out.find(
      (o) =>
        o.source === "Caltrans highway report" &&
        (o.dir === dr || o.dir === "both" || o.dir === null) &&
        ((o.mi != null && Math.abs(o.mi - x.mi!) <= 1) || (w.includes("stateline") && cmp(o.place).includes("stateline"))),
    );
    if (dup) {
      if (dup.mi == null) dup.mi = x.mi;
      continue;
    }
    out.push({ dir: dr, place: `at ${x.location.trim()}`, reason: "", mi: x.mi, source: "chain-control checkpoint" });
  }
  for (const c of route.closures) {
    if (c.source === "Caltrans highway report" || !c.full || !c.active_now || !onHwy(c, hwy) || !near(c)) continue;
    out.push({ dir: dir1(c.dir), place: `at ${c.location}`, reason: "", mi: c.mi, source: "Caltrans lane-closure system" });
  }
  return mi == null ? out : out.filter((o) => o.mi == null || Math.abs(o.mi - mi) <= radius);
}

/** "CLOSED in both directions: eastbound at Colfax (42 mi from the summit, spinouts), westbound in Truckee (...)" /
 * "CLOSED eastbound at X (...); no westbound closure reported". Unknown directions are said as unclear, never dropped. */
export function closurePhrase(cl: ClosedItem[], hwy: string | null | undefined, mi: number | null, ref = "the summit"): string {
  if (!cl.length) return "";
  const seen = new Set(cl.map((o) => o.dir));
  const axis =
    hwyAxis(hwy) ??
    ((seen.has("northbound") || seen.has("southbound")) && !seen.has("eastbound") && !seen.has("westbound")
      ? ["northbound", "southbound"]
      : ["eastbound", "westbound"]);
  const where = (o: ClosedItem) => {
    const extra: string[] = [];
    if (o.mi != null && mi != null) {
      const dist = Math.abs(o.mi - mi);
      extra.push(dist < 3 ? `near ${ref}` : `${Math.round(dist)} mi from ${ref}`);
    } else if (o.mi != null) extra.push(`route mile ${Math.round(o.mi)}`);
    if (o.reason) extra.push(o.reason);
    return o.place + (extra.length ? ` (${extra.join(", ")})` : "");
  };
  const by = new Map<string | null, ClosedItem[]>();
  const add = (k: string | null, o: ClosedItem) => by.set(k, [...(by.get(k) ?? []), o]);
  for (const o of cl) {
    if (o.dir === "both") axis.forEach((a) => add(a, o));
    else if (o.dir && axis.includes(o.dir)) add(o.dir, o);
    else add(null, o);
  }
  const places = (xs: ClosedItem[]) => {
    const keys = new Set<string>();
    const out: string[] = [];
    for (const o of xs) {
      if (keys.has(cmp(o.place))) continue;
      keys.add(cmp(o.place));
      out.push(out.length ? o.place : where(o)); // distance and reason for the first place only (keeps it speakable)
    }
    return out.slice(0, 2).join(" and ") + (out.length > 2 ? ` and ${out.length - 2} more` : "");
  };
  const closed = axis.filter((a) => by.has(a));
  let s = "";
  if (closed.length === 2 && places(by.get(closed[0])!) === places(by.get(closed[1])!)) s = `CLOSED in both directions ${places(by.get(closed[0])!)}`;
  else if (closed.length === 2) s = `CLOSED in both directions: ${closed.map((a) => `${a} ${places(by.get(a)!)}`).join(", ")}`;
  else if (closed.length === 1) s = `CLOSED ${closed[0]} ${places(by.get(closed[0])!)}; no ${axis.find((a) => !by.has(a))} closure reported`;
  if (by.has(null)) {
    const u = places(by.get(null)!);
    s = s ? `${s}; also closed (direction unclear) ${u}; check QuickMap` : `CLOSED (direction unclear) ${u}; check QuickMap`;
  }
  return s;
}

/** One line per highway with a full closure now (route_status). */
export function routeClosedNow(route: Route): string[] {
  const names = new Map<string, string>();
  for (const x of route.chain_controls) {
    const n = hwyNum(x.road);
    // Caltrans' checkpoint feed labels Donner Pass Road (old US-40, next to I-80) as "I-40"
    if (n && /^(I|US|SR|CA)-?\s*\d/.test(x.road) && !names.has(n))
      names.set(n, n === "40" && /donner/i.test(x.location) ? "Old US-40 (Donner Pass Rd)" : x.road);
  }
  const nums = [
    ...new Set(
      [
        ...route.closures.filter((c) => c.source === "Caltrans highway report" || (c.full && c.active_now)).map((c) => hwyNum(c.road)),
        ...route.chain_controls.filter((x) => x.status === "CLOSED").map((x) => hwyNum(x.road)),
      ].filter(Boolean),
    ),
  ];
  const out: string[] = [];
  for (const n of nums) {
    const hwy = names.get(n) ?? n;
    const cl = hwyClosures(route, hwy, null);
    if (cl.length) out.push(`${hwy}: ${closurePhrase(cl, hwy, null)}`);
  }
  return out.length === 1 ? [out[0].replace(/^[^:]+: /, "")] : out; // one highway: no prefix ("I-80 over Donner Pass: CLOSED ...")
}

export function weatherNear(route: Route, mi: number): WeatherPoint | null {
  const pts = route.weather?.points ?? [];
  if (!pts.length) return null;
  return [...pts].sort((a, b) => Math.abs(a.mi - mi) - Math.abs(b.mi - mi))[0];
}

/** Nearest car-relevant official checkpoint (or closure) to a route mile, as one short line. */
export function officialNear(route: Route, mi: number | null, radius = 10): string {
  if (mi == null) return "";
  if (route.feed_down) return "OFFICIAL: chain-control status UNKNOWN (feed down); do not assume clear";
  const near = (x: { mi: number | null; to_mi?: number | null }) => within(x, mi, radius);
  const full = route.closures.filter((c) => c.active_now && c.full && near(c));
  if (full.length) {
    const c = full.sort((a, b) => Math.abs(a.mi! - mi) - Math.abs(b.mi! - mi))[0];
    return `OFFICIAL: CLOSED ${c.dir || ""} at ${c.location || c.road} (mi ${c.mi})`.replace(/\s+/g, " ");
  }
  const cc = route.chain_controls.filter((x) => CAR_RELEVANT.has(x.status) && near(x));
  if (!cc.length && route.official && !officialFresh(route))
    return `OFFICIAL: chain-control status UNKNOWN (last official data ${ago(route.checked_ts)}); do not assume clear`;
  if (!cc.length) return route.official ? `OFFICIAL: no chain controls within ${radius} mi` : "OFFICIAL: no chain-control feed for this road yet";
  const w = cc.sort((a, b) => (RANK[normStatus(b.status)] ?? 0) - (RANK[normStatus(a.status)] ?? 0) || Math.abs(a.mi! - mi) - Math.abs(b.mi! - mi))[0];
  return `OFFICIAL: ${CC_LONG[w.status] ?? w.status} at ${w.location} ${w.dir || ""} (mi ${w.mi}, checked ${ago(route.checked_ts)})`.replace(/\s+\(/, " (");
}

export type GoodFrame = Frame & { path: string };

export function goodFrame(c: Camera): GoodFrame | null {
  const f = c.last_good_frame ?? (c.latest_frame?.usable ? c.latest_frame : null);
  if (!f || !f.path || !f.usable) return null;
  if (f.flags?.some((x) => CAM_BAD_FLAGS.has(x))) return null;
  return f as GoodFrame;
}

function framePenalty(f: Frame): number {
  return (f.flags?.some((x) => x === "night" || x === "night_glare") ? 1 : 0) + (f.confidence === "low" ? 1 : 0);
}

/** Best recent frames, one per camera, spread round-robin across groups (routes), like service/og.py pick_frames. */
export function pickFrames(routes: Route[], n: number, maxAgeS: number, now = Date.now() / 1000): { cam: Camera; frame: GoodFrame; route: Route }[] {
  const seen = new Set<string>();
  const cands: { cam: Camera; frame: GoodFrame; route: Route; pen: number }[] = [];
  for (const r of routes) {
    for (const cam of r.cameras) {
      if (seen.has(cam.id)) continue;
      const f = goodFrame(cam);
      if (!f || now - f.ts > maxAgeS) continue;
      seen.add(cam.id);
      cands.push({ cam, frame: f, route: r, pen: framePenalty(f) });
    }
  }
  cands.sort((a, b) => a.pen - b.pen || b.frame.ts - a.frame.ts);
  const groups = new Map<string, typeof cands>();
  for (const c of cands) {
    if (!groups.has(c.route.key)) groups.set(c.route.key, []);
    groups.get(c.route.key)!.push(c);
  }
  const out: { cam: Camera; frame: GoodFrame; route: Route }[] = [];
  while (out.length < n && [...groups.values()].some((g) => g.length)) {
    for (const g of groups.values()) if (g.length && out.length < n) out.push(g.shift()!);
  }
  return out;
}

// ------------------------------------------------------------------ speakable reports

export interface PassReport {
  speakable: string;
  details: string[];
  covered: boolean;
  warming?: string; // cold route key to warm via /internal/demand
  route?: Route;
  mi?: number;
}

function isWinter(now: Date): boolean {
  const m = now.getUTCMonth() + 1;
  return m >= 11 || m <= 5;
}

export function asOf(snap: Snapshot): string {
  return `data as of ${ptTime(snap.generated_ts)}`;
}

export function passReport(p: PassInfo, snap: Snapshot, stale: boolean, now = new Date()): PassReport {
  const label = p.hwy ? `${p.name}, ${p.hwy}` : p.name;
  const seasonalClosed = !!p.seasonal && isWinter(now);
  const pr = p.routes.find((x) => snap.routes.some((r) => r.key === x.route)) ?? p.routes[0];
  const route = pr ? snap.routes.find((r) => r.key === pr.route) : undefined;
  if (pr && !route) {
    return { speakable: warmingText(label), covered: true, warming: pr.route, details: [] };
  }
  if (!pr || !route) {
    const s = seasonalClosed
      ? `${label} is normally closed for the winter (seasonal closure); Scout does not track it.`
      : `${label} is not covered by Scout yet, so I have no conditions for it. Check the National Weather Service (weather.gov) and the state 511 site.`;
    const covered = allCoveredNames(snap);
    return { speakable: s, covered: false, details: [`Covered passes right now: ${covered.join(", ") || "none"}.`] };
  }
  const mi = pr.mi;
  const near = (x: { mi?: number | null; to_mi?: number | null }) => within(x, mi, PASS_RADIUS_MI);
  const parts: string[] = [];
  const details: string[] = [];
  if (seasonalClosed) parts.push("normally closed for the winter");
  // lane-system closures near the summit (text-report closures are handled by hwyClosures, with place and direction)
  const closures = route.closures.filter((c) => c.active_now && c.source !== "Caltrans highway report" && near(c));
  const full = closures.filter((c) => c.full);
  // only this highway's mainline: SR-89 / SR-267 checkpoints at Truckee are not I-80
  const cc = route.chain_controls.filter((x) => CAR_RELEVANT.has(x.status) && x.status !== "CLOSED" && near(x) && onHwy(x, p.hwy));
  const closed = hwyClosures(route, p.hwy, mi, CLOSURE_RADIUS_MI, p.keywords?.length ? p.keywords : [p.name.toLowerCase().replace(/\s*\(.*|\b(pass|summit|grade)\b/g, "").trim()]);
  const alerts = route.alerts.filter((a) => (a.from_mi ?? -1e9) - 5 <= mi && mi <= (a.to_mi ?? 1e9) + 5);
  if (closed.length) parts.push(closurePhrase(closed, p.hwy, mi));
  if (cc.length) {
    const worst = cc.reduce((a, b) => (RANK[normStatus(b.status)] > RANK[normStatus(a.status)] ? b : a));
    const same = cc.filter((x) => x.status === worst.status);
    const d = axisDirs(same, p.hwy);
    const loc = same.map((x) => x.location).filter(Boolean);
    parts.push(`${SHORT_CC[worst.status] ?? worst.status}${d ? ` ${d}` : ""}${loc.length ? ` from ${loc[0]}` : ""}`);
  } else if (route.feed_down) {
    parts.push("chain-control status unknown (feed down)");
  } else if (route.official && route.checked_ts && !closed.length && !officialFresh(route)) {
    parts.push(`chain-control status unknown (official data is ${ago(route.checked_ts)} old)`);
  } else if (route.official && route.checked_ts && !closed.length) {
    parts.push("no chain controls");
  }
  const wx = weatherNear(route, mi);
  if (wx) {
    const bits = [wx.now, wx.temp_f != null ? `${Math.round(wx.temp_f)}°F` : null].filter(Boolean);
    if (bits.length) parts.push(bits.join(", "));
  }
  const lane = closures.length - full.length;
  if (lane > 0) parts.push(`${lane} lane closure${lane > 1 ? "s" : ""}`);
  if (alerts.length) {
    const ev = [...new Set(alerts.map((a) => a.event).filter(Boolean))].sort();
    if (ev.length) parts.push(ev.length === 1 ? ev[0] : `${ev[0]} and ${ev.length - 1} more alert${ev.length > 2 ? "s" : ""}`);
  }
  if (!route.checked_ts && !wx) parts.push("Scout has no current data for it yet, so check again shortly");
  else if (!parts.length) parts.push("no closures or chain controls reported");
  let s = `${label}: ${parts.join("; ")}.`;
  const ageMin = route.checked_ts ? Math.round((Date.now() / 1000 - route.checked_ts) / 60) : null;
  if (stale || (ageMin != null && ageMin > 30)) s += ` (${asOf(snap)})`;

  if (route.checked_ts) details.push(`Official data checked ${ago(route.checked_ts)} (route ${route.key}, summit near mile ${Math.round(mi)}).`);
  for (const o of closed)
    details.push(`Closed ${o.dir ?? "(direction unclear)"} ${o.place}${o.mi != null ? ` (mi ${o.mi})` : ""}${o.reason ? `: ${o.reason}` : ""} [${o.source}].`);
  for (const x of cc) details.push(`Chain control: ${CC_LONG[x.status] ?? x.status} at ${x.location} ${x.dir || ""} (mi ${x.mi}).`);
  for (const c of closures.slice(0, 6)) details.push(`Closure: ${c.type} ${c.dir || ""} ${c.location} (mi ${c.mi})${c.text ? `: ${c.text.slice(0, 160)}` : ""}.`);
  for (const a of alerts.slice(0, 3)) details.push(`NWS: ${a.event}${a.ends ? ` until ${ptDay(Date.parse(a.ends) / 1000)}` : ""}.`);
  if (wx) {
    details.push(
      `Forecast near the summit${wx.elev_ft ? ` (${Math.round(wx.elev_ft)} ft)` : ""}: next 12 h snow ${wx.snow_next_12h_in ?? "?"}", gusts to ${wx.max_gust_next_12h_mph ?? "?"} mph` +
        (wx.min_visibility_mi != null ? `, visibility down to ${wx.min_visibility_mi} mi` : "") + ".",
    );
  }
  const cams = route.cameras.filter((c) => c.route_mile != null && Math.abs(c.route_mile - mi) <= 8 && goodFrame(c)).length;
  if (cams) details.push(`${cams} camera${cams > 1 ? "s" : ""} near the summit: call road_cameras("${p.key}") to see them. Images never override official controls.`);
  return { speakable: s, details, covered: true, route, mi };
}

export function allCoveredNames(snap: Snapshot): string[] {
  return (snap.passes ?? []).filter((p) => (p.routes ?? []).some((r) => snap.routes.some((x) => x.key === r.route))).map((p) => p.name);
}

export function routeSpeakable(r: Route, stale: boolean, snap: Snapshot): string {
  if (!r.official || r.worst == null) {
    const al = r.alerts.length ? ` ${[...new Set(r.alerts.map((a) => a.event))].join(", ")} in effect.` : "";
    return `${r.label}: Scout has no official chain-control feed for this road yet.${al} Check the state 511 site.`;
  }
  const s = normStatus(r.worst);
  const parts: string[] = [];
  const full = r.closures.filter((c) => c.active_now && c.full);
  const closedNow = routeClosedNow(r);
  if (closedNow.length) parts.push(closedNow.slice(0, 2).join("; "));
  else if (full.length || s === "CLOSED") parts.push("closed (direction and place unclear; check QuickMap)");
  const cc = r.chain_controls.filter((x) => CAR_RELEVANT.has(x.status) && x.status !== "CLOSED");
  if (cc.length) {
    const w = cc.reduce((a, b) => (RANK[normStatus(b.status)] > RANK[normStatus(a.status)] ? b : a));
    const sameRoad = cc.filter((x) => x.status === w.status && hwyNum(x.road) === hwyNum(w.road));
    parts.push(`${SHORT_CC[w.status]} ${axisDirs(sameRoad, w.road)} near ${w.location}`.replace(/\s+/g, " "));
  } else if (r.feed_down) parts.push("chain-control status unknown (feed down)");
  else if (!full.length && s !== "CLOSED" && !officialFresh(r)) parts.push(`chain-control status unknown (official data ${ago(r.checked_ts)})`);
  else if (!full.length && s !== "CLOSED") parts.push("no chain controls");
  const ev = [...new Set(r.alerts.map((a) => a.event))];
  if (ev.length) parts.push(ev.slice(0, 2).join(" and "));
  let out = `${r.label}: ${parts.join("; ")}.`;
  if (stale) out += ` (${asOf(snap)})`;
  return out;
}

export function ccLine(x: ChainControl): string {
  return `mi ${x.mi ?? "?"} ${x.road} ${x.location} ${x.dir || ""}: ${CC_LONG[x.status] ?? x.status}${x.since ? ` since ${ptTime(Date.parse(x.since) / 1000)}` : ""}`.replace(/\s+:/, ":");
}

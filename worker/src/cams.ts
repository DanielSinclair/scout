// Camera pages: stable "latest image" URLs, the drive view (/cams), its tiny JSON feed (/cams.json) and the
// camera_page MCP tool. Pure functions over the snapshot. service/campage.py is a line-by-line port: keep the two in
// step (tests/test_camera_page.py and test/cams.test.ts compare both against test/fixtures/camera_page.golden.json).
//
// Public URLs never contain underscores: camera ids map "_" -> "--", frame paths "<cam>_HHMMSS.jpg" -> "<cam>-HHMMSS.jpg",
// route/pass/region keys use hyphens in query strings (resolvers accept either).
import { cleanName } from "./camnames";
import { resolvePass } from "./passes";
import { ASK_ROUTE, CAR_RELEVANT, goodFrame, normStatus, officialNear, RANK, resolveCold, resolveRegion, resolveRoute, within, warmingText } from "./status";
import type { Camera, Route, Snapshot } from "./types";

export const WIDTHS = [160, 320, 640, 1280] as const; // accepted in ?w= / .wNNN for old links; ignored (native resolution only)
export const FORMATS = ["avif", "webp", "jpeg", "png", "original"] as const;
export type Fmt = (typeof FORMATS)[number];
export const REFRESH_S = 60;
export const PAGE_MAX = 40; // cameras on the drive-view strip (thumbnails load lazily)
export const PAGE_MAX_CAP = 60;
export const TOOL_MAX = 12;
const MAX_FRAME_AGE_S = 6 * 3600;
const OFFLINE_FLAGS = new Set(["camera_offline", "placeholder", "blank"]); // camquality reason "offline": "Camera offline", not the photo
const PASS_SPAN_MI = 30;
const DRIVE_PAD_MI = 3;

export const NOTE =
  "To show the driver, open page_url in the browser (drive view: big current image, thumbnails in route order below; tap through to see ahead). " +
  "To build your own page, use latest_image_url in <img> tags and refresh every 60 s (poll json_url with If-None-Match for changes); " +
  "official chain controls override what images look like.";
export const FORMATS_DOC =
  "Images are always served at the camera's native resolution (never resized; ?w= is accepted for old links and ignored). " +
  "?format=avif|webp|jpeg|png|original picks the encoding; without it the agency's original image is served. " +
  "Re-encodes are visually lossless and used only when smaller than the original, otherwise the original bytes are served. " +
  "Variants are made once per frame and cached; frame URLs are immutable, latest URLs redirect (60 s).";

// ------------------------------------------------------------------ URL-safe ids and frame paths

export const pubId = (id: string): string => id.replace(/_/g, "--");
export const internalIds = (pid: string): string[] => (pid.includes("--") ? [pid, pid.replace(/--/g, "_")] : [pid]);
export const pubKey = (k: string): string => k.replace(/_/g, "-");

const STEM_CANON = /^(\d{8}\/.+)_(\d{6})$/;
const STEM_PUB = /^(\d{8}\/.+)-(\d{6})$/;
const VARIANT = /^(\d{8}\/[A-Za-z0-9._~@:+-]+?)(?:\.w(\d{2,4}))?\.(jpe?g|png|webp|avif)$/;

/** "20261227/CA-x_022400.jpg" -> "20261227/CA-x-022400.jpg" */
export function pubPath(path: string): string {
  const m = path.match(/^(\d{8}\/)(.+)_(\d{6})(\..+)$/);
  return m ? `${m[1]}${m[2].replace(/_/g, "--")}-${m[3]}${m[4]}` : path.replace(/_/g, "--");
}

export interface FrameRef {
  orig: string; // canonical stored path (as written by the collector), e.g. 20261227/CA-x_022400.jpg
  w: number | null; // always null: images are native resolution (a .wNNN suffix is accepted and ignored)
  fmt: Fmt | null; // null = not chosen by the path (query string / Accept decide)
}

/** Parse a public or canonical frame path, optionally with a variant suffix (".w320.webp"). null = not a frame path. */
export function parseFramePath(p: string): FrameRef | null {
  if (p.includes("..") || p.length > 200) return null;
  const m = p.match(VARIANT);
  if (!m) return null;
  let stem = m[1];
  const ext = m[3].toLowerCase();
  // the collector writes .jpg (and .png for a few feeds); the original's extension is .jpg unless the request says .png
  if (STEM_CANON.test(stem)) {
    /* canonical */
  } else if (STEM_PUB.test(stem)) {
    const s = stem.match(STEM_PUB)!;
    stem = `${s[1].replace(/--/g, "_")}_${s[2]}`;
  } else return null;
  const origExt = ext === "png" ? "png" : "jpg";
  const w = m[2] ? snapWidth(Number(m[2])) : null;
  const fmt: Fmt | null = ext === "webp" ? "webp" : ext === "avif" ? "avif" : m[2] ? (ext === "png" ? "png" : "jpeg") : null;
  return { orig: `${stem}.${origExt}`, w, fmt };
}

/** Always null: images are never resized (owner rule: native resolution only). Kept so old ?w= / .wNNN links work. */
export function snapWidth(_w?: number | null): number | null {
  return null;
}

/** The agency's original bytes unless a format is asked for explicitly. Accept headers are ignored: re-encoding a
 *  DOT JPEG is a second lossy generation that smears detail for a few KB (see service/campage.py pick_format). */
export function pickFormat(explicit: string | null | undefined, _accept?: string | null): Fmt {
  const e = (explicit || "").toLowerCase().replace("jpg", "jpeg");
  return (FORMATS as readonly string[]).includes(e) ? e as Fmt : "original";
}

/** Storage path of a variant (what /internal/frame/ serves); the original itself when nothing changes. */
export function variantPath(orig: string, w: number | null, fmt: Fmt): string {
  const origFmt: Fmt = orig.endsWith(".png") ? "png" : "jpeg";
  const f = fmt === "original" ? origFmt : fmt;
  if (!w && f === origFmt) return orig;
  const stem = orig.replace(/\.(jpe?g|png)$/, "");
  return `${stem}${w ? `.w${w}` : ""}.${f === "jpeg" ? "jpg" : f}`;
}

// ------------------------------------------------------------------ selection

export interface CamQuery {
  route?: string;
  pass?: string;
  region?: string;
  ids?: string;
  from?: string;
  to?: string;
  dir?: string;
  cam?: string;
  max?: number;
}

/** A from/to drive matched to a configured route (by the droplet: /internal/drive-match). */
export interface DriveMatch {
  route: string;
  from_mi: number | null;
  to_mi: number | null;
  from_label?: string;
  to_label?: string;
  off_mi?: number | null;
}

interface Pick {
  cam: Camera;
  route: Route;
}

export interface Selection {
  kind: "ids" | "drive" | "pass" | "route" | "region";
  key: string; // canonical key (pass/route/region) or the id list
  title: string;
  where: string; // "on I-80 near Donner Pass"
  picks: Pick[];
  center: number | null; // index of the camera nearest the pass / drive start
  direction: string | null;
  warming?: { kind: "route" | "pass" | "region"; key: string; label: string };
  error?: string;
}

const camsOf = (r: Route, now: number, needGood = true) =>
  r.cameras.filter((c) => !needGood || (goodFrame(c) && now - goodFrame(c)!.ts < MAX_FRAME_AGE_S));
export const onRoute = (c: Camera) => c.on_route !== false && c.kind !== "nearby";
/** Mile order; within a ~2-mile stretch the on-route cameras come before nearby town street cameras. */
const byMile = (a: Pick, b: Pick) => {
  const am = a.cam.route_mile ?? 0;
  const bm = b.cam.route_mile ?? 0;
  const sa = Math.floor(am / 2);
  const sb = Math.floor(bm / 2);
  if (sa !== sb) return am - bm;
  return Number(!onRoute(a.cam)) - Number(!onRoute(b.cam)) || am - bm;
};

function travel(picks: Pick[]): string | null {
  if (picks.length < 2) return null;
  const a = picks[0].cam;
  const b = picks[picks.length - 1].cam;
  const dx = (b.lon - a.lon) * Math.cos((((a.lat + b.lat) / 2) * Math.PI) / 180);
  const dy = b.lat - a.lat;
  if (Math.abs(dx) < 1e-6 && Math.abs(dy) < 1e-6) return null;
  return Math.abs(dx) >= Math.abs(dy) ? (dx > 0 ? "eastbound" : "westbound") : dy > 0 ? "northbound" : "southbound";
}

/** Order picks (already in mile order) for the requested direction of travel. */
function orient(picks: Pick[], dir: string | undefined): Pick[] {
  const d = (dir || "").toLowerCase().replace(/bound$/, "");
  if (!d || picks.length < 2) return picks;
  if (d === "desc") return [...picks].reverse();
  if (d === "asc") return picks;
  const t = travel(picks);
  if (!t) return picks;
  const want = { east: "eastbound", west: "westbound", north: "northbound", south: "southbound" }[d as "east"];
  const opposite = { eastbound: "westbound", westbound: "eastbound", northbound: "southbound", southbound: "northbound" }[t as "eastbound"];
  return want === opposite ? [...picks].reverse() : picks;
}

function thin<T>(xs: T[], n: number, keep: number | null): T[] {
  if (xs.length <= n) return xs;
  const step = xs.length / n;
  const idx = new Set(Array.from({ length: n }, (_, i) => Math.floor(i * step)));
  if (keep != null && !idx.has(keep)) {
    // keep the pass camera: swap it for the nearest chosen index
    const near = [...idx].sort((a, b) => Math.abs(a - keep) - Math.abs(b - keep))[0];
    idx.delete(near);
    idx.add(keep);
  }
  return [...idx].sort((a, b) => a - b).map((i) => xs[i]);
}

export function selectCameras(snap: Snapshot, q: CamQuery, now: number, drive: DriveMatch | null = null): Selection {
  const max = Math.max(1, Math.min(PAGE_MAX_CAP, Math.floor(q.max || PAGE_MAX)));
  const sel = (s: Omit<Selection, "center" | "direction"> & { center?: number | null }): Selection => {
    let picks = s.picks;
    let center = s.center ?? null;
    const centerId = center != null ? picks[center]?.cam.id : null;
    picks = thin(picks, max, center);
    if (s.kind !== "ids" && s.kind !== "region") picks = orient(picks, q.dir);
    center = centerId ? picks.findIndex((p) => p.cam.id === centerId) : null;
    if (center != null && center < 0) center = null;
    const direction = s.kind === "region" || s.kind === "ids" ? null : travel(picks);
    return { ...s, picks, center, direction };
  };
  const ids = (q.ids || "")
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean)
    .slice(0, PAGE_MAX_CAP);
  if (ids.length) {
    const picks: Pick[] = [];
    for (const pid of ids) {
      const want = internalIds(pid);
      for (const r of snap.routes) {
        const cam = r.cameras.find((c) => want.includes(c.id));
        if (cam) {
          if (!picks.some((p) => p.cam.id === cam.id)) picks.push({ cam, route: r });
          break;
        }
      }
    }
    return sel({ kind: "ids", key: ids.join(","), title: "Selected cameras", where: "you asked for", picks });
  }
  if (drive) {
    const r = snap.routes.find((x) => x.key === drive.route);
    const label = `${drive.from_label || q.from} to ${drive.to_label || q.to}`;
    if (!r) {
      const c = (snap.cold ?? []).find((x) => x.key === drive.route);
      return sel({ kind: "drive", key: drive.route, title: label, where: `from ${label}`, picks: [], warming: { kind: "route", key: drive.route, label: c?.label ?? drive.route } });
    }
    let picks = camsOf(r, now).map((cam) => ({ cam, route: r }));
    if (drive.from_mi != null && drive.to_mi != null) {
      const lo = Math.min(drive.from_mi, drive.to_mi) - DRIVE_PAD_MI;
      const hi = Math.max(drive.from_mi, drive.to_mi) + DRIVE_PAD_MI;
      picks = picks.filter((p) => p.cam.route_mile != null && p.cam.route_mile >= lo && p.cam.route_mile <= hi);
    }
    picks.sort(byMile);
    if (!q.dir && drive.from_mi != null && drive.to_mi != null && drive.from_mi > drive.to_mi) picks.reverse();
    const s = sel({ kind: "drive", key: r.key, title: `${r.label}: ${label}`, where: `on ${r.label} from ${label}`, picks, center: picks.length ? 0 : null });
    return s;
  }
  // no default route or pass: a request that names nothing gets how-to-ask, not Donner
  if (!q.pass && !q.route && !q.region) return { kind: "region", key: "", title: "", where: "", picks: [], center: null, direction: null, error: ASK_ROUTE };
  if (q.pass) {
    const p = resolvePass(q.pass, snap);
    if (p) {
      const pr = p.routes[0];
      const r = pr ? snap.routes.find((x) => x.key === pr.route) : undefined;
      const where = `on ${p.hwy ? `${p.hwy} near ` : ""}${p.name}`;
      if (!pr) return sel({ kind: "pass", key: p.key, title: p.name, where, picks: [], error: `${p.name} is not covered by Scout yet. Check weather.gov and the state 511 site.` });
      if (!r) {
        const c = (snap.cold ?? []).find((x) => x.key === pr.route);
        return sel({ kind: "pass", key: p.key, title: p.name, where, picks: [], warming: { kind: "route", key: pr.route, label: c?.label ?? p.name } });
      }
      const picks = camsOf(r, now)
        .filter((c) => c.route_mile != null && Math.abs(c.route_mile - pr.mi) <= PASS_SPAN_MI)
        .map((cam) => ({ cam, route: r }))
        .sort(byMile);
      let center: number | null = null;
      picks.forEach((x, i) => {
        if (!onRoute(x.cam)) return; // the pass view centres on a camera on the highway, never a street camera
        if (center == null || Math.abs(x.cam.route_mile! - pr.mi) < Math.abs(picks[center].cam.route_mile! - pr.mi)) center = i;
      });
      return sel({ kind: "pass", key: p.key, title: `${p.name}${p.hwy ? `, ${p.hwy}` : ""}`, where, picks, center });
    }
    if (q.pass) {
      const r = resolveRoute(q.pass, snap);
      if (!r) return unknownSel(snap, q.pass);
      q = { ...q, route: q.pass, pass: undefined };
    }
  }
  if (q.route) {
    const r = resolveRoute(q.route, snap);
    if (!r) return unknownSel(snap, q.route);
    const picks = camsOf(r, now)
      .map((cam) => ({ cam, route: r }))
      .sort(byMile);
    return sel({ kind: "route", key: r.key, title: r.label, where: `on ${r.label}`, picks });
  }
  const reg = resolveRegion(q.region || "", snap);
  if (!reg) return { kind: "region", key: q.region || "", title: q.region || "", where: "", picks: [], center: null, direction: null, error: `I don't know a region called "${q.region}". Regions: ${snap.regions.map((r) => pubKey(r.key)).join(", ")}.` };
  const keys = reg.routes ?? [];
  const picks: Pick[] = [];
  const seen = new Set<string>();
  for (const k of keys) {
    const r = snap.routes.find((x) => x.key === k);
    if (!r) continue;
    for (const cam of camsOf(r, now).map((cam) => ({ cam, route: r })).sort(byMile).map((p) => p.cam)) {
      if (seen.has(cam.id)) continue;
      seen.add(cam.id);
      picks.push({ cam, route: r });
    }
  }
  const cold = keys.some((k) => (snap.cold ?? []).some((c) => c.key === k));
  return sel({ kind: "region", key: reg.key, title: reg.name, where: `in ${reg.name}`, picks, warming: !picks.length && cold ? { kind: "region", key: reg.key, label: reg.name } : undefined });
}

function unknownSel(snap: Snapshot, q: string): Selection {
  const c = resolveCold(q, snap);
  if (c) return { kind: "route", key: c.key, title: c.label, where: `on ${c.label}`, picks: [], center: null, direction: null, warming: { kind: "route", key: c.key, label: c.label } };
  return {
    kind: "route",
    key: q,
    title: q,
    where: "",
    picks: [],
    center: null,
    direction: null,
    error: `I don't know a route or pass called "${q}". Routes with cameras: ${snap.routes
      .filter((r) => r.cameras.length)
      .map((r) => pubKey(r.key))
      .slice(0, 30)
      .join(", ")}.`,
  };
}

// ------------------------------------------------------------------ payload (identical shape on both servers)

/** Status code for colouring: CLOSED | HT | R-3 | R-2 | R-1 | none | unknown. */
export function officialLevel(route: Route, mi: number | null, radius = 10): string {
  if (mi == null || route.feed_down) return "unknown";
  if (route.closures.some((c) => c.active_now && c.full && within(c, mi, radius))) return "CLOSED";
  const cc = route.chain_controls.filter((x) => CAR_RELEVANT.has(x.status) && within(x, mi, radius));
  if (!cc.length) return route.official ? "none" : "unknown";
  return cc.map((x) => normStatus(x.status)).sort((a, b) => RANK[b] - RANK[a])[0];
}

const num = (x: number | null | undefined, d = 1): number | null => (x == null || !Number.isFinite(x) ? null : Math.round(x * 10 ** d) / 10 ** d);

function weatherAt(route: Route, mi: number | null) {
  if (mi == null) return null;
  const pts = (route.weather?.points ?? []).filter((p) => Math.abs(p.mi - mi) <= 10).sort((a, b) => Math.abs(a.mi - mi) - Math.abs(b.mi - mi));
  const p = pts[0];
  if (!p) return null;
  return { name: p.name ?? null, mi: num(p.mi), now: p.now ?? null, temp_f: num(p.temp_f, 0), snow_next_12h_in: num(p.snow_next_12h_in), max_gust_next_12h_mph: num(p.max_gust_next_12h_mph, 0) };
}

export interface Urls {
  base: string;
  /** Public URL of a stored frame (immutable), given its canonical path. */
  frame: (orig: string) => string;
}

export function pageParams(s: Selection, q: CamQuery): string {
  const u = new URLSearchParams();
  if (s.kind === "ids") u.set("ids", s.picks.map((p) => pubId(p.cam.id)).join(","));
  else if (s.kind === "drive") {
    u.set("from", q.from || "");
    u.set("to", q.to || "");
  } else if (s.kind === "pass") u.set("pass", pubKey(s.key));
  else if (s.kind === "route") u.set("route", pubKey(s.key));
  else u.set("region", pubKey(s.key));
  if (q.dir) u.set("dir", q.dir.toLowerCase());
  return pubKey(u.toString());
}

export function buildPayload(snap: Snapshot, s: Selection, q: CamQuery, urls: Urls, now: number, toolMax: number | null = null) {
  const params = pageParams(s, q);
  const page_url = `${urls.base}/cams?${params}`;
  const shown = toolMax ? thin(s.picks, toolMax, s.center) : s.picks;
  const cameras = shown.map(({ cam, route }) => {
    const f = goodFrame(cam);
    const id = pubId(cam.id);
    const frameUrl = f ? urls.frame(f.path) : null;
    return {
      id,
      name: onRoute(cam) ? cleanName(cam.name) : cam.caption || cleanName(cam.name),
      road: cam.road,
      on_route: onRoute(cam),
      kind: onRoute(cam) ? "route" : "nearby",
      route: pubKey(route.key),
      route_label: route.label,
      mile: num(cam.route_mile),
      lat: cam.lat,
      lon: cam.lon,
      latest_image_url: `${urls.base}/cam/${id}/latest.jpg`,
      latest_frame_url: frameUrl,
      thumb_url: frameUrl || null,
      frame_ts: f ? Math.round(f.ts) : null,
      age_s: f ? Math.max(0, Math.round(now - f.ts)) : null,
      usable: !!cam.latest_frame?.usable && !!f,
      offline: (cam.latest_frame?.flags ?? []).some((x) => OFFLINE_FLAGS.has(x)), // newest poll is an offline card / blank
      status: officialLevel(route, cam.route_mile),
      nearest_official_status: officialNear(route, cam.route_mile) || "OFFICIAL: unknown (camera not on a tracked route mile)",
      weather: weatherAt(route, cam.route_mile),
    };
  });
  const n = s.picks.length;
  let speakable: string;
  if (s.error) speakable = s.error;
  else if (s.warming) speakable = warmingText(s.warming.label);
  else if (n) speakable = `I found ${n} camera${n > 1 ? "s" : ""} ${s.where}; here's a live page: ${page_url}`;
  else speakable = `I couldn't find usable live camera images ${s.where} right now (night, storm or feed outage). Official chain controls and closures still apply; ask pass_status or route_status.`;
  const selected = toolMax ? (s.center != null ? shown.findIndex((p) => p.cam.id === s.picks[s.center!].cam.id) : 0) : (s.center ?? 0);
  return {
    speakable,
    title: s.title,
    page_url,
    grid_url: `${page_url}&view=grid`,
    json_url: `${urls.base}/cams.json?${params}`,
    direction: s.direction,
    selected: Math.max(0, selected),
    count: n,
    refresh_s: REFRESH_S,
    data_as_of: snap.generated_at,
    note: NOTE,
    formats: FORMATS_DOC,
    cameras,
  };
}
export type Payload = ReturnType<typeof buildPayload>;

/** ETag over what the page shows (frames, statuses, weather), not over ages or the generation time. */
export async function payloadEtag(p: Payload): Promise<string> {
  const core = JSON.stringify([p.title, p.direction, p.cameras.map((c) => [c.id, c.latest_frame_url, c.status, c.nearest_official_status.replace(/checked [^)]*/, ""), c.weather])]);
  const d = await crypto.subtle.digest("SHA-1", new TextEncoder().encode(core));
  return `"${[...new Uint8Array(d)].slice(0, 10).map((b) => b.toString(16).padStart(2, "0")).join("")}"`;
}

/** Tool text: speakable first line, the note, then the JSON. */
export function toolText(p: Payload): string {
  return `${p.speakable}\n${NOTE}\n${JSON.stringify(p, null, 1)}`;
}


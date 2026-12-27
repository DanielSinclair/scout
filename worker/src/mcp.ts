// Public, read-only MCP server (stateless Streamable HTTP). Every answer comes from the cached snapshot; the only
// origin traffic is camera JPEGs, and those go through the same immutable edge cache as /f/<path>.
import { createMcpHandler, McpServer } from "@modelcontextprotocol/server";
import { z } from "zod";
import { camsPayload } from "./camroutes";
import { feedbackKey, driveMissAllowed } from "./limits";
import { parseFramePath, pubKey, TOOL_MAX, toolText, variantPath } from "./cams";
import { demand, frameUrl, getFrame, getSnapshot, originFetch } from "./origin";
import { allPasses, resolvePass } from "./passes";
import {
  ago,
  ASK_ROUTE,
  asOf,
  CAR_RELEVANT,
  ccLine,
  goodFrame,
  LABEL,
  normStatus,
  officialNear,
  passReport,
  ptTime,
  regionRoutes,
  resolveCold,
  resolveRegion,
  resolveRoute,
  routeSpeakable,
  warmingText,
  worstOf,
} from "./status";
import { canonicalKey } from "./analytics";
import { anonId, type Telemetry } from "./telemetry";
import type { Env, Loaded, Route } from "./types";
import { buildEvents, registerWatchResources, routeUpdates, UPDATES_TOOL, WATCH_TOOL, watchRoute } from "./watch-mcp";
import { watchMcpFetch } from "./watch-http";

export const INSTRUCTIONS =
  "Scout: live winter mountain-pass and highway conditions (official chain controls, closures, NWS alerts, " +
  "forecasts at the passes, and road-camera images) for drivers, often asking by voice from a car (e.g. Grok in a Tesla). " +
  "Answer SHORT and spoken first: one or two sentences a driver can hear, then offer details only if asked. " +
  "For 'how is <pass>' or 'do I need chains' call pass_status (its first line is ready to speak). For a whole road " +
  "call route_status; for a state or area call region_status; to SEE the road call road_cameras and look at the images yourself. " +
  "To SHOW the driver live cameras ('build me a live traffic camera page', 'open the cameras in my browser') call camera_page: it returns a ready-made drive-view page_url to open, plus per-camera latest_image_url links (any size/format) for building your own HTML page. " +
  "Official chain controls and closures always win: camera images may only make you report conditions WORSE than " +
  "official data, never better. Never say a road is clear when Scout says it has no data. If Scout does not cover a " +
  "road, say so and point to the National Weather Service (weather.gov) and the state 511 site. Mention the data time " +
  "when a tool says 'data as of'. Do not read URLs aloud. If Scout's data looks wrong or missing, or something is " +
  "broken, offer to report it with report_issue (what the driver saw vs what Scout said; never personal info). " +
  "request_route asks Scout to cover a new drive; request_data asks for missing data. " +
  "Scout has no default route: every road tool needs the road, pass, region or trip the driver means. If they have not " +
  "said, ask them (e.g. 'Sacramento to Reno', 'Donner Pass', 'I-70 Eisenhower'); never assume a road. " +
  "To follow a drive over time (any route, pass, region, or origin to destination) call watch_route once, keep its " +
  "cursor, and later call route_updates(watch, since=cursor): it says only what changed.";

const RO = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false } as const;
// The three feedback tools are the only writes: non-destructive, not idempotent (each call files a report).
const WRITE = { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false } as const;
export const FEEDBACK_KINDS = ["broken", "wrong_data", "missing_data", "suggestion", "other"] as const;
// Argument descriptions: keep identical to _FA in service/server.py (same names, schemas and wording on both servers).
const FA = {
  kind: "broken | wrong_data | missing_data | suggestion | other",
  message: "What the driver saw vs what Scout said, and when (up to 1000 characters). No personal info.",
  route: "Scout route key if known, e.g. i80",
  pass_name: "Pass name if relevant, e.g. donner",
  location: "Place in words, e.g. 'Truckee westbound'",
  camera_id: "Camera id if the report is about one camera",
  contact: "Only if the user asks to be contacted back; otherwise leave empty",
  origin: "Starting town, e.g. 'Reno, NV'",
  destination: "Destination town, e.g. 'Bend, OR'",
  name: "Optional short label for the route",
  why: "Optional reason, e.g. 'weekly ski trip'",
  region_or_state: "State code or region, e.g. NV or Sierra",
  what: "What is missing, e.g. 'cameras on US-395'",
} as const;
const opt = (k: keyof typeof FA) => z.string().describe(FA[k]).default("");
const req = (k: keyof typeof FA) => z.string().describe(FA[k]);
const FEEDBACK_FAIL = "Sorry, I couldn't save that report right now. Please try again in a few minutes.";

/** Per-request caller identity for the feedback tools: daily-rotating anon id and a hashed-IP limiter key. */
export interface Caller {
  anon: Promise<string>;
  limitKey: Promise<string>;
  /** may this caller start an uncached from/to drive lookup (camera_page)? absent = no limit (tests) */
  driveOk?: () => Promise<boolean>;
}
const MAX_IMAGES = 6;
const MAX_IMAGE_BYTES = 200_000;
const MAX_TOTAL_IMAGE_BYTES = 900_000;

type Content = { type: "text"; text: string } | { type: "image"; data: string; mimeType: string };
const text = (t: string) => ({ content: [{ type: "text" as const, text: t }] });
const fail = (t: string) => ({ content: [{ type: "text" as const, text: t }], isError: true });
const ask = () => fail(ASK_ROUTE);

function b64(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

function unknownRoute(q: string, l: Loaded): string {
  return `I don't know a route called "${q}". Routes Scout covers: ${l.snap.routes
    .filter((r) => r.official)
    .map((r) => r.key)
    .slice(0, 30)
    .join(", ")}. For anything else check weather.gov and the state 511 site.`;
}

function routeDetail(r: Route, l: Loaded): string {
  const now = Date.now() / 1000;
  const lines = [routeSpeakable(r, l.stale, l.snap)];
  lines.push(`- Official conditions checked ${ago(r.checked_ts, now)}${r.worst_reason ? `; worst: ${r.worst_reason}` : ""}.`);
  for (const c of r.closures.filter((c) => c.active_now).slice(0, 10))
    lines.push(`- Closure mi ${c.mi ?? "?"} ${c.road} ${c.location} ${c.dir || ""}: ${c.full ? "FULL CLOSURE" : c.type}${c.text ? ` (${c.text.slice(0, 140)})` : ""}`);
  for (const x of r.chain_controls.filter((x) => CAR_RELEVANT.has(x.status) || x.status === "FEED_DOWN").slice(0, 15)) lines.push(`- Chain control ${ccLine(x)}`);
  for (const a of r.alerts.slice(0, 6)) lines.push(`- NWS ${a.event}${a.headline ? `: ${a.headline.slice(0, 160)}` : ""}${a.ends ? ` (until ${ptTime(Date.parse(a.ends) / 1000)})` : ""}`);
  for (const i of (r.incidents ?? []).slice(0, 6)) lines.push(`- Incident mi ${i.mi ?? "?"}: ${i.type} ${i.desc.slice(0, 140)}`);
  const wx = (r.weather?.points ?? []).filter((p) => (p.snow_next_12h_in ?? 0) >= 0.5 || (p.max_gust_next_12h_mph ?? 0) >= 40 || (p.min_visibility_mi ?? 99) < 1);
  for (const p of wx.slice(0, 8))
    lines.push(
      `- Weather mi ${Math.round(p.mi)}${p.name ? ` ${p.name}` : ""}${p.elev_ft ? ` (${Math.round(p.elev_ft)} ft)` : ""}: ${p.now ?? "dry now"}, ${p.temp_f ?? "?"}°F, next 12 h snow ${p.snow_next_12h_in ?? "?"}", gusts ${p.max_gust_next_12h_mph ?? "?"} mph` +
        (p.min_visibility_mi != null ? `, vis ${p.min_visibility_mi} mi` : ", visibility unknown"),
    );
  const good = r.cameras.filter((c) => goodFrame(c)).length;
  lines.push(`- Cameras: ${good} with a usable recent image of ${r.cameras.length} (road_cameras("${r.key}") to see them).`);
  lines.push(`- ${asOf(l.snap)}.`);
  return lines.join("\n");
}

/** One registered tool, as the REST API (src/rest.ts), OpenAPI and /docs see it: the same schema and handler as /mcp. */
export interface ToolDef {
  name: string;
  description: string;
  input: z.ZodObject;
  write: boolean;
  run: (args: Record<string, unknown>) => Promise<{ content: Content[]; isError?: boolean; structuredContent?: Record<string, unknown> }>;
}

export function buildServer(env: Env, ctx: ExecutionContext, tel: Telemetry, caller?: Caller, sink?: ToolDef[], era: "legacy" | "modern" = "legacy"): McpServer {
  // route watches (watch-mcp.ts): the Events extension (poll/push/webhook) is served on 2026-07-28 only
  const events = era === "modern" ? buildEvents({ env, ctx }) : null;
  const server = new McpServer(
    { name: "Scout", version: "2.0.0", title: "Scout winter road conditions" },
    { instructions: INSTRUCTIONS, ...(events ? { extensions: [events.ext] } : {}) },
  );
  registerWatchResources(server, env, ctx);
  if (era === "modern") server.server.registerCapabilities({ resources: { subscribe: true } });

  /** Unknown route: if it is configured but cold, ask the droplet to warm it and say so; else list what exists. */
  const missing = (q: string, l: Loaded) => {
    const c = resolveCold(q, l.snap);
    if (c) {
      demand(env, ctx, "route", c.key);
      return text(warmingText(c.label));
    }
    return fail(unknownRoute(q, l));
  };

  const tool = <A extends z.ZodObject>(
    name: string,
    description: string,
    input: A,
    fn: (args: z.infer<A>, l: Loaded) => Promise<{ content: Content[]; isError?: boolean; structuredContent?: Record<string, unknown> }>,
    scope?: (args: z.infer<A>) => string | undefined,
  ) => {
    const run = async (args: z.infer<A>) => {
      const t0 = Date.now();
      let ok = true;
      let source = "none";
      let snap: Loaded | undefined;
      let errorCode: string | undefined;
      try {
        const l = await getSnapshot(env, ctx);
        snap = l;
        source = l.source;
        const res = await fn(args, l);
        ok = !res.isError;
        if (!ok) errorCode = "tool_error";
        return res;
      } catch (e) {
        ok = false;
        errorCode = snap ? "internal" : "unavailable";
        const id = crypto.randomUUID().slice(0, 8);
        console.error("tool", name, id, (e as Error).stack || e);
        return fail(`Scout could not load conditions right now (ref ${id}). Check weather.gov and the state 511 site.`);
      } finally {
        // analytics: the argument only as its configured key (canonicalKey), never the text the user typed
        tel.tool(name, { ...canonicalKey(scope?.(args), snap?.snap), ok, error_code: errorCode, snapshot: source, stale: snap?.stale, ms: Date.now() - t0 });
      }
    };
    server.registerTool(name, { description, inputSchema: input, annotations: { ...RO, title: name } }, run as never);
    sink?.push({ name, description, input, write: false, run: run as ToolDef["run"] });
  };

  tool(
    "pass_status",
    "ONE call for 'how is <pass> right now / do I need chains?'. First line is a short speakable sentence (closures, chain controls, weather, temperature); compact details follow. pass_name as people say it: donner, echo summit / us50, carson / ca88, mt rose, brockway, spooner, kingsbury, snoqualmie, stevens, white pass, santiam, siskiyou, parleys, vail, eisenhower, sherman ... Says clearly when a pass is not covered yet.",
    z.object({ pass_name: z.string().describe("pass or road as spoken, e.g. 'donner', 'snoqualmie' or 'eisenhower' (required)").default("") }),
    async ({ pass_name }, l) => {
      if (!pass_name.trim()) return ask();
      const p = resolvePass(pass_name, l.snap);
      if (!p) {
        const covered = allPasses(l.snap).filter((x) => x.routes.length).map((x) => x.name);
        return text(`I don't know a pass called "${pass_name}". Passes Scout covers: ${covered.join(", ") || "none yet"}. For other passes check weather.gov and the state 511 site.`);
      }
      const rep = passReport(p, l.snap, l.stale);
      if (rep.warming) {
        demand(env, ctx, "pass", p.key);
        demand(env, ctx, "route", rep.warming);
      }
      return text(rep.speakable + (rep.details.length ? `\n${rep.details.map((d) => `- ${d}`).join("\n")}` : ""));
    },
    (a) => a.pass_name.toLowerCase().slice(0, 40),
  );

  tool(
    "route_status",
    "Official conditions for one route: closures, chain controls by checkpoint, NWS alerts, weather hazards at the passes, camera health. First line is speakable. route = key from list_routes (e.g. i80, us50tahoe, i90wa) or a highway name like 'I-80' or 'US 50'.",
    z.object({ route: z.string().describe("route key or highway name, e.g. i90wa, i70co, 'US 50' (required)").default("") }),
    async ({ route }, l) => {
      if (!route.trim()) return ask();
      const r = resolveRoute(route, l.snap);
      return r ? text(routeDetail(r, l)) : missing(route, l);
    },
    (a) => a.route.toLowerCase().slice(0, 40),
  );

  tool("list_routes", "Routes Scout tracks, with worst official status now. Use a key with route_status, road_cameras, alerts or find_superchargers.", z.object({}), async (_a, l) => {
    const lines = l.snap.routes.map((r) => {
      const st = r.official && r.worst != null ? LABEL[normStatus(r.worst)] : "no official chain-control feed yet";
      return `${r.key}: ${r.label} [${r.states.join("/")}] - ${st}`;
    });
    return text(`${lines.join("\n")}\n(${asOf(l.snap)})`);
  });

  tool("regions", "Regions with winter weather now (Sierra/Tahoe, Cascades, Rockies, Northeast, ...) and how well Scout covers each.", z.object({}), async (_a, l) => {
    const lines = l.snap.regions
      .filter((r) => r.active !== false)
      .map((r) => {
        const w = worstOf(regionRoutes(r, l.snap));
        const cov = r.covered === true ? "covered" : r.covered === "partial" ? "partial coverage" : "coming soon (NWS alerts only)";
        return `${r.key}: ${r.name} - ${cov}; ${w ? `worst official: ${LABEL[w.status]} (${w.route.label})` : "no official chain data"}${r.alert ? `; ${r.alert}` : ""}`;
      });
    return text(lines.join("\n"));
  });

  tool(
    "region_status",
    "Summary for a region (key from regions, a name like 'Tahoe' or 'Cascades', or a state code): speakable first line, then each route's official status and active alerts.",
    z.object({ region: z.string().describe("region key, name or state, e.g. cascades, CO (required)").default("") }),
    async ({ region }, l) => {
      if (!region.trim()) return ask();
      const reg = resolveRegion(region, l.snap);
      if (!reg) return fail(`I don't know a region called "${region}". Regions: ${l.snap.regions.map((r) => r.key).join(", ")}.`);
      const routes = regionRoutes(reg, l.snap);
      const coldKeys = (reg.routes ?? []).filter((k) => (l.snap.cold ?? []).some((c) => c.key === k));
      if (coldKeys.length) demand(env, ctx, "region", reg.key);
      const w = worstOf(routes);
      let first: string;
      if (w) {
        const bad = routes.filter((r) => r.official && r.worst && normStatus(r.worst) !== "none");
        first = bad.length
          ? `${reg.name}: ${bad.slice(0, 3).map((r) => routeSpeakable(r, false, l.snap).replace(/\.$/, "")).join(". ")}.`
          : `${reg.name}: no closures or chain controls on the routes Scout tracks.`;
      } else {
        first = `${reg.name}: Scout has no official chain-control data here yet${reg.alert ? `; ${reg.alert}` : ""}. Check weather.gov and the state 511 site.`;
      }
      if (l.stale) first += ` (${asOf(l.snap)})`;
      const lines = [first];
      if (reg.alert) lines.push(`- Alert: ${reg.alert}`);
      for (const r of routes) lines.push(`- ${r.key} ${r.label}: ${r.official && r.worst != null ? LABEL[normStatus(r.worst)] : "no official feed"}`);
      if (coldKeys.length) lines.push(`- ${coldKeys.length} more route${coldKeys.length > 1 ? "s are" : " is"} warming up (${coldKeys.join(", ")}); ask again in a few minutes.`);
      if (reg.covered !== true) lines.push(`- Coverage: ${reg.covered === "partial" ? "partial; more routes coming" : "coming soon"}.`);
      lines.push(`- Page: ${env.PUBLIC_URL}/r/${pubKey(reg.key)}`);
      return text(lines.join("\n"));
    },
    (a) => a.region.toLowerCase().slice(0, 40),
  );

  tool(
    "road_cameras",
    "Latest usable road-camera images for a pass or route (images attached, plus a public URL each) with the nearest OFFICIAL chain control next to each. To SHOW the driver a live page or build your own HTML camera page, use camera_page instead. Look at each image and judge the road surface yourself (snow, slush, wet, dry, visibility). Official data always overrides images: an image may only make you report conditions worse than official, never better.",
    z.object({
      route_or_pass: z.string().describe("pass name (donner, snoqualmie, eisenhower...) or route key/highway (i90wa, us50tahoe, 'I-70') (required)").default(""),
      limit: z.number().int().min(1).max(MAX_IMAGES).default(4),
    }),
    async ({ route_or_pass, limit }, l) => {
      if (!route_or_pass.trim()) return ask();
      const p = resolvePass(route_or_pass, l.snap);
      let route: Route | null = null;
      let center: number | null = null;
      let label = route_or_pass;
      if (p && p.routes.length) {
        route = l.snap.routes.find((r) => r.key === p.routes[0].route) ?? null;
        center = p.routes[0].mi;
        label = p.name;
      }
      if (!route) {
        route = resolveRoute(route_or_pass, l.snap);
        if (route) label = route.label;
      }
      if (!route) {
        if (p) {
          const rep = passReport(p, l.snap, l.stale);
          if (rep.warming) demand(env, ctx, "route", rep.warming);
          return text(rep.speakable);
        }
        return missing(route_or_pass, l);
      }
      const now = Date.now() / 1000;
      let cams = route.cameras.filter((c) => goodFrame(c) && now - goodFrame(c)!.ts < 3 * 3600);
      if (center != null) {
        const c0 = center;
        cams = cams.filter((c) => c.route_mile != null && Math.abs(c.route_mile - c0) <= 12).sort((a, b) => Math.abs(a.route_mile! - c0) - Math.abs(b.route_mile! - c0));
      } else {
        // spread along the route: sort by mile, then take evenly spaced cameras
        cams.sort((a, b) => (a.route_mile ?? 0) - (b.route_mile ?? 0));
        if (cams.length > limit) {
          const step = cams.length / limit;
          cams = Array.from({ length: limit }, (_, i) => cams[Math.floor(i * step)]);
        }
      }
      cams = cams.slice(0, Math.min(limit, MAX_IMAGES));
      if (!cams.length) return text(`No usable recent camera images for ${label} (night, storm or feed outage). ${routeSpeakable(route, l.stale, l.snap)}`);
      const frames = await Promise.all(cams.map((c) => getFrame(env, goodFrame(c)!.path, ctx).catch(() => null)));
      const content: Content[] = [
        {
          type: "text",
          text:
            `${cams.length} camera${cams.length > 1 ? "s" : ""} for ${label}. ${routeSpeakable(route, l.stale, l.snap)}\n` +
            "Judge each image yourself. OFFICIAL data overrides images: images may only report conditions worse than official, never better. Night, glare or snow on the lens make an image unreliable.",
        },
      ];
      let total = 0;
      cams.forEach((c, i) => {
        const f = goodFrame(c)!;
        const url = frameUrl(env, f.path);
        const fb = frames[i];
        const inline = fb && fb.body.byteLength <= MAX_IMAGE_BYTES && total + fb.body.byteLength <= MAX_TOTAL_IMAGE_BYTES;
        content.push({
          type: "text",
          text:
            `#${i + 1} ${c.name}${c.route_mile != null ? ` (mi ${Math.round(c.route_mile)})` : ""}, ${c.road}: image ${ago(f.ts, now)}${f.flags?.length ? `, flags: ${f.flags.join(",")}` : ""}` +
            `${f.surface && f.surface !== "unknown" ? `, server guess: ${f.surface}` : ""}. ${officialNear(route!, c.route_mile)}. URL: ${url}` +
            (inline ? "" : fb ? " (image too large to attach; open the URL)" : " (image unavailable right now; try the URL)"),
        });
        if (inline) {
          total += fb!.body.byteLength;
          content.push({ type: "image", data: b64(fb!.body), mimeType: fb!.type });
        }
      });
      return { content };
    },
    (a) => a.route_or_pass.toLowerCase().slice(0, 40),
  );

  tool(
    "camera_page",
    "Live road-camera PAGE for the driver, or the links to build your own. Returns page_url (a ready-made drive view: big current image, thumbnails of every camera in route order below to tap through and see ahead, nearest OFFICIAL chain-control status and weather per camera, auto-refresh every 60 s, Tesla-screen friendly) plus a JSON list of cameras with stable latest_image_url (/cam/<id>/latest.jpg, CORS-open, always the newest usable image) and immutable latest_frame_url. To show the driver, open page_url in the browser. To build your own HTML page, put latest_image_url in <img> tags and refresh every 60 s. Images are always the camera's native resolution (never resized; ?w= is ignored); ?format=avif|webp|jpeg|png|original picks the encoding (default: Accept header; the original bytes when a re-encode isn't smaller). Pick ONE of: pass_name (centres on the pass), route, region, camera_ids (comma list), or from_place + to_place for any drive (matched to the nearest route Scout covers). direction: east|west|north|south orders the cameras in the direction of travel. Images are attached only when include_images is true (max 4, native resolution). Official chain controls override what images look like.",
    z.object({
      route: z.string().describe("route key or highway, e.g. i80, us50tahoe, 'I-80'").default(""),
      pass_name: z.string().describe("pass as spoken, e.g. donner, echo summit, snoqualmie").default(""),
      region: z.string().describe("region key or name, e.g. sierra-tahoe, cascades").default(""),
      camera_ids: z.string().describe("comma-separated camera ids from a previous answer").default(""),
      from_place: z.string().describe("drive start town, e.g. 'Reno, NV' (with to_place)").default(""),
      to_place: z.string().describe("drive end town, e.g. 'Sacramento, CA' (with from_place)").default(""),
      direction: z.string().describe("east | west | north | south: order cameras in the direction of travel").default(""),
      max_cameras: z.number().int().min(1).max(40).default(TOOL_MAX),
      include_images: z.boolean().describe("attach up to 4 images at native resolution (default false: URLs only, saves bandwidth)").default(false),
    }),
    async (a) => {
      const q = { route: a.route || undefined, pass: a.pass_name || undefined, region: a.region || undefined, ids: a.camera_ids || undefined, from: a.from_place || undefined, to: a.to_place || undefined, dir: a.direction || undefined };
      const p = await camsPayload(env, ctx, q, a.max_cameras, caller?.driveOk);
      const content: Content[] = [{ type: "text", text: toolText(p) }];
      if (a.include_images) {
        let total = 0;
        for (const c of p.cameras.filter((x) => x.latest_frame_url).slice(0, 4)) {
          const orig = c.latest_frame_url!.split("/f/")[1];
          const ref = orig ? parseFramePath(orig) : null;
          const fb = ref ? await getFrame(env, ref.orig /* native resolution, original bytes */, ctx).catch(() => null) : null;
          if (!fb || fb.body.byteLength > MAX_IMAGE_BYTES || total + fb.body.byteLength > MAX_TOTAL_IMAGE_BYTES) continue;
          total += fb.body.byteLength;
          content.push({ type: "text", text: `Image: ${c.name}` }, { type: "image", data: b64(fb.body), mimeType: fb.type });
        }
      }
      return { content, isError: p.count === 0 && (/^I don't know/.test(p.speakable) || p.speakable === ASK_ROUTE) ? true : undefined, structuredContent: p as unknown as Record<string, unknown> };
    },
    // never log free-text places (could be a home address): only the kind of request or a known key
    (a) => (a.pass_name || a.route || a.region || (a.from_place ? "drive" : "") || (a.camera_ids ? "ids" : "")).toLowerCase().slice(0, 40),
  );

  tool(
    "alerts",
    "Active NWS alerts (winter storm warnings, advisories, wind) along a route or across a region.",
    z.object({ route_or_region: z.string().describe("route key/highway, pass, or region/state, e.g. i70co, cascades, NV (required)").default("") }),
    async ({ route_or_region }, l) => {
      if (!route_or_region.trim()) return ask();
      const reg = l.snap.regions.find((r) => r.key === route_or_region) ?? null;
      const route = reg ? null : resolveRoute(route_or_region, l.snap);
      const region = reg ?? (route ? null : resolveRegion(route_or_region, l.snap));
      const routes = route ? [route] : region ? regionRoutes(region, l.snap) : [];
      if (!routes.length && !region) return missing(route_or_region, l);
      const seen = new Set<string>();
      const lines: string[] = [];
      if (region?.alert) lines.push(`${region.name}: ${region.alert}`);
      for (const r of routes)
        for (const a of r.alerts) {
          const k = `${a.event}|${a.ends}|${a.areas ?? r.key}`;
          if (seen.has(k)) continue;
          seen.add(k);
          lines.push(`- ${a.event} (${r.label}${a.from_mi != null ? `, mi ${a.from_mi}-${a.to_mi}` : ""})${a.ends ? ` until ${ptTime(Date.parse(a.ends) / 1000)}` : ""}${a.headline ? `: ${a.headline.slice(0, 200)}` : ""}`);
        }
      if (!lines.length) lines.push(`No active NWS alerts on the routes Scout tracks for ${route?.label ?? region?.name}.`);
      lines.push(`(${asOf(l.snap)}; source: National Weather Service)`);
      return text(lines.join("\n"));
    },
    (a) => a.route_or_region.toLowerCase().slice(0, 40),
  );

  tool(
    "find_superchargers",
    "Tesla Superchargers along a route (route mile, stalls, max kW), from supercharge.info via Scout.",
    z.object({ route: z.string().describe("route key or highway name, e.g. i80, i70co (required)").default("") }),
    async ({ route }, l) => {
      if (!route.trim()) return ask();
      const r = resolveRoute(route, l.snap);
      if (!r) return missing(route, l);
      const sc = r.superchargers ?? [];
      if (!sc.length) return text(`Scout has no Supercharger list for ${r.label} yet. Use the car's navigation to find chargers.`);
      const lines = [...sc]
        .sort((a, b) => (a.mi ?? 0) - (b.mi ?? 0))
        .map((s) => `- mi ${s.mi ?? "?"}: ${s.name}${s.stalls ? `, ${s.stalls} stalls` : ""}${s.kw ? `, up to ${s.kw} kW` : ""}${s.off_mi ? `, ${s.off_mi} mi off route` : ""}${s.status && s.status !== "OPEN" ? ` (${s.status})` : ""}`);
      return text(`${sc.length} Superchargers along ${r.label}:\n${lines.join("\n")}\nData: supercharge.info.`);
    },
    (a) => a.route.toLowerCase().slice(0, 40),
  );

  tool("data_sources", "Where Scout's data comes from, how fresh it is, and attribution.", z.object({}), async (_a, l) => {
    const lines = l.snap.data_sources.map((d) => `- ${d.name}: ${d.what}${d.url ? ` (${d.url})` : ""}`);
    return text(
      `Scout data sources (${asOf(l.snap)}${l.stale ? ", origin currently unreachable: serving the last good copy" : ""}):\n${lines.join("\n")}\n${l.snap.attribution}\nOfficial 511 information and posted signs always win.`,
    );
  });

  tool(WATCH_TOOL.name, WATCH_TOOL.description, WATCH_TOOL.schema, (a, l) => watchRoute(env, ctx, a, l), (a) => (a.origin || a.destination ? "trip" : a.pass_name ? "pass" : a.region ? "region" : "route")); // kind only: no free-text places in telemetry
  tool(UPDATES_TOOL.name, UPDATES_TOOL.description, UPDATES_TOOL.schema, (a, l) => routeUpdates(env, ctx, a, l), (a) => (a.since ? "cursor" : "history"));

  // ------------------------------------------------------------------ feedback (writes, forwarded to the droplet)
  const writeTool = <A extends z.ZodObject>(name: string, description: string, input: A) => {
    const run = async (args: z.infer<A>) => {
      const t0 = Date.now();
      let ok = false;
      try {
        if (env.FEEDBACK_LIMITER && caller) {
          let allowed = true;
          try {
            allowed = (await env.FEEDBACK_LIMITER.limit({ key: await caller.limitKey })).success;
          } catch {
            allowed = true; // never fail closed on the limiter itself
          }
          if (!allowed) return fail("You've sent several reports in the last minute. Thanks! Please try again in a minute.");
        }
        const body = JSON.stringify({ tool: name, ...args, anon_id: caller ? await caller.anon : undefined });
        const r = await originFetch(env, "/internal/feedback", { method: "POST", headers: { "Content-Type": "application/json" }, body }, 8000);
        const j = (await r.json().catch(() => null)) as { text?: string; error?: string } | null;
        if (r.status === 201 && j?.text) {
          ok = true;
          return text(j.text);
        }
        if ((r.status === 400 || r.status === 429) && j?.error) return fail(j.error);
        return fail(FEEDBACK_FAIL);
      } catch {
        return fail(FEEDBACK_FAIL);
      } finally {
        tel.tool(name, { ok, error_code: ok ? undefined : "tool_error", ms: Date.now() - t0 });
      }
    };
    server.registerTool(name, { description, inputSchema: input, annotations: { ...WRITE, title: name } }, run as never);
    sink?.push({ name, description, input, write: true, run: run as ToolDef["run"] });
  };

  writeTool(
    "report_issue",
    "Report a problem with Scout: something broken, wrong or missing data, or a suggestion. Use it when the driver says Scout is wrong, or when Scout's data looks wrong or is missing. kind: broken | wrong_data | missing_data | suggestion | other. message (up to 1000 chars): what the driver saw vs what Scout said, and when. Never include personal info (names, phone, email, plates, exact home address). route / pass_name / location / camera_id: where, if known. contact: only if the user asks to be contacted. Returns a short spoken confirmation with a reference number.",
    z.object({
      kind: z.enum(FEEDBACK_KINDS).describe(FA.kind),
      message: req("message"),
      route: opt("route"),
      pass_name: opt("pass_name"),
      location: opt("location"),
      camera_id: opt("camera_id"),
      contact: opt("contact"),
    }),
  );

  writeTool(
    "request_route",
    "Ask Scout to cover a drive it doesn't track yet (origin and destination as towns, e.g. 'Reno, NV' to 'Bend, OR'). If Scout already covers it, says which route to ask about and refreshes it. Doesn't add routes automatically: the Scout team reviews requests. name: optional label; why: optional reason (e.g. weekly ski trip). No personal info.",
    z.object({ origin: req("origin"), destination: req("destination"), name: opt("name"), why: opt("why") }),
  );

  writeTool(
    "request_data",
    "Ask Scout to add missing data or coverage, e.g. region_or_state='NV', what='chain controls for Mt Rose NV-431' or 'cameras on US-395'. why: optional reason. No personal info. Returns a short spoken confirmation.",
    z.object({ region_or_state: req("region_or_state"), what: req("what"), why: opt("why") }),
  );

  return server;
}

/** The public tool registry (schemas + handlers) shared by /mcp, the REST API, OpenAPI and /docs. */
export function toolDefs(env: Env, ctx: ExecutionContext, tel: Telemetry, caller?: Caller): ToolDef[] {
  const sink: ToolDef[] = [];
  buildServer(env, ctx, tel, caller, sink);
  return sink;
}

export function mcpFetch(req: Request, env: Env, ctx: ExecutionContext, tel: Telemetry): Promise<Response> {
  // created on first use: only the feedback tools read the caller identity
  let memo: Caller | undefined;
  const make = (): Caller =>
    (memo ??= {
      anon: anonId(req, env),
      limitKey: feedbackKey(env, req),
    });
  const caller: Caller = {
    get anon() {
      return make().anon;
    },
    get limitKey() {
      return make().limitKey;
    },
    driveOk: () => driveMissAllowed(env, req),
  };
  // watch-http.ts: 2025-era events/poll, subscriptions/listen bus, era-aware factory
  return watchMcpFetch(req, env, ctx, (era, bus) =>
    createMcpHandler((c) => buildServer(env, ctx, tel, caller, undefined, c.era ?? era), { responseMode: "json", onerror: (e) => console.warn("mcp", e.message), ...(bus ? { bus } : {}) }),
  );
}

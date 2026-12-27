// OpenGraph cards rendered on the Worker (satori + resvg via workers-og), ported from service/og.py:
// 1200x630, a 2x2 grid of up to 4 real recent camera frames (usable, daytime / normal confidence first, one per
// camera, spread across routes), camera names on the tiles, and a bottom bar with the title, region, "updated h:mm PT"
// and the worst OFFICIAL chain-control badge (grey "Chain data coming soon" when there is no official feed: never a
// false all-clear). Text card when there are no frames. Rendered at most once per OG_FRESH_S per region per colo.
import { ImageResponse } from "workers-og";
import interBold from "../assets/fonts/inter-latin-700-normal.woff";
import interRegular from "../assets/fonts/inter-latin-400-normal.woff";
import { cleanName } from "./camnames";
import { pubKey } from "./cams";
import { getFrame, publicBase } from "./origin";
import { pickFrames, ptTime, regionRoutes, worstOf } from "./status";
import type { Env, Loaded, Route, Status } from "./types";

export const W = 1200;
export const H = 630;
const BAR_H = 150;
export const OG_FRESH_S = 300; // serve without re-rendering for 5 min
const OG_KEEP_S = 3600; // then serve stale (and re-render in the background) for up to an hour
const STATUS_TEXT: Record<Status, string> = {
  "R-1": "Chain control R-1",
  "R-2": "Chain control R-2",
  "R-3": "Chain control R-3",
  HT: "Traffic held",
  CLOSED: "Road closed",
  none: "No chain controls",
};
// shared status palette (--clear, --chain-r1/2/3, --closed in service/region.html, docs.css, cams.html)
const STATUS_COLOR: Record<Status, string> = { none: "#8ad2c3", "R-1": "#ffd27a", "R-2": "#ffa94d", "R-3": "#ff7a3d", HT: "#ff6b6b", CLOSED: "#ff6b6b" };

// workers-og's HTML parser does not decode entities, so text is passed raw with only tag characters removed.
const esc = (s: string): string => s.replace(/[<>]/g, "");

function toB64(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

export interface OgPlan {
  regionName: string | null;
  tiles: { name: string; path: string; ts: number }[];
  status: { status: Status; route: string } | null;
}

/** What goes on the card (pure; easy to test). key = "site" or a region key. Returns null for an unknown region. */
export function planOg(l: Loaded, key: string): OgPlan | null {
  const snap = l.snap;
  let routes: Route[];
  let regionName: string | null = null;
  if (key === "site") routes = snap.routes;
  else {
    const reg = snap.regions.find((r) => pubKey(r.key) === pubKey(key));
    if (!reg) return null;
    routes = regionRoutes(reg, snap);
    regionName = reg.name;
  }
  let picked = pickFrames(routes, 4, 1800);
  if (!picked.length) picked = pickFrames(routes, 4, 3 * 3600);
  const w = worstOf(routes);
  return {
    regionName,
    tiles: picked.map((p) => ({ name: cleanName(p.cam.name) || p.cam.id, path: p.frame.path, ts: p.frame.ts })),
    status: w ? { status: w.status, route: w.route.key } : null,
  };
}

const CELLS: Record<number, [number, number, number, number][]> = {
  1: [[0, 0, W, H - BAR_H]],
  2: [
    [0, 0, W / 2, H - BAR_H],
    [W / 2, 0, W / 2, H - BAR_H],
  ],
  3: [
    [0, 0, W / 2, H - BAR_H],
    [W / 2, 0, W / 2, (H - BAR_H) / 2],
    [W / 2, (H - BAR_H) / 2, W / 2, (H - BAR_H) / 2],
  ],
  4: [
    [0, 0, W / 2, (H - BAR_H) / 2],
    [W / 2, 0, W / 2, (H - BAR_H) / 2],
    [0, (H - BAR_H) / 2, W / 2, (H - BAR_H) / 2],
    [W / 2, (H - BAR_H) / 2, W / 2, (H - BAR_H) / 2],
  ],
};

/** Pixel size of a JPEG, PNG or WebP from its header, or null. */
export function imageSize(b: Uint8Array): { w: number; h: number } | null {
  const u16 = (i: number) => (b[i] << 8) | b[i + 1];
  const le16 = (i: number) => b[i] | (b[i + 1] << 8);
  if (b.length > 24 && b[0] === 0x89 && b[1] === 0x50) return { w: (u16(16) << 16) | u16(18), h: (u16(20) << 16) | u16(22) };
  if (b.length > 30 && b[0] === 0x52 && b[8] === 0x57) {
    const tag = String.fromCharCode(b[12], b[13], b[14], b[15]);
    if (tag === "VP8 ") return { w: le16(26) & 0x3fff, h: le16(28) & 0x3fff };
    if (tag === "VP8L") return { w: 1 + (le16(21) & 0x3fff), h: 1 + (((b[22] >> 6) | (b[23] << 2) | (b[24] << 10)) & 0x3fff) };
    if (tag === "VP8X") return { w: 1 + (b[24] | (b[25] << 8) | (b[26] << 16)), h: 1 + (b[27] | (b[28] << 8) | (b[29] << 16)) };
    return null;
  }
  if (b[0] !== 0xff || b[1] !== 0xd8) return null;
  let i = 2;
  while (i + 9 < b.length) {
    if (b[i] !== 0xff) return null;
    const m = b[i + 1];
    if (m >= 0xc0 && m <= 0xcf && m !== 0xc4 && m !== 0xc8 && m !== 0xcc) return { w: u16(i + 7), h: u16(i + 5) };
    i += 2 + u16(i + 2);
  }
  return null;
}

/** <img> for a w x h tile, matching service/og.py: never downscaled (owner rule: native resolution). A big frame is
 * centre-cropped at 1:1 pixels; only a frame smaller than the tile is scaled up to cover it. */
function tileImg(src: string, w: number, h: number, size: { w: number; h: number } | null | undefined): string {
  if (!size || !size.w || !size.h) return `<img src="${src}" width="${w}" height="${h}" style="width:${w}px;height:${h}px;object-fit:cover" />`;
  const k = Math.max(1, w / size.w, h / size.h);
  const iw = Math.max(w, Math.round(size.w * k));
  const ih = Math.max(h, Math.round(size.h * k));
  const x = Math.floor((w - iw) / 2);
  const y = Math.floor((h - ih) / 2);
  return `<img src="${src}" width="${iw}" height="${ih}" style="position:absolute;left:${x}px;top:${y}px;width:${iw}px;height:${ih}px" />`;
}

export function ogHtml(plan: OgPlan, images: (string | null)[], nowTs = Date.now() / 1000, sizes: ({ w: number; h: number } | null)[] = []): string {
  const tiles = plan.tiles.map((t, i) => ({ ...t, img: images[i], size: sizes[i] })).filter((t) => t.img);
  const gridH = H - BAR_H;
  let top: string;
  if (tiles.length) {
    const cells = CELLS[Math.min(4, tiles.length)];
    top = tiles
      .slice(0, 4)
      .map((t, i) => {
        const [x, y, w, h] = cells[i];
        return `<div style="display:flex;position:absolute;left:${x + 1}px;top:${y + 1}px;width:${w - 2}px;height:${h - 2}px;background:#000;overflow:hidden">
${tileImg(t.img!, w - 2, h - 2, t.size)}
<div style="display:flex;position:absolute;left:8px;bottom:8px;max-width:${w - 26}px;background:#181b1e;border-radius:8px;color:#f1f3f3;font-size:18px;font-weight:700;padding:3px 8px"><span style="overflow:hidden;white-space:nowrap;text-overflow:ellipsis">${esc(t.name)}</span></div>
</div>`;
      })
      .join("");
  } else {
    top = `<div style="display:flex;flex-direction:column;position:absolute;left:60px;top:130px;width:${W - 120}px">
<div style="display:flex;font-size:64px;letter-spacing:-3px;font-weight:700;color:#8ad2c3">Scout</div>
<div style="display:flex;font-size:40px;color:#f1f3f3;margin-top:18px">${esc(plan.regionName ?? "Live winter pass conditions")}</div>
<div style="display:flex;font-size:28px;color:#b5bfc3;margin-top:18px">Chain controls · closures · live road cameras</div></div>`;
  }
  let badge = "";
  if (plan.status || plan.regionName) {
    const [label, color] = plan.status ? [STATUS_TEXT[plan.status.status], STATUS_COLOR[plan.status.status]] : ["Chain data coming soon", "#b5bfc3"];
    badge = `<div style="display:flex;position:absolute;right:32px;top:18px;background:${color};color:#142726;font-size:26px;font-weight:700;padding:5px 16px;border-radius:28px">${esc(label)}</div>`;
  }
  const sub = plan.regionName ?? "Sierra · Cascades · Rockies";
  const updTs = tiles.length ? Math.max(...tiles.map((t) => t.ts)) : nowTs;
  const upd = `updated ${ptTime(updTs).replace(/ AM| PM/, (m) => m.toLowerCase())}`;
  const cams = tiles.length ? tiles.map((t) => t.name).join(", ") : "no recent camera frames";
  return `<div style="display:flex;position:relative;width:${W}px;height:${H}px;background:#213634;font-family:Inter">
${top}
<div style="display:flex;position:absolute;left:0;top:${gridH}px;width:${W}px;height:${BAR_H}px;background:#181b1e">
<div style="display:flex;position:absolute;left:32px;top:16px;font-size:36px;letter-spacing:-1px;font-weight:700;color:#8ad2c3">Scout · Winter road conditions</div>
${badge}
<div style="display:flex;position:absolute;left:32px;top:70px;width:${W - 64}px;font-size:26px;color:#f1f3f3"><span style="overflow:hidden;white-space:nowrap;text-overflow:ellipsis">${esc(`${sub} · ${upd}`)}</span></div>
<div style="display:flex;position:absolute;left:32px;top:110px;width:${W - 64}px;font-size:20px;color:#b5bfc3"><span style="overflow:hidden;white-space:nowrap;text-overflow:ellipsis">${esc(cams)}</span></div>
</div></div>`;
}

export async function renderOg(env: Env, l: Loaded, key: string, ctx?: ExecutionContext): Promise<ArrayBuffer | null> {
  const plan = planOg(l, key);
  if (!plan) return null;
  const got = await Promise.all(
    plan.tiles.map(async (t) => {
      const f = await getFrame(env, t.path, ctx).catch(() => null);
      return f && f.body.byteLength < 1_500_000
        ? { src: `data:${f.type};base64,${toB64(f.body)}`, size: imageSize(new Uint8Array(f.body)) }
        : null;
    }),
  );
  const res = new ImageResponse(ogHtml(plan, got.map((g) => g?.src ?? null), Date.now() / 1000, got.map((g) => g?.size ?? null)), {
    width: W,
    height: H,
    format: "png",
    fonts: [
      { name: "Inter", data: interRegular, weight: 400, style: "normal" },
      { name: "Inter", data: interBold, weight: 700, style: "normal" },
    ],
  });
  return res.arrayBuffer();
}

// ------------------------------------------------------------------ edge-cached handler

const rendering = new Map<string, Promise<ArrayBuffer | null>>();
const cache = (): Cache => (caches as unknown as { default: Cache }).default;

function ogResponse(body: ArrayBuffer | ReadableStream | null, renderedAt: number, hit: string): Response {
  return new Response(body, {
    headers: {
      "Content-Type": "image/png",
      "Cache-Control": `public, max-age=${OG_FRESH_S}, stale-while-revalidate=600`,
      "X-Scout-Rendered-At": String(renderedAt),
      "X-Scout-Cache": hit,
      "Access-Control-Allow-Origin": "*",
    },
  });
}

async function renderAndStore(env: Env, load: () => Promise<Loaded>, key: string, cacheKey: string, ctx: ExecutionContext): Promise<ArrayBuffer | null> {
  const running = rendering.get(cacheKey);
  if (running) return running;
  const p = (async () => {
    const png = await renderOg(env, await load(), key, ctx);
    if (!png) return null;
    const stored = new Response(png, {
      headers: { "Content-Type": "image/png", "Cache-Control": `public, max-age=${OG_KEEP_S}`, "X-Scout-Rendered-At": String(Math.floor(Date.now() / 1000)) },
    });
    ctx.waitUntil(cache().put(cacheKey, stored));
    return png;
  })().finally(() => rendering.delete(cacheKey));
  rendering.set(cacheKey, p);
  return p;
}

/** /og.png, /og.jpg, /og/<region>.png|.jpg -> PNG (the .jpg names are kept as aliases for old links). */
export async function handleOg(env: Env, ctx: ExecutionContext, key: string, load: () => Promise<Loaded>): Promise<Response> {
  const cacheKey = `${publicBase(env)}/og/${pubKey(key)}.png`;
  const hit = await cache().match(cacheKey);
  const now = Math.floor(Date.now() / 1000);
  if (hit) {
    const at = Number(hit.headers.get("X-Scout-Rendered-At") || 0);
    if (now - at < OG_FRESH_S) return ogResponse(hit.body, at, "HIT");
    ctx.waitUntil(renderAndStore(env, load, key, cacheKey, ctx).catch((e) => console.warn("og refresh", e)));
    return ogResponse(hit.body, at, "STALE");
  }
  const png = await renderAndStore(env, load, key, cacheKey, ctx);
  if (!png) return new Response("unknown region", { status: 404 });
  return ogResponse(png, now, "MISS");
}

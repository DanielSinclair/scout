// Ported from service/region.html + service/regions.py (render_region / render_index). Same markup and CSS.
import { framePath } from "../origin";
import { ago, CAR_RELEVANT, goodFrame, LABEL, normStatus, ptDay, RANK, regionRoutes, worstOf } from "../status";
import type { Region, Route, Snapshot, Status } from "../types";

import page from "../../../service/region.html";
import index from "../../../service/regions.html";
import card from "../../../service/region-card.html";
import errorPage from "../../../service/error.html";
import { pubKey, pubPath } from "../cams";
import { cleanName } from "../camnames";

export const esc = (s: unknown): string =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#x27;" })[c]!);

// Python string.Template placeholders. Substitute once so data containing "$" stays literal.
const fill = (template: string, values: Record<string, string>) =>
  template.replace(/\$([a-z_]+)/g, (_, key: string) => values[key]);
const shell = (body: string) => page.replace(/<main>[\s\S]*?<\/main>/, () => "<main>" + body + "</main>");

const OFFLINE_FLAGS = new Set(["camera_offline", "placeholder", "blank"]);
const OLD_FRAME_S = 7200;
const MAX_FRAME_S = 7 * 86400;
const frameAgo = (ts: number, now: number) => (now - ts >= 48 * 3600 ? `${Math.floor((now - ts) / 86400)} days ago` : ago(ts, now));
const UNCHECKED = "Scout checks these routes when someone asks. Ask your assistant about a road to check it now.";
const badge = (st: Status | null): string => (st == null ? '<span class="b s-nodata">Not checked yet</span>' : `<span class="b s-${st}">${esc(LABEL[st])}</span>`);

function staleBanner(snap: Snapshot, stale: boolean): string {
  return stale ? `<div class="stale">Live data is delayed: showing data as of ${esc(ptDay(snap.generated_ts))}.</div>` : "";
}

export function renderRegion(snap: Snapshot, region: Region, base: string, stale: boolean): string {
  const now = Date.now() / 1000;
  const mcpUrl = `${base}/mcp`;
  const routes = regionRoutes(region, snap)
    .map((r) => {
      const status: Status | null = r.official && r.worst != null ? normStatus(r.worst) : null;
      const where: [Status, string][] = [];
      if (status) {
        for (const x of r.chain_controls) {
          const st = normStatus(x.status);
          if (st !== "none" && CAR_RELEVANT.has(x.status)) where.push([st, x.location || x.road || ""]);
        }
        for (const c of r.closures) if (c.active_now && c.full) where.push(["CLOSED", `${c.location}${c.dir ? ` ${c.dir}` : ""}`]);
        where.sort((a, b) => RANK[b[0]] - RANK[a[0]]);
      }
      return { r, status, where };
    })
    .concat(
      (snap.cold ?? [])
        .filter((c) => (region.routes ?? []).includes(c.key))
        .map((c) => ({ r: { key: c.key, label: c.label, checked_ts: null } as unknown as Route, status: null as Status | null, where: [] as [Status, string][] })),
    )
    .sort((a, b) => (b.status == null ? -1 : RANK[b.status]) - (a.status == null ? -1 : RANK[a.status]));
  const worst = worstOf(regionRoutes(region, snap));
  const title = `${region.name} road conditions — Scout`;
  let desc = region.blurb ?? "";
  if (worst) desc = `${LABEL[worst.status]} now. ${desc}`;

  const routesHtml = routes.length && routes.every((x) => x.status == null)
    ? `<p class="soon">${UNCHECKED}</p>` // nothing collected yet: one line, not a table of "Not checked yet"
    : routes.length
    ? `<table><tr><th>Route</th><th>Status</th></tr>${routes
        .map(({ r, status, where }) => {
          const w = where
            .slice(0, 4)
            .map(([st, loc]) => `${esc(st)} ${esc(loc)}`)
            .join("; ");
          const age = r.checked_ts ? `<div class="mut">${esc(ago(r.checked_ts, now))}</div>` : "";
          return `<tr><td><a href="/map?route=${esc(pubKey(r.key))}">${esc(r.label)}</a>${age}</td><td>${badge(status)}${w ? `<div class=mut>${w}</div>` : ""}</td></tr>`;
        })
        .join("")}</table>`
    : '<p class="soon">Official chain-control feeds for this region are coming soon.</p>';

  // cameras: newest usable frame per camera in the last 2 h, not frozen; daytime / normal confidence first
  const seen = new Set<string>();
  // offline: the newest poll is an offline card / blank (show "Camera offline" + last good image age, not the photo);
  // old: last good image older than 2 h (muted, "Last image 3 days ago"). Same rules as service/regions.py.
  const frames: { name: string; road: string; ts: number; path: string; surface?: string | null; night: boolean; low: boolean; offline: boolean; old: boolean }[] = [];
  for (const r of regionRoutes(region, snap))
    for (const c of r.cameras) {
      const f = goodFrame(c);
      if (!f || seen.has(c.id) || now - f.ts > MAX_FRAME_S || !framePath(f.path)) continue;
      seen.add(c.id);
      const offline = (c.latest_frame?.flags ?? []).some((x) => OFFLINE_FLAGS.has(x));
      frames.push({ name: cleanName(c.name) || c.id, road: c.road, ts: f.ts, path: f.path, surface: f.surface, night: f.flags.includes("night"), low: f.confidence === "low", offline, old: now - f.ts > OLD_FRAME_S });
    }
  frames.sort((a, b) => Number(a.offline) - Number(b.offline) || Number(a.old) - Number(b.old) || Number(a.night) - Number(b.night) || Number(a.low) - Number(b.low) || b.ts - a.ts);
  const covered = region.covered;
  let camsHtml: string;
  if (frames.length) {
    camsHtml = `<div class="grid">${frames
      .slice(0, 8)
      .map((f) => {
        const surf = f.surface && f.surface !== "unknown" ? ` · ${esc(f.surface)}` : "";
        const url = esc(`${base}/f/${pubPath(f.path)}`);
        const when = f.old || f.offline ? `Last image ${frameAgo(f.ts, now)}` : frameAgo(f.ts, now);
        const pic = f.offline ? '<div class="offline">Camera offline</div>' : `<a href="${url}"><img loading="lazy" src="${url}" alt="${esc(f.name)} camera"></a>`;
        return `<figure${f.old || f.offline ? " class=old" : ""}>${pic}<figcaption>${esc(f.name)}<div class="mut">${esc(f.road)} · ${esc(when)}${surf}</div></figcaption></figure>`;
      })
      .join("")}</div>`;
  } else if (covered === false) camsHtml = '<p class="soon">Coming soon — camera data sources for this region are being added.</p>';
  else camsHtml = '<p class="soon">No recent usable camera frames (night, storm or feed outage). Check back shortly.</p>';

  const passes = (region.passes ?? []).map((p) => {
    const rr = routes.find((x) => x.r.key === p.route);
    return `<li><strong>${esc(p.name)}</strong> ${rr ? badge(rr.status) : ""}<a href="/map?at=${p.lat},${p.lon}&amp;z=11">View on map →</a></li>`;
  });
  const passesHtml = passes.length ? `<ul class="passes">${passes.join("")}</ul>` : '<p class="mut">—</p>';
  const coverageHtml =
    covered === false
      ? '<p class="soon"><strong>Coming soon.</strong> Data sources for this region are being added; the alert summary above is from the National Weather Service.</p>'
      : covered === "partial"
        ? '<p class="soon">Partial coverage: some routes and cameras in this region are still being added.</p>'
        : "";
  const slug = pubKey(region.key);
  return fill(page, {
    title: esc(title), description: esc(desc), url: esc(`${base}/r/${slug}`), og_image: esc(`${base}/og/${slug}.jpg`),
    name: esc(region.name), blurb: esc(region.blurb), slug: esc(slug),
    alert_html: staleBanner(snap, stale) + (region.alert ? `<div class="alert">${esc(region.alert)}</div>` : ""),
    coverage_html: coverageHtml, routes_html: routesHtml, cams_html: camsHtml, passes_html: passesHtml,
    mcp_url: esc(mcpUrl), updated: esc(ptDay(snap.generated_ts)),
    questions_html: (region.questions ?? []).map(q => `<li>“${esc(q)}”</li>`).join(""),
  });
}

/** Card strip, same markup as service/regions.py status_strip: coloured dot + words, cameras, alerts. */
export function statusStrip(worst: Status | null, cams: number, alerts: number): string {
  const words = worst == null ? "Not checked yet" : LABEL[worst];
  const cam = cams ? `${cams} camera${cams === 1 ? "" : "s"}` : "No cameras yet";
  const al = alerts ? `${alerts} active alert${alerts === 1 ? "" : "s"}` : "No active alerts";
  return `<span class="st s-${esc(worst ?? "nodata")}"><span class="dot" aria-hidden="true"></span>${esc(words)}</span><span>${esc(cam)}</span><span${alerts ? " class=al" : ""}>${esc(al)}</span>`;
}

function regionSummary(snap: Snapshot, region: Region, nowMs = Date.now()): { worst: Status | null; cams: number; alerts: number } {
  const rs = regionRoutes(region, snap);
  const cams = new Set(rs.flatMap((r) => r.cameras.map((c) => c.id))).size;
  const alerts = new Set(
    rs.flatMap((r) => r.alerts).filter((a) => !a.ends || !(Date.parse(a.ends) < nowMs)).map((a) => a.headline || a.event).filter(Boolean),
  ).size;
  return { worst: worstOf(rs)?.status ?? null, cams, alerts };
}

export function renderIndex(snap: Snapshot, base: string): string {
  const cards = snap.regions.filter(r => r.active !== false).map(r => {
    const tag = r.covered === true ? "" : r.covered === "partial" ? " · partial coverage" : " · coming soon";
    const sm = regionSummary(snap, r);
    return fill(card, {slug: esc(pubKey(r.key)), name: esc(r.name), summary: esc((r.alert ?? "") + tag), status_html: statusStrip(sm.worst, sm.cams, sm.alerts)});
  }).join("");
  return fill(shell(index), {
    cards: cards || "<p>No active storm regions.</p>", title: "Winter storm regions — Scout",
    description: "Live chain controls, closures and road cameras where winter weather is active now.",
    url: esc(base + "/routes"), og_image: esc(base + "/og.jpg"),
  });
}

export function renderError(base: string, unavailable = false): string {
  const heading = unavailable ? "Scout is temporarily unavailable" : "Page not found";
  const message = unavailable
    ? 'Check <a href="https://quickmap.dot.ca.gov/">Caltrans QuickMap</a>, your state 511 site and <a href="https://www.weather.gov/">weather.gov</a>.'
    : "Try the live map or choose a region to check current road conditions.";
  return fill(shell(errorPage), {title: heading + " — Scout", heading, message,
    description: heading, url: esc(base + "/routes"), og_image: esc(base + "/og.jpg")});
}

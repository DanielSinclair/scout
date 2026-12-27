// Docs and Markdown routes: /docs(.md), /api/v1/openapi.json, /llms.txt, /llms-full.txt, /mcp/server-card,
// /robots.txt, every page as Markdown (<path>.md or Accept: text/markdown), and the rel="alternate" Link header on
// HTML pages. Markdown is generated from the snapshot and the tool registry, never scraped from HTML.
import { skillMd } from "./templates/skill";
import { pubKey } from "./cams";
import { routesPage } from "./routeboard";
import { mdToHtml } from "./mdhtml";
import { landingHtml } from "./templates/landing";
import areas from "../../config/regions.json";
import { agentsMarkdown, docsHtml, docsMarkdown, liveExamples, llmsTxt, serverCard } from "./docs";
import { type ToolDef, toolDefs } from "./mcp";
import { openapi } from "./openapi";
import { getSnapshot, publicBase } from "./origin";
import { API_PREFIX, CORS, STALE_NOTE } from "./rest";
import { signLines } from "./sign";
import { LABEL, regionRoutes, resolveRegion, worstOf } from "./status";
import type { Telemetry } from "./telemetry";
import type { Env, Loaded } from "./types";

// docs examples and Markdown pages run tools server-side: never counted as tool calls
const NOOP_TEL: Telemetry = { capture() {}, tool() {}, event() {}, extend() {}, observeMcp() {}, observe() {}, flush() {}, queued: [] } as unknown as Telemetry;
const DOCS_TTL_S = 300;
const MD_TTL_S = 60;
const cache = (): Cache => (caches as unknown as { default: Cache }).default;

const unescape = (s: string) => s.replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#39;/g, "'");

/** Every assistant's setup steps from the landing page's setup block (the steps' one source). Mirrors rest_api.setup_md. */
export function setupMarkdown(page: string, base: string): string {
  const out = ["## Set up your assistant", "", `Add \`${base}/mcp\` as a remote MCP connector (Streamable HTTP, no sign-in).`, ""];
  for (const [, name, raw] of page.matchAll(/<div class="steps" id="setup-[a-z-]+"><h3>(.*?)<\/h3>([\s\S]*?)\n    <\/div>/g)) {
    const body = raw.replace(/<a [^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/g, (_m, u: string, t: string) => `[${t.replace(/<[^>]+>/g, "").trim()}](${u})`).replace(/<\/?b>/g, "**");
    const items = [...body.matchAll(/<li>([\s\S]*?)<\/li>/g)].map((m) => m[1].replace(/<[^>]+>/g, "").trim());
    const lines = items.length ? items.map((x, i) => `${i + 1}. ${x}`) : body.replace(/<[^>]+>/g, "\n").split("\n").map((x) => x.trim()).filter(Boolean);
    out.push(`### ${unescape(name)}`, "", ...lines.map(unescape), "");
  }
  return out.join("\n");
}

/** HTML pages that have a Markdown twin: path -> .md path. */
export function mdPathFor(p: string): string | null {
  if (p === "/" || p === "/index.html") return "/index.md";
  if (["/docs", "/docs/", "/map", "/routes", "/routes/", "/cams", "/cams/"].includes(p)) return `${p.replace(/\/$/, "")}.md`;
  const r = p.match(/^\/r\/([a-z0-9-]{1,64})\/?$/);
  return r ? `/r/${r[1]}.md` : null;
}

/** Does the client prefer Markdown? (Accept names text/markdown with a q at least as high as text/html.) */
export function wantsMarkdown(req: Request): boolean {
  const accept = req.headers.get("Accept") || "";
  let mdQ = -1;
  let htmlQ = -1;
  for (const part of accept.split(",")) {
    const [t, ...params] = part.trim().split(";");
    const tt = t.trim().toLowerCase();
    const qp = params.find((x) => x.trim().startsWith("q="));
    const v = qp ? Number(qp.trim().slice(2)) : 1;
    if (tt === "text/markdown" || tt === "text/x-markdown") mdQ = Math.max(mdQ, v);
    else if (tt === "text/html") htmlQ = Math.max(htmlQ, v);
    else if (tt === "text/*" || tt === "*/*") htmlQ = Math.max(htmlQ, v - 0.001); // wildcards favour HTML (browsers)
  }
  return mdQ > 0 && mdQ >= htmlQ;
}

function md(body: string, ttl = MD_TTL_S, status = 200, canonical?: string): Response {
  const h: Record<string, string> = {
    "Content-Type": "text/markdown; charset=utf-8",
    "Cache-Control": `public, max-age=${ttl}`,
    "Access-Control-Allow-Origin": "*",
    Vary: "Accept",
    "X-Content-Type-Options": "nosniff",
  };
  if (canonical) h.Link = `<${canonical}>; rel="canonical"; type="text/html"`;
  return new Response(body, { status, headers: h });
}

async function cached(env: Env, ctx: ExecutionContext, key: string, make: () => Promise<Response>): Promise<Response> {
  const k = `${publicBase(env)}/__scout/site${key}`;
  const hit = await cache().match(k);
  if (hit) return new Response(hit.body, hit);
  const res = await make();
  if (res.status === 200) ctx.waitUntil(cache().put(k, res.clone()));
  return res;
}

const staleLine = (l: Loaded): string => (l.stale ? `\n> **Stale data:** ${STALE_NOTE}\n` : "");
const asOfLine = (l: Loaded): string => `Data as of ${l.snap.generated_at}${l.stale ? " (stale: treat as unknown)" : ""}.`;

async function runTool(defs: ToolDef[], name: string, args: Record<string, unknown>): Promise<string | null> {
  const d = defs.find((x) => x.name === name);
  if (!d) return null;
  const parsed = d.input.safeParse(args);
  if (!parsed.success) return parsed.error.issues.map((i) => i.message).join("; ");
  const r = await d.run(parsed.data as Record<string, unknown>);
  return r.content
    .map((c) => (c.type === "text" ? c.text : ""))
    .filter(Boolean)
    .join("\n\n");
}

// ------------------------------------------------------------------ Markdown pages

function signTable(l: Loaded): string[] {
  if (l.stale) return ["Pass status is hidden while Scout's data is stale: treat every pass as unknown and check the state 511 site."];
  const lines = signLines(l.snap);
  if (!lines.length) return ["No official pass data right now. Check the state 511 site."];
  return ["| pass | road | status |", "|---|---|---|", ...lines.map((s) => `| ${s.pass} | ${s.route} | ${s.text} |`)];
}

export function indexMd(base: string, l: Loaded): string {
  return [
    "# Scout",
    "",
    "> Winter road conditions for your assistant: chain controls and closures, road cameras, storm alerts and forecasts at the passes. Free and open source. Ask Grok, ChatGPT or Claude about a drive.",
    "",
    `Add Scout to your assistant as a remote MCP connector (no sign-in): \`${base}/mcp\`. Setup steps for each assistant: [docs](${base}/docs.md#connect).`,
    "",
    "## Passes now",
    "",
    ...signTable(l),
    "",
    asOfLine(l),
    "",
    "## Ask things like",
    "",
    '- "Do I need chains on Donner right now?"',
    '- "Show me the cameras on Echo Summit."',
    '- "Any winter storm warnings for the Cascades tonight?"',
    '- "Is US-50 open to South Lake Tahoe?"',
    "",
    "## More",
    "",
    `- [Live map](${base}/map.md)`,
    `- [Routes](${base}/routes.md)`,
    `- [Docs: MCP tools and REST API](${base}/docs.md)`,
    `- [llms.txt](${base}/llms.txt)`,
    "",
    "Official chain controls, closures and road signs always win. Scout can be wrong or stale.",
    "",
  ].join("\n");
}

export function regionsMd(base: string, l: Loaded): string {
  const rows = l.snap.regions
    .filter((r) => r.active !== false)
    .map((r) => {
      const w = worstOf(regionRoutes(r, l.snap));
      const cov = r.covered === true ? "covered" : r.covered === "partial" ? "partial" : "coming soon";
      const worst = l.stale ? "unknown (stale)" : w ? `${LABEL[w.status]} (${w.route.label})` : "no official data";
      return `| [${r.name}](${base}/r/${pubKey(r.key)}.md) | ${cov} | ${worst} | ${(r.alert ?? "").replace(/\|/g, "/")} |`;
    });
  return ["# Scout regions", staleLine(l), "| region | coverage | worst official now | alert |", "|---|---|---|---|", ...rows, "", asOfLine(l), ""].join("\n");
}

export async function regionMd(base: string, l: Loaded, defs: ToolDef[], key: string): Promise<string | null> {
  const reg = l.snap.regions.find((r) => pubKey(r.key) === key) ?? null;
  if (!reg) return null;
  const st = await runTool(defs, "region_status", { region: reg.key });
  const passes = (reg.passes ?? []).map((p) => `- ${p.name}${p.route ? ` (${p.route})` : ""}`);
  const s = pubKey(reg.key);
  return [
    `# ${reg.name}`,
    "",
    reg.blurb ?? "",
    staleLine(l),
    "## Now",
    "",
    st ?? "Scout couldn't load this region right now.",
    "",
    ...(passes.length ? ["## Passes", "", ...passes, ""] : []),
    "## Cameras",
    "",
    `[Live cameras](${base}/cams?region=${s}) · Markdown: [/cams.md?region=${s}](${base}/cams.md?region=${s})`,
    "",
    ...((reg.questions ?? []).length ? ["## Ask Scout", "", ...(reg.questions ?? []).map((q) => `- "${q}"`), ""] : []),
    asOfLine(l),
    "",
    `[All routes](${base}/routes.md)`,
    "",
  ].join("\n");
}

export async function mapMd(base: string, l: Loaded, defs: ToolDef[]): Promise<string> {
  const routes = await runTool(defs, "list_routes", {});
  return [
    "# Scout live map",
    "",
    `The [interactive map](${base}/map) shows tracked routes, chain controls, closures and cameras. This is its text summary.`,
    staleLine(l),
    "## Passes",
    "",
    ...signTable(l),
    "",
    "## Routes",
    "",
    "```text",
    routes ?? "Scout couldn't load routes right now.",
    "```",
    "",
    asOfLine(l),
    "",
  ].join("\n");
}

/** /cams.md?pass=donner etc.: camera_page's text for the same query the drive view takes. */
export async function camsMd(base: string, l: Loaded, defs: ToolDef[], url: URL): Promise<string> {
  const g = (k: string) => (url.searchParams.get(k) || "").slice(0, 120);
  const args: Record<string, unknown> = {
    route: g("route"),
    pass_name: g("pass"),
    region: g("region"),
    camera_ids: (url.searchParams.get("ids") || "").slice(0, 2000),
    from_place: g("from"),
    to_place: g("to"),
    direction: g("dir"),
  };
  const max = Number(url.searchParams.get("max"));
  if (max >= 1 && max <= 40) args.max_cameras = Math.floor(max);
  const text = await runTool(defs, "camera_page", args);
  return [
    "# Scout road cameras",
    staleLine(l),
    text ?? "Scout couldn't load cameras right now.",
    "",
    `Pick cameras with ?pass=, ?route=, ?region=, ?ids= or ?from=&to= (and ?dir=east|west|north|south). Image sizes and formats: [docs](${base}/docs.md#camera-pages-and-images). Official chain controls override what images look like.`,
    "",
  ].join("\n");
}

// ------------------------------------------------------------------ router

async function docsMd(env: Env, ctx: ExecutionContext, defs: ToolDef[]): Promise<string> {
  const loaded = await getSnapshot(env, ctx).catch(() => null);
  const examples = loaded ? await liveExamples(defs) : {};
  return docsMarkdown({ base: publicBase(env), defs, loaded, examples });
}

function robots(base: string): string {
  return [
    "User-agent: *",
    "Allow: /",
    "Allow: /llms.txt",
    "Allow: /llms-full.txt",
    "Allow: /docs",
    `Allow: ${API_PREFIX}/openapi.json`,
    "Disallow: /admin/",
    "Disallow: /mcp",
    "Disallow: /internal/",
    "",
    `Sitemap: ${base}/sitemap.xml`,
    `# Docs for LLMs: ${base}/llms.txt`,
    "",
  ].join("\n");
}

/** Owns docs / Markdown / llms routes; null for anything else. Call before the page routes. */
export async function siteFetch(req: Request, env: Env, ctx: ExecutionContext, url: URL): Promise<Response | null> {
  if (req.method !== "GET" && req.method !== "HEAD") return null;
  const p = url.pathname;
  const base = publicBase(env);
  const defs = () => toolDefs(env, ctx, NOOP_TEL);

  if (p === "/regions" || p === "/regions/") return Response.redirect(base + "/routes",301);
  if (p === "/routes" || p === "/routes/" || p === "/routes.json" || p === "/routes.md")
    return routesPage(req,env,ctx,p.startsWith("/routes.") ? p : wantsMarkdown(req) ? "/routes.md" : "/routes");
  if (p === "/sitemap.xml") {
    const links = ["/","/map","/routes","/cams","/docs", ...areas.regions.map(r => "/r/"+pubKey(r.key))];
    return new Response(`<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">${links.map(path=>"<url><loc>"+base+path+"</loc></url>").join("")}</urlset>`, {headers:{"Content-Type":"application/xml"}});
  }
  if (p === "/" && !wantsMarkdown(req)) return cached(env,ctx,"/home.html",async () => new Response(
    landingHtml(base).replace("<!--AGENTS-->", () => mdToHtml(agentsMarkdown(base,defs())).html),
    {headers:{"Content-Type":"text/html; charset=utf-8","Cache-Control":"public, max-age=600","X-Content-Type-Options":"nosniff"}}));
  if (p === "/robots.txt") return new Response(robots(base), { headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=86400" } });
  if (p === `${API_PREFIX}/openapi.json`) return Response.json(openapi(defs(), base), { headers: { ...CORS, "Cache-Control": "public, max-age=3600" } });
  if (p === "/mcp/server-card" || p === "/.well-known/mcp/server-card.json" || p === "/.well-known/mcp.json")
    return Response.json(serverCard(base), { headers: { ...CORS, "Cache-Control": "public, max-age=3600",
      ...(p === "/.well-known/mcp.json" ? {} : { "Content-Type": "application/mcp-server-card+json" }) } });
  if (p === "/.well-known/ard.json" || p === "/.well-known/ai-catalog.json")
    return Response.json({ entries: [{ type: "application/mcp-server-card+json", url: `${base}/mcp/server-card`, name: "Scout",
      description: (serverCard(base) as { description?: string }).description ?? "" }] }, { headers: { ...CORS, "Cache-Control": "public, max-age=3600" } });
  if (p === "/llms.txt") return md(llmsTxt(base, defs()), 3600);
  if (p === "/skill.md") return md(skillMd(base), 3600);
  if (p === "/docs/api" || p === "/docs/mcp") return Response.redirect(`${base}/docs#${p === "/docs/api" ? "rest-api" : "mcp-tools"}`, 301);

  let mdPath: string | null = p.endsWith(".md") || p === "/llms-full.txt" ? p : null;
  if (mdPath === "/.md") mdPath = "/index.md";
  if (!mdPath && wantsMarkdown(req)) mdPath = mdPathFor(p); // content negotiation on the HTML path itself
  if (!mdPath && (p === "/docs" || p === "/docs/"))
    return cached(
      env,
      ctx,
      "/docs.html",
      async () =>
        new Response(docsHtml(await docsMd(env, ctx, defs()), base), {
          headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": `public, max-age=${DOCS_TTL_S}`, Vary: "Accept", "X-Content-Type-Options": "nosniff" },
        }),
    );
  if (!mdPath) return null;

  const canonical = mdPath === "/index.md" ? `${base}/` : `${base}${mdPath.replace(/\.md$/, "")}`;
  if (mdPath === "/docs.md" || mdPath === "/llms-full.txt")
    return cached(env, ctx, mdPath, async () => {
      let body = await docsMd(env, ctx, defs());
      if (mdPath === "/llms-full.txt") {
        const l = await getSnapshot(env, ctx).catch(() => null);
        if (l) body += `\n\n---\n\n${indexMd(base, l)}\n\n---\n\n${regionsMd(base, l)}`;
      }
      return md(body, DOCS_TTL_S, 200, mdPath === "/docs.md" ? canonical : undefined);
    });

  const known = ["/index.md", "/map.md", "/regions.md", "/cams.md"].includes(mdPath) || /^\/r\/[a-z0-9_-]{1,64}\.md$/.test(mdPath);
  if (!known) return null;
  if (mdPath === "/index.md") {
    const snapshot = await getSnapshot(env, ctx).catch(() => null);
    const intro = snapshot ? indexMd(base, snapshot) : `# Scout\n\nLive reports unavailable. Connect at ${base}/mcp.\n`;
    return md(intro + "\n" + setupMarkdown(landingHtml(base), base) + "\n" + agentsMarkdown(base, defs()), snapshot && !snapshot.stale ? MD_TTL_S : 15, 200, canonical);
  }
  const l = await getSnapshot(env, ctx);
  const ttl = l.stale ? 15 : MD_TTL_S;
  if (mdPath === "/regions.md") return md(regionsMd(base, l), ttl, 200, canonical);
  if (mdPath === "/map.md") return md(await mapMd(base, l, defs()), ttl, 200, canonical);
  if (mdPath === "/cams.md") return md(await camsMd(base, l, defs(), url), 30, 200, `${base}/cams${url.search}`);
  const key = mdPath.slice(3, -3);
  if (key.includes("_")) return Response.redirect(`${base}/r/${pubKey(key)}.md`, 301); // public URLs use hyphens
  const body = await regionMd(base, l, defs(), key);
  if (body == null) {
    const near = resolveRegion(key.replace(/-/g, " "), l.snap);
    return md(`# Not found\n\nUnknown region "${key}".${near ? ` Did you mean [${near.name}](${base}/r/${pubKey(near.key)}.md)?` : ""} See [all routes](${base}/routes.md).\n`, 60, 404);
  }
  return md(body, ttl, 200, canonical);
}

/** Adds `Link: <….md>; rel="alternate"; type="text/markdown"` to HTML page responses (no page markup changes). */
export function withMarkdownLink(req: Request, res: Response, env: Env): Response {
  const url = new URL(req.url);
  const alt = mdPathFor(url.pathname);
  if (!alt || !(res.headers.get("Content-Type") || "").includes("text/html") || res.status >= 300) return res;
  const out = new Response(res.body, res);
  out.headers.append("Link", `<${publicBase(env)}${alt}${alt === "/cams.md" ? url.search : ""}>; rel="alternate"; type="text/markdown"`);
  const vary = out.headers.get("Vary");
  if (!vary?.toLowerCase().includes("accept")) out.headers.set("Vary", vary ? `${vary}, Accept` : "Accept");
  return out;
}

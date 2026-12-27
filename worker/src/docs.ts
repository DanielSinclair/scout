// /docs (HTML + Markdown), /llms.txt, /llms-full.txt and the MCP server card. Generated from the tool registry
// (toolDefs), config/rest_api.json (via rest.ts) and the live snapshot, so the docs list exactly what /mcp and
// /api/v1 serve. The HTML is rendered from the same Markdown (mdhtml.ts).
import { SUPPORTED_PROTOCOL_VERSIONS } from "@modelcontextprotocol/server";
import { FORMATS, FORMATS_DOC } from "./cams";
import table from "../../config/rest_api.json";
import docsCss from "../../service/static/docs.css";
import { mdToHtml } from "./mdhtml";
import type { ToolDef } from "./mcp";
import { STALE_AFTER_S } from "./origin";
import { API_PREFIX, coverage, endpoints, FRESH_MAX_AGE_S, inputSchema, type JsonSchema, STALE_MAX_AGE_S, toolSlug } from "./rest";
import { STALE_OFFICIAL_S } from "./status";
import type { Loaded } from "./types";

export const REPO_URL = "https://github.com/DanielSinclair/scout";
export const PROTOCOL_VERSIONS: string[] = [...SUPPORTED_PROTOCOL_VERSIONS];

/** Example arguments per tool (config/rest_api.json, shared with the droplet); others fall back to schema defaults. */
export const EXAMPLES: Record<string, Record<string, unknown>> = table.examples;
/** Never run while building docs: writes, and tools whose state lives in Durable Objects. */
export const NO_LIVE_EXAMPLE = new Set(["report_issue", "request_route", "request_data", "watch_route", "route_updates"]);

const CONNECT = (base: string) => `No account and no key. Add this URL as a remote MCP server (Streamable HTTP, no authentication):

\`\`\`
${base}/mcp
\`\`\`

- **Grok:** Connect apps → Add a custom connector → Remote MCP (HTTPS), URL above, Authentication: None. Then ask: "Using Scout, is I-80 over Donner open?"
- **ChatGPT:** Settings → Apps & Connectors → Advanced settings → Developer mode on. Create a connector named Scout with the URL above and No authentication, then pick Scout from the tools menu (+ → More → Scout).
- **Claude (claude.ai, desktop, mobile):** Settings → Connectors → Add custom connector. Name Scout, URL above, leave OAuth empty, then enable it for a chat.
- **Claude Code:** \`claude mcp add --transport http scout ${base}/mcp\`
- **Any other MCP client:** Streamable HTTP at \`${base}/mcp\`, no auth. Quick check: \`curl -s ${base}/health\`

See the [setup steps on the home page](${base}/) for each assistant. Clients cache the tool list when you add the connector: after a Scout update, refresh or re-add it to see new tools.`;

// ------------------------------------------------------------------ helpers

/** Public one-line summary: first whole sentence ("e.g." doesn't end one), no code ticks or shouting. Mirrors rest_api.summary. */
export const firstSentence = (s: string): string =>
  s.replace(/\s+/g, " ").trim().split(/(?<=[.!?])(?<!\b(?:e\.g|i\.e|vs|Mt|St|etc)\.)\s+(?=[A-Z("'])/)[0].replace(/`/g, "").replace(/\bONE\b/g, "one").trim();

const truncate = (s: string, lines = 14, chars = 1200): string => {
  let t = s.split("\n").slice(0, lines).join("\n");
  if (t.length > chars) t = `${t.slice(0, chars)}…`;
  return t.length < s.length ? `${t}\n… (truncated)` : t;
};

/** Text safe inside Markdown (no raw <tags>, which renderers swallow) and inside a table cell. */
const plain = (s: string): string => s.replace(/<([^<>\n]{1,40})>/g, "[$1]");
const cell = (s: unknown): string => plain(String(s ?? "")).replace(/\|/g, "\\|").replace(/\n/g, " ");

function typeOf(s: JsonSchema): string {
  if (s.enum) return s.enum.map((x) => JSON.stringify(x)).join(" \\| ");
  const t = Array.isArray(s.type) ? s.type.join(" \\| ") : (s.type ?? "any");
  return s.minimum != null || s.maximum != null ? `${t} (${s.minimum ?? ""}–${s.maximum ?? ""})` : t;
}

export function exampleArgs(def: ToolDef): Record<string, unknown> {
  const ex = EXAMPLES[def.name];
  if (ex) return ex;
  const out: Record<string, unknown> = {};
  for (const [k, s] of Object.entries(inputSchema(def).properties ?? {})) if (s.default !== undefined && s.default !== "") out[k] = s.default;
  return out;
}

/** The REST URL for a tool call (friendly path when there is one), for curl examples. */
export function restExample(def: ToolDef, base: string, defs: ToolDef[]): { method: "GET" | "POST"; url: string; body?: Record<string, unknown> } {
  const args = { ...exampleArgs(def) };
  const ep = endpoints(defs).find((e) => e.tool === def.name);
  const method = ep?.method ?? (def.write ? "POST" : "GET");
  let path = ep?.path ?? `${API_PREFIX}/tools/${toolSlug(def.name)}`;
  for (const k of ep?.pathParams ?? []) {
    path = path.replace(`{${k}}`, encodeURIComponent(String(args[k] ?? "").replace(/_/g, "-")));
    delete args[k];
  }
  if (method === "POST") return { method, url: `${base}${path}`, body: args };
  const q = new URLSearchParams(Object.entries(args).map(([k, v]) => [k, String(v)]));
  return { method, url: `${base}${path}${q.size ? `?${q}` : ""}` };
}

export function curl(ex: ReturnType<typeof restExample>): string {
  return ex.method === "POST"
    ? `curl -s -X POST '${ex.url}' \\\n  -H 'Content-Type: application/json' \\\n  -d '${JSON.stringify(ex.body).replace(/'/g, "'\\''")}'`
    : `curl -s '${ex.url}'`;
}

/** Run each read tool once with its example arguments (for the docs' example responses). Never throws. */
export async function liveExamples(defs: ToolDef[]): Promise<Record<string, string>> {
  const out: Record<string, string> = {};
  await Promise.all(
    defs
      .filter((d) => !d.write && !NO_LIVE_EXAMPLE.has(d.name))
      .map(async (d) => {
        try {
          const parsed = d.input.safeParse(exampleArgs(d));
          if (!parsed.success) return;
          const r = await d.run(parsed.data as Record<string, unknown>);
          out[d.name] = r.content.map((c) => (c.type === "text" ? c.text : `[image ${c.mimeType}]`)).join("\n");
        } catch {
          /* example omitted */
        }
      }),
  );
  return out;
}

/** Short human summaries for the tool table (the full model-facing description stays in each section). */
const SUMMARY: Record<string, string> = {
  pass_status: "One pass right now: closures, chain controls, weather. Answers \"do I need chains?\"",
  route_status: "Official conditions along one route",
  list_routes: "Every route Scout tracks, with its worst official status",
  regions: "Regions with winter weather now and how well Scout covers each",
  region_status: "Summary for a region or state",
  road_cameras: "Recent camera images for a pass or route, next to the nearest official control",
  camera_page: "A live camera page to open, or image links to build your own",
  alerts: "Active NWS alerts along a route or across a region",
  find_superchargers: "Tesla Superchargers along a route",
  data_sources: "Where the data comes from, freshness and attribution",
  watch_route: "Start watching a drive; returns a watch id and a cursor",
  route_updates: "What changed on a watched drive since your cursor",
  report_issue: "Report wrong or missing data, or something broken",
  request_route: "Ask Scout to cover a new drive",
  request_data: "Ask Scout to add missing data or coverage",
};

/** Fallback help for parameters whose schema has no description. */
const PARAM_HELP: Record<string, string> = {
  limit: "how many cameras (images attached, up to 6)",
  max_cameras: "how many cameras to list (1–40)",
  kind: "what kind of report: broken, wrong_data, missing_data, suggestion or other",
};

// ------------------------------------------------------------------ the docs (Markdown)

export interface DocsInput {
  base: string;
  defs: ToolDef[];
  loaded: Loaded | null;
  examples: Record<string, string>;
}

function toolSection(def: ToolDef, d: DocsInput): string {
  const schema = inputSchema(def);
  const props = Object.entries(schema.properties ?? {});
  const req = new Set(schema.required ?? []);
  const args = exampleArgs(def);
  const rest = restExample(def, d.base, d.defs);
  const lines = [`### ${def.name}`, "", plain(def.description), ""];
  const kind = def.write ? "**Writes:** files a report (5 per minute per client)." : def.name === "watch_route" ? "**Creates a watch** (Scout keeps no account; keep the returned cursor)." : "**Read-only.**";
  lines.push(`${kind} REST: \`${rest.method} ${rest.url.replace(d.base, "").split("?")[0]}\`.`, "");
  if (props.length) {
    lines.push("| parameter | type | required | default | description |", "|---|---|---|---|---|");
    for (const [k, s] of props) {
      const must = req.has(k) && s.default === undefined;
      lines.push(`| \`${k}\` | ${typeOf(s)} | ${must ? "yes" : "no"} | ${must || s.default === undefined ? "–" : cell(JSON.stringify(s.default))} | ${cell(s.description ?? PARAM_HELP[k] ?? "")} |`);
    }
  } else lines.push("No parameters.");
  lines.push(
    "",
    "MCP request body (POST it to `/mcp` as shown in [Calling the MCP server](#calling-the-mcp-server)):",
    "",
    "```json",
    JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: def.name, arguments: args } }),
    "```",
    "",
    "REST:",
    "",
    "```bash",
    curl(rest),
    "```",
    "",
  );
  const ex = d.examples[def.name];
  if (ex) lines.push("Example response (live, truncated):", "", "```text", truncate(ex), "```", "");
  else if (def.write) lines.push("Example response:", "", "```text", "Thanks, I've logged that for the Scout team. Reference number 7.", "```", "");
  return lines.join("\n");
}

export function docsMarkdown(d: DocsInput): string {
  const { base, defs } = d;
  const read = defs.filter((x) => !x.write);
  const write = defs.filter((x) => x.write);
  const eps = endpoints(defs);
  const hasWatch = defs.some((x) => x.name === "watch_route");
  const out: string[] = [];
  out.push(
    "# Scout docs",
    "",
    "> Scout gives AI assistants live winter road conditions: official chain controls and closures, NWS alerts, forecasts at the passes, and road-camera images. Use it from any MCP client or over plain HTTP. It's free, read-only and open source.",
    "",
    `This page is also available as Markdown: [docs.md](${base}/docs.md). Machine-readable: [OpenAPI](${base}${API_PREFIX}/openapi.json), [llms.txt](${base}/llms.txt), [llms-full.txt](${base}/llms-full.txt).`,
    "",
    "## Connect",
    "",
    CONNECT(base),
    "",
    "## MCP tools",
    "",
    `The MCP server at \`${base}/mcp\` is stateless Streamable HTTP (JSON responses). ${read.length} read-only tools and ${write.length} feedback tools. Answers start with one short sentence a driver can hear; details follow. Each tool is also a REST endpoint with the same arguments and the same text.`,
    "",
    "### Calling the MCP server",
    "",
    "MCP clients do this for you. By hand, the server is stateless: no session and no `initialize` handshake are required for `tools/list` and `tools/call`. Send each JSON-RPC message as its own POST (batches are refused):",
    "",
    "```bash",
    `curl -s ${base}/mcp \\\n  -H 'Content-Type: application/json' \\\n  -H 'Accept: application/json, text/event-stream' \\\n  -H 'MCP-Protocol-Version: 2025-06-18' \\\n  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'`,
    "```",
    "",
    "Replace the body with a `tools/call` request from any tool below. Results are JSON (`result.content[]`, text first). Route, pass and region names are forgiving: `sierra-tahoe`, `sierra_tahoe` and `Tahoe` all work; links and URLs always use hyphens.",
    "",
    "| Tool | REST | What it does |",
    "|---|---|---|",
    ...defs.map((t) => {
      const r = restExample(t, base, defs);
      return `| [\`${t.name}\`](#${t.name.replace(/_/g, "-")}) | \`${r.method} ${r.url.replace(base, "").split("?")[0]}\` | ${cell(SUMMARY[t.name] ?? firstSentence(t.description))} |`;
    }),
    "",
  );
  for (const t of defs) out.push(toolSection(t, d));

  out.push(
    "## REST API",
    "",
    `Base URL \`${base}${API_PREFIX}\`. Public, no key, CORS \`*\`. Reads are \`GET\` with query parameters; the feedback endpoints are \`POST\` with a JSON body. Path segments use hyphens (public URLs never contain underscores); parameter names match the MCP tools. The [OpenAPI 3.1 spec](${base}${API_PREFIX}/openapi.json) is generated from the same schemas as the MCP tools.`,
    "",
    "| method | path | MCP tool | summary |",
    "|---|---|---|---|",
    ...eps.map((e) => `| ${e.method} | \`${e.path}\` | [\`${e.tool}\`](#${e.tool.replace(/_/g, "-")}) | ${cell(e.summary)} |`),
    "| GET | `/api/v1/regions/{key}/live` | (REST only) | Road segments and cameras |",
    `| GET | \`${API_PREFIX}/coverage\` | (REST only) | States, regions, routes and data sources |`,
    `| GET or POST | \`${API_PREFIX}/tools/{tool-name}\` | any | Any public MCP tool by name, underscores as hyphens (e.g. \`${API_PREFIX}/tools/pass-status?pass_name=donner\`) |`,
    `| GET | \`${API_PREFIX}/openapi.json\` | | This API as OpenAPI 3.1 |`,
    "",
    "### Responses",
    "",
    "Every tool endpoint returns the same envelope (illustrative values):",
    "",
    "```json",
    JSON.stringify(
      {
        tool: "pass_status",
        ok: true,
        text: "Donner Pass, I-80: chains required (R-2) westbound at Kingvale; snowing, 27°F.",
        content: [{ type: "text", text: "…" }],
        data: null,
        generated_at: "2026-12-26T19:02:11Z",
        age_s: 41,
        stale: false,
        source: "edge",
      },
      null,
      2,
    ),
    "```",
    "",
    "- `text` is exactly what the MCP tool returns. Its first line is speakable.",
    "- `content` is the MCP content list. Image bytes are left out (`omitted: true`); each image's public URL is in the text.",
    "- `data` is the tool's structured output when it has one (`camera_page`: page_url, cameras with latest_image_url, …).",
    `- \`stale: true\` means Scout's data is old or the origin is down. A \`warning\` field then says so. **Treat stale data as unknown, never as clear.**`,
    "",
    "Errors always look like `{\"error\": {\"code\": \"…\", \"message\": \"…\"}}`:",
    "",
    "| status | code | when |",
    "|---|---|---|",
    "| 400 | `invalid_request` | unknown or invalid parameter (the message lists the valid ones) |",
    "| 404 | `not_found` | unknown endpoint, or a route, pass or region Scout doesn't cover (the message lists what it covers) |",
    "| 405 | `method_not_allowed` | reads are GET, feedback is POST |",
    "| 429 | `rate_limited` | over the limit; see `Retry-After` |",
    "| 503 | `unavailable` | Scout can't load conditions right now |",
    "",
    "### Caching",
    "",
    `Read responses carry an \`ETag\`; send \`If-None-Match\` to get \`304 Not Modified\`. \`Cache-Control\` follows freshness: \`max-age=${FRESH_MAX_AGE_S}\` for fresh data (the snapshot refreshes about once a minute), \`max-age=${STALE_MAX_AGE_S}\` while stale. \`X-Scout-Stale\` and \`X-Scout-Generated-At\` repeat the freshness fields as headers. Feedback responses are \`no-store\`.`,
    "",
    "### Camera pages and images",
    "",
    `- \`GET /cams?pass=donner\` (or \`route=\`, \`region=\`, \`ids=\`, \`from=&to=\`, \`dir=east|west|north|south\`): the drive view for people, Tesla-screen friendly, auto-refreshes every 60 s. [Example: the Donner drive view](${base}/cams?pass=donner).`,
    "- `GET /cams.json` with the same parameters: the drive view's feed (ETag, poll with `If-None-Match`). `camera_page` returns the same payload as `data`.",
    "- `GET /cam/{camera-id}/latest.jpg` (`.webp`, `.avif`, `.png`): 302 to the newest usable image, CORS-open, cached 60 s. A `?format=` parameter wins over the extension.",
    "- `GET /f/{frame-path}`: one stored frame. Immutable, cached for a year.",
    `- Formats \`?format=${FORMATS.join("|")}\` work on every image URL. ${FORMATS_DOC}`,
    "",
  );

  out.push(
    "## Live route updates",
    "",
    hasWatch
      ? `Call \`watch_route\` once (route, pass_name, region, or origin + destination) and keep the returned watch id and cursor. Later, \`route_updates(watch, since=cursor)\` returns only what changed (chain controls, closures, NWS alerts, snow starting, camera surfaces) and a new cursor. Scout keeps no account for you. REST: \`POST ${API_PREFIX}/watches\` and \`GET ${API_PREFIX}/route-updates?watch=…&since=…\`. MCP clients that support the Events extension also get pushes on the watch resource.`
      : "Coming soon: watch a drive and hear only what changed.",
    "",
    "## Rate limits",
    "",
    "Limits are per client network (an IPv4 address, or an IPv6 /64) and approximate: they may vary slightly by region.",
    "",
    "| what | limit |",
    "|---|---|",
    "| `/mcp` | 300 requests per minute. Known AI-platform networks (by ASN) share a larger bucket: 1800 per minute per address |",
    `| \`${API_PREFIX}/*\` reads | 120 requests per minute (AI-platform networks: the shared bucket above) |`,
    "| feedback (`report_issue`, `request_route`, `request_data`, MCP or REST) | 5 per minute, and 10 per hour per client |",
    "| new drive lookups (`from_place` + `to_place`, or `origin` + `destination`) | 6 per minute (repeat lookups are cached) |",
    "| camera frames that miss the cache | 60 per minute |",
    "",
    "JSON-RPC batches (arrays) are refused on `/mcp`: send one message per request. Over the limit you get HTTP 429 with `Retry-After: 60`.",
    "",
    "## Freshness and safety",
    "",
    "- **Official chain controls and closures always win.** Camera images may only make Scout report conditions worse than official data, never better. Night, glare and snow on the lens make images unreliable.",
    "- **Stale means unknown.** Scout never says a road is clear when it has no data or old data: answers say \"data as of HH:MM\", and REST adds `stale: true`.",
    `- The snapshot is rebuilt about every minute. Data older than ${STALE_AFTER_S / 60} minutes is marked stale; official chain-control data older than ${STALE_OFFICIAL_S / 60} minutes can't support "no chain controls".`,
    "- If Scout doesn't cover a road, it says so. Check the state 511 site and [weather.gov](https://www.weather.gov/). Obey road signs and officers.",
    "- Scout summarizes public sources and can be wrong. Use `report_issue` (or `POST /api/v1/feedback`) to tell us what you saw. Never include personal information.",
    "",
  );

  out.push("## Data sources and coverage", "");
  if (d.loaded) {
    const c = coverage(d.loaded, base);
    const states = [...new Set([...c.states, ...c.regions.filter((r) => r.coverage !== "coming-soon").flatMap((r) => r.states)])].sort();
    out.push(
      `Live from [${API_PREFIX}/coverage](${base}${API_PREFIX}/coverage), data as of ${c.generated_at}${c.stale ? " (stale)" : ""}. States with routes Scout tracks: ${states.join(", ") || "none"}. **covered**: official chain controls or closures, cameras and forecasts on the listed routes; **partial**: official data on some routes, NWS alerts and forecasts on the rest; **coming-soon**: routes are configured but only NWS alerts and forecasts are live.`,
      "",
      "| region | coverage | routes |",
      "|---|---|---|",
      ...c.regions.map((r) => `| [${cell(r.name)}](${r.page}) | ${r.coverage} | ${r.routes.length} |`),
      "",
      "Sources:",
      "",
      ...c.data_sources.map((s) => `- ${s.url ? `[${s.name}](${s.url})` : s.name}: ${s.what}`),
      "",
      c.attribution,
      "",
    );
  } else out.push(`Scout couldn't load coverage just now. See [${API_PREFIX}/coverage](${base}${API_PREFIX}/coverage).`, "");

  out.push(
    "## Markdown and machine-readable pages",
    "",
    "Every HTML page is also served as Markdown, generated from the same data: add `.md` to the path, or send `Accept: text/markdown`.",
    "",
    `- [/index.md](${base}/index.md): what Scout is, how to connect, current pass status`,
    `- [/docs.md](${base}/docs.md): this page`,
    `- [/map.md](${base}/map.md): every tracked route's status now`,
    `- [/routes.md](${base}/routes.md) and \`/r/{region}.md\`, e.g. [/r/sierra-tahoe.md](${base}/r/sierra-tahoe.md)`,
    `- \`/cams.md?pass=donner\`: the camera list for a drive`,
    `- [/llms.txt](${base}/llms.txt) and [/llms-full.txt](${base}/llms-full.txt) ([llmstxt.org](https://llmstxt.org/) format)`,
    `- [/mcp/server-card](${base}/mcp/server-card): MCP Server Card (SEP-2127)`,
    "",
    "## Privacy and analytics",
    "",
    "No accounts, no cookies needed. Scout counts requests (page, endpoint or tool name, success, timing, coarse location such as country) with sampled, anonymous analytics; raw IP addresses, user agents and tool arguments are not sent. Rate limits use a salted hash of your network address. Feedback you send is stored for the Scout team to review; the `contact` field is optional, so leave it empty unless you want a reply. Never put personal information in reports.",
    "",
    "## Terms, attribution and source",
    "",
    "Scout is free and open source under the MIT License: " + `[${REPO_URL.replace("https://", "")}](${REPO_URL})` + ". Run your own instance with the same code. Data belongs to the agencies and projects listed above; keep their attribution when you show it. Scout is provided as is, without warranty: it is not an official traffic or safety service.",
    "",
  );
  return out.join("\n");
}

// ------------------------------------------------------------------ HTML shell (homepage design tokens)

const DOCS_CSS: string = docsCss;

const MARK = `<svg viewBox="0 0 36 36" aria-hidden="true"><circle cx="18" cy="18" r="18" fill="currentColor"/><path d="M27 7 21 21 9 29l6-14z" fill="var(--on-accent)"/><circle cx="18" cy="18" r="2.5" fill="currentColor"/></svg>`;
const FAVICON = `<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 36 36'%3E%3Ccircle cx='18' cy='18' r='18' fill='%238ad2c3'/%3E%3Cpath d='M27 7 21 21 9 29l6-14z' fill='%23142726'/%3E%3Ccircle cx='18' cy='18' r='2.5' fill='%238ad2c3'/%3E%3C/svg%3E">`;
const escAttr = (s: string) => s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]!);

export function agentsMarkdown(base: string, _defs: ToolDef[]) {
  return ["## For agents and developers", "",
    "### MCP", "", `Remote MCP server at \`${base}/mcp\` (Streamable HTTP, no sign-in). Tools and schemas: [server card](${base}/mcp/server-card). `
      + `Agents without MCP can install the [Scout skill](${base}/skill.md). Examples: \`route_status i80\`, \`camera_frames\`, \`plan_route\`.`, "",
    "### REST API", "", `Every tool is also a REST endpoint: see the [OpenAPI spec](${base}/api/v1/openapi.json). Examples:`, "",
    `- [\`/api/v1/routes/i80\`](${base}/api/v1/routes/i80): I-80 status, chain controls and cameras`,
    `- [\`/api/v1/regions/sierra-tahoe/live\`](${base}/api/v1/regions/sierra-tahoe/live): a region's live cameras and conditions`,
    `- [\`/api/v1/coverage\`](${base}/api/v1/coverage): states and sources`, ""].join("\n");
}

export function docsHtml(md: string, base: string): string {
  const { html, headings } = mdToHtml(md);
  const toc = headings
    .filter((h) => h.level === 2 || h.level === 3)
    .map((h) => `<li class="l${h.level}"><a href="#${h.id}">${escAttr(h.text)}</a></li>`)
    .join("");
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#181b1e">
<title>Scout docs: MCP tools and REST API</title>
<meta name="description" content="Connect Scout to your assistant, call its MCP tools or REST API, and learn about freshness, rate limits and data sources.">
<link rel="canonical" href="${base}/docs">
<link rel="alternate" type="text/markdown" href="${base}/docs.md">
${FAVICON}
<script>if(/Tesla|QtCarBrowser/i.test(navigator.userAgent)||new URLSearchParams(location.search).get('car')==='1')document.documentElement.classList.add('car')</script>
<style>${DOCS_CSS}</style>
</head>
<body>
<header>
  <a class="brand" href="/">${MARK}Scout</a>
  <nav aria-label="Main"><a href="/map">Live map</a><a href="/routes">Routes</a></nav>
</header>
<div class="layout">
<aside aria-label="On this page"><details open><summary>On this page</summary><ol>${toc}</ol></details></aside>
<main>
${html}
</main>
</div>
<footer>Data: state DOTs, National Weather Service, Open-Meteo (CC BY 4.0), supercharge.info. See <a href="#terms-attribution-and-source">terms and attribution</a>. · Markdown: <a href="/docs.md">/docs.md</a> · <a href="/llms.txt">llms.txt</a> · <a href="${API_PREFIX}/openapi.json">OpenAPI</a> · <a href="/docs" aria-current="page">Docs</a> · <a href="${REPO_URL}">GitHub</a> · MIT License</footer>
<script>if(matchMedia('(max-width:880px)').matches||document.documentElement.classList.contains('car'))document.querySelector('aside details').removeAttribute('open')</script>
</body>
</html>`;
}

// ------------------------------------------------------------------ llms.txt (https://llmstxt.org/)

export function llmsTxt(base: string, defs: ToolDef[]): string {
  const eps = endpoints(defs);
  return [
    "# Scout",
    "",
    "> Live winter road conditions for AI assistants and developers: official chain controls and closures, NWS alerts, forecasts at mountain passes, and road-camera images, for the western US and beyond. Free, read-only, no key. Use it as a remote MCP server or a REST API. Official controls always override camera images; stale data means unknown, never clear.",
    "",
    `MCP server (Streamable HTTP, no auth): ${base}/mcp`,
    "",
    "## Docs",
    "",
    `- [Scout docs](${base}/docs.md): how to connect, every MCP tool and REST endpoint with examples, freshness, rate limits, data sources`,
    `- [OpenAPI 3.1 spec](${base}${API_PREFIX}/openapi.json): the REST API, generated from the MCP tool schemas`,
    `- [MCP server card](${base}/mcp/server-card): connection metadata (SEP-2127)`,
    "",
    "## MCP tools",
    "",
    ...defs.map((t) => `- [${t.name}](${base}/docs.md#${t.name.replace(/_/g, "-")}): ${firstSentence(t.description)}`),
    "",
    "## REST API",
    "",
    ...eps.map((e) => `- [${e.method} ${e.path}](${base}/docs.md#${e.tool.replace(/_/g, "-")}): ${e.summary}`),
    `- [GET ${API_PREFIX}/coverage](${base}${API_PREFIX}/coverage): states, regions, routes and data sources`,
    "",
    "## Pages",
    "",
    `- [Home](${base}/index.md): what Scout is, current pass status and setup steps for Grok, Grok Bot, ChatGPT, Claude and any MCP client`,
    `- [Map](${base}/map.md): status of every tracked route now`,
    `- [Regional live map data](${base}/api/v1/regions/sierra-tahoe/live)`,
    `- [Routes](${base}/routes.md): current problems and storms by route, each region at /r/{region}.md`,
    "",
    "## Optional",
    "",
    `- [Full docs in one file](${base}/llms-full.txt)`,
    `- [Source code (MIT)](${REPO_URL})`,
    "",
  ].join("\n");
}

// ------------------------------------------------------------------ MCP Server Card (SEP-2127, served at <mcp-url>/server-card)

export function serverCard(base: string): Record<string, unknown> {
  return {
    $schema: "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
    name: "me.danielsinclair/scout",
    version: "2.0.0",
    title: "Scout",
    description: "Live winter road conditions: chain controls, closures, NWS alerts, pass weather, road cameras.",
    websiteUrl: `${base}/`,
    repository: { url: REPO_URL, source: "github" },
    remotes: [{ type: "streamable-http", url: `${base}/mcp`, supportedProtocolVersions: PROTOCOL_VERSIONS }],
  };
}

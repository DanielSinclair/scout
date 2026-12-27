// One source of ranked reports for HTML, Markdown and REST. The origin has the per-layer
// collection timestamps, WSSI windows and route polylines that aren't in the MCP snapshot.
import template from "../../service/routes.html";
import { mdToHtml } from "./mdhtml";
import { originFetch, publicBase } from "./origin";
import type { Env } from "./types";

type Spot = { key: string; rank: number; headline: string; source: string; group: string; age: string };
type Row = { key: string; region: string; name: string; short?: string; via?: string; summary: string; age: string; cameras: number; group: string };
type Board = { stale: boolean; notice?: string; problems: Spot[]; storms: Spot[]; routes: Row[] };

export async function liveData(env: Env, ctx: ExecutionContext, path = "/routes.json") {
  const cache = (caches as unknown as {default: Cache}).default;
  const key = publicBase(env) + path;
  const hit = await cache.match(key);
  if (hit) return new Response(hit.body, hit);
  const res = await originFetch(env, path);
  if (!res.ok) return Response.json({error: {message:"Live data unavailable"}}, {status: res.status === 404 ? 404 : 503});
  const headers = new Headers({"Cache-Control":"public, max-age=60", "Content-Type":"application/json", "Access-Control-Allow-Origin":"*", "Access-Control-Expose-Headers":"ETag"});
  const tag = res.headers.get("ETag");
  if (tag) headers.set("ETag", tag);
  const out = new Response(res.body, {headers});
  ctx.waitUntil(cache.put(key, out.clone()));
  return out;
}

export async function conditional(req: Request, res: Response) {
  if (!res.ok) return res;
  const headers = new Headers(res.headers);
  headers.set("Cache-Control","public, max-age=60");
  headers.set("Vary","Accept");
  let tag = headers.get("ETag");
  if (!tag) {
    const digest = await crypto.subtle.digest("SHA-256", await res.clone().arrayBuffer());
    tag = 'W/"' + [...new Uint8Array(digest).slice(0,16)].map(v => v.toString(16).padStart(2,"0")).join("") + '"';
    headers.set("ETag",tag);
  }
  if (req.headers.get("If-None-Match")?.split(/\s*,\s*/).includes(tag)) return new Response(null,{status:304,headers});
  return new Response(res.body,{headers});
}

// The stale notice is the page's only blockquote: render it as a real notice, not a quotation.
const noticeHtml = (html: string) => html.replace("<blockquote>", '<div class="notice" role="status">').replace("</blockquote>", "</div>");

const plain = (s: string) => s.replace(/[\[\]|*\n`]/g, " ");

function routesMarkdown(data: Board, base: string) {
  const out = ["# Routes", "", "## Problem spots right now", ""];
  if (data.stale) out.push("> " + (data.notice || "Reports are stale. Conditions are unknown. Check the state 511 service."), "");
  else if (!data.problems.length) out.push("No current problem reports. Unchecked roads may still have restrictions.", "");
  else for (const x of data.problems.sort((a,b) => b.rank-a.rank)) {
    out.push(`- [${plain(x.headline)}](${base}/api/v1/routes/${x.key}) · ${plain(x.source)} · ${x.age} · [Cameras](${base}/cams?route=${x.key}) · [Map](${base}/map?route=${x.key})`);
  }
  out.push("", "## Storms to watch", "");
  if (!data.stale) for (const x of data.storms) out.push(`- **${plain(x.group)}** · ${plain(x.headline)} · ${x.source} · ${x.age}`);
  if (data.stale || !data.storms.length) out.push("No recent winter alerts or major storm forecasts available.");
  out.push("", "## All routes", "");
  let group = "";
  for (const r of data.routes) {
    if (group !== r.group) {
      group = r.group;
      out.push("", `### ${plain(group)}`, "");
      if (r.region) out.push(`[Region details](${base}/r/${r.region})`, "");
      out.push("| Route | Official status | Cameras |", "|---|---|---|");
    }
    const status = r.summary + (r.age ? " · checked " + r.age : "");
    const via = r.via ? " " + plain(r.via) : "";
    const cams = r.cameras ? `[${r.cameras} camera${r.cameras === 1 ? "" : "s"}](${base}/cams?route=${r.key})` : "0 cameras";
    out.push(`| [${plain(r.short || r.name)}](${base}/map?route=${r.key})${via} | ${status} | ${cams} |`);
  }
  return out.join("\n");
}

export async function routesPage(req: Request, env: Env, ctx: ExecutionContext, path: string) {
  const response = await liveData(env, ctx);
  if (!response.ok || path === "/routes.json") return conditional(req,response);
  const md = routesMarkdown(await response.json<Board>(),publicBase(env));
  const markdown = path === "/routes.md";
  const body = markdown ? md : template.replace("<!--ROUTES-->", () => noticeHtml(mdToHtml(md).html));
  return conditional(req,new Response(body,{headers:{"Content-Type":markdown ? "text/markdown; charset=utf-8" : "text/html; charset=utf-8"}}));
}

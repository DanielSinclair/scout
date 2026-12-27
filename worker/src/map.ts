import dashboard from "../../service/dashboard.html";
import config from "../../config/regions.json";
import { pubKey } from "./cams";
import { driveMissAllowed } from "./limits";
import { originFetch, publicBase } from "./origin";
import type { Env } from "./types";

const regions = config.regions.map(({key, name, bbox, active, alert, states}) =>
  ({ key: pubKey(key), name, bbox, active, alert, states }));

// Cloudflare can supply a full region name without its two-letter code.
const stateCodes: Record<string, string> = {
  Alaska: "AK", California: "CA", Connecticut: "CT", Delaware: "DE", Georgia: "GA", Idaho: "ID",
  Maine: "ME", Maryland: "MD", Massachusetts: "MA", Montana: "MT", Nevada: "NV", "New Hampshire": "NH",
  "New Jersey": "NJ", "New York": "NY", "North Carolina": "NC", Oregon: "OR", Pennsylvania: "PA",
  "Rhode Island": "RI", Tennessee: "TN", Vermont: "VT", Virginia: "VA", Washington: "WA", "West Virginia": "WV",
};

// Only the configured box leaves this function. Never forward cf or cache the viewer's choice.
export function viewerBox(cf?: Pick<IncomingRequestCfProperties, "latitude" | "longitude" | "regionCode" | "region">) {
  if (!cf) return null;
  const lat = Number(cf.latitude), lon = Number(cf.longitude);
  if (!cf.latitude || !cf.longitude || !Number.isFinite(lat + lon) || Math.abs(lat) > 90 || Math.abs(lon) > 180) {
    const state = cf.regionCode?.toUpperCase() || stateCodes[cf.region ?? ""] || cf.region?.toUpperCase();
    if (!state) return null;
    return regions.find(r => r.states.includes(state))?.bbox ?? null;
  }
  const scale = Math.cos(lat * Math.PI / 180);
  const distance = ({bbox: [w,s,e,n]}: typeof regions[number]) =>
    Math.hypot(Math.max(w-lon, 0, lon-e)*scale, Math.max(s-lat, 0, lat-n)) +
    0.0001 * Math.hypot((lon-(w+e)/2)*scale, lat-(s+n)/2);
  return [...regions].sort((a,b) => distance(a)-distance(b))[0]?.bbox ?? null;
}

/** Approximate viewer location for the first map view: Cloudflare's IP geolocation rounded to 0.1° (~10 km), so the
 * page never carries more than a town-level hint. Never logged, never cached (the page is private, no-store). */
export function viewerPoint(cf?: Pick<IncomingRequestCfProperties, "latitude" | "longitude">): { lat: number; lon: number } | null {
  if (!cf?.latitude || !cf?.longitude) return null;
  const lat = Number(cf.latitude), lon = Number(cf.longitude);
  if (!Number.isFinite(lat + lon) || Math.abs(lat) > 85 || Math.abs(lon) > 180) return null;
  return { lat: Math.round(lat * 10) / 10, lon: Math.round(lon * 10) / 10 };
}

export function mapPage(req: Request) {
  const body = dashboard.replace('<a href="/regions">Regions</a>', '<a href="/routes">Routes</a>')
    .replace(/\/\*REGIONS\*\/.*?\/\*ENDREGIONS\*\//s, () => JSON.stringify(regions).replaceAll("<", "\\u003c"))
    .replace("/*VIEWER*/null", JSON.stringify(viewerBox(req.cf as IncomingRequestCfProperties)))
    .replace("/*WHERE*/null", JSON.stringify(viewerPoint(req.cf as IncomingRequestCfProperties)));
  return new Response(body, { headers: {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "private, no-store"} });
}

export async function search(req: Request, url: URL, env: Env, ctx: ExecutionContext) {
  const q = (url.searchParams.get("q") || "").trim().toLowerCase().replace(/\s+/g, " ");
  if (q.length < 2 || q.length > 80) return Response.json([], {status: 400});
  const path = "/api/search?" + new URLSearchParams({q});
  const cache = (caches as unknown as { default: Cache }).default;
  const key = publicBase(env) + path;
  const hit = await cache.match(key);
  if (hit) return hit;
  if (!(await driveMissAllowed(env, req))) return Response.json([], {status: 429, headers: {"Retry-After": "60"}});
  const res = await originFetch(env, path);
  if (!res.ok) return Response.json([], {status: res.status});
  const out = new Response(res.body, {headers: {"Content-Type": "application/json", "Cache-Control": "public, max-age=600"}});
  ctx.waitUntil(cache.put(key, out.clone()));
  return out;
}

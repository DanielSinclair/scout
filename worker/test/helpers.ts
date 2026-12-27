import { createExecutionContext, waitOnExecutionContext } from "cloudflare:test";
import { vi } from "vitest";
import worker from "../src/index";
import { _resetMemory } from "../src/origin";
import type { Env, Snapshot } from "../src/types";
import { FRAME_B64 } from "./fixtures/frame";
import sample from "./fixtures/snapshot.sample.json";

export const FRAME = Uint8Array.from(atob(FRAME_B64), (c) => c.charCodeAt(0));

/** The sample with every timestamp moved so that it was generated `ageS` seconds ago. Frame paths stay as-is. */
export function freshSnapshot(ageS = 0): Snapshot {
  const s = structuredClone(sample) as unknown as Snapshot;
  const delta = Date.now() / 1000 - ageS - s.generated_ts;
  const walk = (o: unknown): void => {
    if (Array.isArray(o)) o.forEach(walk);
    else if (o && typeof o === "object") {
      for (const [k, v] of Object.entries(o as Record<string, unknown>)) {
        if (typeof v === "number" && (k === "ts" || k.endsWith("_ts"))) (o as Record<string, number>)[k] = v + delta;
        else if (typeof v === "string" && ["ends", "since", "start", "generated_at"].includes(k) && /^\d{4}-/.test(v))
          (o as Record<string, string>)[k] = new Date(Date.parse(v) + delta * 1000).toISOString();
        else walk(v);
      }
    }
  };
  walk(s);
  return s;
}

export interface Origin {
  calls: string[];
  up: boolean;
  snapshot: Snapshot;
  /** bodies POSTed to /internal/feedback, and the response the mock origin gives */
  feedback: Record<string, unknown>[];
  feedbackReply: { status: number; body: Record<string, unknown> };
}

let n = 0;
/** A fresh env with its own PUBLIC_URL (so edge-cache keys don't leak between tests) and a mocked origin. */
export function setup(opts: { limiterOk?: boolean; feedbackLimiterOk?: boolean } = {}): { env: Env; origin: Origin } {
  _resetMemory();
  n++;
  const origin: Origin = {
    calls: [],
    up: true,
    snapshot: freshSnapshot(),
    feedback: [],
    feedbackReply: { status: 201, body: { ok: true, id: 7, text: "Thanks, I've logged that for the Scout team. Reference number 7." } },
  };
  const env: Env = {
    ORIGIN_URL: "https://origin.test",
    PUBLIC_URL: `https://scout-${n}-${Math.random().toString(36).slice(2, 8)}.test`,
    ORIGIN_KEY: "secret-key",
    TELEMETRY_SALT: "test-salt",
    CURSOR_SECRET: "test-cursor-secret",
    MCP_LIMITER: { limit: async () => ({ success: opts.limiterOk ?? true }) },
    FEEDBACK_LIMITER: { limit: async () => ({ success: opts.feedbackLimiterOk ?? true }) },
  };
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url);
    if (url.host !== "origin.test") return new Response(`unexpected outbound ${url.href}`, { status: 599 });
    const key = new Headers(init?.headers).get("X-Scout-Origin-Key");
    origin.calls.push(url.pathname);
    if (!origin.up) throw new Error("connect ECONNREFUSED");
    // /admin/* must arrive WITHOUT the origin key (the owner's bearer is its only credential)
    if (url.pathname.startsWith("/admin")) return key ? new Response("origin key leaked to /admin", { status: 500 }) : Response.json({ echoed: new Headers(init?.headers).get("Authorization") });
    if (key !== "secret-key") return new Response("forbidden", { status: 403 });
    if (url.pathname === "/routes.json") return Response.json({
      stale:false,
      routes:[{key:"i80",name:"I-80 over Donner",group:"Sierra",region:"sierra-tahoe",summary:"Closed",age:"2 min ago",cameras:3}],
      problems:[
        {key:"us50tahoe",rank:5,headline:"R-2 chains on US-50 at Echo Summit",source:"Caltrans",age:"1 min ago"},
        {key:"i80",rank:8,headline:"I-80 closed both ways, Colfax to Truckee",source:"Caltrans",age:"2 min ago"}
      ],storms:[],
    });
    if (url.pathname === "/api/v1/regions/sierra-tahoe/live") return Response.json({
      routes:[{key:"i80",segments:[["CLOSED",[[-120,39],[-120.2,39.3]]]]}],cameras:[],
    },{headers:{ETag:'W/"sierra"'}});
    if (url.pathname === "/internal/snapshot.json") return Response.json(origin.snapshot);
    if (url.pathname.startsWith("/internal/frame/")) return new Response(FRAME, { headers: { "Content-Type": "image/jpeg" } });
    if (url.pathname === "/internal/demand") {
      origin.calls.push(`demand:${init?.body}`);
      return Response.json({ ok: true }, { status: 202 });
    }
    if (url.pathname === "/internal/feedback" && init?.method === "POST") {
      origin.feedback.push(JSON.parse(String(init.body)));
      return Response.json(origin.feedbackReply.body, { status: origin.feedbackReply.status });
    }
    if (url.pathname === "/admin/mcp") return Response.json({ echoed: new Headers(init?.headers).get("Authorization") });
    return new Response("not found", { status: 404 });
  });
  return { env, origin };
}

export async function call(env: Env, path: string, init?: RequestInit): Promise<Response> {
  const ctx = createExecutionContext();
  const headers = new Headers(init?.headers);
  headers.set("CF-Connecting-IP", "203.0.113.9");
  const req = new Request(`https://scout.test${path}`, { ...init, headers });
  const res = await worker.fetch(req, env, ctx);
  const body = new Uint8Array(await res.arrayBuffer());
  await waitOnExecutionContext(ctx);
  return new Response(body.byteLength ? body : null, { status: res.status, headers: res.headers });
}

let rpcId = 0;
// biome-ignore lint: test helper returns loose JSON
export async function rpc(env: Env, method: string, params: Record<string, unknown> = {}): Promise<{ status: number; body: any }> {
  const res = await call(env, "/mcp", {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18" },
    body: JSON.stringify({ jsonrpc: "2.0", id: ++rpcId, method, params }),
  });
  const text = await res.text();
  // biome-ignore lint: loose JSON
  let body: any = null;
  if ((res.headers.get("Content-Type") || "").includes("text/event-stream")) {
    const data = text
      .split("\n")
      .filter((l) => l.startsWith("data:"))
      .map((l) => l.slice(5).trim());
    body = data.length ? JSON.parse(data[data.length - 1]) : null;
  } else if (text) body = JSON.parse(text);
  return { status: res.status, body };
}

export const INIT = { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "test", version: "1" } };

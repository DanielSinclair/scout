// /mcp front for route watches: answers 2025-era events/* itself (droplet-compatible poll), gives
// subscriptions/listen streams a per-request change bus, and advertises the Events extension on 2025 initialize
// (as service/mcp_events.py does). Everything else goes to the SDK handler unchanged.
import type { McpHttpHandler, ServerEventBus } from "@modelcontextprotocol/server";
import type { Env } from "./types";
import { EVENTS_EXT, legacyEvents, listenBus, MAX_LISTEN_URIS, RpcError } from "./watch-mcp";

const MODERN = "2026-07-28";
type Msg = { jsonrpc?: string; id?: string | number | null; method?: string; params?: Record<string, unknown> };

function eraOf(m: Msg): "legacy" | "modern" {
  const v = (m.params?._meta as Record<string, unknown> | undefined)?.["io.modelcontextprotocol/protocolVersion"];
  return typeof v === "string" && /^\d{4}-\d{2}-\d{2}$/.test(v) && v >= MODERN ? "modern" : "legacy";
}

const rpc = (id: Msg["id"], body: Record<string, unknown>) =>
  new Response(JSON.stringify({ jsonrpc: "2.0", id: id ?? null, ...body }), { headers: { "Content-Type": "application/json" } });

export async function watchMcpFetch(
  req: Request,
  env: Env,
  ctx: ExecutionContext,
  make: (era: "legacy" | "modern", bus?: ServerEventBus) => McpHttpHandler,
): Promise<Response> {
  let msg: Msg | null = null;
  if (req.method === "POST") {
    try {
      const raw = await req.clone().text();
      const j = raw.length <= 4_194_304 ? JSON.parse(raw) : null;
      msg = j && typeof j === "object" && !Array.isArray(j) ? (j as Msg) : null;
    } catch {
      msg = null;
    }
  }
  const method = msg?.method ?? "";
  const era = msg ? eraOf(msg) : "legacy";

  if (msg && era === "legacy" && method.startsWith("events/")) {
    if (msg.id === undefined) return new Response(null, { status: 202 });
    try {
      return rpc(msg.id, { result: await legacyEvents(env, ctx, method, msg.params) });
    } catch (e) {
      if (e instanceof RpcError) return rpc(msg.id, { error: { code: e.code, message: e.message, ...(e.data ? { data: e.data } : {}) } });
      throw e;
    }
  }

  let bus: ServerEventBus | undefined;
  if (msg && era === "modern" && method === "subscriptions/listen") {
    const uris = ((msg.params?.notifications as { resourceSubscriptions?: unknown } | undefined)?.resourceSubscriptions ?? []) as unknown[];
    if (!Array.isArray(uris) || uris.length > MAX_LISTEN_URIS || uris.some((u) => typeof u !== "string"))
      return rpc(msg.id, { error: { code: -32602, message: `Scout accepts at most ${MAX_LISTEN_URIS} resource subscriptions per stream.` } });
    bus = listenBus(env, ctx, uris as string[]);
  }

  const res = await make(era, bus).fetch(req, msg ? { parsedBody: msg } : undefined);
  if (method === "initialize" && era === "legacy") return advertiseEvents(res);
  return res;
}

/** Add capabilities.extensions[events] to a 2025 initialize result (JSON body or a one-message SSE body). */
async function advertiseEvents(res: Response): Promise<Response> {
  const type = res.headers.get("Content-Type") || "";
  const sse = type.includes("text/event-stream");
  if (!sse && !type.includes("application/json")) return res;
  const raw = await res.text();
  const patch = (json: string) => {
    try {
      const j = JSON.parse(json) as { result?: { capabilities?: Record<string, Record<string, unknown>> } };
      if (!j.result) return json;
      const caps = (j.result.capabilities ??= {});
      caps.extensions = { ...(caps.extensions ?? {}), [EVENTS_EXT]: {} };
      return JSON.stringify(j);
    } catch {
      return json;
    }
  };
  const body = sse ? raw.replace(/^data: ?(.*)$/gm, (_m, d: string) => `data: ${patch(d)}`) : patch(raw);
  const h = new Headers(res.headers);
  h.delete("Content-Length");
  return new Response(body, { status: res.status, headers: h });
}

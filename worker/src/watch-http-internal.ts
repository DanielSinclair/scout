// POST /internal/events: the droplet says conditions changed (after a collection), so run the watch tick now rather
// than waiting for the cron. Origin key required; at most one tick per 20 s; the body is ignored (the tick reads the
// snapshot, which the Worker caches for up to 60 s).
import type { Env } from "./types";
import { watchTick } from "./watch-cron";
import { watchIndex } from "./watch-mcp";

export { watchTick };

function sameKey(a: string, b: string): boolean {
  if (!a || !b || a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}

export async function internalEvents(req: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
  if (req.method !== "POST" || !env.ORIGIN_KEY || !sameKey(req.headers.get("X-Scout-Origin-Key") || "", env.ORIGIN_KEY)) return new Response("not found", { status: 404 });
  await req.body?.cancel();
  const idx = watchIndex(env);
  if (!idx) return Response.json({ ok: true, ran: false, reason: "watches not configured" }, { status: 202 });
  if (!(await idx.gate("internal-events", 20))) return Response.json({ ok: true, ran: false, reason: "debounced" }, { status: 202 });
  ctx.waitUntil(watchTick(env, ctx).catch((e: Error) => console.warn("watch tick", e.message)));
  return Response.json({ ok: true, ran: true }, { status: 202 });
}

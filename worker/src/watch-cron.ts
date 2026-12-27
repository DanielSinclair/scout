// The watch tick: run by the Worker cron (every minute) and by POST /internal/events from the droplet. Diffs only
// the watches the WatchIndex says are active and calls a RouteHub only when that watch's state hash changed; the hub
// appends the changes to its shared log (route_updates without a cursor reads it). Pull clients and push streams
// don't depend on it: they diff the snapshot themselves.
import { getSnapshot } from "./origin";
import type { Env } from "./types";
import { stateHash, watchState } from "./watch";
import { hub, watchIndex } from "./watch-mcp";

export const TICK_MAX_PUBLISH = 200; // RouteHub calls per tick at most (the rest wait for the next tick)

export interface TickResult {
  active: number;
  changed: number;
  events: number;
}

export async function watchTick(env: Env, ctx?: ExecutionContext): Promise<TickResult> {
  const idx = watchIndex(env);
  const out: TickResult = { active: 0, changed: 0, events: 0 };
  if (!idx) return out;
  const active = await idx.active();
  out.active = active.length;
  if (!active.length) return out;
  const l = await getSnapshot(env, ctx);
  const changed: { name: string; hash: string }[] = [];
  let events = 0;
  let calls = 0;
  for (const w of active) {
    const st = watchState(w.desc, l.snap);
    const h = await stateHash(st);
    if (h === w.hash) continue;
    if (++calls > TICK_MAX_PUBLISH) break;
    try {
      const r = await hub(env, w.name)!.publish(st, w.desc);
      if (r.applied) changed.push({ name: w.name, hash: h });
      events += r.events.length;
    } catch (e) {
      console.warn("tick publish", w.name, (e as Error).message);
    }
  }
  if (changed.length) await idx.setHashes(changed);
  out.changed = changed.length;
  out.events = events;
  return out;
}

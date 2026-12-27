// Durable Objects for route watches. Only what genuinely needs server state lives here (see CONTRACT.md "Route
// watches"): the agent keeps its own cursor, and push streams poll the colo's cached snapshot, so neither needs a DO.
//
// RouteHub (one per watch, SQLite): the watch descriptor (ad-hoc trips need it), the last published state, and a
//   shared log of the last 100 changes, written by the cron tick. route_updates without a cursor reads it ("what
//   happened in the last hour"). It wakes only for a tick that found a change, a watch_route call or a history read;
//   otherwise it is evicted and costs nothing. An alarm wipes it once nobody has asked about the watch for a while.
// WatchIndex (singleton "index", SQLite): which watches are active (so the cron diffs only those) and their last
//   state hash (so unchanged watches cost no RouteHub call). No accounts, no per-user rows, no callback URLs:
//   webhook delivery is deliberately not offered (live pushes go over the client's own open stream instead).
import { DurableObject } from "cloudflare:workers";
import type { Env } from "./types";
import { diffStates, stateKey, type WatchDesc, type WatchEvent, type WState } from "./watch";

export const HUB_LOG_MAX = 100; // events kept per watch
export const HUB_MIN_GAP_S = 30; // debounce: at most one published change per watch per 30 s
export const HUB_MAX_EVENTS_PER_CHANGE = 20;
export const INTEREST_TTL_S = 6 * 3600; // a watch_route call keeps the watch active this long
export const LIMITS = {
  activeWatches: 5000, // the cron diffs at most this many watches; more still work statelessly, without history
};

const now = () => Date.now() / 1000;

export class RouteHub extends DurableObject<Env> {
  private sql: SqlStorage;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.init();
  }

  private init(): void {
    this.sql.exec("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)");
    this.sql.exec("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, data TEXT NOT NULL)");
  }

  private get<T>(k: string): T | null {
    const r = this.sql.exec<{ v: string }>("SELECT v FROM meta WHERE k = ?", k).toArray()[0];
    return r ? (JSON.parse(r.v) as T) : null;
  }

  private set(k: string, v: unknown): void {
    this.sql.exec("INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", k, JSON.stringify(v));
  }

  private index() {
    return this.env.WATCH_INDEX?.get(this.env.WATCH_INDEX.idFromName("index"));
  }

  /** Someone is watching: keep the descriptor, seed the baseline state, stay active for `ttlS`. */
  async touch(name: string, desc: WatchDesc, state: WState | null, ttlS = INTEREST_TTL_S): Promise<{ until: number; baseline: boolean; since: number }> {
    const t = now();
    this.set("name", name);
    const old = this.get<WatchDesc>("desc");
    if (!old || JSON.stringify(old) !== JSON.stringify(desc)) this.set("desc", desc);
    let baseline = false;
    if (state && !this.get<WState>("state")) {
      this.set("state", state);
      this.set("since", t);
      baseline = true;
    }
    const until = Math.max(this.get<number>("until") ?? 0, t + ttlS);
    this.set("until", until);
    // tell the index at most about once an hour per watch
    const told = this.get<number>("told") ?? 0;
    if (until - told > 3600) {
      const ok = await this.index()?.register(name, desc, until);
      if (ok !== false) this.set("told", until);
    }
    await this.ctx.storage.setAlarm((until + 60) * 1000);
    return { until, baseline, since: this.get<number>("since") ?? t };
  }

  async desc(): Promise<WatchDesc | null> {
    return this.get<WatchDesc>("desc");
  }

  /**
   * A new state from the cron tick. Returns the change events (also appended to the log). Debounced: a second change
   * within HUB_MIN_GAP_S is not applied (applied=false) so the next tick sees it again.
   */
  async publish(state: WState, desc?: WatchDesc): Promise<{ applied: boolean; events: WatchEvent[] }> {
    const d = desc ?? this.get<WatchDesc>("desc");
    if (!d) return { applied: false, events: [] };
    if (desc) this.set("desc", desc);
    const old = this.get<WState>("state");
    if (!old) {
      this.set("state", state);
      this.set("since", now());
      return { applied: true, events: [] };
    }
    if (stateKey(old) === stateKey(state)) return { applied: true, events: [] };
    const last = this.get<number>("last_change") ?? 0;
    if (now() - last < HUB_MIN_GAP_S) return { applied: false, events: [] };
    const events = (await diffStates(old, state, d)).slice(0, HUB_MAX_EVENTS_PER_CHANGE);
    this.set("state", state);
    this.set("last_change", now());
    for (const e of events) this.sql.exec("INSERT INTO events (ts, data) VALUES (?, ?)", e.ts, JSON.stringify(e));
    this.sql.exec("DELETE FROM events WHERE seq <= (SELECT MAX(seq) FROM events) - ?", HUB_LOG_MAX);
    return { applied: true, events };
  }

  /** Logged changes at or after `sinceTs`, oldest first. */
  async history(sinceTs: number, limit = 50): Promise<{ events: WatchEvent[]; since: number | null }> {
    const rows = this.sql
      .exec<{ data: string }>("SELECT data FROM (SELECT seq, data FROM events WHERE ts >= ? ORDER BY seq DESC LIMIT ?) ORDER BY seq", sinceTs, Math.min(limit, HUB_LOG_MAX))
      .toArray();
    return { events: rows.map((r) => JSON.parse(r.data) as WatchEvent), since: this.get<number>("since") };
  }

  async alarm(): Promise<void> {
    const until = this.get<number>("until") ?? 0;
    if (until > now()) {
      await this.ctx.storage.setAlarm((until + 60) * 1000);
      return;
    }
    const idx = this.index();
    const name = this.get<string>("name");
    if (idx && name) await idx.unregister(name);
    await this.ctx.storage.deleteAll();
    this.init();
  }
}

type WatchRow = {
  name: string;
  desc: string;
  hash: string;
};

export class WatchIndex extends DurableObject<Env> {
  private sql: SqlStorage;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.sql.exec("CREATE TABLE IF NOT EXISTS watches (name TEXT PRIMARY KEY, desc TEXT NOT NULL, until REAL NOT NULL, hash TEXT NOT NULL DEFAULT '')");
    this.sql.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v REAL NOT NULL)");
  }

  private count(q: string, ...a: unknown[]): number {
    return Number(this.sql.exec<{ n: number }>(q, ...a).one().n);
  }

  /** false when the index is full (the watch still works statelessly; it just has no shared history). */
  async register(name: string, desc: WatchDesc, until: number): Promise<boolean> {
    if (!name) return false;
    const exists = this.count("SELECT COUNT(*) n FROM watches WHERE name = ?", name) > 0;
    if (!exists && this.count("SELECT COUNT(*) n FROM watches WHERE until > ?", now()) >= LIMITS.activeWatches) return false;
    this.sql.exec(
      "INSERT INTO watches (name, desc, until) VALUES (?, ?, ?) ON CONFLICT(name) DO UPDATE SET desc = excluded.desc, until = MAX(until, excluded.until)",
      name,
      JSON.stringify(desc),
      until,
    );
    return true;
  }

  async unregister(name: string): Promise<void> {
    this.sql.exec("DELETE FROM watches WHERE name = ? AND until <= ?", name, now());
  }

  /** Watches the cron should diff: someone asked about them recently. Purges expired rows. */
  async active(): Promise<{ name: string; desc: WatchDesc; hash: string }[]> {
    const t = now();
    this.sql.exec("DELETE FROM watches WHERE until < ?", t - 3600);
    return this.sql
      .exec<WatchRow>("SELECT name, desc, hash FROM watches WHERE until > ? LIMIT ?", t, LIMITS.activeWatches)
      .toArray()
      .map((r) => ({ name: r.name, desc: JSON.parse(r.desc) as WatchDesc, hash: r.hash }));
  }

  async setHashes(rows: { name: string; hash: string }[]): Promise<void> {
    for (const r of rows) this.sql.exec("UPDATE watches SET hash = ? WHERE name = ?", r.hash, r.name);
  }

  /** At most once per `minS` for `key` (debounces droplet-triggered ticks). */
  async gate(key: string, minS: number): Promise<boolean> {
    const last = this.sql.exec<{ v: number }>("SELECT v FROM kv WHERE k = ?", key).toArray()[0]?.v ?? 0;
    if (now() - last < minS) return false;
    this.sql.exec("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", key, now());
    return true;
  }
}

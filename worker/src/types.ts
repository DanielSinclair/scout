// Shape of GET {ORIGIN_URL}/internal/snapshot.json (see CONTRACT.md and snapshot.schema.json).

export type Status = "none" | "R-1" | "R-2" | "R-3" | "HT" | "CLOSED";
export type CheckpointStatus = "R-0" | "R-1" | "R-2" | "R-3" | "HT" | "TS" | "MAX" | "MIN" | "FEED_DOWN" | "CLOSED";

export interface ChainControl {
  status: CheckpointStatus;
  mi: number | null; // route mile of the checkpoint
  road: string; // e.g. "80"
  location: string; // e.g. "Colfax"
  dir: string; // "eastbound" | "westbound" | "both" | "E" | ...
  since?: string | null; // ISO time the status started
  lat?: number | null;
  lon?: number | null;
}

export interface Closure {
  type: string; // "full" | "lane" | "HELD" | ...
  full: boolean; // all lanes in at least one direction
  active_now: boolean;
  mi: number | null; // start of the closed segment (or the point)
  to_mi?: number | null; // end of the closed segment, when it is a segment
  road: string;
  location: string;
  dir: string;
  start?: string | null;
  end?: string | null;
  text?: string;
  // Caltrans highway text report closures (type "CLOSED"): place keeps its preposition ("in Truckee", "from A to B")
  place?: string;
  reason?: string; // "spinouts"
  source?: string; // "Caltrans highway report"
  mountain?: boolean; // item from a Sierra / mountain region of the report
}

export interface Alert {
  event: string; // "Winter Storm Warning"
  headline?: string;
  severity?: string; // NWS severity
  from_mi?: number | null;
  to_mi?: number | null;
  ends?: string | null; // ISO
  areas?: string;
}

export interface WeatherPoint {
  mi: number;
  name?: string;
  elev_ft?: number | null;
  lat?: number;
  lon?: number;
  now: "snowing" | "raining" | "freezing rain" | null;
  temp_f: number | null;
  snow_next_12h_in: number | null;
  snow_next_24h_in?: number | null;
  max_gust_next_12h_mph: number | null;
  min_visibility_mi?: number | null; // null = unknown (never "unlimited")
}

export interface Frame {
  path: string | null; // "YYYYMMDD/<cam_id>_HHMMSS.jpg", immutable; null when the poll stored no image
  ts: number; // unix seconds
  usable: boolean;
  confidence: "normal" | "low" | string;
  flags: string[];
  surface?: string | null;
  bytes?: number | null;
}

export interface Camera {
  id: string;
  name: string;
  road: string;
  state?: string;
  route_mile: number | null;
  off_mi?: number | null;
  lat: number;
  lon: number;
  latest_frame: Frame | null; // newest poll (may be unusable)
  last_good_frame?: Frame | null; // newest usable frame with an image (may equal latest_frame)
  kind?: "route" | "nearby"; // nearby = a town street camera near the route, not on its highway (service/routematch.py)
  on_route?: boolean; // absent = true (older snapshots)
  caption?: string; // nearby only: "Salt Lake City · 400 S at State St"
}

export interface Supercharger {
  name: string;
  mi: number | null;
  off_mi?: number | null;
  stalls: number | null;
  kw: number | null;
  lat?: number;
  lon?: number;
  status?: string;
}

export interface Route {
  key: string;
  label: string;
  kind?: string | null; // "corridor" | "candidate" | null (trip route)
  states: string[];
  miles?: number | null;
  official: boolean; // true when Scout has an official chain-control/closure feed for this route
  checked_ts: number | null; // when official conditions were last collected (unix s)
  worst: Status | null; // null = no official data
  worst_reason?: string | null;
  feed_down?: boolean;
  chain_controls: ChainControl[];
  closures: Closure[];
  alerts: Alert[];
  incidents?: { mi: number | null; type: string; road?: string; desc: string }[];
  weather?: { checked_ts: number | null; points: WeatherPoint[] } | null;
  cameras: Camera[];
  superchargers?: Supercharger[];
  sources?: { source: string; fetched_at?: string | number | null; via?: string; errors?: unknown }[];
}

/** A configured route the collector is not refreshing right now (POST /internal/demand warms it). */
export interface ColdRoute {
  key: string;
  label: string;
  states?: string[];
}

export interface RegionPass {
  name: string;
  lat: number;
  lon: number;
  route?: string;
}

export interface Region {
  key: string;
  name: string;
  blurb?: string;
  alert?: string;
  states?: string[];
  routes?: string[];
  passes?: RegionPass[];
  bbox?: number[];
  questions?: string[];
  active?: boolean;
  covered?: boolean | "partial";
}

export interface PassRoute {
  route: string;
  mi: number;
  off_mi: number;
}

export interface PassInfo {
  key: string;
  name: string;
  hwy?: string;
  region?: string;
  lat?: number;
  lon?: number;
  seasonal?: boolean;
  aliases?: string[];
  keywords?: string[]; // places on the pass, to match Caltrans text closures outside its mountain region
  routes: PassRoute[]; // configured routes over the pass, best first; [] = not covered
}

export interface DataSource {
  name: string;
  what: string;
  url?: string;
  attribution?: string;
}

export interface Snapshot {
  schema_version: 1;
  generated_at: string; // ISO 8601 UTC
  generated_ts: number; // unix seconds
  collector_heartbeat_ts?: number | null;
  routes: Route[]; // warm routes and the storm set
  cold?: ColdRoute[]; // every other configured route
  storm?: string[];
  regions: Region[];
  passes?: PassInfo[];
  data_sources: DataSource[];
  attribution: string;
}

export interface Env {
  ORIGIN_URL: string;
  PUBLIC_URL: string;
  ORIGIN_KEY?: string;
  POSTHOG_KEY?: string;
  POSTHOG_HOST?: string;
  TELEMETRY_SAMPLE?: string; // legacy: mcp_tool_call sample rate (ANALYTICS_SAMPLE wins)
  ANALYTICS_SAMPLE?: string; // "event=rate,..." overrides src/analytics.ts RATES
  ANALYTICS_MAX_PER_MIN?: string; // per-isolate event cap a minute (default 600)
  CLIENT_ASNS?: string; // "grok=ASN,chatgpt=ASN,claude=ASN": client_family by network when the UA says nothing
  TELEMETRY_SALT?: string;
  MCP_LIMITER?: RateLimit;
  ADMIN_LIMITER?: RateLimit; // /admin/* pass-through per client network (caps bearer guessing)
  REST_LIMITER?: RateLimit; // /api/v1 reads per client network (falls back to MCP_LIMITER)
  FEEDBACK_LIMITER?: RateLimit; // feedback tools: a few submissions per minute per hashed IP (the origin also caps per hour)
  PAGE_LIMITER?: RateLimit;
  MCP_SHARED_LIMITER?: RateLimit; // AI-platform egress (Grok/ChatGPT/Claude servers): one large bucket per egress address
  FRAME_LIMITER?: RateLimit; // /f/ cache misses (origin fetches) per client
  DRIVE_LIMITER?: RateLimit; // from/to drive lookups that miss the edge cache (droplet geocodes) per client
  SHARED_ASNS?: string; // comma-separated ASNs treated as AI-platform egress
  MCP_RATE_LIMIT?: string; // "off" disables the /mcp limiter (staging load tests only)
  // route watches (src/hub.ts, src/watch*.ts); optional so the stateless tools work without them
  ROUTE_HUB?: DurableObjectNamespace<import("./hub").RouteHub>;
  WATCH_INDEX?: DurableObjectNamespace<import("./hub").WatchIndex>;
  CURSOR_SECRET?: string; // signs watch cursors (required; no fallback)
}

export interface RateLimit {
  limit(opts: { key: string }): Promise<{ success: boolean }>;
}

export interface Loaded {
  snap: Snapshot;
  stale: boolean; // origin unreachable and/or data older than STALE_AFTER_S
  source: "memory" | "edge" | "origin" | "last-good";
}

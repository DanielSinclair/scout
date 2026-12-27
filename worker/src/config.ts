// Required secrets. No public defaults: with a known salt anyone could recompute anonymous ids and rate-limit keys.
import type { Env } from "./types";

export class ConfigError extends Error {}

/** TELEMETRY_SALT salts anonymous ids and rate-limit keys. Missing -> throws, so /mcp and /api/v1 fail closed and
 * /health names the problem. Tests (test/helpers.ts) and `wrangler dev` (.dev.vars) set it. */
export function salt(env: Env): string {
  if (!env.TELEMETRY_SALT) throw new ConfigError("TELEMETRY_SALT is not set");
  return env.TELEMETRY_SALT;
}

// OpenAPI 3.1 for /api/v1, generated from the MCP tool registry (zod schemas via z.toJSONSchema) and
// config/rest_api.json, so the spec cannot drift from what /mcp and the REST router accept.
import type { ToolDef } from "./mcp";
import { API_PREFIX, endpoints, inputSchema, type JsonSchema, toolSlug } from "./rest";

const ERROR = {
  type: "object",
  required: ["error"],
  properties: { error: { type: "object", required: ["code", "message"], properties: { code: { type: "string" }, message: { type: "string" } } } },
};

const RESULT = {
  type: "object",
  required: ["tool", "ok", "text", "content", "data", "generated_at", "age_s", "stale", "source"],
  properties: {
    tool: { type: "string", description: "MCP tool that produced this answer" },
    ok: { type: "boolean" },
    text: { type: "string", description: "The tool's text, exactly as /mcp returns it. The first line is a short speakable sentence." },
    content: {
      type: "array",
      description: "MCP content items. Image bytes are omitted; the text carries each image's public URL.",
      items: {
        oneOf: [
          { type: "object", required: ["type", "text"], properties: { type: { const: "text" }, text: { type: "string" } } },
          { type: "object", required: ["type", "mimeType", "omitted"], properties: { type: { const: "image" }, mimeType: { type: "string" }, omitted: { const: true } } },
        ],
      },
    },
    data: { type: ["object", "null"], description: "MCP structuredContent when the tool returns one (camera_page), else null" },
    generated_at: { type: "string", format: "date-time", description: "When Scout's snapshot was built" },
    age_s: { type: "integer", description: "Snapshot age in seconds" },
    stale: { type: "boolean", description: "true: the data is old or the origin is down. Treat conditions as UNKNOWN, never clear." },
    source: { type: "string", description: "memory | edge | origin | last-good" },
    warning: { type: "string", description: "Present when stale" },
  },
};

const COVERAGE = {
  type: "object",
  required: ["states", "regions", "routes", "data_sources", "generated_at", "stale"],
  properties: {
    states: { type: "array", items: { type: "string" } },
    regions: { type: "array", items: { type: "object" } },
    routes: { type: "array", items: { type: "object" } },
    warming: { type: "array", items: { type: "object" } },
    data_sources: { type: "array", items: { type: "object" } },
    attribution: { type: "string" },
    generated_at: { type: "string", format: "date-time" },
    age_s: { type: "integer" },
    stale: { type: "boolean" },
    source: { type: "string" },
    warning: { type: "string" },
  },
};

const errResp = (d: string) => ({ description: d, content: { "application/json": { schema: { $ref: "#/components/schemas/Error" } } } });
const COMMON_ERRORS = {
  "400": errResp("Invalid parameters"),
  "429": errResp("Rate limited (see Retry-After)"),
  "503": errResp("Scout is temporarily unavailable"),
};

function params(schema: JsonSchema, inPath: string[], query: boolean) {
  const props = schema.properties ?? {};
  const req = new Set(schema.required ?? []);
  return Object.entries(props)
    .filter(([k]) => inPath.includes(k) || query)
    .map(([k, s]) => ({
      name: k,
      in: inPath.includes(k) ? "path" : "query",
      required: inPath.includes(k) || (req.has(k) && s.default === undefined),
      description: s.description,
      schema: Object.fromEntries(Object.entries(s).filter(([x]) => x !== "description")),
    }));
}

function operation(def: ToolDef, summary: string, method: "GET" | "POST", pathParams: string[]) {
  const schema = inputSchema(def);
  const op: Record<string, unknown> = {
    operationId: def.name,
    summary,
    description: `${def.description}\n\nSame as the MCP tool \`${def.name}\`.`,
    tags: [def.write ? "feedback" : "conditions"],
    "x-mcp-tool": def.name,
    parameters: params(schema, pathParams, method === "GET"),
    responses: {
      [method === "POST" ? "201" : "200"]: { description: "Tool answer", content: { "application/json": { schema: { $ref: "#/components/schemas/Result" } } } },
      ...(method === "GET" ? { "304": { description: "Not modified (If-None-Match matched the ETag)" } } : {}),
      "404": errResp(def.write ? "Unknown endpoint" : "Unknown route, pass or region (message lists what Scout covers)"),
      ...COMMON_ERRORS,
    },
  };
  if (method === "POST") {
    const body = { ...schema, properties: Object.fromEntries(Object.entries(schema.properties ?? {}).filter(([k]) => !pathParams.includes(k))) };
    op.requestBody = { required: true, content: { "application/json": { schema: body } } };
  }
  return op;
}

export function openapi(defs: ToolDef[], base: string): Record<string, unknown> {
  const paths: Record<string, Record<string, unknown>> = {};
  for (const e of endpoints(defs)) {
    const def = defs.find((d) => d.name === e.tool)!;
    (paths[e.path] ??= {})[e.method.toLowerCase()] = operation(def, e.summary, e.method, e.pathParams);
  }
  paths["/api/v1/regions/{key}/live"] = {get: {operationId:"regionLive", summary:"Road segments and cameras",
    parameters:[{name:"key",in:"path",required:true,schema:{type:"string"}}],
    responses:{"200":{description:"Regional live map data"},"404":errResp("Unknown region")}}};
  paths[`${API_PREFIX}/coverage`] = {
    get: {
      operationId: "coverage",
      summary: "Coverage: states, regions, routes and data sources",
      description: "REST only (no MCP tool). Built from the same snapshot the tools answer from.",
      tags: ["meta"],
      responses: { "200": { description: "Coverage", content: { "application/json": { schema: { $ref: "#/components/schemas/Coverage" } } } }, ...COMMON_ERRORS },
    },
  };
  for (const def of defs) {
    const path = `${API_PREFIX}/tools/${toolSlug(def.name)}`;
    const op = operation(def, `${def.name} (generic tool endpoint)`, def.write ? "POST" : "GET", []);
    op.operationId = `tool_${def.name}`;
    paths[path] = { [def.write ? "post" : "get"]: op };
  }
  return {
    openapi: "3.1.0",
    info: {
      title: "Scout REST API",
      version: "1.0.0",
      summary: "Live winter road conditions: chain controls, closures, NWS alerts, pass weather and road cameras.",
      description:
        "Read-only, public, no key. Every endpoint is one of Scout's public MCP tools with the same arguments and the same text. " +
        "Official chain controls and closures always win over camera images. When `stale` is true, treat every condition as unknown, never clear. " +
        `Docs: ${base}/docs`,
      license: { name: "MIT", identifier: "MIT" },
    },
    servers: [{ url: base }],
    externalDocs: { url: `${base}/docs`, description: "Scout docs" },
    tags: [
      { name: "conditions", description: "Read-only conditions (GET)" },
      { name: "feedback", description: "Reports to the Scout team (POST, 5 per minute per client)" },
      { name: "meta", description: "Coverage" },
    ],
    paths,
    components: { schemas: { Result: RESULT, Error: ERROR, Coverage: COVERAGE } },
  };
}

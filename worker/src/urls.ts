import { pubId, pubKey, pubPath } from "./cams";

// Mirror campage.canonical_url. Never change a signed prefix or a non-Scout parameter.
export function canonicalUrl(url: URL): string | null {
  const path = url.pathname.replace(/%5f/gi, "_");
  let next = path;
  if (path.startsWith("/f/")) {
    const prefix = path.match(/^\/f\/(?:[0-9a-f]{24}\/)?/)![0];
    next = prefix + pubPath(path.slice(prefix.length));
  } else if (path.startsWith("/cam/")) next = pubId(path);
  else if (/^\/(r|og|static|api\/v1)\//.test(path) || path === "/api/chain_controls") next = pubKey(path);
  const target = new URL(url);
  target.pathname = next;
  if (["/map", "/cams", "/cams/", "/cams.json", "/api/search"].includes(path)) {
    for (const key of ["region","route","pass","from","to","q","ids","cam"]) {
      const value = target.searchParams.get(key);
      if (value?.includes("_")) target.searchParams.set(key, ["ids","cam"].includes(key) ? pubId(value) : pubKey(value));
    }
  }
  return target.href === url.href ? null : target.href;
}

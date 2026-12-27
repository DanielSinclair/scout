// Display names for cameras: a line-by-line port of service/camnames.py (keep the two in step; both test suites run
// the cases in test/fixtures/camnames.json). Cleans provider names for people, never for matching. Idempotent.
//   "I-80 TV986 -- I-80 : AT AT LINCOLN HWY IC" -> "I-80 at Lincoln Hwy Interchange"

const CALTRANS = /^\S+(?: \S+)?\s+(?:TV|CCTV|CAM ?)[A-Z0-9]{1,6}\s+--\s+([^:]+?)\s*:\s*(.+)$/i;
const ROUTE_COLON = /^((?:I|SR|US|CA|NV|OR|WA|ID|UT|AZ)-\d{1,4}[A-Z]?)\s*:\s*(.+)$/i;
const RELATIVE = /^(?:(?:north|south|east|west)\s+of|near|before|after|between)\b/i;
const LEAD_AT = /^(?:at\s+)+/i;
const DUP_ROUTE = /^([A-Z]{1,4}[- ]?\d{1,4}[A-Z]?)\s+\1\b/;
const DUP_WORD = /\b(at|of|and|the|to|on|in|near|by)(?:\s+\1\b)+/gi; // "AT AT"; never "Walla Walla"
const ABBR_RE = /\b(IC|OC|UC|JCT|AV)\b/g;
const ABBREV: Record<string, string> = { IC: "Interchange", OC: "Overcrossing", UC: "Undercrossing", JCT: "Junction", AV: "Ave", AVE: "Ave" };
const SMALL = new Set(["at", "of", "and", "the", "to", "on", "in", "near", "by", "for", "or", "from"]);
// Short words that are words, not acronyms: title-cased. Any other all-caps word of 1-3 letters (SLC, MP, QEW) is kept.
const SHORT_WORDS = new Set(["RD", "ST", "DR", "LN", "CT", "PL", "HWY", "AVE", "WAY", "CIR", "TRL", "MT", "FT", "OLD", "NEW", "BAY",
  "OAK", "ELK", "LAKE", "END", "TOP", "GAP", "RUN", "BR", "CR"]);
const UPPER = new Set(["NB", "SB", "EB", "WB", "US", "SR", "NE", "NW", "SE", "SW"]);
const STATES = new Set(("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND " +
  "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split(" "));

const hasDigit = (w: string) => /\d/.test(w);

function mostlyUpper(s: string): boolean {
  const letters = s.split(/\s+/).filter((w) => w && !hasDigit(w) && !SMALL.has(w.toLowerCase())).join("").replace(/[^A-Za-z]/g, "");
  if (letters.length < 2) return false;
  return letters.replace(/[^A-Z]/g, "").length >= 0.8 * letters.length;
}

function title(s: string): string {
  const toks = s.split(" ");
  return toks.map((tok, i) => {
    if (hasDigit(tok)) return tok;
    const nxt = toks[i + 1] ?? "";
    return tok.replace(/[A-Za-z]+/g, (w) => {
      const up = w.toUpperCase();
      if (up in ABBREV) return ABBREV[up];
      if (UPPER.has(up) || (STATES.has(up) && /^\d/.test(nxt))) return up;
      if (SMALL.has(up.toLowerCase()) && i !== 0) return up.toLowerCase();
      if (up.length <= 3 && !SHORT_WORDS.has(up) && w === up) return up;
      return up[0] + up.slice(1).toLowerCase();
    });
  }).join(" ");
}

const NEAR: Record<string, string> = { JNO: "just north of", JSO: "just south of", JEO: "just east of", JWO: "just west of" };
// Provider IDs used as names ("Sly_Park_ED50_EB_1"): words back, county postmile codes and index numbers out.
function unsnake(s: string): string {
  return s.split(" ").flatMap(w => {
    if (!w.includes("_")) return [w];
    const parts = w.split("_").filter(Boolean);
    while (parts.length && /^\d+$/.test(parts[parts.length - 1])) parts.pop();
    for (let i = 0; i < parts.length; i++) parts[i] = NEAR[parts[i]] ?? parts[i];
    // "ED50", "SAC99": Caltrans county postmile codes (a state or route prefix such as NC150 or US50 stays)
    return parts.filter(x => { const m = x.match(/^([A-Z]{2,3})\d+(?:\.\d+)?$/); return !(m && !STATES.has(m[1]) && !UPPER.has(m[1])); });
  }).join(" ");
}

const MILEPOST = /^((?:I|US|CO|SH)[- ]?\d+[A-Z]?) MP \d+(?:\.\d+)? ([NSEW]B)\s*(?::|\bat\b)\s*(.+)$/;
const DIRS: Record<string, string> = { N: "north", S: "south", E: "east", W: "west" };
const road = (r: string) => r.replace(/^(I|US|CO|SH)[- ]?(\d)/, "$1-$2");

/** COtrip milepost names; mirrors service/camnames.py _milepost. */
function milepost(m: RegExpMatchArray): string {
  const place = m[3].trim().replace(/\b(I|US|CO|SH) (\d)/g, "$1-$2");
  const rel = place.match(/^(\d+(?:\.\d+)?) miles? ([NSEW])\b(?: of\b)?\s*(.*)$/);
  if (rel) return `${road(m[1])} ${rel[1]} mi ${DIRS[rel[2]]} of ${rel[3]} ${m[2]}`;
  return `${road(m[1])} at ${place} ${m[2]}`;
}

export function cleanName(name: string | null | undefined): string {
  let s = (name ?? "").replace(/\s+/g, " ").trim();
  if (!s) return "";
  const mp = s.match(MILEPOST);
  if (mp) return milepost(mp);
  s = unsnake(s);
  s = s.replace(DUP_ROUTE, "$1");
  const m = s.match(CALTRANS) ?? s.match(ROUTE_COLON);
  if (m) {
    const route = m[1].trim();
    let place = m[2].trim().replace(/^\(\d+\)\s*/, "").replace(LEAD_AT, "").replace(DUP_WORD, "$1");
    if (mostlyUpper(place)) place = title(place);
    s = RELATIVE.test(place) ? `${route} ${place[0].toLowerCase()}${place.slice(1)}` : `${route} at ${place}`;
  }
  s = s.replace(/^(\S+) CAM \d+ /, "$1 "); // "I-84 CAM 11 Manchester ..." (Connecticut)
  s = s.replace(/\s*@\s*/g, " at ");
  s = s.replace(DUP_ROUTE, "$1");
  s = s.replace(DUP_WORD, "$1");
  // title-case each all-caps part ("Penn Ave I-376 at JEFFERSON HEIGHTS"); expand IC/OC/... in the others
  s = s.split(" at ").map((p) => (mostlyUpper(p) ? title(p) : p.replace(ABBR_RE, (_, a: string) => ABBREV[a]))).join(" at ");
  return s.trim();
}

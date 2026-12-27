// Well-known passes (ported from service/server.py PASSES) so names resolve even before the snapshot lists them.
// Which configured routes cross each pass (and at which route mile) comes from snapshot.passes, computed on the
// droplet from route geometry. A pass with no routes there is "not covered yet".
import type { PassInfo, Snapshot } from "./types";

interface PassDef {
  name: string;
  hwy: string;
  region: string;
  ll: [number, number];
  aliases: string[];
  seasonal?: boolean;
}

export const PASSES: Record<string, PassDef> = {
  donner: { name: "Donner Pass", hwy: "I-80", ll: [39.3403, -120.3448], region: "Sierra Nevada, CA", aliases: ["donner", "donner summit", "i80", "i 80", "i80 sierra", "truckee", "interstate 80"] },
  echo: { name: "Echo Summit", hwy: "US-50", ll: [38.8126, -120.03], region: "Sierra Nevada, CA", aliases: ["echo", "echo summit", "us50", "us 50", "highway 50", "hwy 50", "50"] },
  carson: { name: "Carson Pass", hwy: "CA-88", ll: [38.695, -119.989], region: "Sierra Nevada, CA", aliases: ["carson", "kit carson", "ca88", "ca 88", "sr88", "sr 88", "highway 88", "hwy 88", "88"] },
  mt_rose: { name: "Mount Rose Summit", hwy: "NV-431", ll: [39.3127, -119.8857], region: "Carson Range, NV", aliases: ["mt rose", "mount rose", "mt rose highway", "mount rose highway", "nv431", "nv 431", "sr431", "431"] },
  spooner: { name: "Spooner Summit", hwy: "US-50", ll: [39.105, -119.897], region: "Carson Range, NV", aliases: ["spooner", "spooner summit"] },
  kingsbury: { name: "Kingsbury Grade", hwy: "NV-207", ll: [38.97, -119.885], region: "Carson Range, NV", aliases: ["kingsbury", "kingsbury grade", "daggett", "daggett pass", "nv207", "nv 207"] },
  brockway: { name: "Brockway Summit", hwy: "CA-267", ll: [39.2604, -120.06], region: "Lake Tahoe, CA", aliases: ["brockway", "brockway summit", "ca267", "ca 267", "267"] },
  yuba: { name: "Yuba Pass", hwy: "CA-49", ll: [39.6163, -120.4911], region: "Sierra Nevada, CA", aliases: ["yuba", "yuba pass", "ca49"] },
  tioga: { name: "Tioga Pass", hwy: "CA-120", ll: [37.911, -119.258], region: "Yosemite, CA", seasonal: true, aliases: ["tioga", "tioga pass", "ca120", "ca 120", "highway 120", "yosemite"] },
  sonora: { name: "Sonora Pass", hwy: "CA-108", ll: [38.328, -119.637], region: "Sierra Nevada, CA", seasonal: true, aliases: ["sonora pass", "ca108", "ca 108", "highway 108"] },
  ebbetts: { name: "Ebbetts Pass", hwy: "CA-4", ll: [38.5445, -119.8135], region: "Sierra Nevada, CA", seasonal: true, aliases: ["ebbetts", "ebbetts pass", "ca4", "ca 4"] },
  monitor: { name: "Monitor Pass", hwy: "CA-89", ll: [38.6705, -119.615], region: "Sierra Nevada, CA", seasonal: true, aliases: ["monitor", "monitor pass"] },
  grapevine: { name: "Tejon Pass (the Grapevine)", hwy: "I-5", ll: [34.802, -118.876], region: "Southern California", aliases: ["grapevine", "the grapevine", "tejon", "tejon pass", "i5 grapevine"] },
  cajon: { name: "Cajon Pass", hwy: "I-15", ll: [34.316, -117.474], region: "Southern California", aliases: ["cajon", "cajon pass"] },
  tehachapi: { name: "Tehachapi Pass", hwy: "CA-58", ll: [35.101, -118.318], region: "Southern California", aliases: ["tehachapi", "tehachapi pass", "ca58", "ca 58"] },
  siskiyou: { name: "Siskiyou Summit", hwy: "I-5", ll: [42.0767, -122.6037], region: "CA/OR border", aliases: ["siskiyou", "siskiyou summit", "siskiyou pass", "i5 oregon"] },
  parleys: { name: "Parleys Summit", hwy: "I-80", ll: [40.761, -111.629], region: "Wasatch, UT", aliases: ["parleys", "parley's", "parleys summit", "parleys canyon", "i80 utah", "park city"] },
  soldier: { name: "Soldier Summit", hwy: "US-6", ll: [39.9294, -111.0786], region: "Utah", aliases: ["soldier summit", "soldier", "us6", "us 6"] },
  daniels: { name: "Daniels Summit", hwy: "US-40", ll: [40.302, -111.258], region: "Utah", aliases: ["daniels", "daniels summit", "us40 utah"] },
  sherman: { name: "Sherman Summit", hwy: "I-80", ll: [41.1306, -105.3989], region: "Wyoming", aliases: ["sherman", "sherman summit", "sherman hill", "i80 summit", "i80 wyoming", "laramie summit"] },
  elk_mountain: { name: "Elk Mountain (I-80 Arlington)", hwy: "I-80", ll: [41.594, -106.21], region: "Wyoming", aliases: ["elk mountain", "arlington", "arlington wy"] },
  teton: { name: "Teton Pass", hwy: "WY-22", ll: [43.4975, -110.955], region: "Wyoming", aliases: ["teton", "teton pass", "wy22"] },
  vail: { name: "Vail Pass", hwy: "I-70", ll: [39.531, -106.217], region: "Colorado", aliases: ["vail", "vail pass"] },
  eisenhower: { name: "Eisenhower Tunnel", hwy: "I-70", ll: [39.6797, -105.93], region: "Colorado", aliases: ["eisenhower", "eisenhower tunnel", "johnson tunnel", "i70 tunnel", "i70 colorado", "i 70 colorado"] },
  loveland: { name: "Loveland Pass", hwy: "US-6", ll: [39.6633, -105.8792], region: "Colorado", aliases: ["loveland", "loveland pass"] },
  berthoud: { name: "Berthoud Pass", hwy: "US-40", ll: [39.798, -105.777], region: "Colorado", aliases: ["berthoud", "berthoud pass"] },
  monarch: { name: "Monarch Pass", hwy: "US-50", ll: [38.4967, -106.3253], region: "Colorado", aliases: ["monarch", "monarch pass"] },
  wolf_creek: { name: "Wolf Creek Pass", hwy: "US-160", ll: [37.4829, -106.8017], region: "Colorado", aliases: ["wolf creek", "wolf creek pass"] },
  snoqualmie: { name: "Snoqualmie Pass", hwy: "I-90", ll: [47.4245, -121.4137], region: "Cascades, WA", aliases: ["snoqualmie", "snoqualmie pass", "i90", "i 90", "i90 washington"] },
  stevens: { name: "Stevens Pass", hwy: "US-2", ll: [47.7462, -121.089], region: "Cascades, WA", aliases: ["stevens", "stevens pass", "us2", "us 2"] },
  white_pass: { name: "White Pass", hwy: "US-12", ll: [46.6385, -121.3922], region: "Cascades, WA", aliases: ["white pass", "us12", "us 12"] },
  blewett: { name: "Blewett Pass", hwy: "US-97", ll: [47.335, -120.578], region: "Cascades, WA", aliases: ["blewett", "blewett pass", "swauk pass"] },
  chinook: { name: "Chinook Pass", hwy: "SR-410", ll: [46.872, -121.516], region: "Cascades, WA", seasonal: true, aliases: ["chinook", "chinook pass"] },
  santiam: { name: "Santiam Pass", hwy: "US-20", ll: [44.4251, -121.8572], region: "Cascades, OR", aliases: ["santiam", "santiam pass"] },
  willamette: { name: "Willamette Pass", hwy: "OR-58", ll: [43.5965, -122.0379], region: "Cascades, OR", aliases: ["willamette", "willamette pass"] },
  government_camp: { name: "Government Camp (Mount Hood)", hwy: "US-26", ll: [45.3036, -121.752], region: "Cascades, OR", aliases: ["government camp", "mt hood", "mount hood", "us26"] },
  deadman: { name: "Deadman Pass", hwy: "I-84", ll: [45.602, -118.51], region: "Blue Mountains, OR", aliases: ["deadman", "deadman pass", "blue mountains", "cabbage hill", "i84 oregon"] },
  lookout: { name: "Lookout Pass", hwy: "I-90", ll: [47.4566, -115.6967], region: "Idaho/Montana", aliases: ["lookout", "lookout pass"] },
  fourth_of_july: { name: "Fourth of July Pass", hwy: "I-90", ll: [47.5383, -116.4886], region: "Idaho", aliases: ["fourth of july", "4th of july pass"] },
  monida: { name: "Monida Pass", hwy: "I-15", ll: [44.5594, -112.3153], region: "Idaho/Montana", aliases: ["monida", "monida pass"] },
};

export function norm(t: string, strip = false): string {
  let s = (t || "").toLowerCase().replace(/mt\./g, "mt").replace(/'/g, "").replace(/[^a-z0-9 ]+/g, " ");
  if (strip) s = s.replace(/\b(pass|summit|the|road|roads|conditions?|status|how is|hows)\b/g, " ");
  return s.replace(/\s+/g, " ").trim();
}

/** All passes: built-in table merged with snapshot.passes (snapshot wins on routes and may add passes). */
export function allPasses(snap: Snapshot | null): PassInfo[] {
  const out = new Map<string, PassInfo>();
  for (const [key, p] of Object.entries(PASSES)) {
    out.set(key, { key, name: p.name, hwy: p.hwy, region: p.region, lat: p.ll[0], lon: p.ll[1], seasonal: p.seasonal, aliases: p.aliases, routes: [] });
  }
  for (const p of snap?.passes ?? []) {
    const base = out.get(p.key);
    out.set(p.key, { ...base, ...p, aliases: [...new Set([...(base?.aliases ?? []), ...(p.aliases ?? [])])], routes: p.routes ?? [] });
  }
  // configured routes (warm or cold); a pass whose routes are all unknown is not covered
  const known = new Set([...(snap?.routes ?? []).map((r) => r.key), ...(snap?.cold ?? []).map((r) => r.key)]);
  for (const p of out.values()) p.routes = p.routes.filter((r) => known.has(r.route));
  return [...out.values()];
}

/** Resolve a spoken/typed pass name: exact alias, then without filler words, then all query words in one name. */
export function resolvePass(name: string, snap: Snapshot | null): PassInfo | null {
  const ps = allPasses(snap);
  for (const strip of [false, true]) {
    const q = norm(name, strip);
    if (!q) continue;
    for (const p of ps) {
      for (const n of [p.key.replace(/_/g, " "), p.name, ...(p.aliases ?? [])]) {
        const nn = norm(n, strip);
        if (q === nn || q.replace(/ /g, "") === nn.replace(/ /g, "")) return p;
      }
    }
  }
  const q = norm(name, true);
  if (!q) return null;
  for (const p of ps) {
    for (const n of [p.name, ...(p.aliases ?? [])]) {
      const words = norm(n, true).split(" ");
      if (q.split(" ").every((w) => words.includes(w))) return p;
    }
  }
  return null;
}

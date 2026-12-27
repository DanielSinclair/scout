// GET /api/sign for the landing page's amber "changeable message sign": worst official status at the Sierra/Tahoe
// passes. Each entry is computed ONLY from that pass's own route key and the checkpoints/closures within
// PASS_RADIUS_MI route-miles of the summit (never by matching a highway number across states: the old client-side
// /api/state logic showed Wyoming I-80 closures as "Donner"). Passes without official data are left off. The page
// reads [] as "no chain controls", so when NO pass has official data the handler answers 503 instead (the page then
// keeps its neutral default and never shows a false all-clear).
import { resolvePass } from "./passes";
import { CAR_RELEVANT, normStatus, officialFresh, PASS_RADIUS_MI, RANK, within } from "./status";
import type { Route, Snapshot } from "./types";

export interface SignLine {
  pass: string; // "Donner Pass"
  route: string; // highway as signed: "I-80"
  route_key: string; // Scout route key: "i80"
  status: "CLOSED" | "R-3" | "R-2" | "R-1" | "HT" | "none";
  text: string; // <= 24 characters (one sign line)
  closed: boolean;
  rank: number; // 5 closed, 4 R-3 / traffic held, 3 R-2, 2 R-1, 0 none
  updated: number; // unix seconds when the official data was checked
}

// [pass label, highway, pass key] or [label, highway, route key, "route"] for a whole short route (CA-89 at the lake)
const SIGN: [string, string, string, ("route" | undefined)?][] = [
  ["Donner Pass", "I-80", "donner"],
  ["Echo Summit", "US-50", "echo"],
  ["Carson Pass", "SR-88", "carson"],
  ["Lake Tahoe", "CA-89", "ca89tahoe", "route"],
  ["Mt Rose", "NV-431", "mt_rose"],
];
const TEXT: Record<SignLine["status"], string> = {
  CLOSED: "Closed",
  "R-3": "Chains on all vehicles",
  HT: "Traffic held",
  "R-2": "Chains, 4WD exempt",
  "R-1": "Chains or snow tires",
  none: "No chain controls",
};
const SIGN_RANK: Record<SignLine["status"], number> = { CLOSED: 5, "R-3": 4, HT: 4, "R-2": 3, "R-1": 2, none: 0 };

function line(pass: string, hwy: string, r: Route, mi: number | null): SignLine | null {
  if (!r.official || !r.checked_ts || r.feed_down) return null;
  const near = (x: { mi?: number | null; to_mi?: number | null }) => mi == null || within(x, mi, PASS_RADIUS_MI);
  let status: SignLine["status"] = "none";
  if (r.closures.some((c) => c.active_now && c.full && near(c)) || r.chain_controls.some((c) => c.status === "CLOSED" && near(c))) status = "CLOSED";
  else {
    for (const x of r.chain_controls) {
      if (!CAR_RELEVANT.has(x.status) || !near(x)) continue;
      const s = normStatus(x.status);
      if (RANK[s] > RANK[status]) status = s as SignLine["status"];
    }
  }
  if (status === "none" && !officialFresh(r)) return null; // stale data never lights "no chain controls"
  return { pass, route: hwy, route_key: r.key, status, text: TEXT[status], closed: status === "CLOSED", rank: SIGN_RANK[status], updated: Math.round(r.checked_ts) };
}

/** Sign entries, worst first. */
export function signLines(snap: Snapshot): SignLine[] {
  const out: SignLine[] = [];
  for (const [pass, hwy, key, kind] of SIGN) {
    let l: SignLine | null = null;
    if (kind === "route") {
      const r = snap.routes.find((x) => x.key === key);
      if (r) l = line(pass, hwy, r, null);
    } else {
      const pr = resolvePass(key, snap)?.routes[0];
      const r = pr && snap.routes.find((x) => x.key === pr.route);
      if (pr && r) l = line(pass, hwy, r, pr.mi);
    }
    if (l) out.push(l);
  }
  return out.sort((a, b) => b.rank - a.rank);
}

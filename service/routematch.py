"""Which cameras belong to a route, and how.

A camera is kept for a route as one of two kinds:
  route   on the route's highway(s) and within ON_ROUTE_MI of the geometry; or, when the camera's road is unknown and
          its name names no highway, within UNKNOWN_ROAD_MI (tighter, since nothing confirms the road).
  nearby  a city/town street camera (no highway ref, or a non-interstate state/US road from a feed that also carries
          surface streets) within NEARBY_MI, or a route-highway camera just outside ON_ROUTE_MI.
Everything else is dropped: cameras on another interstate (I-580 at the Bay Bridge approach on the I-80 route), on another
highway from a freeway-only feed (Caltrans: Posey Tube SR-260), more than NEARBY_MI away, or past the route's start/end.

Route highways come from config/routes.json `highways` (per state, as each DOT spells them) plus every ref in the
route's label ("I-80 to Reno, US-395 + CA-88 Carson Pass" -> I-80, US-395, SR-88), so multi-highway routes keep each leg.
"""
import math
import re

VERSION = "1"  # bump when the rules change: cached route_cameras rebuild
ON_ROUTE_MI = 0.3
UNKNOWN_ROAD_MI = 0.15
NEARBY_MI = 1.0
END_MARGIN_MI = 0.25
FREEWAY_ONLY_SRC = {"CT"}  # Caltrans CWWP2 has state-highway cameras only: a non-route ref there is another highway

_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH "
           "OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()
_PATTERNS = [
    ("I", re.compile(r"\b(?:I|IH|Interstate)(?:[\s-]*Hwy)?[\s-]*(\d{1,3}(?:/\d{1,3})*)\b", re.I)),
    ("US", re.compile(r"\b(?:US|U\.S\.)(?:[\s-]*(?:Hwy|Highway|Route|Rte))?[\s-]*(\d{1,3}(?:/\d{1,3})*)\b", re.I)),
    ("SR", re.compile(r"\b(?:SR|SH|State[\s-]+(?:Route|Rte|Hwy|Highway)|" + "|".join(_STATES) + r")[\s-]*(\d{1,4})[A-Z]?\b")),
    ("*", re.compile(r"\b(?:Hwy|Highway|Route|Rte)[\s-]*(\d{1,4})\b", re.I)),
]
_BARE = re.compile(r"^\s*(?:[NSEW]B?[\s-]*)?(\d{1,3})[A-Z]?\s*$", re.I)  # "80", "W80", "EB 80"; not grid streets ("400 S")
UNKNOWN = {"", "unknown", "n/a", "na", "none", "null", "-"}


def refs(text: str | None, road_field: bool = False) -> set[tuple[str, int]]:
    """Highway refs in free text as {(class, number)}: class I / US / SR, or * when the text doesn't say ("Hwy 50", "80").
    road_field=True also reads bare and direction-prefixed numbers ("80", "W80"), which in a name would be street
    addresses ("W 400 S")."""
    s = str(text or "").strip()
    if s.lower() in UNKNOWN:
        return set()
    out, rest = set(), s
    for cls, rx in _PATTERNS:
        for m in rx.finditer(rest):
            out |= {(cls, int(n)) for n in m[1].split("/")}  # "US 11/15", "US 22/322": concurrent routes
        rest = rx.sub(" ", rest)
    if road_field and not out and (m := _BARE.match(s)):
        out.add(("*", int(m[1])))
    return out


def _match(a: set, b: set) -> bool:
    return any(n == m and (c == d or "*" in (c, d)) for c, n in a for d, m in b)


def route_highways(meta: dict) -> dict[str, set]:
    """state -> refs allowed there; key None -> refs for states the config doesn't list (all of them, unioned)."""
    label = refs(" ".join(str(meta.get(k) or "") for k in ("label", "name")))
    out, union = {}, set(label)
    for st, roads in (meta.get("highways") or {}).items():
        r = set()
        for road in roads:
            r |= refs(road, road_field=True)
        out[st] = r | label
        union |= r
    out[None] = union
    return out


def camera_refs(cam: dict) -> tuple[set, bool]:
    """(refs, from_road_field). The road field wins; an unknown road falls back to highways named in the camera name."""
    r = refs(cam.get("road"), road_field=True)
    return (r, True) if r else (refs(cam.get("name")), False)


def classify(cam: dict, off_mi: float, hw: dict[str, set]) -> str | None:
    """'route', 'nearby' or None (drop) for a camera off_mi from the route geometry. hw from route_highways()."""
    if off_mi > NEARBY_MI:
        return None
    allowed = hw.get(cam.get("state")) or hw.get(None) or set()
    cr, _ = camera_refs(cam)
    if not cr:  # unknown road, no highway in the name: a street camera (or an unlabeled highway one)
        return "route" if off_mi <= UNKNOWN_ROAD_MI else "nearby"
    if not allowed or _match(cr, allowed):
        return "route" if off_mi <= ON_ROUTE_MI else "nearby"
    if any(c == "I" for c, _ in cr) or cam.get("src") in FREEWAY_ONLY_SRC:
        return None  # another freeway: not this route, however close
    return "nearby"  # a US/state road through town (UDOT "State St / US-89 @ 400 S")


def _along(p0, p1, q) -> float:
    """Signed miles of q past p1 along direction p0 -> p1 (planar, fine at these scales)."""
    kx = math.cos(math.radians(p1[1]))
    dx, dy = (p1[0] - p0[0]) * kx, p1[1] - p0[1]
    n = math.hypot(dx, dy)
    if n == 0:
        return 0.0
    return ((q[0] - p1[0]) * kx * dx + (q[1] - p1[1]) * dy) / n * 69.0


def _ref_point(route, from_end: bool, span: float = 0.5):
    """The route point about span miles in from the start (or end): the direction the route leaves/arrives from."""
    total = route.cum[-1]
    idx = range(len(route.pts) - 1, -1, -1) if from_end else range(len(route.pts))
    for i in idx:
        if (total - route.cum[i] if from_end else route.cum[i]) >= span:
            return route.pts[i]
    return route.pts[0 if from_end else -1]


def past_ends(route, p, mi: float, margin: float = END_MARGIN_MI) -> bool:
    """True when the camera lies beyond the route's start or end by more than margin miles (it snapped to an end)."""
    if not route.pts or len(route.pts) < 2:
        return False
    if mi <= 1.0 and _along(_ref_point(route, False), route.pts[0], p) > margin:
        return True
    if route.cum[-1] - mi <= 1.0 and _along(_ref_point(route, True), route.pts[-1], p) > margin:
        return True
    return False


def nearby_caption(name: str | None, clean=lambda s: s, road: str | None = None) -> str:
    """'Salt Lake City · 400 S at State St' for a UDOT-style 'State St / US-89 @ 400 S, SLC'; else the cleaned name."""
    s = re.sub(r"\s+", " ", name or "").strip()
    town = None
    if (m := re.search(r",\s*([A-Z]{2,4})$", s)) and m[1] in UT_TOWNS:
        town, s = UT_TOWNS[m[1]], s[: m.start()]
    s = re.sub(r"^(.+?) (?=\1\b)", "", s)  # catalog names repeat the road: "400 S 400 S / US-89 @ Main St"
    if road and road.lower() not in UNKNOWN and s.startswith(road + " ") and not s[len(road) + 1:].startswith("/"):
        s = s[len(road) + 1:]  # "SR 186 State St / SR-186 @ 200 S"
    s = re.sub(r"\s*/\s*MP [\d.]+", "", s)
    parts = [p.strip() for p in re.split(r"\s*@\s*", s, maxsplit=1)]
    if len(parts) == 2:  # "State St / US-89 @ 400 S / University Blvd" -> "400 S at State St"
        a, b = (p.split(" / ")[0].strip() for p in parts)
        s = f"{b} at {a}"
    s = clean(s)
    return f"{town} · {s}" if town else s


UT_TOWNS = {  # UDOT camera-name suffixes for the towns along the routes Scout covers
    "SLC": "Salt Lake City", "WVC": "West Valley City", "SSL": "South Salt Lake", "MUR": "Murray", "MCK": "Millcreek",
    "HDY": "Holladay", "CWH": "Cottonwood Heights", "TAY": "Taylorsville", "WJD": "West Jordan", "SJD": "South Jordan",
    "SDY": "Sandy", "DPR": "Draper", "MDV": "Midvale", "BLF": "Bluffdale", "RVT": "Riverton", "HRR": "Herriman",
    "LHI": "Lehi", "AFK": "American Fork", "PLG": "Pleasant Grove", "ORM": "Orem", "PRV": "Provo", "SSP": "Saratoga Springs",
    "WBN": "Woods Cross", "BTF": "Bountiful", "NSL": "North Salt Lake", "LTN": "Layton", "OGD": "Ogden", "PKC": "Park City",
    "TOO": "Tooele", "GRV": "Grantsville", "WDX": "Wendover", "LDN": "Logan", "MGN": "Magna", "KNS": "Kearns",
}

"""Build tools/geo/us_states.json from the Census cartographic boundary shapefile (cb_2023_us_state_5m)."""
import json, sys, shapefile

SRC, OUT, TOL = sys.argv[1], sys.argv[2], float(sys.argv[3])
KEEP = {"PR", "VI", "GU", "AS", "MP"}

def dp(pts, tol):
    if len(pts) < 4:
        return pts
    keep = [False] * len(pts); keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = pts[a], pts[b]
        dx, dy = x2 - x1, y2 - y1; L = (dx * dx + dy * dy) ** 0.5
        best, bi = 0.0, -1
        for i in range(a + 1, b):
            x, y = pts[i]
            d = abs(dy * (x - x1) - dx * (y - y1)) / L if L else ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
            if d > best:
                best, bi = d, i
        if best > tol:
            keep[bi] = True; stack += [(a, bi), (bi, b)]
    return [p for p, k in zip(pts, keep) if k]

def area(r):
    return abs(sum(r[i][0] * r[i - 1][1] - r[i - 1][0] * r[i][1] for i in range(len(r)))) / 2

r = shapefile.Reader(SRC)
states, npts = {}, 0
for sr in r.shapeRecords():
    st = sr.record["STUSPS"]
    if st in KEEP:
        continue
    sh = sr.shape
    parts = list(sh.parts) + [len(sh.points)]
    rings = []
    for a, b in zip(parts, parts[1:]):
        ring = [(round(x, 4), round(y, 4)) for x, y in sh.points[a:b]]
        if area(ring) < 0.002:   # tiny islands (~20 km2): no roads Scout tracks
            continue
        s = dp(ring, TOL)
        if len(s) >= 4:
            rings.append([v for p in s[:-1] for v in (int(round(p[0] * 1e4)), int(round(p[1] * 1e4)))])
    if not rings:  # keep at least the biggest ring (DC is small)
        ring = max((sh.points[a:b] for a, b in zip(parts, parts[1:])), key=len)
        s = dp([(round(x, 4), round(y, 4)) for x, y in ring], TOL / 4)
        rings = [[v for p in s[:-1] for v in (int(round(p[0] * 1e4)), int(round(p[1] * 1e4)))]]
    states[st] = rings
    npts += sum(len(x) // 2 for x in rings)
doc = {
    "_source": "US Census Bureau, 2023 Cartographic Boundary File, States, 1:5,000,000 (cb_2023_us_state_5m), "
               "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_state_5m.zip",
    "_license": "Public domain (US federal government work, 17 U.S.C. 105).",
    "_format": f"50 states + DC. states[ST] = list of rings; each ring is a flat [lon*1e4, lat*1e4, ...] list (closing point "
               f"omitted). Islands under ~20 km2 dropped; Douglas-Peucker simplified at {TOL} deg (~{TOL*111:.1f} km). Point-in-state "
               "= even-odd rule over all of a state's rings. Built by tools/geo/README.md's recipe.",
    "states": dict(sorted(states.items())),
}
json.dump(doc, open(OUT, "w"), separators=(",", ":"))
print(len(states), npts)

"""Camera-frame quality gates: decide whether a frame is trustworthy BEFORE anyone (human or model) classifies it.

Bad camera data seen in testing: Caltrans "Temporarily Unavailable" placeholder cards, frozen feeds that keep
serving the same frame, night frames that are only headlight glare, and tiny or broken downloads. A frame that
fails a gate is never classified. It is reported as `unusable` with the reason, and the route verdict leans on
chain controls and the other cameras instead.

Pure functions (Pillow only), so they're unit-tested in tests/test_camquality.py and mirrored in the Worker.
"""
from __future__ import annotations

import datetime as dt
import io
import math

from PIL import Image, ImageStat

MIN_W, MIN_H = 200, 150


_DIR = {"NB": 0, "NORTHBOUND": 0, "EB": 90, "EASTBOUND": 90, "SB": 180, "SOUTHBOUND": 180, "WB": 270, "WESTBOUND": 270}


def view_scope(name: str, route_bearing: float | None, off_mi: float | None, max_on_mi: float = 0.3) -> list[str]:
    """Why a camera can't serve as clearance for the driver's own lanes: off the route, labelled for the opposite
    direction, or labelled for a crossing road. Empty list = nothing known against it (still not proof of clear)."""
    out = []
    if off_mi is not None and off_mi > max_on_mi:
        out.append(f"off-route ({off_mi:.1f} mi from the route line)")
    import re as _re
    m = _re.search(r"(?i)\b(NB|SB|EB|WB|northbound|southbound|eastbound|westbound)\b", name or "")
    if m and route_bearing is not None:
        d = abs((_DIR[m.group(1).upper()] - route_bearing + 180) % 360 - 180)
        if d > 135:
            out.append(f"labelled {m.group(1).upper()}: opposite-direction lanes to this route here")
        elif d > 45:
            out.append(f"labelled {m.group(1).upper()}: crossing/side-road direction, not this route's lanes")
    return out


def load(b: bytes) -> Image.Image | None:
    try:
        im = Image.open(io.BytesIO(b))
        im.load()
        return im.convert("RGB")
    except Exception:  # noqa: BLE001
        return None


def ahash(im: Image.Image, n: int = 32) -> int:
    """Average hash: a fingerprint that survives JPEG recompression; equal hashes = same picture."""
    g = im.convert("L").resize((n, n), Image.BILINEAR)
    px = list(g.get_flattened_data())
    avg = sum(px) / len(px)
    return sum(1 << i for i, p in enumerate(px) if p > avg)


def signature(im: Image.Image) -> bytes:
    """64x48 greyscale thumbnail: compared pixel-by-pixel to spot a frozen feed (same picture re-served)."""
    return im.convert("L").resize((64, 48), Image.BILINEAR).tobytes()


def frame_diff(a: bytes, b: bytes) -> float:
    """Mean absolute pixel difference between two signatures (0 = identical; JPEG re-encode noise is < 1)."""
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def is_navy_card(im: Image.Image) -> bool:
    """UDOT 'This camera is offline' card (navy gradient + white logo/text): most pixels strongly blue-dominant.
    Real road scenes, even at dusk, are close to grey (measured: card 94% navy pixels, Scipio night frame 7%)."""
    px = list(im.convert("RGB").resize((128, 72)).get_flattened_data())
    navy = sum(1 for r, g, b in px if b - r > 35 and b > 50) / len(px)
    lum = sorted(int(.299 * r + .587 * g + .114 * b) for r, g, b in px)
    # Daytime snow scenes under blue sky are also blue-dominant (0.6-0.9) but bright (median >= 95); the card is dark navy.
    return navy > 0.8 and lum[len(lum) // 2] < 80


def night_glare(im: Image.Image) -> bool:
    """Night frame where headlights/streetlights saturate and everything else is dark: the pavement can't be read.
    (Scipio MP 187 sample: 1.8% saturated, median of the rest 62.)"""
    p = list(im.convert("L").resize((128, 72)).get_flattened_data())
    sat = sum(1 for x in p if x > 245) / len(p)
    rest = sorted(x for x in p if x <= 245)
    if not rest or sat < 0.005 or rest[len(rest) // 2] >= 90:
        return False
    # Usable night/dusk frames keep lane lines and edges (mean edge strength >= 13.7 across eval/labels.csv); a frame that
    # is only blooming headlights on haze has almost no structure (Scipio sample 11.2).
    from PIL import ImageFilter
    return ImageStat.Stat(im.convert("L").resize((128, 72)).filter(ImageFilter.FIND_EDGES)).mean[0] < 12.5


def dhash(im: Image.Image) -> int:
    """256-bit difference hash (16x16 horizontal gradients): stable under JPEG noise, timestamp bars and small overlays."""
    g = im.convert("L").resize((17, 16), Image.BILINEAR)
    px = list(g.get_flattened_data())
    v = 0
    for y in range(16):
        for x in range(16):
            v = v << 1 | (px[y * 17 + x] > px[y * 17 + x + 1])
    return v


# Provider "camera offline" cards seen in production frames (samples: tests/fixtures/camframes/placeholder_*.jpg).
# Real frames sit >= 50 bits away from every reference (4,918 production frames, 2026-12-04..27); the cards <= 14.
KNOWN_PLACEHOLDERS = [
    ("caltrans_temporarily_unavailable", 0x0000000000000000603060f0764866a875606d480000000000000001aa632267),
    ("ndot_technical_difficulties", 0x000000000000000003b801b8097809ec03cc06cc000c15961536027e01180000),
    ("ndot_technical_difficulties", 0x3b80978097801cc07ce060c15861536027e003800140055),  # variant with a timestamp bar
    ("udot_camera_offline", 0x19c059c0578057005b000000170017801780170000000000001),
]
PLACEHOLDER_MAX_BITS = 28


def known_placeholder(im: Image.Image) -> str | None:
    """Name of the provider placeholder card this frame matches, or None."""
    h = dhash(im)
    for name, ref in KNOWN_PLACEHOLDERS:
        if hamming(h, ref) <= PLACEHOLDER_MAX_BITS:
            return name
    return None


def flat_centre(im: Image.Image) -> tuple[float, float]:
    """(stddev, mean) of the centre of the frame (label text and timestamp bars at the edges left out)."""
    g = im.convert("L")
    w, h = g.size
    st = ImageStat.Stat(g.crop((int(w * .1), int(h * .12), int(w * .9), int(h * .85))).resize((128, 96)))
    return st.stddev[0], st.mean[0]


def is_placeholder(im: Image.Image) -> bool:
    """Caltrans 'Temporarily Unavailable' card, UDOT 'camera is offline' card, NDOT 'technical difficulties' card
    and similar."""
    if is_navy_card(im) or known_placeholder(im):
        return True
    g = im.convert("L")
    w, h = g.size
    # Centre crop: the cards carry timestamp bars / black padding at the edges that dilute a whole-frame check.
    c = g.crop((int(w * .15), int(h * .15), int(w * .85), int(h * .80))).resize((64, 48))
    px = list(c.get_flattened_data())
    white = sum(1 for p in px if p > 235) / len(px)
    # Real snow scenes are bright but textured (trees, poles, tracks); cards are flat white + a little text.
    midtones = sum(1 for p in px if 60 < p < 200) / len(px)
    st = ImageStat.Stat(c)
    if (white > 0.70 and midtones < 0.12) or (st.stddev[0] < 6 and st.mean[0] > 200):
        return True
    full = list(g.resize((64, 48)).get_flattened_data())
    return sum(1 for p in full if p > 235) / len(full) > 0.80


FLAT_SD = 6.0     # centre stddev below this = no picture (measured: grey/blue "no video" cards 1.0-5.7; real frames > 7)
SYNTH_BLACK_SD = 1.0  # a sensor at night still has noise; an all-zero frame is generated (camera off)


def is_blank(im: Image.Image) -> bool:
    """Solid black/grey/blue test card, lens fully covered, or a 'no video' frame that only carries the camera label."""
    st = ImageStat.Stat(im.convert("L").resize((64, 48)))
    return st.stddev[0] < 4 or flat_centre(im)[0] < FLAT_SD


def sun_elevation(lat: float, lon: float, when: dt.datetime) -> float:
    """Approximate solar elevation in degrees (NOAA formula, about 0.5 degree accuracy). `when` must be timezone-aware."""
    t = when.astimezone(dt.timezone.utc)
    doy = t.timetuple().tm_yday
    hour = t.hour + t.minute / 60 + t.second / 3600
    g = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g)
                    - 0.040849 * math.sin(2 * g))
    tst = hour * 60 + eqt + 4 * lon
    ha = math.radians(tst / 4 - 180)
    la = math.radians(lat)
    cz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return 90 - math.degrees(math.acos(max(-1, min(1, cz))))


def assess(b: bytes | None, lat: float, lon: float, when: dt.datetime, prev_sig: bytes | None = None,
           frozen_runs: int = 0, image_age_min: float | None = None, max_age_min: float = 30, ocr: bool = True) -> dict:
    """Return {'usable', 'confidence': 'normal'|'low', 'flags', 'hash' (ahash, for dedupe), 'sig' (pass back as prev_sig), 'frozen_runs'}.

    usable=False -> never classify. confidence='low' -> classify, but a single camera can't flip the verdict.
    frozen_runs = how many consecutive previous checks returned this same picture.
    """
    flags, low = [], False
    if not b:
        return {"usable": False, "confidence": "low", "flags": ["no_data"], "hash": None}
    im = load(b)
    if im is None:
        return {"usable": False, "confidence": "low", "flags": ["corrupt"], "hash": None}
    if im.width < MIN_W or im.height < MIN_H:
        flags.append("too_small")
    elev = sun_elevation(lat, lon, when)
    offline = None
    if is_placeholder(im):
        flags.append("placeholder")
        offline = known_placeholder(im) or "placeholder card"
    if is_blank(im):
        sd, mean = flat_centre(im)
        if elev < 3 and mean < 40 and sd >= SYNTH_BLACK_SD and not offline:
            flags.append("dark")  # a real, noisy sensor seeing nothing at night: unusable, but the camera is up
        else:
            flags.append("blank")
            offline = offline or "no picture (flat frame)"
    if offline is None and ocr:  # a text card no reference hash knows yet: local OCR, only for card-like frames
        try:
            import camocr  # tools/camocr.py (Tesseract, optional)
            hit = camocr.detect(im)
        except Exception:  # noqa: BLE001  (OCR must never break quality gating)
            hit = None
        if hit:
            flags.append("placeholder")
            offline = hit
    if offline:
        flags.append("camera_offline")  # placeholder card or no picture: distinct from night / dark
    h = ahash(im)
    sig = signature(im)
    if prev_sig is not None and frame_diff(sig, prev_sig) < 0.8:
        frozen_runs += 1
        if frozen_runs >= 3:
            flags.append("frozen_feed")  # identical picture 3+ checks in a row: the camera isn't updating
    if image_age_min is not None and image_age_min > max_age_min:
        flags.append("stale_timestamp")
    if elev < -6:
        flags.append("night")
        low = True
        if night_glare(im):
            flags.append("night_glare")  # headlight glare on black: lane surface not interpretable -> UNKNOWN
    elif elev < 3:
        flags.append("twilight")
        low = True
    usable = not any(f in flags for f in ("too_small", "placeholder", "blank", "dark", "frozen_feed", "stale_timestamp", "night_glare"))
    else_reset = prev_sig is not None and "frozen_feed" not in flags and frame_diff(sig, prev_sig) >= 0.8
    if else_reset:
        frozen_runs = 0
    return {"usable": usable, "confidence": "low" if low else "normal", "flags": flags, "hash": h, "sig": sig,
            "frozen_runs": frozen_runs, "sun_elev": round(elev, 1), "offline": offline}

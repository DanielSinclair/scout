"""Local OCR for camera "offline" cards (no external APIs): catches provider placeholders that tools/camquality.py's
reference hashes don't know yet (a new card design, another state's text).

  1. prefilter(im)   cheap: a frame dominated by one flat colour with few edges (a card), not a road scene.
  2. learned cache   dHash of every card OCR confirmed (.cache/placeholders.json); a repeat skips OCR.
  3. ocr(im)         Tesseract binary (apt `tesseract-ocr` on the droplet; `brew install tesseract` on a Mac), run
                     under `nice -n 15`, one at a time (1 vCPU box), 8 s timeout. Missing binary -> skipped (logged
                     once); detection then falls back to the reference hashes and flat-frame heuristic.
  4. match(text)     fuzzy, case-insensitive match against PHRASES.

  detect(im) -> phrase/card name or None
"""
from __future__ import annotations

import difflib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading

from PIL import Image, ImageFilter, ImageStat

PHRASES = ["temporarily unavailable", "camera offline", "camera is offline", "image not available", "image unavailable",
           "no image", "under maintenance", "out of service", "video loss", "no signal", "connection lost",
           "check back later", "maintenance", "technical difficulties", "feed unavailable", "not available"]
TIMEOUT_S = 8
MATCH_RATIO = 0.85
CACHE_BITS = 20
_lock = threading.Lock()
_logged = {"missing": False}


def _cache_path() -> str:
    try:
        import lib  # tools/lib.py (its CACHE dir is shared by every Scout process)
        return os.path.join(lib.CACHE, "placeholders.json")
    except Exception:  # noqa: BLE001
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".cache", "placeholders.json")


def binary() -> str | None:
    return os.environ.get("RW_TESSERACT") or shutil.which("tesseract")


def available() -> bool:
    if os.environ.get("RW_OCR", "1") in ("0", "false", "no"):
        return False
    if binary():
        return True
    if not _logged["missing"]:
        _logged["missing"] = True
        print("camocr: tesseract not installed; placeholder detection uses reference hashes + heuristics only", file=sys.stderr)
    return False


def prefilter(im: Image.Image) -> bool:
    """A card, not a scene: >= 80 % of the frame smooth (edge strength < 8: flat colour or a gradient) and not dark.
    Measured on 4,918 production frames: every provider card 0.84-0.89 smooth; 2.4 % of real frames pass (mostly fog
    and flat light), so OCR runs rarely. The gate only decides whether OCR runs; the OCR text decides the verdict."""
    g = im.convert("L").resize((160, 120))
    e = list(g.filter(ImageFilter.FIND_EDGES).get_flattened_data())
    smooth = sum(1 for x in e if x < 8) / len(e)
    return smooth >= 0.8 and ImageStat.Stat(g).mean[0] > 50


def ocr(im: Image.Image) -> str:
    """Text in the frame (upscaled 2x, greyscale). '' when OCR is unavailable, times out or fails."""
    exe = binary()
    if not exe:
        return ""
    g = im.convert("L")
    if g.width < 800:
        g = g.resize((g.width * 2, g.height * 2), Image.LANCZOS)  # OCR input only; stored frames are never resized
    buf = io.BytesIO()
    g.save(buf, "PNG")
    cmd = ([shutil.which("nice"), "-n", "15"] if shutil.which("nice") else []) + [exe, "stdin", "stdout", "--psm", "11"]
    with _lock:  # one OCR at a time on a 1 vCPU box
        try:
            r = subprocess.run(cmd, input=buf.getvalue(), capture_output=True, timeout=TIMEOUT_S, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
    return r.stdout.decode("utf-8", "replace")


def norm(text: str) -> str:
    t = (text or "").lower().translate(str.maketrans("0158|", "olsbl"))  # common OCR digit/letter confusions
    return " ".join(re.sub(r"[^a-z]+", " ", t).split())


def match(text: str) -> str | None:
    """The first phrase found in text: exact substring, or a fuzzy match over word windows (OCR misreads)."""
    t = norm(text)
    if not t:
        return None
    words = t.split()
    for ph in PHRASES:
        if ph in t:
            return ph
        n = len(ph.split())
        for i in range(max(1, len(words) - n + 1)):
            if difflib.SequenceMatcher(None, " ".join(words[i:i + n]), ph).ratio() >= MATCH_RATIO:
                return ph
    return None


def _load_cache() -> list[dict]:
    try:
        return json.load(open(_cache_path())).get("cards", [])
    except (OSError, ValueError):
        return []


def _remember(h: int, phrase: str):
    p = _cache_path()
    try:
        import lib
        lib._locked_json(p, lambda d: {**d, "cards": ([*(d.get("cards") or []), {"dhash": f"{h:x}", "phrase": phrase}])[-200:]})
    except Exception:  # noqa: BLE001
        pass


def detect(im: Image.Image) -> str | None:
    """'ocr:<phrase>' when this frame is a text card saying the camera is unavailable, else None."""
    from camquality import dhash, hamming  # same directory
    if not prefilter(im):
        return None
    h = dhash(im)
    for card in _load_cache():
        try:
            if hamming(h, int(card["dhash"], 16)) <= CACHE_BITS:
                return f"ocr:{card['phrase']}"
        except (KeyError, ValueError):
            continue
    if not available():
        return None
    ph = match(ocr(im))
    if not ph:  # light text on a dark/coloured card (NDOT, UDOT): Tesseract reads dark-on-light best
        from PIL import ImageOps
        ph = match(ocr(ImageOps.invert(ImageOps.autocontrast(im.convert("L")).convert("RGB"))))
    if ph:
        _remember(h, ph)
        return f"ocr:{ph}"
    return None

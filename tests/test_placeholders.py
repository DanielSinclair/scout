"""Provider "camera offline" cards and flat no-video frames (real production samples in tests/fixtures/camframes):
unusable as placeholder/blank (camera offline), distinct from night darkness, and never mistaken for real frames."""
import datetime as dt
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "tools")]
import camquality as q  # noqa: E402

FX = os.path.join(ROOT, "tests", "fixtures", "camframes")
DAY = dt.datetime(2026, 12, 5, 20, tzinfo=dt.timezone.utc)     # noon PST in the Sierra
NIGHT = dt.datetime(2026, 12, 6, 9, tzinfo=dt.timezone.utc)    # 01:00 PST


def frame(name):
    return open(os.path.join(FX, name), "rb").read()


@pytest.mark.parametrize("name,card", [
    ("placeholder_caltrans_unavailable_1.jpg", "caltrans_temporarily_unavailable"),
    ("placeholder_caltrans_unavailable_2.jpg", "caltrans_temporarily_unavailable"),
    ("placeholder_ndot_technical_difficulties_1.jpg", "ndot_technical_difficulties"),
    ("placeholder_ndot_technical_difficulties_2.jpg", "ndot_technical_difficulties"),
    ("placeholder_udot_offline.jpg", "udot_camera_offline"),
])
@pytest.mark.parametrize("when", [DAY, NIGHT])
def test_provider_cards_are_offline(name, card, when):
    r = q.assess(frame(name), 39.3, -120.3, when)
    assert not r["usable"] and "placeholder" in r["flags"] and r["offline"] == card


@pytest.mark.parametrize("name", ["offline_caltrans_flat_grey.jpg", "offline_caltrans_flat_blue.jpg", "offline_ndot_black_logo.jpg"])
@pytest.mark.parametrize("when", [DAY, NIGHT])
def test_flat_no_video_frames_are_offline(name, when):
    r = q.assess(frame(name), 39.3, -120.3, when)
    assert not r["usable"] and "blank" in r["flags"] and r["offline"]   # the all-zero black frame is offline even at night


@pytest.mark.parametrize("name,when", [("real_donner_summit.jpg", DAY), ("real_donner_lake.jpg", DAY), ("real_day_fog.jpg", DAY),
                                       ("real_night_lights.jpg", NIGHT), ("real_castle_peak_night_snow.jpg", NIGHT)])
def test_real_frames_are_not_placeholders(name, when):
    r = q.assess(frame(name), 39.3, -120.3, when)
    assert "placeholder" not in r["flags"] and "blank" not in r["flags"] and r["offline"] is None
    assert q.known_placeholder(q.load(frame(name))) is None


def test_dark_night_is_not_offline():
    """A noisy sensor that sees nothing at night: unusable ("dark"), but the camera is up (no offline back-off)."""
    from PIL import Image
    import io
    import random
    random.seed(3)
    im = Image.new("L", (320, 240))
    im.putdata([max(0, min(255, int(random.gauss(14, 3)))) for _ in range(320 * 240)])
    b = io.BytesIO()
    im.convert("RGB").save(b, "JPEG")
    r = q.assess(b.getvalue(), 39.3, -120.3, NIGHT)
    assert "dark" in r["flags"] and not r["usable"] and r["offline"] is None
    assert "blank" in q.assess(b.getvalue(), 39.3, -120.3, DAY)["flags"]   # the same flat frame at noon is no picture


def test_reference_hashes_are_far_from_real_frames():
    reals = [n for n in os.listdir(FX) if n.startswith("real_")]
    for n in reals:
        h = q.dhash(q.load(frame(n)))
        assert min(q.hamming(h, ref) for _, ref in q.KNOWN_PLACEHOLDERS) > 2 * q.PLACEHOLDER_MAX_BITS - 10


# ---------------------------------------------------------------- local OCR (tools/camocr.py)
import camocr  # noqa: E402

NEGATIVES = ["real_donner_summit.jpg", "real_donner_lake.jpg", "real_day_fog.jpg", "real_night_lights.jpg",
             "real_castle_peak_night_snow.jpg", "real_snow_whiteout_i80_grassy.jpg", "real_night_glare_bright.jpg"]


@pytest.fixture
def ocr_cache(monkeypatch, tmp_path):
    import lib
    monkeypatch.setattr(lib, "CACHE", str(tmp_path))
    return tmp_path


def test_phrase_matching_is_fuzzy_and_case_insensitive():
    assert camocr.match("TEMPORARILY\nUNAVAILABLE") == "temporarily unavailable"
    assert camocr.match("Ternporarily Unavailab1e") == "temporarily unavailable"   # OCR misreads
    assert camocr.match("This camera is offline. We are working to resolve the issue.") == "camera is offline"
    assert camocr.match("NO SIGNAL") == "no signal"
    for real in ("I-80 Hwy 80 at Donner Summit", "Saturday, December 26, 2026 20:56:07 PST", "CHAINS REQUIRED", ""):
        assert camocr.match(real) is None


@pytest.mark.parametrize("name", NEGATIVES)
def test_prefilter_skips_real_scenes(name):
    assert not camocr.prefilter(q.load(frame(name)))   # snow white-out, fog, night: OCR never even runs


@pytest.mark.parametrize("name", [n for n in os.listdir(FX) if n.startswith("placeholder_")])
def test_prefilter_passes_cards(name):
    assert camocr.prefilter(q.load(frame(name)))


@pytest.mark.skipif(not camocr.binary(), reason="tesseract not installed (brew install tesseract / apt install tesseract-ocr)")
@pytest.mark.parametrize("name,phrase", [("placeholder_caltrans_unavailable_bayview.jpg", "temporarily unavailable"),
                                         ("placeholder_caltrans_unavailable_1.jpg", "temporarily unavailable"),
                                         ("placeholder_udot_offline.jpg", "camera is offline")])
def test_ocr_reads_cards(ocr_cache, name, phrase):
    assert camocr.detect(q.load(frame(name))) == f"ocr:{phrase}"


@pytest.mark.skipif(not camocr.binary(), reason="tesseract not installed")
@pytest.mark.parametrize("name", NEGATIVES + ["offline_caltrans_flat_grey.jpg"])
def test_ocr_never_flags_real_frames(ocr_cache, name):
    assert camocr.detect(q.load(frame(name))) is None


def test_learned_cache_skips_ocr_and_missing_binary_falls_back(ocr_cache, monkeypatch):
    im = q.load(frame("placeholder_caltrans_unavailable_bayview.jpg"))
    calls = []
    monkeypatch.setattr(camocr, "binary", lambda: "/usr/bin/tesseract")
    monkeypatch.setattr(camocr, "ocr", lambda im_: calls.append(1) or "Temporarily Unavailable")
    assert camocr.detect(im) == "ocr:temporarily unavailable" and len(calls) == 1
    assert camocr.detect(im) == "ocr:temporarily unavailable" and len(calls) == 1   # repeat: dHash cache, no OCR
    monkeypatch.setattr(camocr, "binary", lambda: None)                             # no tesseract on this box
    assert camocr.detect(q.load(frame("placeholder_udot_offline.jpg"))) is None     # (hash list still catches it:)
    assert "placeholder" in q.assess(frame("placeholder_udot_offline.jpg"), 39.3, -120.3, DAY)["flags"]


def test_ocr_card_unknown_to_hashes_is_offline(ocr_cache, monkeypatch):
    """A new card design no reference hash knows: OCR text alone marks it camera_offline."""
    from PIL import Image, ImageDraw
    import io
    im = Image.new("RGB", (640, 360))
    im.putdata([(90 + y // 3, 110 + y // 3, 150 + y // 4) for y in range(360) for _ in range(640)])  # smooth gradient card
    ImageDraw.Draw(im).text((200, 160), "VIDEO LOSS", fill=(250, 250, 250))
    b = io.BytesIO()
    im.save(b, "JPEG")
    monkeypatch.setattr(camocr, "binary", lambda: "/usr/bin/tesseract")
    monkeypatch.setattr(camocr, "ocr", lambda im_: "VIDEO L0SS")
    r = q.assess(b.getvalue(), 39.3, -120.3, DAY)
    assert not r["usable"] and {"placeholder", "camera_offline"} <= set(r["flags"]) and r["offline"] == "ocr:video loss"

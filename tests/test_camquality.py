"""Quality gates must reject bad camera frames before anything classifies them.  Run: uv run --with pytest --with pillow pytest -q"""
import csv
import datetime as dt
import io
import os
import random
import sys

import pytest
from PIL import Image, ImageDraw

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "tools"))
import camquality as q  # noqa: E402

NOON = dt.datetime(2026, 12, 3, 20, 0, tzinfo=dt.timezone.utc)  # 12:00 PST
DONNER = (39.32, -120.33)


def jpeg(im):
    b = io.BytesIO()
    im.save(b, "JPEG", quality=85)
    return b.getvalue()


def road_scene(seed=1, w=640, h=480):
    """Synthetic textured 'road scene': grey sky, dark lanes, noise. Not a placeholder."""
    rnd = random.Random(seed)
    im = Image.new("RGB", (w, h), (150, 155, 160))
    d = ImageDraw.Draw(im)
    d.polygon([(w * .3, h * .45), (w * .7, h * .45), (w, h), (0, h)], fill=(70, 70, 75))
    for _ in range(400):
        x, y = rnd.randrange(w), rnd.randrange(h)
        c = rnd.randrange(30, 230)
        d.rectangle([x, y, x + 6, y + 6], fill=(c, c, c))
    return im


def card(text="Temporarily Unavailable", w=352, h=240):
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    d.text((w * .3, h * .45), text, fill=(20, 20, 120))
    d.rectangle([0, h - 20, w, h], fill=(60, 60, 60))  # timestamp bar like Caltrans
    return im


# ---------- gates on synthetic frames ----------

def test_good_frame_is_usable_in_daylight():
    r = q.assess(jpeg(road_scene()), *DONNER, NOON)
    assert r["usable"] and r["confidence"] == "normal" and r["flags"] == []


@pytest.mark.parametrize("b,flag", [(None, "no_data"), (b"", "no_data"), (b"<html>404</html>", "corrupt"),
                                    (b"\xff\xd8\xff\xe0garbage", "corrupt")])
def test_missing_or_corrupt(b, flag):
    r = q.assess(b, *DONNER, NOON)
    assert not r["usable"] and flag in r["flags"]


def test_placeholder_card_rejected():
    r = q.assess(jpeg(card()), *DONNER, NOON)
    assert not r["usable"] and "placeholder" in r["flags"]


def test_placeholder_with_black_padding_rejected():
    """Caltrans card as served inside a padded tile (the case that slipped through the first version)."""
    im = Image.new("RGB", (380, 260), "black")
    im.paste(card(), (0, 0))
    assert "placeholder" in q.assess(jpeg(im), *DONNER, NOON)["flags"]


@pytest.mark.parametrize("color", [(0, 0, 0), (128, 128, 128), (0, 0, 200)])
def test_blank_test_cards_rejected(color):
    r = q.assess(jpeg(Image.new("RGB", (640, 480), color)), *DONNER, NOON)
    assert not r["usable"] and "blank" in r["flags"]


def test_bright_snow_scene_is_not_a_placeholder():
    """Daylight snow is bright, but textured; it must NOT be thrown away as a placeholder."""
    im = road_scene(seed=3)
    im = Image.eval(im, lambda p: min(255, p + 70))
    assert "placeholder" not in q.assess(jpeg(im), *DONNER, NOON)["flags"]


def test_too_small():
    assert "too_small" in q.assess(jpeg(road_scene(w=160, h=120)), *DONNER, NOON)["flags"]


def test_frozen_feed_after_three_identical_frames():
    b = jpeg(road_scene())
    h, runs = None, 0
    for i in range(4):
        r = q.assess(b, *DONNER, NOON, prev_sig=h, frozen_runs=runs)
        h, runs = r["sig"], r["frozen_runs"]
    assert not r["usable"] and "frozen_feed" in r["flags"]


def test_changing_feed_is_not_frozen():
    h, runs = None, 0
    for i in range(5):
        r = q.assess(jpeg(road_scene(seed=i)), *DONNER, NOON, prev_sig=h, frozen_runs=runs)
        h, runs = r["sig"], r["frozen_runs"]
    assert r["usable"] and "frozen_feed" not in r["flags"]


def test_recompressed_frame_hash_matches():
    im = road_scene()
    b1 = jpeg(im)
    b2 = io.BytesIO()
    im.save(b2, "JPEG", quality=40)
    assert q.hamming(q.ahash(q.load(b1)), q.ahash(q.load(b2.getvalue()))) <= 8


def test_stale_timestamp():
    r = q.assess(jpeg(road_scene()), *DONNER, NOON, image_age_min=95)
    assert not r["usable"] and "stale_timestamp" in r["flags"]


# ---------- day / night ----------

@pytest.mark.parametrize("utc_hour,expect", [(20, None), (4, "night"), (1, "twilight")])
def test_night_and_twilight_lower_confidence(utc_hour, expect):
    # Dec 3 at Donner: noon PST = 20Z (day), 8pm PST = 04Z next day (night), 5pm PST = 01Z (civil twilight)
    day = 4 if utc_hour < 12 else 3
    r = q.assess(jpeg(road_scene()), *DONNER, dt.datetime(2026, 12, day, utc_hour, 0, tzinfo=dt.timezone.utc))
    if expect is None:
        assert r["confidence"] == "normal"
    else:
        assert expect in r["flags"] and r["confidence"] == "low" and r["usable"]


def test_sun_elevation_sanity():
    # Solar noon in SLC in December: elevation about 26 degrees
    e = q.sun_elevation(40.76, -111.89, dt.datetime(2026, 12, 21, 19, 25, tzinfo=dt.timezone.utc))
    assert 24 < e < 28


# ---------- real frames labelled in eval/labels.csv ----------

ROWS = list(csv.DictReader(open(os.path.join(ROOT, "eval", "labels.csv"))))


@pytest.mark.parametrize("row", ROWS, ids=[r["file"][:40] for r in ROWS])
def test_real_frames_gate_matches_label(row):
    b = open(os.path.join(ROOT, "eval", "frames", row["file"]), "rb").read()
    r = q.assess(b, *DONNER, NOON)
    assert ("usable" if r["usable"] else "unusable") == row["gate"], r["flags"]


def test_udot_offline_card_and_night_glare_are_unusable():
    import os
    import datetime as _dt
    import camquality
    fx = os.path.join(os.path.dirname(__file__), "fixtures")
    card = open(os.path.join(fx, "udot_offline_card.png"), "rb").read()
    glare = open(os.path.join(fx, "udot_scipio_night_glare.jpg"), "rb").read()
    night = _dt.datetime(2026, 12, 4, 8, 12, tzinfo=_dt.timezone.utc)   # 01:12 MST
    noon = _dt.datetime(2026, 12, 4, 19, 0, tzinfo=_dt.timezone.utc)
    q = camquality.assess(card, 39.2, -112.1, noon)
    assert not q["usable"] and "placeholder" in q["flags"]          # offline card, even in daylight
    q = camquality.assess(glare, 39.2, -112.1, night)
    assert not q["usable"] and "night_glare" in q["flags"]
    q = camquality.assess(glare, 39.2, -112.1, noon)                # same pixels in daytime are not a 'night glare' case
    assert "night_glare" not in q["flags"] and "placeholder" not in q["flags"]


def test_view_scope_flags_off_route_and_opposite_direction():
    import camquality
    assert camquality.view_scope("I-15 SB @ Scipio/MP 187.03", 180, 0.1) == []                 # southbound route, SB camera
    assert "opposite-direction" in camquality.view_scope("I-15 NB MP 144", 185, 0.1)[0]
    assert "crossing" in camquality.view_scope("US-50 EB at I-15", 175, 0.1)[0]
    assert camquality.view_scope("Cove Fort", 200, 1.2)[0].startswith("off-route")
    assert camquality.view_scope("no direction label", None, None) == []


def test_route_bearing_at():
    import lib
    r = lib.Route.__new__(lib.Route)
    r.pts = [(-112.0, 40.0), (-112.0, 39.9), (-112.0, 39.8)]
    r.cum = [0.0, 6.9, 13.8]
    assert abs(r.bearing_at(6.9) - 180) < 1

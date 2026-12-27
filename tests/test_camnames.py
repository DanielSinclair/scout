"""Camera display names: one cleaner shared by the map, /cams, region pages, the snapshot and MCP tools. The cases in
worker/test/fixtures/camnames.json are also run by worker/test/camnames.test.ts (Python/Worker parity)."""
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "service")]
from camnames import clean_name  # noqa: E402

CASES = json.load(open(os.path.join(ROOT, "worker", "test", "fixtures", "camnames.json")))


@pytest.mark.parametrize("raw,want", CASES)
def test_clean_name_cases_shared_with_worker(raw, want):
    assert clean_name(raw) == want
    assert clean_name(want) == want  # idempotent


def test_owner_examples():
    assert clean_name("I-80 TV986 -- I-80 : AT AT LINCOLN HWY IC") == "I-80 at Lincoln Hwy Interchange"
    assert clean_name("I-580 TV518 -- I-580 : AT BAYVIEW AV") == "I-580 at Bayview Ave"
    assert clean_name("I-80 TV176 -- I-80 : AT LEISURE TOWN RD") == "I-80 at Leisure Town Rd"


def test_keeps_direction_tokens_and_real_repeats():
    assert "EB" in clean_name("I-84 CAM 11 Manchester I-84 EB Exit 60")
    assert clean_name("Walla Walla") == "Walla Walla"

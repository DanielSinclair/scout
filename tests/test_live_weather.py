import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "service"))
import live_routes  # noqa: E402

AREA = {"name": "Sierra", "bbox": [-121.2, 38.4, -119.6, 39.9],
        "passes": [{"name": "Donner Summit (I-80)", "lon": -120.3315, "lat": 39.3165}]}


def db(rows):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE weather (route TEXT, ts REAL, mi REAL, lon REAL, lat REAL, elev_ft REAL, data TEXT)")
    for route, ts, lon, lat, h in rows:
        c.execute("INSERT INTO weather VALUES (?,?,0,?,?,0,?)", (route, ts, lon, lat, json.dumps(h)))
    return c


def hour(now, **values):
    return {"time": [time.strftime("%Y-%m-%dT%H:00", time.gmtime(now))], **{k: [v] for k, v in values.items()}}


def test_weather_cells_name_the_heaviest_snow_and_skip_calm_or_old_data():
    now = time.time()
    c = db([("i80", now - 600, -120.33, 39.32, hour(now, snowfall=1.4, precipitation=0.2, weather_code=75, visibility=400)),
            ("us50", now - 600, -120.0, 38.8, hour(now, snowfall=0, precipitation=0, weather_code=1, visibility=20000)),
            ("ca88", now - 5 * 3600, -119.99, 38.69, hour(now, snowfall=2, precipitation=0.3, weather_code=75))])
    wx = live_routes.weather(c, AREA, now)
    assert wx["headline"] == "Heavy snow over Donner Summit now"
    assert wx["cells"] == [[-120.33, 39.32, "snow", 1]]


def test_no_weather_key_on_a_calm_day():
    now = time.time()
    c = db([("i80", now - 600, -120.33, 39.32, hour(now, snowfall=0, precipitation=0, weather_code=2, visibility=20000))])
    assert live_routes.weather(c, AREA, now) is None

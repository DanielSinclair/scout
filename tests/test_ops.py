"""Tests for the local ops dashboard's pure logic (ops/opslib.py): df/free parsing and the scaling recommendation."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
import opslib

DF_K = """Filesystem     1024-blocks    Used Available Capacity Mounted on
/dev/vda1          9070000 7550000   1680000      82% /
/dev/vda15          106858    6182    100677       6% /boot/efi
/dev/sda          51290592 15700000  33000000      33% /mnt/route_watch_data
"""
DF_H = """Filesystem      Size  Used Avail Use% Mounted on
/dev/vda1       8.7G  7.2G  1.6G  83% /
/dev/sda         50G   15G   33G  31% /mnt/route_watch_data
"""
FREE = """               total        used        free      shared  buff/cache   available
Mem:             961         575          73           3         504         386
Swap:           1023          38         985
"""

SIZES = [
    {"slug": "s-1vcpu-1gb-amd", "memory": 1024, "vcpus": 1, "disk": 25, "price_monthly": 7.0},
    {"slug": "s-1vcpu-1gb-intel", "memory": 1024, "vcpus": 1, "disk": 25, "price_monthly": 7.0},
    {"slug": "s-1vcpu-2gb-amd", "memory": 2048, "vcpus": 1, "disk": 50, "price_monthly": 14.0},
    {"slug": "s-1vcpu-2gb-intel", "memory": 2048, "vcpus": 1, "disk": 50, "price_monthly": 14.0},
    {"slug": "s-1vcpu-2gb-70gb-intel", "memory": 2048, "vcpus": 1, "disk": 70, "price_monthly": 16.0},
    {"slug": "s-2vcpu-2gb-amd", "memory": 2048, "vcpus": 2, "disk": 60, "price_monthly": 21.0},
    {"slug": "s-2vcpu-4gb-amd", "memory": 4096, "vcpus": 2, "disk": 80, "price_monthly": 28.0},
]
CUR = {"slug": "s-1vcpu-1gb-amd", "memory": 1024, "vcpus": 1, "disk": 25, "price_monthly": 7.0}


def test_parse_df_k():
    d = {x["mount"]: x for x in opslib.parse_df(DF_K)}
    assert set(d) == {"/", "/boot/efi", "/mnt/route_watch_data"}
    assert d["/"]["pct"] == 82.0 and d["/"]["size"] == 9070000 * 1024 and d["/"]["avail"] == 1680000 * 1024


def test_parse_df_human():
    d = {x["mount"]: x for x in opslib.parse_df(DF_H)}
    assert d["/"]["pct"] == 83.0
    assert abs(d["/mnt/route_watch_data"]["size"] - 50 * 2**30) < 1


def test_parse_free():
    f = opslib.parse_free(FREE)
    assert f["mem"]["total"] == 961 and f["mem"]["available"] == 386
    assert f["mem"]["pct"] == round(100 * (961 - 386) / 961, 1)
    assert f["swap"] == {"total": 1023, "used": 38, "free": 985, "pct": 3.7}


def test_parse_free_no_swap():
    f = opslib.parse_free("              total        used        free      shared  buff/cache   available\n"
                          "Mem:            961         575          73           3         504         386\n"
                          "Swap:             0           0           0\n")
    assert f["swap"]["pct"] == 0.0


def test_split_sections_and_show():
    s = opslib.split_sections("junk\n@@a\n1\n2\n@@show x.service\nId=x.service\nActiveState=active\n")
    assert s["a"] == "1\n2"
    assert opslib.parse_systemctl_show(s["show x.service"]) == {"Id": "x.service", "ActiveState": "active"}


def test_redact():
    out = opslib.redact("GET https://x/api?key=abc123&lat=1 Authorization: Bearer abcdefghijk")
    assert "abc123" not in out and "abcdefghijk" not in out and "lat=1" in out


def test_recommend_memory_pressure_picks_same_family_2gb():
    r = opslib.recommend({"mem_p95": 86, "cpu_p95": 30, "disk_p95": 50}, CUR, SIZES, droplet_id=1)
    assert r["action"] == "resize" and r["target"]["slug"] == "s-1vcpu-2gb-amd" and r["delta_monthly"] == 7.0
    assert "--resize-disk" not in r["command"]
    assert r["command"].index("power-off") < r["command"].index("resize 1 --size s-1vcpu-2gb-amd") < r["command"].index("power-on")


def test_recommend_swap_triggers_memory():
    r = opslib.recommend({"mem_p95": 60, "swap_pct": 70}, CUR, SIZES)
    assert r["target"]["slug"] == "s-1vcpu-2gb-amd"


def test_recommend_cpu_pressure_needs_more_vcpus():
    r = opslib.recommend({"mem_p95": 50, "cpu_p95": 92}, CUR, SIZES)
    assert r["target"]["slug"] == "s-2vcpu-2gb-amd"


def test_recommend_none_when_quiet():
    r = opslib.recommend({"mem_p95": 56, "cpu_p95": 40, "disk_p95": 60, "swap_pct": 4}, CUR, SIZES)
    assert r["action"] == "none" and r["command"] is None


def test_recommend_disk_only_does_not_resize():
    r = opslib.recommend({"mem_p95": 40, "cpu_p95": 10, "disk_p95": 88}, CUR, SIZES)
    assert r["action"] == "disk" and r["command"] is None and "disk_warning" in r
    r = opslib.recommend({"mem_p95": 40, "disk_p95": 60, "disk_days_until_full": 5}, CUR, SIZES)
    assert r["action"] == "disk"


def test_recommend_no_bigger_size():
    r = opslib.recommend({"mem_p95": 95}, SIZES[-1], SIZES)
    assert r["target"] is None and r["command"] is None and any("No larger size" in n for n in r["notes"])


def test_percentile_and_cpu_series():
    assert opslib.percentile([1, 2, 3, 4, 5], 50) == 3
    assert opslib.percentile([], 95) is None
    cpu = {"data": {"result": [
        {"metric": {"mode": "idle"}, "values": [[0, "100"], [60, "130"], [120, "5"]]},   # reset at t=120
        {"metric": {"mode": "user"}, "values": [[0, "10"], [60, "40"], [120, "1"]]}]}}
    assert opslib.cpu_busy_pct_series(cpu) == [50.0]


def test_mem_series():
    tot = {"data": {"result": [{"values": [[0, "1000"], [60, "1000"]]}]}}
    av = {"data": {"result": [{"values": [[0, "250"], [60, "1500"]]}]}}
    assert opslib.mem_used_pct_series(tot, av) == [75.0, 0.0]


def test_project_cost():
    import calendar
    now = calendar.timegm((2026, 12, 16, 12, 0, 0))  # day 16 noon of 31
    c = opslib.project_cost(6.0, [{"name": "a", "monthly": 7}, {"name": "b", "monthly": 5}], now=now)
    assert c["run_rate_monthly"] == 12 and c["days_in_month"] == 31
    assert abs(c["projected_do_linear"] - 6.0 / (15.5 / 31)) < 0.01

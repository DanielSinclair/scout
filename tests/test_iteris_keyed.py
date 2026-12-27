"""Iteris 511 sites: keyless /List/GetData is disallowed by every Iteris robots.txt, so only the keyed developer API
(type ibi_api, /api/v2/get/<layer>?key=) is used. No enabled keyless 'ibi' entry; a keyed provider without its key
makes no HTTP request at all.
Run: uv run --with pytest pytest -q tests/test_iteris_keyed.py"""
import os
import sys
import tempfile
import urllib.request

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "tools"))
import lib  # noqa: E402
import providers  # noqa: E402
from providers import _util as u  # noqa: E402

MIGRATED = {"UT": ("UT511_KEY", "www.udottraffic.utah.gov", "approved"), "NC": ("NC511_KEY", "www.drivenc.gov", "approved"),
            "CT": ("CT511_KEY", "ctroads.org", "approved"), "AK": ("AK511_KEY", "511.alaska.gov", "approved"),
            "GA": ("GA511_KEY", "511ga.org", "pending")}


class AnyRoute:
    meta = {"states": []}
    miles = 10

    def locate(self, p):
        return 0.0, 1.0

    def roads(self):
        return None


def all_providers():
    return {k: pv for k, pv in lib._cfg("providers.json")["providers"].items() if not k.startswith("_")}


@pytest.fixture
def no_network(monkeypatch):
    """Every HTTP path an adapter could take fails the test."""
    calls = []

    def boom(*a, **k):
        calls.append(a[:1])
        raise AssertionError(f"HTTP request made: {a[:1]}")
    monkeypatch.setattr(lib, "CACHE", tempfile.mkdtemp())
    monkeypatch.setattr(lib, "get", boom)
    monkeypatch.setattr(u, "fetch", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    return calls


def test_no_keyless_ibi_provider_is_enabled():
    provs = all_providers()
    for k, pv in provs.items():
        if pv.get("type") == "ibi":
            assert pv.get("enabled") is False, k
            assert "robots.txt disallows /list/getdata" in pv.get("note", ""), k
        assert providers.skip_reason(pv) is not None or pv.get("type") != "ibi", k
    # even a config entry that forgets enabled:false is skipped
    assert providers.skip_reason({"type": "ibi", "base": "https://x.example"}) == "disabled"


def test_iteris_states_use_the_keyed_api():
    provs = all_providers()
    for st, (env, host, status) in MIGRATED.items():
        pv = provs[st]
        assert pv["type"] == "ibi_api" and pv["needs_key"] is True and pv["key_env"] == env, st
        assert pv["base"] == f"https://{host}" and pv.get("enabled", True) is not False, st
        assert pv["key_status"] == status, st
        assert {"cameras", "incidents"} <= set(pv["supplies"]) and pv["limits"]["calls_per_min"] <= 10, st
    for st in ("PA", "VT"):
        assert provs[st]["enabled"] is False and provs[st]["status"] == "disabled"


def test_keyed_providers_without_a_key_make_no_requests(monkeypatch, no_network):
    keyed = {k: pv for k, pv in all_providers().items() if pv.get("needs_key") is True}
    assert set(MIGRATED) <= set(keyed)
    for k, pv in keyed.items():
        monkeypatch.delenv(pv["key_env"], raising=False)
        assert providers.skip_reason(pv) in (f"needs_key:{pv['key_env']}", "disabled"), k
        for st in providers.states_of(k, pv):
            assert providers.cameras(st, pv) == []
            assert providers.incidents(st, pv, AnyRoute()) == []
            assert providers.conditions(st, pv, AnyRoute(), ["I-80"]) == []
            assert providers.chain_controls(st, pv, AnyRoute()) == []
    assert no_network == []


def test_ibi_api_adapter_refuses_without_key_before_any_request(monkeypatch, no_network):
    from providers import ibi_api
    pv = {**all_providers()["UT"]}
    monkeypatch.delenv("UT511_KEY", raising=False)
    with pytest.raises(RuntimeError, match="UT511_KEY not set"):
        ibi_api.cameras("UT", pv)
    assert no_network == []


def test_keyless_list_getdata_is_never_fetched(no_network):
    with pytest.raises(lib.KeylessIterisDisallowed):
        lib.ibi_list("https://www.udottraffic.utah.gov", "Cameras")
    assert no_network == []
    assert lib.ibi_states(["UT", "PA", "VT", "NC", "CT", "GA", "AK"]) == []


def test_keyed_camera_urls_are_map_cctv_stills(monkeypatch):
    from providers import ibi_api
    recs = [{"Id": 1, "Roadway": "I-80", "Latitude": 40.7, "Longitude": -111.9, "Location": "Parleys",
             "Views": [{"Id": 55, "Url": "/map/Cctv/55", "Status": "Enabled"},
                       {"Id": 56, "Url": "https://www.udottraffic.utah.gov/map/Cctv/56", "Status": "Enabled"}]}]
    cams = ibi_api.parse_cameras("UT", recs, "https://www.udottraffic.utah.gov")
    assert [c["url"] for c in cams] == ["https://www.udottraffic.utah.gov/map/Cctv/55",
                                        "https://www.udottraffic.utah.gov/map/Cctv/56"]
    assert [c["id"] for c in cams] == ["UT-55", "UT-56"]  # same ids as the old keyless catalog rows


def test_coverage_report_shows_key_pending_and_needs_key(monkeypatch):
    monkeypatch.setenv("RW_DATA", tempfile.mkdtemp())
    for m in ("store", "server", "mcp_events", "mcp_skills", "telemetry", "rest_api", "mdhtml"):
        sys.modules.pop(m, None)
    sys.path[:0] = [os.path.join(ROOT, "service")]
    import server
    for pv in all_providers().values():
        if pv.get("key_env"):
            monkeypatch.delenv(pv["key_env"], raising=False)
    monkeypatch.setenv("UT511_KEY", "set-for-test")
    rows = {r["state"]: r for r in server.coverage_report()["states"]}
    assert rows["UT"]["status"] == "live" and "key" not in rows["UT"]
    assert rows["GA"]["status"] == "coming" and rows["GA"]["key"] == "key pending"
    assert rows["NV"]["key"] == "key pending"
    for st in ("NC", "CT", "AK", "AZ", "LA"):
        assert rows[st]["status"] == "coming" and rows[st]["key"] == "needs key", st
    for st in ("PA", "VT", "NH", "ME"):
        assert rows[st]["status"] == "off" and "robots.txt" in rows[st]["reason"], st

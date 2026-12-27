"""Car simulator (sim/): Grok CLI stream parsing, scripted tool plan, SCREEN line, least-privilege grok args.
Run: uv run --with pytest --with "mcp>=1.2,<2" pytest -q tests/test_sim.py"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "sim"))
import agents  # noqa: E402


def lines(*evs):
    return [json.dumps(e) for e in evs]


def test_grok_stream_unwraps_use_tool_and_keeps_text_after_last_call():
    p = agents.GrokStreamParser()
    out = []
    for line in lines(
        {"type": "text", "data": "I'll check."},
        {"type": "tool_call", "toolCallId": "a", "toolName": "search_tool", "rawInput": {"query": "scout pass"}},
        {"type": "tool_call_update", "toolCallId": "a", "status": "completed",
         "content": [{"type": "content", "content": {"type": "text", "text": "{\"results\": []}"}}], "rawOutput": {"type": "SearchTool"}},
        {"type": "tool_call", "toolCallId": "b", "toolName": "use_tool",
         "rawInput": {"tool_name": "scout__pass_status", "tool_input": {"pass_name": "donner"}}},
        {"type": "tool_call_update", "toolCallId": "b", "status": None},
        {"type": "tool_call_update", "toolCallId": "b", "status": "completed",
         "rawOutput": {"type": "MCP", "output": {"OkayOutput": "Donner Pass (I-80): CLOSED both directions."}}},
        {"type": "text", "data": "Donner is closed.\nSCREEN: http://localhost:8787/map"},
        {"type": "end", "sessionId": "s1", "total_cost_usd": 0.01, "num_turns": 2, "stopReason": "end_turn"},
    ):
        out += p.feed(line)
    calls = [e for e in out if e["t"] == "tool_call"]
    results = [e for e in out if e["t"] == "tool_result"]
    assert [c["name"] for c in calls] == ["search_tool", "scout__pass_status"]
    assert calls[1]["args"] == {"pass_name": "donner"}
    assert results[0]["text"] == "{\"results\": []}"
    assert results[1] == {"t": "tool_result", "id": "b", "name": "scout__pass_status", "ok": True,
                          "text": "Donner Pass (I-80): CLOSED both directions."}
    assert p.session == "s1" and {"t": "session", "id": "s1"} in out
    assert agents.split_screen(p.answer) == ("Donner is closed.", "http://localhost:8787/map")


def test_grok_stream_marks_failed_mcp_calls():
    p = agents.GrokStreamParser()
    p.feed(json.dumps({"type": "tool_call", "toolCallId": "x", "toolName": "use_tool", "rawInput": {"tool_name": "scout__route_status"}}))
    [r] = p.feed(json.dumps({"type": "tool_call_update", "toolCallId": "x", "status": "failed",
                             "rawOutput": {"output": {"ErrOutput": "unknown route"}}}))
    assert r["ok"] is False and r["text"] == "unknown route" and r["name"] == "scout__route_status"


def test_split_screen_without_line():
    assert agents.split_screen(" Chains required on I-80. ") == ("Chains required on I-80.", None)


def test_scripted_plan():
    assert agents.scripted_plan("How's Donner Pass right now?") == [("pass_status", {"pass_name": "donner"})]
    assert agents.scripted_plan("what do the cameras on echo summit look like") == [
        ("pass_status", {"pass_name": "echo summit"}), ("camera_frames", {"max_images": 2})]
    assert agents.scripted_plan("Do I need chains on I-80?")[0] == ("pass_status", {"pass_name": "i80"})
    assert agents.scripted_plan("how are the roads on my drive")[0] == ("route_status", {})


def test_grok_args_least_privilege_and_resume():
    a = agents.grok_args("hi", "http://localhost:8787/", project="/tmp/p", session=None)
    assert a[a.index("--permission-mode") + 1] == "dontAsk"
    assert a[a.index("--allow") + 1] == "MCPTool(scout__*)" and a.count("--allow") == 1
    assert "run_terminal_cmd" in a[a.index("--disallowed-tools") + 1] and "--disable-web-search" in a
    assert "--session-id" in a and "--resume" not in a
    assert "http://localhost:8787/map" in a[a.index("--rules") + 1]
    b = agents.grok_args("again", "http://localhost:8787", project="/tmp/p", session="s1")
    assert b[b.index("--resume") + 1] == "s1" and "--session-id" not in b


def test_grok_config_is_project_scoped_public_mcp():
    toml = agents.grok_config_toml("https://scout.example/")
    assert 'url = "https://scout.example/mcp"' in toml and "headers" not in toml
    assert agents.GROK_PROJECT != os.path.expanduser("~")  # never the owner's global ~/.grok

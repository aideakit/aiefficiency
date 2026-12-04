"""AIEFF_DEBUG_PAYLOAD=1 records the shape of hook payloads, never their values (audit F-14, step 1)."""

import json

from aiefficiency import hook, paths

SECRET = "sk-test-0123456789abcdef"
PAYLOAD = {"session_id": "cx-1", "turn_id": "1", "cwd": "E:\\proj", "hook_event_name": "PostToolUse",
           "tool_name": "Bash", "tool_use_id": "call_1", "tool_input": {"command": f"echo {SECRET}"},
           "tool_response": json.dumps({"exit_code": 0, "wall_time_seconds": 20.1, "output": SECRET})}


def _shapes():
    path = paths.state_dir() / "payload-shapes.jsonl"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_shape_is_recorded_without_values_when_enabled(isolated_state, monkeypatch):
    monkeypatch.setenv("AIEFF_DEBUG_PAYLOAD", "1")
    hook.run("codex", "post", json.dumps(PAYLOAD))
    text = _shapes()
    assert SECRET not in text and "E:\\\\proj" not in text and "call_1" not in text
    shape = json.loads(text.splitlines()[0])
    assert (shape["client"], shape["event"]) == ("codex", "post")
    assert shape["shape"]["tool_response"] == {"json": {"exit_code": "int", "wall_time_seconds": "float",
                                                        "output": f"str[{len(SECRET)}]"}}
    assert shape["shape"]["tool_input"] == {"command": f"str[{len('echo ' + SECRET)}]"}


def test_nothing_is_recorded_by_default(isolated_state, monkeypatch):
    monkeypatch.delenv("AIEFF_DEBUG_PAYLOAD", raising=False)
    hook.run("codex", "post", json.dumps(PAYLOAD))
    assert _shapes() == ""

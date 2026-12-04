import pytest

from aiefficiency import classify, events


@pytest.mark.parametrize("cmd", [
    "pytest -q",
    "uv run pytest tests/test_x.py -k foo",
    "python -m pytest",
    "& .venv\\Scripts\\python.exe -m pytest tests -q",
    'cd "/e/proj" && npm test',
    "npm run build",
    "pnpm lint",
    "npx tsc --noEmit",
    "cargo test --all",
    "go test ./...",
    "dotnet build",
    "ruff check src",
    "mypy src",
    "node --test",
    "python -m scripts.run_checks --full",
    "gradlew test",
])
def test_verification_commands(cmd):
    assert classify.is_verification(cmd)


@pytest.mark.parametrize("cmd", [
    'git commit -m "fix pytest config"',
    "pip install pytest",
    "uv add --dev pytest",
    "npm install",
    "rg pytest src",
    "cat pytest.ini",
    "pytest --version",
    "npx jest --watch",
    "ls -la",
    "echo npm test",
    "",
])
def test_not_verification(cmd):
    assert not classify.is_verification(cmd)


def test_project_extra_and_ignore():
    assert classify.is_verification("node test.cjs", extra=["node test.cjs"])
    assert not classify.is_verification("pytest -m slow", ignore=["-m slow"])


def test_window_base_and_cd():
    assert classify.window_base("pytest -q 2>&1 | tail -20") == ("pytest -q", True)
    assert classify.window_base("pytest -q | Select-Object -Last 5") == ("pytest -q", True)
    assert classify.window_base("pytest -q") == ("pytest -q", False)
    eff = classify.effective_cwd("C:/x", 'cd "/e/proj" && pytest')
    assert eff.replace("\\", "/").lower().endswith("e:/proj")
    assert classify.effective_cwd("C:/x", "pytest") == "C:/x"


def test_claude_events():
    ok = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": "a", "duration_ms": 1500,
                              "tool_input": {"command": "pytest"}, "tool_response": {"stdout": "1 passed", "stderr": "", "interrupted": False}}, "claude")
    assert (ok.kind, ok.tool, ok.exit_code, ok.duration_ms, ok.response_text) == ("post", "shell", 0, 1500, "1 passed")
    fail = events.from_payload({"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "tool_input": {"command": "pytest"},
                                "error": "Exit code 2\nboom"}, "claude")
    assert (fail.kind, fail.exit_code) == ("postfail", 2)
    bg = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                              "tool_input": {"command": "pytest", "run_in_background": True},
                              "tool_response": {"backgroundTaskId": "b1", "stdout": ""}}, "claude")
    assert bg.background
    rd = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "a"},
                              "tool_response": {"type": "text", "file": {"filePath": "a", "content": "hello"}}}, "claude")
    assert (rd.tool, rd.response_text) == ("read", "hello")


def test_codex_events():
    text = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "pytest"},
                                "tool_response": "Chunk ID: 1\nWall time: 2.1 seconds\nProcess exited with code 1\nOutput:\nFAILED"}, "codex")
    assert text.exit_code == 1
    js = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "pytest"},
                              "tool_response": '{"output": "3 passed", "metadata": {"exit_code": 0, "duration_seconds": 1.2}}'}, "codex")
    assert (js.exit_code, js.response_text) == (0, "3 passed")
    unknown = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "pytest"},
                                   "tool_response": "3 passed"}, "codex")
    assert unknown.exit_code is None
    patch = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "apply_patch", "tool_input": {}}, "codex")
    assert patch.tool == "edit"


@pytest.mark.real_verdict
def test_command_keys_and_exit_reliability():
    from aiefficiency import verdict

    assert classify.command_key('cd "/e/p" && pytest -q; echo "EXIT=$?"') == "pytest -q"
    assert classify.command_key("Set-Location -LiteralPath 'E:\\p'; python -m unittest discover -s tests -v 2>&1") == \
        "python -m unittest discover -s tests -v 2>&1"
    assert classify.effective_cwd("C:\\x", "Set-Location -Path 'E:\\p'; pytest").lower() == "e:\\p"
    assert classify.loose_key("python -m pytest -v --tb=short -rA") == "python -m pytest"
    assert classify.loose_key("pytest -k slow -x") == "pytest -k slow -x"
    assert verdict.exit_reliable('cd "/e/p" && pytest -q')
    assert verdict.exit_reliable("pytest -q && ruff check .")
    assert not verdict.exit_reliable("pytest -q | tail -5")
    assert not verdict.exit_reliable('pytest -q; echo "EXIT=$?"')
    assert verdict.exit_reliable('pytest -k "a or b"')
    assert verdict.judge("pytest -q", "3 passed in 0.1s", 0)[0] == "pass"
    assert verdict.judge("pytest -q", "3 passed in 0.1s", 1)[0] == "fail"
    assert verdict.judge("ruff check . | tail -3", "All checks passed!", 0)[0] == "pass"
    assert verdict.judge("ruff check . | tail -3", "Found 2 errors.", 0)[0] == "fail"
    assert verdict.judge("npm test | tail -3", "done", 0)[0] == "unknown"

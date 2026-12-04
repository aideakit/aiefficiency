"""1.6.6, observer case 03.12.2026 (a multi-agent integration exercise): `python3 - <<'EOF'` with an empty body, `python3 -` and a
bare `python` in a Claude shell call on Windows sit in Python's interactive prompt until the 120 s tool timeout (the
null device answers isatty() with true). The pre-shell hook holds such a call once; an identical repeat runs; every
call that gives Python its program is left alone."""

import os

import pytest
from conftest import Agent, context, denied

from aiefficiency import detectors, stdin_python, store

HANGS_BASH = [
    "python3 - <<'EOF' 2>/dev/null || echo nopython\nEOF\ntail -c 600 src/chat/live.test.ts",  # E6 20:44:53
    "cd E:/x/wt && python3 - <<'E' 2>&1 || true\nE\nE:/v/python.exe - <<'E'\np=1\nE",          # E6 01:31:11
    "cd x && python3 - 2>/dev/null || true; node -e \"x\"",                                    # E6 00:50:05
    "python3",
    "python -",
    "python3 - </dev/null",
    "python3 - <<-EOF\n\tEOF\n",
    "X=1 C:/example/tools/.venv/Scripts/python.exe -I -B -",
    "timeout 10 python -i -c pass",
    "python3 -i x.py",
    "python -X utf8 -",
    "python3 - <<'A' && python3 - <<'B'\nprint(1)\nA\nB",
]
QUIET_BASH = [
    "python3 - <<'EOF'\nprint(1)\nEOF",
    "python3 - <<'EOF'\n\nEOF",           # one blank line is data, not the null device (checked 03.12.2026)
    "echo x | python3 -",
    "python3 -c 'print(1)'",
    "python3 script.py",
    "python3 -m pytest -q",
    "python3 - < x.py",
    "python3 - <<<''",
    "python --version",
    "python -V",
    "python -Bc 'x'",
    "python -W ignore x.py",
    "cat a <<EOF > s.sh\npython -\nEOF",   # Python inside a here-document body is data
    "echo 'python -'",
    "for f in a; do python3 -; done",      # loops are not followed: no hold
    "cd \"$(git rev-parse --show-toplevel)\" && python3 -",
    "python3 - <<'A' && python3 - <<'B'\nprint(1)\nA\nprint(2)\nB",
    "pythonw -",
]
HANGS_POWERSHELL = ["python3 -", "python", "& 'E:/v/python.exe' -", "python - 2>$null; echo ok"]
QUIET_POWERSHELL = ["'x' | python3 -", "python -c 'print(1)'", "@'\nprint(1)\n'@ | python -", "python script.py",
                    "foreach ($f in 1) { python - }", "python - < x.py"]


@pytest.mark.parametrize("command", HANGS_BASH)
def test_bash_calls_that_wait_on_an_empty_input(command):
    assert stdin_python.hang(command, "Bash")


@pytest.mark.parametrize("command", QUIET_BASH)
def test_bash_calls_that_give_python_its_program(command):
    assert stdin_python.hang(command, "Bash") is None


@pytest.mark.parametrize("command", HANGS_POWERSHELL)
def test_powershell_calls_that_wait_on_an_empty_input(command):
    assert stdin_python.hang(command, "PowerShell")


@pytest.mark.parametrize("command", QUIET_POWERSHELL)
def test_powershell_calls_that_give_python_its_program(command):
    assert stdin_python.hang(command, "PowerShell") is None


def _windows(monkeypatch):
    monkeypatch.setattr(detectors, "WINDOWS", True)


def test_the_hook_holds_once_and_an_identical_repeat_runs(project, monkeypatch):
    _windows(monkeypatch)
    agent = Agent(project)
    command = "python3 - <<'EOF' 2>/dev/null || echo nopython\nEOF\necho ok"
    out, action = agent.pre(command)
    assert denied(out) and action == "stdin-python"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "python3 -" in reason and "interactive prompt" in reason and "-c" in reason
    out, action = agent.pre(command)
    assert not denied(out) and action == "stdin-python-repeat"
    con = store.connect()
    try:
        rows = con.execute("SELECT status FROM signals WHERE type='stdin_python' ORDER BY id").fetchall()
    finally:
        con.close()
    assert [row["status"] for row in rows] == ["shown", "overridden"]


def test_another_agent_is_held_on_its_own_first_call(project, monkeypatch):
    _windows(monkeypatch)
    main = Agent(project)
    helper = Agent(project, session=main.session, agent_id="a1")
    assert denied(main.pre("python3 -")[0])
    assert denied(helper.pre("python3 -")[0])


@pytest.mark.parametrize("command", ["python3 - <<'EOF'\nprint(1)\nEOF", "python -m pytest -q", "echo python"])
def test_the_hook_is_silent_when_python_gets_its_program(project, monkeypatch, command):
    _windows(monkeypatch)
    out, action = Agent(project).pre(command)
    assert not denied(out) and "interactive prompt" not in context(out) and not action.startswith("stdin-python")


def test_only_windows_and_claude_are_held(project, monkeypatch):
    monkeypatch.setattr(detectors, "WINDOWS", False)
    assert not Agent(project).pre("python3 -")[1].startswith("stdin-python")
    _windows(monkeypatch)
    assert not Agent(project, client="codex").pre("python3 -")[1].startswith("stdin-python")


def test_powershell_tool_is_held(project, monkeypatch):
    _windows(monkeypatch)
    out, action = Agent(project).pre("python -", tool="PowerShell")
    assert denied(out) and action == "stdin-python"


def test_without_a_session_record_the_text_is_advice_only(project, monkeypatch):
    _windows(monkeypatch)
    monkeypatch.setattr(detectors, "_signal", lambda *a, **k: False)  # another writer holds the database
    out, action = Agent(project).pre("python3 -")
    assert not denied(out) and action == "stdin-python-note" and "interactive prompt" in context(out)


@pytest.mark.skipif(os.name != "nt", reason="the null device answers isatty() only on Windows")
def test_the_null_device_reads_as_a_console_here():
    """The premise of the hold, measured without starting the prompt: a child Python sees isatty() true on NUL."""
    import subprocess
    import sys

    with open(os.devnull, "rb") as null:
        res = subprocess.run([sys.executable, "-I", "-c", "import sys; print(sys.stdin.isatty())"], stdin=null,
                             capture_output=True, text=True, timeout=30, check=True)
    assert res.stdout.strip() == "True"

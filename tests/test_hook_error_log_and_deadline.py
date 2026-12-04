"""Audit 02.12.2026: the hook never raises out of its error log (F-25) and never outlives its hard deadline.

The deadline is the owner's hard limit for 1.4.6: whatever a hook is doing (a stuck regex, a locked database, a slow
git or Node subprocess, a client that never closes stdin), it ends with exit 0 and no output, so the agent's call goes
on as if AIEFFICIENCY were not installed, and one line in errors.log names the client, the event and the deadline.
"""

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiefficiency import hook

SRC = Path(__file__).resolve().parents[1] / "src"


class _BadStr(Exception):
    def __str__(self):
        raise RuntimeError("str failed")


def test_log_error_never_raises_even_when_the_message_cannot_be_built(isolated_state):
    hook._log_error(_BadStr())


def test_main_fails_open_when_the_error_message_itself_fails(isolated_state, monkeypatch):
    def broken_run(*_args):
        raise _BadStr()

    monkeypatch.setattr(hook, "run", broken_run)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    assert hook.main(["--client", "claude", "--event", "pre"]) == 0


@pytest.mark.parametrize(("raw", "expected"), [(None, 6.0), ("", 6.0), ("abc", 6.0), ("0", 6.0), ("-1", 6.0),
                                               ("nan", 6.0), ("inf", 6.0), ("601", 6.0), ("2.5", 2.5)])
def test_deadline_comes_from_the_environment_only_when_valid(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("AIEFF_HOOK_DEADLINE_S", raising=False)
    else:
        monkeypatch.setenv("AIEFF_HOOK_DEADLINE_S", raw)
    assert hook.HARD_DEADLINE_S == 6.0
    assert hook._deadline_s() == expected


def _child(code: str, state: Path, deadline: str, **popen):
    script = (f"import sys, time\nsys.path.insert(0, {str(SRC)!r})\nfrom aiefficiency import hook\n{code}\n"
              "sys.exit(hook.main(['--client', 'claude', '--event', 'pre']))\n")
    env = {**os.environ, "AIEFF_STATE_DIR": str(state), "AIEFF_HOOK_DEADLINE_S": deadline}
    return subprocess.Popen([sys.executable, "-I", "-B", "-c", script], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, **popen)


def _deadline_lines(state: Path) -> list[str]:
    log = state / "errors.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_a_stuck_hook_ends_at_its_deadline_with_exit_0_and_no_output(isolated_state):
    started = time.monotonic()
    proc = _child("hook.run = lambda *args: time.sleep(30)", isolated_state, "1", stdin=subprocess.PIPE)
    out, err = proc.communicate(json.dumps({"hook_event_name": "PreToolUse"}).encode(), timeout=20)
    elapsed = time.monotonic() - started
    assert (proc.returncode, out) == (0, b""), err
    assert elapsed < 2.0, elapsed
    lines = _deadline_lines(isolated_state)
    assert len(lines) == 1 and "HookDeadline" in lines[0] and "claude" in lines[0] and "1 s" in lines[0], lines


def test_the_deadline_also_covers_a_stdin_that_never_closes(isolated_state):
    started = time.monotonic()
    proc = _child("", isolated_state, "1", stdin=subprocess.PIPE)
    try:
        proc.wait(timeout=20)
    finally:
        proc.stdin.close()
    elapsed = time.monotonic() - started
    assert proc.returncode == 0 and proc.stdout.read() == b""
    assert elapsed < 2.0, elapsed
    assert len(_deadline_lines(isolated_state)) == 1


def test_a_normal_hook_ends_at_once_and_logs_nothing(isolated_state, tmp_path):
    payload = {"session_id": "s", "cwd": str(tmp_path), "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_use_id": "t", "tool_input": {"command": "git status"}}
    started = time.monotonic()
    proc = _child("", isolated_state, "3", stdin=subprocess.PIPE)
    out, err = proc.communicate(json.dumps(payload).encode(), timeout=20)
    assert (proc.returncode, out) == (0, b""), err
    assert time.monotonic() - started < 2.5
    assert _deadline_lines(isolated_state) == []

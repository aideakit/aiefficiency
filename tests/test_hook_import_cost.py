"""The hook process of an ordinary shell command imports only what it uses (release 1.5.6).

Before 1.5.6 a post hook for an ordinary command imported dataclasses (and with it inspect), subprocess, shutil, uuid
and procwin (ctypes) without using any of them: about 28 ms of a 113 ms call (python -X importtime). The records on
the hook path use _record.frozen_record, and checkrun and fingerprint bind those modules through _lazy.lazy_module.
The import test fails on 1.5.5."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from aiefficiency import _lazy, checkrun, store
from aiefficiency._record import frozen_record
from aiefficiency.attribution import Actor
from aiefficiency.classify import RunChecksInvocation
from aiefficiency.config import CheckInputs

SRC = Path(__file__).resolve().parents[1] / "src"
HEAVY = ("dataclasses", "inspect", "subprocess", "shutil", "ctypes", "aiefficiency.procwin", "uuid")
SESSION = "s-import-cost"

_PROBE = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from aiefficiency import hook
out, action = hook.run(sys.argv[2], "", sys.argv[3])
print(json.dumps({"action": action, "out": out, "loaded": [m for m in json.loads(sys.argv[4]) if m in sys.modules]}))
"""


def _probe(client, payload, env):
    res = subprocess.run([sys.executable, "-I", "-B", "-c", _PROBE, str(SRC), client, json.dumps(payload), json.dumps(HEAVY)],
                         capture_output=True, text=True, env=env, timeout=60, check=False)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


@pytest.fixture
def hook_env(isolated_state):
    import os

    return {**os.environ, "AIEFF_STATE_DIR": str(isolated_state)}


def _claude(project, event, command, tool_use_id, **extra):
    return {"session_id": SESSION, "transcript_path": "", "cwd": str(project), "hook_event_name": event,
            "tool_name": "Bash", "tool_use_id": tool_use_id, "tool_input": {"command": command}, **extra}


@pytest.mark.parametrize("kind", ["post", "postfail", "codex-post", "pre"])
def test_an_ordinary_command_hook_loads_no_heavy_module(git_project, hook_env, kind):
    if kind == "post":
        client, payload = "claude", _claude(git_project, "PostToolUse", "ls -la", "t1", duration_ms=20,
                                            tool_response={"stdout": "a\nb\n", "stderr": "", "interrupted": False})
    elif kind == "postfail":
        client, payload = "claude", _claude(git_project, "PostToolUseFailure", "false", "t2", duration_ms=20,
                                            error="Exit code 1")
    elif kind == "codex-post":
        client = "codex"
        payload = {**_claude(git_project, "PostToolUse", "ls", "c1"), "turn_id": "1", "model": "m",
                   "permission_mode": "default",
                   "tool_response": "Chunk ID: a\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\nx\n"}
    else:
        client, payload = "claude", _claude(git_project, "PreToolUse", "ls -la", "t3")
    got = _probe(client, payload, hook_env)
    assert got["loaded"] == []
    if kind == "pre":
        assert got["action"] == "not-verification"
        return
    assert got["action"] == "streak-1"
    con = store.connect()
    try:  # the post still records its call: the seen guard, the output streak and the measurement
        assert con.execute("SELECT COUNT(*) FROM seen WHERE kind='post'").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM streaks WHERE session=?", (SESSION,)).fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM measurements WHERE session=?", (SESSION,)).fetchone()[0] == 1
    finally:
        con.close()


def test_a_check_still_loads_what_it_needs(git_project, hook_env):
    """Control: a check's pre hook hashes the project with git, so subprocess is imported on first use."""
    got = _probe("claude", _claude(git_project, "PreToolUse", "python -m pytest -q", "t4"), hook_env)
    assert "subprocess" in got["loaded"]


@frozen_record
class _Point:
    x: int
    y: int = 0
    label: str | None = None


def test_frozen_record_arguments_and_defaults():
    assert _Point(1) == _Point(x=1) == _Point(1, 0, None)
    assert _Point(1, label="a").label == "a"
    assert _Point(1).y == 0
    with pytest.raises(TypeError, match="missing required argument: 'x'"):
        _Point()
    with pytest.raises(TypeError, match="takes 3 positional arguments but 4 were given"):
        _Point(1, 2, "a", 4)
    with pytest.raises(TypeError, match="unexpected keyword argument 'z'"):
        _Point(1, z=2)
    with pytest.raises(TypeError, match="multiple values for argument 'x'"):
        _Point(1, x=2)


def test_frozen_record_is_immutable_hashable_and_compares_by_class():
    p = _Point(1, 2)
    with pytest.raises(AttributeError):
        p.x = 5
    with pytest.raises(AttributeError):
        del p.y
    assert hash(p) == hash(_Point(1, 2)) and len({p, _Point(1, 2), _Point(2, 1)}) == 2
    assert p != (1, 2, None)
    assert repr(p) == "_Point(x=1, y=2, label=None)"
    match p:
        case _Point(a, b, c):
            assert (a, b, c) == (1, 2, None)


def test_frozen_record_needs_fields():
    with pytest.raises(TypeError, match="needs annotated fields"):
        @frozen_record
        class _Empty:
            pass


def test_the_hot_path_records_keep_their_fields():
    assert Actor("claude", "s") == Actor(client="claude", session="s", agent=None)
    assert Actor.__match_args__ == ("client", "session", "agent", "role", "surface", "task", "turn", "call")
    assert RunChecksInvocation.__match_args__ == ("target", "script", "input_argv", "args", "test_inputs")
    assert CheckInputs(("x",), ".", (), ()).optional_env == () and CheckInputs(("x",), ".", (), ()).runner == ""


def test_a_lazy_module_reads_the_real_module_and_keeps_writes_to_itself():
    import shutil

    lazy = _lazy.lazy_module("shutil")
    assert lazy.which is shutil.which
    lazy.which = "shadow"
    assert lazy.which == "shadow" and shutil.which is not None and shutil.which != "shadow"
    del lazy.which
    assert lazy.which is shutil.which


def test_undoing_a_patch_through_checkrun_procwin_keeps_procwin(monkeypatch):
    """pytest's undo deletes an attribute that was not in the proxy's own __dict__: the real one must survive
    (a first version that forwarded the delete removed procwin.IS_WIN and failed 29 tests)."""
    from aiefficiency import procwin

    real = procwin.IS_WIN
    with monkeypatch.context() as mp:
        mp.setattr(checkrun.procwin, "IS_WIN", "patched")
        assert checkrun.procwin.IS_WIN == "patched"
        assert procwin.IS_WIN is real
    assert procwin.IS_WIN is real and checkrun.procwin.IS_WIN is real

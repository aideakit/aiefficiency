"""Night of 28-29.11: AIEFFICIENCY reached subagents less than it should.
1. `timeout 600 <shared .venv python> -m pytest ...` and `VAR=<path> <python> ...` counted the interpreter (or the
   variable's folder) as a file outside the project: the hook ignored 135 checks.
2. Sessions and subagents start in a parent folder without git while the checks run in project copies: the cards never named
   them.
3. `aieff run` started by a subagent was recorded under the main agent (no subagent id).
Each test failed on 1.3.0, except the controls."""

import os
import subprocess
import time

from conftest import Agent, context, declare_inputs
from test_checkrun import PY

GENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def _layout(tmp_path):
    """coop/ (no git) / room (git) / Temp/x/wt (the copy); a shared interpreter outside the copy."""
    coop = tmp_path / "coop"
    room = coop / "room"
    (room / "tests").mkdir(parents=True)
    (room / "tests" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (coop / ".aiefficiency.toml").write_text("", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=room, check=True, env=GENV, capture_output=True)
    venv = tmp_path / "shared" / ".venv" / "Scripts"
    venv.mkdir(parents=True)
    py = venv / "python.exe"
    py.write_text("", encoding="utf-8")
    temp = tmp_path / "pytest-tmp" / "room"
    temp.mkdir(parents=True)
    return coop, room, py, temp


# 1. wrappers and variables before the program ---------------------------------------------------------------

def test_wrapper_and_variables_are_not_files_of_the_check(tmp_path):
    from aiefficiency import classify

    _, room, py, temp = _layout(tmp_path)
    r = str(room)
    for cmd in (f"timeout 600 {py.as_posix()} -m pytest -q tests/test_a.py",
                f"PYTEST_DEBUG_TEMPROOT={temp.as_posix()} {py.as_posix()} -m pytest -q tests",
                f"S={temp.as_posix()}; PYTEST_DEBUG_TEMPROOT=$S/x timeout 600 {py.as_posix()} -m pytest -q",
                f"env PYTEST_DEBUG_TEMPROOT={temp.as_posix()} time {py.as_posix()} -m pytest -q",
                f"timeout -k 5 600 {py.as_posix()} -m pytest -q"):
        assert not classify.foreign_paths(cmd, r, r), cmd
    # controls: a test file outside the project still is
    other = tmp_path / "other_test.py"
    other.write_text("", encoding="utf-8")
    assert classify.foreign_paths(f"timeout 600 {py.as_posix()} -m pytest {other.as_posix()}", r, r)
    assert classify.foreign_paths(f"{py.as_posix()} -m pytest {other.as_posix()}", r, r)


def test_env_signature_names_the_program_behind_the_wrapper():
    from aiefficiency import fingerprint

    assert fingerprint._program("timeout 600 python -m pytest -q") == "python"
    assert fingerprint._program("PYTEST_DEBUG_TEMPROOT=/tmp/x timeout 600 E:/v/python.exe -m pytest") == "E:/v/python.exe"
    assert fingerprint._program("env A=1 time uv run pytest") == "uv"


def test_hook_records_a_check_started_through_timeout(tmp_path):
    from test_checkrun import rows

    _, room, py, temp = _layout(tmp_path)
    cmd = f"PYTEST_DEBUG_TEMPROOT={temp.as_posix()} timeout 600 {py.as_posix()} -m pytest -q tests/test_a.py"
    Agent(room).run(cmd, stdout="1 passed in 30.0s")
    assert rows() and rows()[-1]["outcome"] == "pass"


# 2. cards for a folder without git ---------------------------------------------------------------------------

def test_cards_in_a_folder_without_git_name_the_checks_of_projects_inside(tmp_path):
    _, room, _, _ = _layout(tmp_path)
    coop = room.parent
    declare_inputs(room, "uv run pytest -q")
    Agent(room).run("uv run pytest -q", stdout="3 passed in 30.0s")
    sub = Agent(coop, agent_id="ag1")
    out, action = sub.call({**sub._base("SubagentStart")})
    text = context(out)
    assert "uv run pytest" in text and "room" in text, (action, text)
    main = Agent(coop)
    out, _ = main.call({**main._base("SessionStart"), "source": "startup"})
    assert "uv run pytest" in context(out)


def test_cards_stay_quiet_for_old_checks_below(tmp_path):
    from aiefficiency import store

    _, room, _, _ = _layout(tmp_path)
    Agent(room).run("uv run pytest -q", stdout="3 passed in 30.0s")
    con = store.connect()
    con.execute("UPDATE runs SET t_start=t_start-100000, t_end=t_end-100000")
    con.close()
    sub = Agent(room.parent, agent_id="ag1")
    out, _ = sub.call({**sub._base("SubagentStart")})
    assert "uv run pytest" not in context(out)


# 3. subagent id in an aieff run receipt ---------------------------------------------------------------------

def test_aieff_run_of_a_subagent_records_the_subagent(tmp_path, monkeypatch):
    from aiefficiency import checkrun, store

    _, room, _, _ = _layout(tmp_path)
    sid = "sess-main-1"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    monkeypatch.delenv("AIEFF_TOOL_USE_ID", raising=False)
    for k in [k for k in os.environ if k.startswith("CODEX_")]:
        monkeypatch.delenv(k, raising=False)
    sub = Agent(room, session=sid, agent_id="agent-sub-7")
    cmd_inner = f"{PY} -c pass"
    sub.pre(f'& "{PY}" -I -B C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.py run -- {cmd_inner}')
    con = store.connect()
    spec = checkrun.RunSpec([PY, "-c", "pass"], str(room))
    _, _, info = checkrun.reusable(con, spec)
    # 1.4.7 (audit F-15): no client passes AIEFF_TOOL_USE_ID, so the single pending call of this folder names the run.
    rid = checkrun.start_record(con, spec, info)
    row = con.execute("SELECT agent,tool_use_id FROM runs WHERE id=?", (rid,)).fetchone()
    assert tuple(row) == ("agent-sub-7", sub.last_id)
    # A consumed call no longer identifies the next run.
    rid2 = checkrun.start_record(con, spec, info)
    assert con.execute("SELECT agent FROM runs WHERE id=?", (rid2,)).fetchone()[0] is None
    # An explicit call ID still selects its own call.
    sub.pre(f'& "{PY}" -I -B C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.py run -- {cmd_inner}')
    monkeypatch.setenv("AIEFF_TOOL_USE_ID", sub.last_id)
    rid3 = checkrun.start_record(con, spec, info)
    row = con.execute("SELECT agent,tool_use_id FROM runs WHERE id=?", (rid3,)).fetchone()
    assert tuple(row) == ("agent-sub-7", sub.last_id)
    con.close()


def test_aieff_run_of_the_main_agent_stays_main(tmp_path, monkeypatch):
    from aiefficiency import checkrun, store

    _, room, _, _ = _layout(tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-main-2")
    for k in [k for k in os.environ if k.startswith("CODEX_")]:
        monkeypatch.delenv(k, raising=False)
    parent = Agent(room, session="sess-main-2")
    parent.pre(f'aieff run -- {PY} -c pass')
    monkeypatch.setenv("AIEFF_TOOL_USE_ID", parent.last_id)
    con = store.connect()
    spec = checkrun.RunSpec([PY, "-c", "pass"], str(room))
    _, _, info = checkrun.reusable(con, spec)
    rid = checkrun.start_record(con, spec, info)
    row = con.execute("SELECT agent,tool_use_id FROM runs WHERE id=?", (rid,)).fetchone()
    assert tuple(row) == ("", parent.last_id)
    con.close()


def test_time_module():
    assert time.time() > 0

"""1.8.9, stream D: `[gate] hold` (default false) turns the hook's hold of a repeated check on or off.

With hold off the hook still records its receipt and gives the earlier run as advice, the command runs; `aieff run`
keeps answering with a ready receipt and joining a running same check (those use `[gate] rerun`, not `hold`).
The rest of the suite runs with the hold on (tests/conftest.py); this file keeps the real default (`hold_default`).
"""

import subprocess
import sys
import time

import pytest
from conftest import Agent, context, declare_inputs, denied

from aiefficiency import config, messages, store

pytestmark = pytest.mark.hold_default

CMD = "python -m pytest -q"
PY = sys.executable
WIN = sys.platform == "win32"
SHELL = "PowerShell" if WIN else "Bash"


def _config(project, gate):
    (project / config.PROJECT_CONFIG).write_text(gate, encoding="utf-8")


def _hook_runs(project):
    con = store.connect()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM runs WHERE source='hook' ORDER BY id")]
    finally:
        con.close()


def _signals(kind):
    con = store.connect()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM signals WHERE type=?", (kind,))]
    finally:
        con.close()


def _aieff(*args, cwd):
    import os

    from conftest import ENTRY

    env = {**os.environ}
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CLAUDECODE", None)
    return subprocess.run([PY, "-I", "-B", str(ENTRY), *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=120, check=False)


def _unittest_project(project, sleep_s):
    (project / "tests").mkdir(exist_ok=True)
    (project / "tests" / "test_x.py").write_text(
        f"import time, unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        time.sleep({sleep_s})\n",
        encoding="utf-8")
    command = [PY, "-m", "unittest", "discover", "-s", "tests"]
    declare_inputs(project, command)
    return command


# configuration


def test_hold_is_off_by_default_and_follows_the_setting(tmp_path):
    assert config.ProjectConfig().gate_hold is False
    assert config.load(str(tmp_path)).gate_hold is False
    _config(tmp_path, "[gate]\nmin_seconds = 1\n")
    assert config.load(str(tmp_path)).gate_hold is False
    _config(tmp_path, "[gate]\nhold = true\n")
    cfg = config.load(str(tmp_path))
    assert (cfg.gate_hold, cfg.gate_rerun, cfg.error) == (True, True, "")
    _config(tmp_path, "[gate]\nhold = false\n")
    assert config.load(str(tmp_path)).gate_hold is False


@pytest.mark.parametrize("value", ['"yes"', "1", "[true]"])
def test_malformed_hold_is_a_config_error(tmp_path, value):
    _config(tmp_path, f"[gate]\nhold = {value}\n")
    cfg = config.load(str(tmp_path))
    assert cfg.error.startswith(config.PROJECT_CONFIG + ": [gate] hold must be true or false"), cfg.error
    assert cfg.gate_hold is False


def test_advise_mode_turns_the_hold_off_even_when_set(tmp_path, monkeypatch):
    _config(tmp_path, "[gate]\nhold = true\n")
    assert config.load(str(tmp_path)).gate_hold is True
    monkeypatch.setenv("AIEFF_MODE", "advise")
    cfg = config.load(str(tmp_path))
    assert (cfg.gate_hold, cfg.gate_rerun) == (False, False)


# the hook


def test_default_off_gives_advice_and_a_receipt_and_never_denies(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    pre, post = a.run(CMD, stdout="12 passed in 40.1s", duration_ms=40100)
    assert pre[0] is None and post[0] is None
    out, action = a.pre(CMD)
    assert not denied(out) and action == "advise"
    text = context(out)
    assert "Repeat run" in text and "PASSED" in text and "This run goes ahead (advice only)" in text
    assert [s["status"] for s in _signals("rerun_advice")] == ["shown"] and _signals("rerun_hold") == []
    rows = _hook_runs(project)
    assert len(rows) == 2 and rows[1]["outcome"] == "running" and not rows[1]["independent"]  # the receipt row of the repeat
    a.post(CMD, stdout="12 passed in 40.1s", duration_ms=40100)
    assert [r["outcome"] for r in _hook_runs(project)] == ["pass", "pass"]
    out, action = a.pre(CMD)  # every further identical call is advised, never denied
    assert not denied(out) and action == "advise"


def test_other_session_and_subagent_are_advised_not_held(project):
    declare_inputs(project, CMD)
    Agent(project).run(CMD, stdout="3 passed")
    other = Agent(project)
    out, action = other.pre(CMD)
    assert not denied(out) and action == "advise" and "by another session" in context(out)
    sub = Agent(project, session=other.session, agent_id="agent-1")
    out, action = sub.pre(CMD)
    assert not denied(out) and action == "advise"


def test_hold_true_holds_and_the_next_identical_call_runs(project):
    _config(project, "[gate]\nhold = true\n")
    declare_inputs(project, CMD)
    a = Agent(project)
    pre, post = a.run(CMD, stdout="12 passed in 40.1s", duration_ms=40100)
    assert pre[0] is None and post[0] is None
    out, action = a.pre(CMD)
    assert denied(out) and action == "hold"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "PASSED" in reason and "earlier run, not a new run" in reason
    assert [s["status"] for s in _signals("rerun_hold")] == ["shown"] and _signals("rerun_advice") == []
    out, action = a.pre(CMD)  # the agent decides it really needs the run
    assert out is None and action == "override"
    assert [s["status"] for s in _signals("rerun_hold")] == ["overridden"]
    out, action = a.pre(CMD)
    assert not denied(out) and action == "after-override"


def test_hold_true_still_holds_a_second_start_while_the_check_runs(project):
    _config(project, "[gate]\nhold = true\n")
    cmd = _unittest_project(project, 4)
    _aieff("run", "--background", "--", *cmd, cwd=project)
    time.sleep(0.8)
    display = subprocess.list2cmdline(cmd) if WIN else " ".join(cmd)
    a = Agent(project)
    out, action = a.pre(display, tool=SHELL)
    assert denied(out) and action == "hold-running"
    assert f"{messages.aieff()} wait 1" in out["hookSpecificOutput"]["permissionDecisionReason"]
    out, action = a.pre(display, tool=SHELL)
    assert not denied(out) and action == "override"
    _aieff("cancel", "1", cwd=project)


def test_default_off_does_not_hold_a_running_same_check(project):
    cmd = _unittest_project(project, 4)
    _aieff("run", "--background", "--", *cmd, cwd=project)
    time.sleep(0.8)
    display = subprocess.list2cmdline(cmd) if WIN else " ".join(cmd)
    a = Agent(project)
    out, action = a.pre(display, tool=SHELL)
    assert not denied(out) and action == "allow" and context(out) == ""
    assert _signals("rerun_hold") == []
    assert len(_hook_runs(project)) == 1  # the hook receipt row of this call
    _aieff("cancel", "1", cwd=project)


def test_advise_mode_with_hold_true_does_not_hold(project, monkeypatch):
    _config(project, "[gate]\nhold = true\n")
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD, stdout="12 passed in 40.1s", duration_ms=40100)
    monkeypatch.setenv("AIEFF_MODE", "advise")
    out, action = a.pre(CMD)
    assert not denied(out) and action == "advise" and "advice only" in context(out)
    assert _signals("rerun_hold") == []
    monkeypatch.delenv("AIEFF_MODE")
    out, action = Agent(project).pre(CMD)
    assert denied(out) and action == "hold"  # control: without the mode the same project holds


# `aieff run` is not the hook: its reuse follows `[gate] rerun`


def test_aieff_run_still_answers_with_the_ready_receipt_when_hold_is_off(project):
    _config(project, "[gate]\nmin_seconds = 0\n")
    command = _unittest_project(project, 0)
    first = _aieff("run", "--", *command, cwd=project)
    assert "PASSED" in first.stdout, first.stdout
    second = _aieff("run", "--", *command, cwd=project)
    assert second.returncode == 0
    assert "not run again: check #1" in second.stdout and "add --force" in second.stdout, second.stdout
    display = subprocess.list2cmdline(command) if WIN else " ".join(command)
    out, action = Agent(project).pre(display, tool=SHELL)  # and the hook advises with the same receipt
    assert not denied(out) and action == "advise" and "PASSED" in context(out)


def test_doctor_passes_against_this_tree_with_hold_default_off(tmp_path, monkeypatch, capsys):
    """aieff doctor enables [gate] hold = true in its temp project so its hold step passes when hold defaults to false."""
    import json

    from aiefficiency import cli, install, paths

    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / "CLAUDE.md").write_text(install._rules_text(), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    # Point RUNTIME at an empty folder so doctor exercises this tree's bin/aieff.py hook instead of a deployed runtime.
    monkeypatch.setattr(paths, "RUNTIME", tmp_path / "no-runtime")
    monkeypatch.setattr(paths, "LAUNCHER", tmp_path / "no-runtime" / "aieff_hook.py")
    monkeypatch.setattr(paths, "CLI_LAUNCHER", tmp_path / "no-runtime" / "aieff.py")
    code = cli.cmd_doctor(None)
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] is True, out

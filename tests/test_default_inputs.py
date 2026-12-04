"""Audit 02.12.2026, F-01 route (a): without a [[checks.inputs]] declaration no repeat was ever held (0 holds since
30.11; live probes: a subagent and a Codex repeat each ran the same 20 s check again). A direct call of a known runner
now gets a built-in declaration: the project fingerprint, the runner's environment signature and a fixed list of
environment variables that change the run. Each test failed on the code before the change, except the marked controls."""

import json

import pytest
from conftest import Agent, context, declare_inputs, denied
from test_checkrun import PY, aieff, no_min_seconds

from aiefficiency import checkrun, messages

CMD = "python -m pytest -q"
PYTEST_PASS = "....\n============================== 3 passed in 20.01s ==============================\n"


def _passed(project, cmd=CMD, duration_ms=20000):
    a = Agent(project)
    a.run(cmd, stdout=PYTEST_PASS, duration_ms=duration_ms)
    return a


def test_repeat_on_unchanged_files_is_held_for_a_subagent_and_names_the_receipt(git_project):
    main = _passed(git_project)
    sub = Agent(git_project, session=main.session, agent_id="agent-1")
    out, action = sub.pre(CMD)
    assert denied(out) and action == "hold", out
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "check #1" in reason and "3 passed" in reason
    assert f"{messages.aieff()} run --force -- {CMD}" in reason


def test_run_goes_ahead_after_a_file_edit(git_project):
    _passed(git_project)
    (git_project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    assert not denied(Agent(git_project).pre(CMD)[0])


def test_codex_repeat_is_held(git_project):
    a = Agent(git_project, client="codex")
    a.pre(CMD, tool="exec_command")
    a.post(CMD, stdout=PYTEST_PASS, duration_ms=20000, tool="exec_command")
    out, _ = Agent(git_project, client="codex").pre(CMD, tool="exec_command")
    assert denied(out), out


@pytest.mark.parametrize("name", ["PYTEST_ADDOPTS", "PYTHONPATH", "PYTHONWARNINGS"])
def test_a_runner_variable_in_the_environment_lifts_applicability(git_project, monkeypatch, name):
    monkeypatch.delenv(name, raising=False)
    _passed(git_project)
    monkeypatch.setenv(name, "-x" if name == "PYTEST_ADDOPTS" else "x")
    out, _ = Agent(git_project).pre(CMD)
    assert not denied(out), out


def test_a_changed_runner_variable_value_lifts_applicability(git_project, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
    _passed(git_project)
    assert denied(Agent(git_project).pre(CMD)[0])  # control: the same value
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x --maxfail=2")
    assert not denied(Agent(git_project).pre(CMD)[0])


def test_cargo_variables_count_by_prefix(git_project, monkeypatch):
    cmd = "cargo test"
    for key in [k for k in __import__("os").environ if k.upper().startswith("CARGO_")]:
        monkeypatch.delenv(key)
    _passed(git_project, cmd)
    monkeypatch.setenv("CARGO_PROFILE_DEV_OPT_LEVEL", "3")
    assert not denied(Agent(git_project).pre(cmd)[0])


def test_session_card_skips_the_project_snapshot_for_built_in_receipts(git_project, monkeypatch):
    """Owner's cost budget: a card does not compute the project fingerprint for receipts that rest on built-in inputs
    (+62 ms per session or subagent start in a small project, once more per linked worktree). The default card stays
    as in 1.4.7 for them; the full list names the receipt; the repeat itself is still held."""
    import time

    from aiefficiency import fingerprint, paths, startup, store

    _passed(git_project)
    calls = []
    real = fingerprint.compute
    monkeypatch.setattr(fingerprint, "compute", lambda *a, **k: calls.append(a) or real(*a, **k))
    con = store.connect()
    try:
        text = startup.card(con, str(git_project)) or ""
        line = startup.checks_line(con, paths.project_id(str(git_project)), time.time(), False, {}) or ""
    finally:
        con.close()
    assert calls == [], calls
    assert "still valid" not in text, text
    assert f"{messages.aieff()} result 1` says whether it still holds" in line, line
    monkeypatch.setattr(fingerprint, "compute", real)
    assert denied(Agent(git_project).pre(CMD)[0])


def test_card_after_a_compaction_checks_a_built_in_receipt(git_project):
    """A compaction or resume takes seconds and the agent has lost what it ran: there the card checks built-in receipts
    and names them as still valid, so the agent does not run the check again."""
    from aiefficiency import startup, store

    _passed(git_project)
    con = store.connect()
    try:
        compact = startup.card(con, str(git_project), source="compact") or ""
        plain = startup.card(con, str(git_project)) or ""
    finally:
        con.close()
    assert "receipt #1" in compact and "still valid" in compact, compact
    assert "still valid" not in plain, plain


def test_opt_out_with_default_inputs_false(git_project):
    (git_project / ".aiefficiency.toml").write_text("[checks]\ndefault_inputs = false\n", encoding="utf-8")
    _passed(git_project)
    assert not denied(Agent(git_project).pre(CMD)[0])


def test_gate_rerun_false_only_advises(git_project):
    """Control: [gate] rerun = false never holds."""
    (git_project / ".aiefficiency.toml").write_text("[gate]\nrerun = false\n", encoding="utf-8")
    _passed(git_project)
    out, _ = Agent(git_project).pre(CMD)
    assert not denied(out) and "Repeat run" in context(out)


def test_a_wrong_type_for_default_inputs_is_a_configuration_error(git_project):
    (git_project / ".aiefficiency.toml").write_text('[checks]\ndefault_inputs = "false"\n', encoding="utf-8")
    from aiefficiency import config

    cfg = config.load(str(git_project))
    assert "default_inputs" in cfg.error
    _passed(git_project)
    assert not denied(Agent(git_project).pre(CMD)[0])


def test_a_project_with_declarations_keeps_only_its_declarations(git_project):
    """Control: once a project declares inputs, an undeclared command is not given the built-in declaration."""
    declare_inputs(git_project, "python -m pytest tests/api", env=["FIXTURE_MODE"])
    _passed(git_project)
    assert not denied(Agent(git_project).pre(CMD)[0])


@pytest.mark.parametrize("cmd", [
    "PYTEST_ADDOPTS=-x python -m pytest -q",   # shell composition: a variable for this call
    "python -m pytest -q && ruff check .",
    "python -m pytest -q --lf",                # reads the pytest cache, which the fingerprint skips
    "python -m pytest -q --stepwise",
    "ruff check .",                            # not a known runner
    "python run_test.py",
])
def test_controls_other_commands_get_no_built_in_declaration(git_project, cmd):
    _passed(git_project, cmd)
    assert not denied(Agent(git_project).pre(cmd)[0]), cmd


def test_bytecode_written_by_the_first_run_does_not_void_its_receipt(git_project):
    """Live probe 02.12 (f148 stand, receipt #1): a project without __pycache__ in .gitignore got 3 untracked .pyc
    files during its first run, so that run never applied. Cache folders are outside a folder scan already."""
    a = Agent(git_project)
    a.pre(CMD)
    cache = git_project / "__pycache__"
    cache.mkdir()
    (cache / "mod.cpython-313.pyc").write_bytes(b"\x00compiled")
    a.post(CMD, stdout=PYTEST_PASS, duration_ms=20000)
    assert denied(Agent(git_project).pre(CMD)[0])


def test_control_short_runs_are_not_held(git_project):
    _passed(git_project, duration_ms=5000)
    assert not denied(Agent(git_project).pre(CMD)[0])


@pytest.mark.parametrize(("argv", "runner"), [
    (("python", "-m", "pytest", "-q"), "pytest"),
    (("python3.13", "-B", "-m", "unittest", "discover"), "unittest"),
    (("pytest", "tests"), "pytest"),
    (("uv", "run", "pytest", "-q"), "uv"),
    (("uv", "run", "--frozen", "python", "-m", "pytest"), "uv"),
    (("cargo", "test", "--release"), "cargo"),
    (("npm", "test"), "npm"),
    (("npm.cmd", "run", "test"), "npm"),
    (("node", "--test", "test/"), "node"),
    (("python", "-c", "print(1)"), None),
    (("cargo", "build"), None),
    (("npm", "run", "lint"), None),
    (("node", "test.js"), None),
    (("pytest", "--lf"), None),
    (("pytest", "--last-failed=1"), None),
    (("uv", "run", "ruff", "check"), None),
])
def test_known_runners(argv, runner):
    assert checkrun.default_runner(argv) == runner


def test_aieff_run_reuses_and_result_holds_without_declaration(git_project):
    no_min_seconds(git_project)
    (git_project / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (git_project / "test_unit.py").write_text("import unittest\n\nclass T(unittest.TestCase):\n"
                                              "    def test_a(self):\n        pass\n", encoding="utf-8")
    cmd = [PY, "-m", "unittest", "test_unit"]
    first = aieff("run", "--", *cmd, cwd=git_project)
    assert first.returncode == 0, first.stdout + first.stderr
    result = json.loads(aieff("result", "1", "--json", cwd=git_project).stdout)
    assert result["validity"]["state"] == "holds", result["validity"]
    assert "not run again: check #1" in aieff("run", "--", *cmd, cwd=git_project).stdout

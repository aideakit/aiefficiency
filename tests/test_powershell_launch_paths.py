"""Observer finding 13 (03.12.2026): PowerShell `& aieff.cmd run -- E:\\...\\python.exe ... 2>&1 | Select-Object -Last 25`
lost the caller (receipts 1992 and 2006). The handoff argv came from the inner text, and its literal reading refused the
backslashes of the program path, which PowerShell keeps and Git Bash drops."""

from contextlib import closing

import pytest
from conftest import Agent
from test_checkrun import PY
from test_run_caller import _no_codex

from aiefficiency import checkrun, classify, store

RUNTIME = "C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.cmd"


@pytest.mark.parametrize("text, argv", [
    ("E:\\AI\\.venv\\Scripts\\python.exe scripts/run_checks.py --changed --root E:/AI/wt 2>&1 | Select-Object -Last 25",
     ("E:\\AI\\.venv\\Scripts\\python.exe", "scripts/run_checks.py", "--changed", "--root", "E:/AI/wt")),
    ("E:\\AI\\python.exe -m pytest -q 2>&1 | Select-Object -First 30", ("E:\\AI\\python.exe", "-m", "pytest", "-q")),
    ("'C:\\Program Files\\Python\\python.exe' -m pytest > out.log", ("C:\\Program Files\\Python\\python.exe", "-m", "pytest")),
    ('"C:\\Program Files\\Python\\python.exe" --root "a b"; echo done',
     ("C:\\Program Files\\Python\\python.exe", "--root", "a b")),
])
def test_powershell_literal_argv_keeps_backslashes(text, argv):
    assert classify.literal_argv(text, "powershell") == argv


@pytest.mark.parametrize("text", [
    "python $args", 'python "a$b"', "python `n", "python a,b", "python @x", "python (x)", "python 'it''s'",
    "python ''", 'python "C:\\dir\\"', 'python --root="a b"', "python -q 2>$null",
])
def test_powershell_literal_argv_refuses_what_powershell_could_change(text):
    assert classify.literal_argv(text, "powershell") is None


def test_bash_still_refuses_backslashes():
    assert classify.literal_argv("E:\\AI\\python.exe -q 2>&1 | tail -5") is None
    assert classify.literal_argv("E:\\AI\\python.exe -q 2>&1 | tail -5", "bash") is None


def _start(con, folder, argv):
    spec = checkrun.RunSpec(list(argv), str(folder))
    _, _, info = checkrun.reusable(con, spec)
    rid = checkrun.start_record(con, spec, info)
    return tuple(con.execute("SELECT agent,agent_role,tool_use_id FROM runs WHERE id=?", (rid,)).fetchone())


@pytest.mark.parametrize("before, after", [
    ("Set-Location {folder}; ", " 2>&1 | Select-Object -Last 25"),  # receipts 1992, 2006
    ("", " 2>&1 | Select-Object -Last 25"),
    ("", " 2>&1 | Select-Object -First 25"),
    ("", " 2>&1 | Select -Last 5"),
])
def test_powershell_aieff_run_behind_a_window_names_its_caller(git_project, monkeypatch, before, after):
    assert "\\" in PY  # the live form: a Windows interpreter path, written with backslashes
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-164")
    sub = Agent(git_project, session="sess-164", agent_id="agent-sub-13")
    _, action = sub.pre(before.format(folder=git_project) + f"& {RUNTIME} run -- {PY} -c pass{after}", tool="PowerShell")
    assert action == "aieff-run"
    with closing(store.connect()) as con:
        assert _start(con, git_project, (PY, "-c", "pass")) == ("agent-sub-13", "subagent", sub.last_id)


def test_the_same_backslash_form_in_bash_leaves_the_caller_unknown(git_project, monkeypatch):
    """Git Bash reads `E:\\x\\python.exe` as `E:xpython.exe`: the argv the hook would hand off is not the one the run
    receives."""
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-164")
    Agent(git_project, session="sess-164", agent_id="agent-sub-14").pre(
        f"{RUNTIME.replace(chr(92), '/')} run -- {PY} -c pass 2>&1 | tail -25")
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM signals WHERE type='aieff_run_call'").fetchone()[0] == 0

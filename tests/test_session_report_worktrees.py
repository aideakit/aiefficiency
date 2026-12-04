"""Release 1.4.7, audit F-05: a session report covers every live worktree of the same Git repository.
The acceptance tests failed on the code before the fix."""

import subprocess
from contextlib import closing

from conftest import Agent

from aiefficiency import session_report, store
from aiefficiency.paths import cwd_key


def test_session_report_includes_receipts_of_sibling_worktrees(git_project, tmp_path):
    linked = tmp_path / "linked copy"
    subprocess.run(["git", "worktree", "add", "--detach", str(linked)], cwd=git_project, check=True, capture_output=True)
    Agent(git_project, session="S-1").run("pytest -q", stdout="1 failed", exit_code=1)
    Agent(linked, session="S-1").run("pytest -q", stdout="1 failed", exit_code=1)
    Agent(linked, session="S-2").run("pytest -q", stdout="1 failed", exit_code=1)
    with closing(store.connect()) as con:
        rep = session_report.build(con, str(git_project), "claude", "S-1", 7, 10)
        other = session_report.build(con, str(git_project), "claude", "S-3", 7, 10)
    assert len(rep["observed"]["receipts"]) == 2
    labels = {row["worktree"] for row in rep["observed"]["receipts"]}
    assert labels == {cwd_key(str(git_project)), cwd_key(str(linked))}
    assert rep["worktree"] == cwd_key(str(git_project))
    text = session_report.render(rep)
    assert f"[{cwd_key(str(linked))}]" in text and f"[{cwd_key(str(git_project))}]" in text
    assert other["observed"]["receipts"] == []


def test_session_report_in_a_folder_without_git_keeps_its_own_project(project, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "pyproject.toml").write_text("[project]\nname='o'\n", encoding="utf-8")
    Agent(project, session="S-1").run("pytest -q", stdout="1 failed", exit_code=1)
    Agent(other, session="S-1").run("pytest -q", stdout="1 failed", exit_code=1)
    with closing(store.connect()) as con:
        rep = session_report.build(con, str(project), "claude", "S-1", 7, 10)
    assert len(rep["observed"]["receipts"]) == 1
    assert rep["observed"]["receipts"][0]["worktree"] == "unknown"
    assert str(other) not in session_report.render(rep)

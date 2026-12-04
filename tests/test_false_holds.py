"""Audit 02.12.2026, F-17: false holds that become reachable once holds work without a declaration (F-01).

B1 (probe review-receipts p1 d2): `run_checks --root <plain copy under the ignored Temp/>` took the fingerprint of the
main checkout, so after the copy was broken `aieff run` answered "not run again: check #N PASSED".
A2 (probe review-hotpath p01 C): a tracked test fixture named like a journal (`tests/data/sample.log`) was left out of
the fingerprint, so its edit kept the hold.
A3 (probe review-hotpath p05 c): the same text with a backslash got one identity in PowerShell and in Git Bash, though
Git Bash turns `tests\\unit` into `testsunit`.
Each test failed on the code before the fix, except the marked controls."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import Agent, declare_inputs, denied
from test_checkrun import PY, aieff, rows

from aiefficiency import fingerprint

WIN = sys.platform == "win32"
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
PYTEST_PASS = "....\n============================== 3 passed in 20.01s ==============================\n"


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, env=GIT_ENV, capture_output=True)


def _commit_all(cwd):
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-q", "-m", "update")


RUNNER = (
    "import os, pathlib, sys\n"
    "a = sys.argv[1:]\n"
    "root = a[a.index('--root') + 1]\n"
    "text = pathlib.Path(root, 'src.py').read_text()\n"
    "print('RED' if 'BROKEN' in text else 'GREEN')\n"
    "sys.exit(1 if 'BROKEN' in text else 0)\n"
)


def test_root_on_a_plain_copy_under_an_ignored_folder_is_not_the_main_checkout(git_project):
    """p1 d1-d2: the second run goes ahead and reports the copy's FAIL."""
    (git_project / ".gitignore").write_text("Temp/\n", encoding="utf-8")
    (git_project / "src.py").write_text("X = 1\n", encoding="utf-8")
    (git_project / "scripts").mkdir()
    (git_project / "scripts" / "run_checks.py").write_text(RUNNER, encoding="utf-8")
    copy = git_project / "Temp" / "copy"
    copy.mkdir(parents=True)
    (copy / "src.py").write_text("X = 1\n", encoding="utf-8")
    cmd = [PY, "scripts/run_checks.py", "--full", "--root", str(copy)]
    (git_project / ".aiefficiency.toml").write_text("[gate]\nmin_seconds = 0\n", encoding="utf-8")
    declare_inputs(git_project, cmd)
    _commit_all(git_project)

    first = aieff("run", "--", *cmd, cwd=git_project)
    log = Path(rows()[0]["out_file"]).read_text(encoding="utf-8")
    assert first.returncode == 0 and "GREEN" in log, first.stdout
    (copy / "src.py").write_text("X = 'BROKEN'\n", encoding="utf-8")
    second = aieff("run", "--", *cmd, cwd=git_project)
    assert "not run again" not in second.stdout, second.stdout
    assert second.returncode == 1, second.stdout + second.stderr
    assert [r["outcome"] for r in rows()] == ["pass", "fail"]


def test_selected_worktree_keeps_tracked_descendants_and_real_worktrees(git_project, tmp_path):
    """Control: a tracked subfolder still selects its worktree, a linked worktree selects itself."""
    (git_project / ".gitignore").write_text("Temp/\n", encoding="utf-8")
    (git_project / "child").mkdir()
    (git_project / "child" / "a.py").write_text("A = 1\n", encoding="utf-8")
    _commit_all(git_project)
    root = str(git_project)
    assert fingerprint.selected_git_worktree(str(git_project / "child")) == root
    assert fingerprint.selected_git_worktree(root) == root
    linked = git_project / "Temp" / "wt"
    _git(git_project, "worktree", "add", "-q", "--detach", str(linked))
    assert fingerprint.selected_git_worktree(str(linked)) == str(linked)
    plain = git_project / "Temp" / "plain"
    plain.mkdir()
    assert fingerprint.selected_git_worktree(str(plain)) is None


def test_tracked_log_fixture_edit_changes_the_fingerprint(git_project):
    """p01 C: a tracked *.log is a test input, not an agent journal."""
    data = git_project / "tests" / "data"
    data.mkdir(parents=True)
    (data / "sample.log").write_text("line 1\n", encoding="utf-8")
    cmd = "python -m pytest tests"
    declare_inputs(git_project, cmd)
    _commit_all(git_project)
    Agent(git_project).run(cmd, stdout=PYTEST_PASS, duration_ms=20000)
    assert denied(Agent(git_project).pre(cmd)[0])  # control: held on the same files
    time.sleep(0.02)
    (data / "sample.log").write_text("line 1\nline 2 CHANGED\n", encoding="utf-8")
    out, _ = Agent(git_project).pre(cmd)
    assert not denied(out), out


def test_untracked_logs_and_tracked_agent_journals_stay_outside_the_fingerprint(git_project):
    """Control: a log the check or an agent writes, and a tracked WORKLOG.md, do not lift the hold."""
    (git_project / "WORKLOG.md").write_text("# log\n", encoding="utf-8")
    cmd = "python -m pytest tests"
    declare_inputs(git_project, cmd)
    _commit_all(git_project)
    Agent(git_project).run(cmd, stdout=PYTEST_PASS, duration_ms=20000)
    time.sleep(0.02)
    (git_project / "run.log").write_text("written by the run\n", encoding="utf-8")
    with open(git_project / "WORKLOG.md", "a", encoding="utf-8") as f:
        f.write("## entry\n")
    out, _ = Agent(git_project).pre(cmd)
    assert denied(out), out
    assert "WORKLOG.md" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.skipif(not WIN, reason="Git Bash path rewriting exists on Windows only")
def test_backslash_text_in_git_bash_is_another_command_than_in_powershell(git_project):
    """p05 c: PowerShell passes tests\\unit, Git Bash passes testsunit."""
    cmd = "python -m pytest tests\\unit"
    declare_inputs(git_project, ["python", "-m", "pytest", "tests\\unit"])
    (git_project / "tests" / "unit").mkdir(parents=True)
    (git_project / "tests" / "unit" / "test_a.py").write_text("X = 1\n", encoding="utf-8")
    _commit_all(git_project)
    a = Agent(git_project)
    a.pre(cmd, tool="PowerShell")
    a.post(cmd, stdout=PYTEST_PASS, duration_ms=20000, tool="PowerShell")
    assert denied(Agent(git_project).pre(cmd, tool="PowerShell")[0])  # control: same shell, same argv
    out, _ = Agent(git_project).pre(cmd, tool="Bash")
    assert not denied(out), out


@pytest.mark.skipif(not WIN, reason="Git Bash path rewriting exists on Windows only")
def test_codex_bash_tool_text_runs_in_powershell(git_project):
    """Codex names its shell tool Bash but runs the text with PowerShell on Windows (pwsh.exe -Command): a backslash
    path keeps the identity it has in PowerShell and in aieff run. Failed on 4f43302, which read Bash as Git Bash."""
    cmd = "python -m pytest tests\\unit"
    declare_inputs(git_project, ["python", "-m", "pytest", "tests\\unit"])
    (git_project / "tests" / "unit").mkdir(parents=True)
    _commit_all(git_project)
    a = Agent(git_project)
    a.pre(cmd, tool="PowerShell")
    a.post(cmd, stdout=PYTEST_PASS, duration_ms=20000, tool="PowerShell")
    assert denied(Agent(git_project, client="codex").pre(cmd, tool="Bash")[0])


@pytest.mark.skipif(not WIN, reason="Git Bash path rewriting exists on Windows only")
def test_plain_text_keeps_one_identity_across_bash_powershell_and_aieff_run(git_project):
    """Control: without a backslash or a POSIX path both shells pass the same argv, so a receipt is shared."""
    cmd = "python -m pytest tests"
    declare_inputs(git_project, cmd)
    _commit_all(git_project)
    a = Agent(git_project)
    a.pre(cmd, tool="PowerShell")
    a.post(cmd, stdout=PYTEST_PASS, duration_ms=20000, tool="PowerShell")
    assert denied(Agent(git_project).pre(cmd, tool="Bash")[0])


@pytest.mark.skipif(not WIN, reason="Git Bash path rewriting exists on Windows only")
def test_posix_path_in_git_bash_is_another_command_than_in_powershell(git_project):
    """Git Bash rewrites /e/x into E:/x for a Windows program; PowerShell passes /e/x."""
    drive = str(git_project)[0].lower()
    posix = "/" + drive + str(git_project)[2:].replace("\\", "/")
    cmd = f"python -m pytest {posix}"
    declare_inputs(git_project, ["python", "-m", "pytest", posix])
    _commit_all(git_project)
    a = Agent(git_project)
    a.pre(cmd, tool="PowerShell")
    a.post(cmd, stdout=PYTEST_PASS, duration_ms=20000, tool="PowerShell")
    out, _ = Agent(git_project).pre(cmd, tool="Bash")
    assert not denied(out), out

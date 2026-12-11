"""A literal run_checks call gets the built-in declaration (reuse without a declaration) in a project without [[checks.inputs]].

In one project 70 of 114 `aieff run` receipts of an external runner (`run_checks.py --root <worktree> --tests ... |
--full --ui | --changed --ui`) said "no unique input declaration" and left validity unknown: that project declares nothing,
and a declaration needs the exact argv, which differs for every --tests selection. The built-in inputs are the selected
worktree with its Git-ignored entries, the runner folder, the venv interpreter, the variables pytest, npm, ruff and the
runner read, ruff/npm/node from PATH, ui/node_modules and the commit behind the hygiene base (master or --base)."""

import json
import os
import subprocess
import sys

import pytest
from test_checkrun import PY, aieff

from aiefficiency import checkrun

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
RUNNER = "scripts/run_checks.py"
TAILS = {
    "tests": ["--tests", "tests/test_a.py", "--timeout", "5"],
    "full": ["--full", "--ui", "--workers", "8"],
}


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env={**os.environ, **GIT_ENV})


@pytest.fixture
def runner_project(git_project, monkeypatch):
    """A main copy without declarations, its runner, and a linked worktree under Temp/ (as agents' copies often are)."""
    for key in [k for k in os.environ if k.upper().startswith(("RUFF_", "PYTEST_ADDOPTS"))]:
        monkeypatch.delenv(key)
    scripts = git_project / "scripts"
    scripts.mkdir()
    (scripts / "run_checks.py").write_text("print('Ran 1 test in 0.1s\\n\\nOK')\n", encoding="utf-8")
    (scripts / "__init__.py").write_text("", encoding="utf-8")
    (git_project / "tests").mkdir()
    (git_project / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    (git_project / ".aiefficiency.toml").write_text("[gate]\nmin_seconds = 0\n", encoding="utf-8")
    (git_project / ".gitignore").write_text("Temp/\n*.local\nnode_modules/\n", encoding="utf-8")
    _git(git_project, "add", ".")
    _git(git_project, "commit", "-q", "-m", "runner")
    _git(git_project, "checkout", "-q", "-B", "master")
    target = git_project / "Temp" / "wt1"
    target.parent.mkdir()
    _git(git_project, "worktree", "add", "-q", "--detach", str(target))
    return git_project, target


def _run(main, target, tail, *extra):
    run = aieff("run", "--", PY, RUNNER, "--root", str(target), *tail, *extra, cwd=main)
    assert run.returncode == 0, run.stdout + run.stderr
    return run


def _result(tmp_path, number=1):
    res = aieff("result", str(number), "--json", cwd=tmp_path)
    return json.loads(res.stdout)


def _expect(tmp_path, state):
    validity = _result(tmp_path)["validity"]
    assert validity["state"] == state, validity


@pytest.mark.parametrize("mode", sorted(TAILS))
def test_a_literal_run_checks_call_holds_without_a_declaration(runner_project, tmp_path, mode):
    main, wt = runner_project
    _run(main, wt, TAILS[mode])
    receipt = _result(tmp_path)
    assert receipt["validity"]["state"] == "holds", receipt["validity"]
    assert "no unique input declaration" not in receipt["project_state_at_start"]
    again = aieff("run", "--", PY, RUNNER, "--root", str(wt), *TAILS[mode], cwd=main)
    assert "not run again: check #1" in again.stdout, again.stdout

    # Quiet case: an edit in the selected worktree voids it.
    (wt / "tests" / "test_a.py").write_text("def test_a():\n    assert 1\n", encoding="utf-8")
    _expect(tmp_path, "changed_since")


@pytest.mark.parametrize(("name", "before", "after"), [("RUFF_CACHE_DIR", "cache-a", "cache-b"),
                                                       ("PYTEST_ADDOPTS", "-x", "-x --maxfail=2"),
                                                       ("NODE_OPTIONS", "--max-old-space-size=4096", "")])
def test_a_variable_the_runner_or_its_children_read_voids_it(runner_project, tmp_path, monkeypatch, name, before, after):
    main, wt = runner_project
    monkeypatch.setenv(name, before)
    _run(main, wt, TAILS["full"])
    _expect(tmp_path, "holds")
    if after:
        monkeypatch.setenv(name, after)
    else:
        monkeypatch.delenv(name)
    _expect(tmp_path, "env_changed")


def test_a_git_ignored_file_of_the_worktree_voids_it(runner_project, tmp_path):
    main, wt = runner_project
    _run(main, wt, TAILS["tests"])
    (wt / "settings.local").write_text("a = 1\n", encoding="utf-8")
    validity = _result(tmp_path)["validity"]
    # Under load `git status` alone can use the 0.3 s budget for Git-ignored entries (it starts before Git runs):
    # then the state is unknown ("too many Git-ignored entries to check"), also no reuse.
    assert validity["state"] in ("changed_since", "unknown") and "Git-ignored" in validity["detail"], validity


def test_a_moved_master_voids_it(runner_project, tmp_path):
    """The hygiene base of every mode is merge-base HEAD master: master is outside the worktree."""
    main, wt = runner_project
    _run(main, wt, TAILS["full"])
    _expect(tmp_path, "holds")
    (main / "other.txt").write_text("x\n", encoding="utf-8")
    _git(main, "add", "other.txt")
    _git(main, "commit", "-q", "-m", "master moves")
    _expect(tmp_path, "env_changed")


def test_a_named_base_counts_by_its_commit(runner_project, tmp_path):
    main, wt = runner_project
    _git(main, "branch", "base-ref")
    _run(main, wt, TAILS["tests"], "--base", "base-ref")
    _expect(tmp_path, "holds")
    _git(main, "commit", "-q", "--allow-empty", "-m", "elsewhere")
    _git(main, "branch", "-f", "base-ref", "HEAD")
    _git(main, "reset", "-q", "--hard", "HEAD~1")  # master back where it was: only base-ref moved
    _expect(tmp_path, "env_changed")


@pytest.mark.skipif(sys.platform != "win32", reason="a directory junction is a Windows link")
def test_ui_node_modules_behind_a_junction_counts(runner_project, tmp_path):
    """Linked worktrees of a project's runner can reach the main copy's ui/node_modules through a junction (Git-ignored)."""
    main, wt = runner_project
    modules = main / "ui" / "node_modules"
    modules.mkdir(parents=True)
    (modules / ".package-lock.json").write_text("{}", encoding="utf-8")
    (wt / "ui").mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(wt / "ui" / "node_modules"), str(modules)], check=True,
                   capture_output=True)
    _run(main, wt, TAILS["full"])
    _expect(tmp_path, "holds")
    (modules / ".package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
    _expect(tmp_path, "env_changed")


@pytest.mark.parametrize("tail", [[*TAILS["tests"], "--pyth", "python"], ["--changed", "--ui"], ["--chan"],
                                  ["--full", "--ui", "--force"], [*TAILS["tests"], "--forc"]])
def test_inputs_outside_the_snapshot_get_no_built_in_declaration(runner_project, tmp_path, tail):
    """--python runs pytest in an interpreter whose packages the signature of the launching one does not cover;
    --changed plans its run from the newest full junit of the shared receipt store; the runner's own --force asks
    for a fresh run, so `aieff run` must not hand back an earlier receipt."""
    main, wt = runner_project
    _run(main, wt, tail)
    receipt = _result(tmp_path)
    assert receipt["validity"]["state"] == "unknown"
    assert "no unique input declaration" in receipt["project_state_at_start"]


@pytest.mark.parametrize(("argv", "runner"), [
    ((PY, "scripts/run_checks.py", "--full"), "run_checks"),
    ((PY, "-m", "scripts.run_checks", "--tests", "t.py"), "run_checks"),
    ((PY, "E:/x/scripts/run_checks.py", "--root", "C:/w", "--full", "--ui"), "run_checks"),
    ((PY, "E:/x/scripts/run_checks.py", "--root", "C:/w", "--changed", "--ui"), None),
    ((PY, "scripts/run_checks.py", "--full", "--python", "other"), None),
    ((PY, "E:/x/scripts/run_checks.py", "--root", "C:/w", "--full", "--ui", "--workers", "8", "--force"), None),
    ((PY, "scripts/run_checks.py", "--r", "x"), None),  # an ambiguous selector
    ((PY, "scripts/other.py", "--full"), None),
])
def test_known_runner(argv, runner):
    assert checkrun.default_runner(argv) == runner


def test_runner_options_are_read_as_argparse_abbreviates_them():
    args = ("--tests", "a.py", "--ba=x", "--bas", "y", "--b")
    assert checkrun._run_checks_option(args, "--base") == ["x", "y", None]
    assert checkrun._run_checks_option(("--tests", "a.py"), "--python") == []

"""A committed declaration of a run_checks command covers its launch with --root <any linked worktree> (1.6.9).

the project runner keeps its declaration in the committed .aiefficiency.toml and launches the main copy's runner with
`--root <Temp/.../wt>`. The worktree path differs for every task, so the declaration cannot name it."""

import json
import subprocess
from pathlib import Path

import pytest
from test_checkrun import PY, aieff

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
DECLARED = ["scripts/run_checks.py", "--full", "--ui"]


def _git(project, *args):
    import os

    subprocess.run(["git", *args], cwd=project, check=True, capture_output=True, env={**os.environ, **GIT_ENV})


def _declaration(argv, files=()):
    return f"\n[[checks.inputs]]\nargv={json.dumps(argv)}\ncwd=\".\"\nfiles={json.dumps(list(files))}\nenv=[]\n"


def _project(git_project, *, module=False, declarations=1, argv_tail=None, extra=""):
    """The main checkout with a committed declaration and a runner, plus two linked worktrees under Temp/."""
    runner = ["-m", "scripts.run_checks"] if module else [DECLARED[0]]
    tail = DECLARED[1:] if argv_tail is None else argv_tail
    scripts = git_project / "scripts"
    scripts.mkdir()
    (scripts / "run_checks.py").write_text("print('Ran 1 test in 0.1s\\n\\nOK')\n", encoding="utf-8")
    (scripts / "__init__.py").write_text("", encoding="utf-8")
    config = "[gate]\nmin_seconds = 0\n" + _declaration([PY, *runner, *DECLARED[1:]]) * declarations + extra
    (git_project / ".aiefficiency.toml").write_text(config, encoding="utf-8")
    (git_project / ".gitignore").write_text("Temp/\n", encoding="utf-8")
    _git(git_project, "add", ".")
    _git(git_project, "commit", "-q", "-m", "runner and declaration")
    trees = []
    for name in ("wt1", "wt2"):
        target = git_project / "Temp" / name
        target.parent.mkdir(exist_ok=True)
        _git(git_project, "worktree", "add", "-q", "--detach", str(target))
        trees.append(target)
    return [PY, *runner, *tail], trees


def _result(tmp_path, number):
    res = aieff("result", str(number), "--json", cwd=tmp_path)
    return json.loads(res.stdout), res.returncode


@pytest.mark.parametrize("module", [False, True])
def test_root_declaration_covers_any_linked_worktree(git_project, tmp_path, module):
    cmd, (wt1, wt2) = _project(git_project, module=module)
    for number, target in ((1, wt1), (2, wt2)):
        run = aieff("run", "--", *cmd, "--root", str(target), cwd=git_project)
        assert run.returncode == 0, run.stdout + run.stderr
        receipt, _ = _result(tmp_path, number)
        assert Path(receipt["root"]) == target and Path(receipt["cwd"]) == git_project
        assert receipt["validity"]["state"] == "holds", receipt["validity"]
        assert "no unique input declaration" not in receipt["project_state_at_start"]

    again = aieff("run", "--", *cmd, "--root", str(wt1), cwd=git_project)
    assert "not run again: check #1" in again.stdout, again.stdout

    # What the receipt covers: its own tree and the runner folder, not the other worktree's files.
    (wt2 / "mod.py").write_text("X = 2\n", encoding="utf-8")
    first, _ = _result(tmp_path, 1)
    second, code = _result(tmp_path, 2)
    assert first["validity"]["state"] == "holds", first["validity"]
    assert code == 4 and second["validity"]["state"] == "changed_since", second["validity"]
    (git_project / "scripts" / "run_checks.py").write_text("print('Ran 1 test in 0.1s\\n\\nOK')\n# edit\n", encoding="utf-8")
    runner_edit, code = _result(tmp_path, 1)
    assert code == 4 and runner_edit["validity"]["state"] == "changed_since", runner_edit["validity"]


def test_another_argument_is_not_declared(git_project, tmp_path):
    cmd, (wt1, _) = _project(git_project, argv_tail=["--changed"])
    run = aieff("run", "--", *cmd, "--root", str(wt1), cwd=git_project)
    assert run.returncode == 0, run.stdout + run.stderr
    receipt, _ = _result(tmp_path, 1)
    assert receipt["validity"]["state"] == "unknown", receipt["validity"]
    assert "no unique input declaration" in receipt["project_state_at_start"]


def test_duplicate_declarations_stay_unknown(git_project, tmp_path):
    cmd, (wt1, _) = _project(git_project, declarations=2)
    run = aieff("run", "--", *cmd, "--root", str(wt1), cwd=git_project)
    assert run.returncode == 0, run.stdout + run.stderr
    receipt, _ = _result(tmp_path, 1)
    assert receipt["validity"]["state"] == "unknown", receipt["validity"]


def test_declaration_naming_another_worktree_does_not_apply(git_project, tmp_path):
    exact = _declaration([PY, *DECLARED, "--root", str(git_project / "Temp" / "wt1")])
    cmd, (_, wt2) = _project(git_project, declarations=0, extra=exact)
    run = aieff("run", "--", *cmd, "--root", str(wt2), cwd=git_project)
    assert run.returncode == 0, run.stdout + run.stderr
    receipt, _ = _result(tmp_path, 1)
    assert receipt["validity"]["state"] == "unknown", receipt["validity"]


def test_runner_of_another_repository_is_not_covered(git_project, tmp_path):
    cmd, _ = _project(git_project)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(git_project), str(clone)], check=True, capture_output=True)
    run = aieff("run", "--", *cmd, "--root", str(clone), cwd=git_project)
    assert run.returncode == 0, run.stdout + run.stderr
    receipt, _ = _result(tmp_path, 1)
    assert Path(receipt["root"]) == clone
    assert receipt["validity"]["state"] == "unknown", receipt["validity"]


def test_exact_root_declaration_and_general_one_do_not_both_apply(git_project, tmp_path):
    """The earlier form (the declaration names the worktree) keeps working; with the general one it is a duplicate."""
    cmd, (wt1, _) = _project(git_project)
    exact = _declaration([PY, *cmd[1:], "--root", str(wt1)])
    with (wt1 / ".aiefficiency.toml").open("a", encoding="utf-8") as f:
        f.write(exact)
    run = aieff("run", "--", *cmd, "--root", str(wt1), cwd=git_project)
    assert run.returncode == 0, run.stdout + run.stderr
    receipt, _ = _result(tmp_path, 1)
    assert receipt["validity"]["state"] == "unknown", receipt["validity"]

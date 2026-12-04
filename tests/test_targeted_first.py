"""1.7.1: before a full check, advise the project's targeted checks when none ran on these files (the project runner 03.12: two
RED `run_checks --full --ui` runs, 16-20 min each, that `--changed` on the candidate would have caught). Advice only."""

import json
import os
import subprocess
import sys

import pytest
from conftest import ENTRY, Agent, context, denied

from aiefficiency import config, store

ADVICE = "No run_checks --changed or --tests receipt on this tree"
FAILED = "The targeted check of these files failed"
RULES = ('\n[[checks.rule]]\npaths = ["*.py"]\nrun = "python scripts/run_checks.py --changed"\n')


def _git(folder, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=folder, env=env, check=True, capture_output=True,
                          encoding="utf-8").stdout.strip()


def _config(main, checks: str, rules: str = RULES):
    full = "python scripts/run_checks.py --full"
    (main / ".aiefficiency.toml").write_text(f"[checks]\nfull={json.dumps(full)}\n{checks}{rules}", encoding="utf-8")


@pytest.fixture
def runner(git_project):
    """A repository with the the project runner runner layout, a linked copy and a receipt folder in the main copy."""
    main = git_project
    target = main / "Temp" / "cand"
    (main / ".gitignore").write_text("/Temp/\n/Artifacts/\n", encoding="utf-8")
    (main / "scripts").mkdir()
    (main / "scripts" / "run_checks.py").write_text("# fixture runner\n", encoding="utf-8")
    _config(main, "")
    _git(main, "add", ".")
    _git(main, "commit", "-qm", "runner")
    (main / "mod.py").write_text("X = 2\n", encoding="utf-8")
    _git(main, "commit", "-qam", "change")
    _git(main, "worktree", "add", "--detach", str(target))
    folder = main / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    return main, target, folder, _git(target, "rev-parse", "HEAD^{tree}"), _git(target, "rev-parse", "HEAD~1^{tree}")


def _receipt(folder, copy, tree, mode, verdict, seq=1, **fields):
    data = {"schema": 1, "tree": tree, "copy": str(copy), "mode": mode, "verdict": verdict, "partial": False,
            "clean": True, **fields}
    path = folder / f"{mode}_{tree}_20261203T2309{seq:02}_000001.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path.name


def _full(target, *extra):
    return ["python", "scripts/run_checks.py", "--root", str(target), "--full", *extra]


def test_full_without_a_targeted_receipt_is_advised_once_per_session_and_never_held(runner):
    main, target, _, tree, _ = runner
    agent = Agent(main)
    out, _ = agent.pre(_full(target, "--ui"))
    text = context(out)
    assert ADVICE in text and f"({tree[:7]})" in text and "advice only; nothing was held" in text
    assert not denied(out)
    assert ADVICE not in context(agent.pre(_full(target, "--ui"))[0])  # the same session and tree: shown once
    assert ADVICE in context(Agent(main).pre(_full(target))[0])  # another session sees it
    con = store.connect()
    try:
        shown = con.execute("SELECT detail FROM signals WHERE type='start_advice' AND key='targeted_first'").fetchall()
    finally:
        con.close()
    assert [row[0] for row in shown] == [f"none={tree}", f"none={tree}"]


@pytest.mark.parametrize("mode", ["changed", "tests"])
def test_a_green_targeted_receipt_on_the_tree_from_any_copy_silences_it(runner, mode):
    main, target, folder, tree, _ = runner
    _receipt(folder, main, tree, mode, "green")  # run in the main copy: the tree is the content's identity
    assert ADVICE not in context(Agent(main).pre(_full(target))[0])
    assert FAILED not in context(Agent(main).pre(_full(target))[0])


def test_a_green_full_receipt_on_the_tree_silences_it(runner):
    main, target, folder, tree, _ = runner
    _receipt(folder, target, tree, "full", "green")
    assert "[AIEFFICIENCY] No run_checks" not in context(Agent(main).pre(_full(target))[0])


@pytest.mark.parametrize("mode, fields", [("changed", {}), ("tests", {}), ("full", {"escalated_from": {"mode": "changed"}})])
def test_a_red_targeted_receipt_names_the_failure(runner, mode, fields):
    main, target, folder, tree, _ = runner
    name = _receipt(folder, target, tree, mode, "red", **fields)
    text = context(Agent(main).pre(_full(target))[0])
    assert f"{FAILED} ({name}): fix it first" in text and ADVICE not in text


def test_a_red_or_unfinished_full_receipt_alone_is_not_a_targeted_check(runner):
    main, target, folder, tree, _ = runner
    _receipt(folder, target, tree, "full", "red", seq=1)
    _receipt(folder, target, tree, "changed", "incomplete", seq=2)
    text = context(Agent(main).pre(_full(target))[0])
    assert ADVICE in text and FAILED not in text


def test_a_targeted_check_of_the_uncommitted_change_counts_after_its_commit(runner):
    main, target, folder, _, parent = runner
    _receipt(folder, target, parent, "changed", "green", clean=True)
    _receipt(folder, target, parent, "full", "green", seq=2, clean=False)
    assert ADVICE in context(Agent(main).pre(_full(target))[0])  # a clean parent or a full run checked other files
    _receipt(folder, target, parent, "changed", "green", seq=3, clean=False)
    assert ADVICE not in context(Agent(main).pre(_full(target))[0])


@pytest.mark.parametrize("case", ["no-rule", "switched-off", "changed-mode", "tests-mode", "other-receipts-dir", "no-store"])
def test_quiet_cases(runner, case):
    main, target, folder, _, _ = runner
    command = _full(target)
    if case == "no-rule":  # the settings of the selected copy apply
        _config(target, "", rules="")
    elif case == "switched-off":
        _config(target, "targeted_first = false\n")
    elif case == "changed-mode":
        command = command[:-1] + ["--changed"]
    elif case == "tests-mode":
        command = command[:-1] + ["--tests", "tests/test_x.py"]
    elif case == "other-receipts-dir":
        command = [*command, "--receipts-dir", str(main / "elsewhere")]
    else:
        folder.rename(folder.parent / "moved")
    assert ADVICE not in context(Agent(main).pre(command)[0])


def test_targeted_first_must_be_a_boolean(git_project):
    (git_project / ".aiefficiency.toml").write_text('[checks]\ntargeted_first = "no"\n', encoding="utf-8")
    assert "targeted_first must be true or false" in config.load(str(git_project)).error


def test_cli_run_prints_the_advice_and_still_runs_the_check(runner, isolated_state):
    main, target, _, tree, _ = runner
    env = {**os.environ, "AIEFF_HOME": str(isolated_state.parent)}
    cmd = [sys.executable, "-I", "-B", str(ENTRY), "run", "--force", "--", *_full(target)]
    result = subprocess.run(cmd, cwd=main, env=env, capture_output=True, encoding="utf-8", timeout=60, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ADVICE in result.stdout and f"({tree[:7]})" in result.stdout
    assert result.stdout.index(ADVICE) < result.stdout.index("started:")
    con = store.connect()
    try:
        row = con.execute("SELECT run_id FROM signals WHERE type='start_advice' AND key='targeted_first'").fetchone()
        outcome = con.execute("SELECT outcome FROM runs WHERE id=?", (row[0],)).fetchone()[0]
    finally:
        con.close()
    assert outcome != "running"


GENERIC_FULL = "python -m pytest -q"
GENERIC_TARGETED = "python -m pytest -q tests/test_a.py"


@pytest.fixture
def declared(git_project):
    (git_project / ".aiefficiency.toml").write_text(
        f'[checks]\nfull = "{GENERIC_FULL}"\n[[checks.rule]]\npaths = ["*.py"]\nrun = "{GENERIC_TARGETED}"\n',
        encoding="utf-8")
    return git_project


def test_declared_full_check_is_advised_until_a_targeted_check_finishes_on_these_files(declared):
    generic = "No targeted check of this project"
    assert generic in context(Agent(declared).pre(GENERIC_FULL)[0])
    assert generic not in context(Agent(declared).pre(GENERIC_TARGETED)[0])  # the targeted check itself
    Agent(declared).run(GENERIC_TARGETED, stdout="1 failed in 0.1s", exit_code=1)
    text = context(Agent(declared).pre(GENERIC_FULL)[0])
    assert "The targeted check #" in text and "failed on these files: fix it first" in text
    Agent(declared).run(GENERIC_TARGETED, stdout="1 passed in 0.1s")
    assert "[AIEFFICIENCY] No targeted" not in context(Agent(declared).pre(GENERIC_FULL)[0])
    assert "The targeted check #" not in context(Agent(declared).pre(GENERIC_FULL)[0])
    (declared / "mod.py").write_text("X = 3\n", encoding="utf-8")  # new files: the pass no longer covers them
    assert generic in context(Agent(declared).pre(GENERIC_FULL)[0])


def test_declared_full_check_that_usually_ends_quickly_gets_no_advice(declared):
    con = store.connect()
    try:
        from aiefficiency import checkrun
        from aiefficiency.paths import project_id

        loose = checkrun.keys_for(GENERIC_FULL)[3]
        con.execute("INSERT INTO runs(project, loose_key, duration_ms, outcome, t_end) VALUES(?,?,?,?,1)",
                    (project_id(str(declared)), loose, 60_000, "pass"))
    finally:
        con.close()
    assert "No targeted check" not in context(Agent(declared).pre(GENERIC_FULL)[0])

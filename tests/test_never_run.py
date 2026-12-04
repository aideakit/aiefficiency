"""aieff report --never-run: tests that no recorded check of the repository executed (OPEN_ITEMS, audit 02.12 §8.1)."""

import json
import os
import subprocess
import time
from contextlib import closing

import pytest

from aiefficiency import cli, never_run, results, store
from aiefficiency.paths import project_id

SLOW = "slow run — uv run pytest -m slow"
WINDOWS = "condition: sys.platform == 'win32'"


def _git(root, *args):
    subprocess.run(["git", *map(str, args)], cwd=root, check=True, capture_output=True)


def _junit(path, cases):
    """cases: (classname, name, outcome, skip type, message), the shape pytest writes."""
    body = []
    for cls, name, outcome, kind, message in cases:
        inner = ""
        if outcome == "skip":
            inner = f'<skipped type="{kind}" message="{message}" />'
        elif outcome == "fail":
            inner = '<failure message="boom" />'
        body.append(f'<testcase classname="{cls}" name="{name}" time="0.1">{inner}</testcase>')
    path.write_text('<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" tests="'
                    f'{len(cases)}">{"".join(body)}</testsuite></testsuites>', encoding="utf-8")
    return path


def _check(con, root, repo, cases, junit, *, age=10.0):
    """One finished check with its JUnit import, as results.ingest leaves it."""
    started = time.time() - age
    run_id = con.execute(
        "INSERT INTO runs(root,project,kind,t_start,t_end,outcome,source,cmd_key) VALUES (?,?,?,?,?,?,?,?)",
        (str(root), project_id(str(root)), "git", started, started + 1, "pass", "run", "pytest -q"),
    ).lastrowid
    _, key, _ = results.parse_junit(str(junit), 0)
    con.execute("INSERT INTO run_meta(run_id,repo,junit,artifact_key,ingest_status) VALUES (?,?,?,?,'complete')",
                (run_id, repo, json.dumps([str(junit)]), json.dumps([key])))
    con.executemany("INSERT INTO tests(run_id,test,outcome,seconds) VALUES (?,?,?,0.1)",
                    [(run_id, f"{cls}::{name}", outcome) for cls, name, outcome, _, _ in cases])
    return run_id


@pytest.fixture
def history(git_project, tmp_path):
    linked = tmp_path / "linked"
    _git(git_project, "worktree", "add", "--detach", linked)
    foreign = tmp_path / "foreign"
    _git(tmp_path, "clone", "--quiet", git_project, foreign)
    common = results.repo_common_dir(str(git_project))
    newest = [
        ("tests.test_a", "test_ran_once", "skip", "pytest.skip", SLOW),
        ("tests.test_a", "test_slow_one", "skip", "pytest.skip", SLOW),
        ("tests.test_a", "test_slow_two", "skip", "pytest.skip", SLOW),
        ("tests.test_a", "test_windows", "skip", "pytest.skip", WINDOWS),
        ("tests.test_a", "test_expected", "skip", "pytest.xfail", "waits for the core branch"),
        ("tests.test_a", "test_fine", "pass", "", ""),
    ]
    older = [
        ("tests.test_a", "test_ran_once", "pass", "", ""),
        ("tests.test_a", "test_slow_one", "skip", "pytest.skip", SLOW),
        ("tests.test_a", "test_windows", "skip", "pytest.skip", WINDOWS),
        ("tests.test_a", "test_changed", "skip", "pytest.skip", "needs a GPU"),
    ]
    outside = [("tests.test_a", "test_slow_one", "pass", "", "")]
    stranger = [("tests.test_a", "test_foreign", "skip", "pytest.skip", SLOW)]
    with closing(store.connect()) as con:
        _check(con, git_project, common, newest, _junit(tmp_path / "new.xml", newest), age=60)
        changed = _junit(tmp_path / "older.xml", older)
        _check(con, linked, common, older, changed, age=3600)
        _check(con, git_project, common, outside, _junit(tmp_path / "outside.xml", outside), age=3 * 86400)
        _check(con, foreign, results.repo_common_dir(str(foreign)), stranger, _junit(tmp_path / "foreign.xml", stranger))
    # The older report was rewritten after its import: its reason is no longer the imported one.
    time.sleep(0.01)
    changed.write_text(changed.read_text(encoding="utf-8").replace("needs a GPU", "edited later"), encoding="utf-8")
    return git_project, linked


def _tests(group):
    return [t["test"] for t in group["tests"]]


def test_lists_only_tests_every_check_skipped_grouped_by_reason(history):
    _, linked = history
    with closing(store.connect_readonly()) as con:
        rep = never_run.build(con, str(linked), 1)
    groups = {(g["kind"], g["reason"]): _tests(g) for g in rep["groups"]}
    assert groups == {
        ("skip", SLOW): ["tests.test_a::test_slow_one", "tests.test_a::test_slow_two"],
        ("platform", "condition: sys.platform == 'win<n>'"): ["tests.test_a::test_windows"],
        ("unknown", never_run.NO_REASON): ["tests.test_a::test_changed"],
        ("xfail", "waits for the core branch"): ["tests.test_a::test_expected"],
    }
    assert [g["kind"] for g in rep["groups"]] == ["skip", "platform", "unknown", "xfail"]
    slow = next(g for g in rep["groups"] if g["kind"] == "skip")
    assert [t["skipped_checks"] for t in slow["tests"]] == [2, 1]
    # Ran once (older check), ran outside the window only, foreign clone, passing test: none of them listed.
    assert rep["never_executed"] == 4 and rep["checks_with_tests"] == 2 and rep["worktrees"] == 2
    assert rep["tests_seen"] == 7
    text = never_run.render(rep)
    assert "Skipped for the platform (cannot run on this operating system):" in text
    assert "test_ran_once" not in text and "test_foreign" not in text


def test_cli_never_run_json_text_help_and_conflicts(history, capsys):
    main, _ = history
    assert cli.main(["report", "--never-run", "--project", str(main), "--json", "--days", "1"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["never_executed"] == 4 and rep["repository"] == results.repo_common_dir(str(main))
    # The default window (7 days) reaches the check where test_slow_one passed: it is no longer listed.
    assert cli.main(["report", "--never-run", "--project", str(main), "--json"]) == 0
    assert "tests.test_a::test_slow_one" not in capsys.readouterr().out
    assert cli.main(["report", "--never-run", "--project", str(main), "--days", "1"]) == 0
    assert f"2 tests: {SLOW}" in capsys.readouterr().out
    assert cli.main(["report", "--never-run", "--repository", "--project", str(main)]) == 2
    assert "--never-run takes only" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["report", "-h"])
    assert "--never-run" in capsys.readouterr().out


def test_quiet_without_state_or_history(git_project, capsys):
    assert cli.main(["report", "--never-run", "--project", str(git_project)]) == 2
    assert "needs an AIEFFICIENCY state database" in capsys.readouterr().err
    store.connect().close()
    assert cli.main(["report", "--never-run", "--project", str(git_project)]) == 0
    out = capsys.readouterr().out
    assert "0 only skipped" in out and "No check of this repository" in out
    assert os.path.isdir(git_project)

"""Observer finding 11 (a multi-agent integration exercise, 02.12.2026): a hook receipt of `run_checks.py ... 2>&1 | tail -N` whose
output ends with the project summary `GREEN tree=... tests: 35 passed, 15.1s; receipt=...` was `unknown` (receipts
1935, 1944, 1952): the exit code behind the pipe is tail's, and the summary is the project's, not a runner's. The
project receipt the run is proven to have written now gives the outcome."""

import os
import subprocess
from datetime import UTC, datetime

import pytest
from conftest import Agent
from test_project_receipts import write_receipt
from test_worktree_check_hooks import check_worktree  # noqa: F401 - fixture

from aiefficiency import store


def _outcome():
    con = store.connect()
    try:
        return con.execute("SELECT outcome FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0]
    finally:
        con.close()


GUARDS = ["tests/unit/test_skeleton.py", "tests/devtools/test_test_waits.py::test_suite_has_no_short_condition_waits"]


@pytest.mark.parametrize("case, expected", [
    ("green", "pass"),
    ("green-no-guards", "pass"),
    ("green-timeout", "pass"),
    ("red", "fail"),
    ("green-partial", "unknown"),
    ("missing", "unknown"),
    ("other-selection", "unknown"),
    ("extra-unlisted-test", "unknown"),  # a test that is neither asked for nor a guard
])
def test_run_checks_behind_a_tail_takes_the_outcome_of_its_project_receipt(check_worktree, case, expected):  # noqa: F811
    main, target, _ = check_worktree
    folder = main / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    agent = Agent(main)
    prefix = "timeout 900 " if case == "green-timeout" else ""
    cmd = f'{prefix}python scripts/run_checks.py --root="{target}" --tests tests/test_api.py 2>&1 | tail -4'
    agent.pre(cmd)
    stdout = "note: no receipt was written"
    if case != "missing":
        stamp = datetime.now(UTC)
        arg = "tests/test_other.py" if case == "other-selection" else "tests/test_api.py"
        # Like the live receipts (1935, 1944, 1952): the runner appends its guard tests after the selection.
        guards = [] if case == "green-no-guards" else GUARDS
        extra = ["tests/test_more.py"] if case == "extra-unlisted-test" else []
        step = subprocess.list2cmdline(["python", "-m", "pytest", "--junitxml=results.xml", arg, *extra, *guards])
        verdict = "red" if case == "red" else "green"
        path, data = write_receipt(folder, target, mode="tests", verdict=verdict, partial=case == "green-partial",
                                   started=stamp.isoformat(), finished=stamp.isoformat(), duration_s=0,
                                   steps=[{"name": "pytest", "command": step}], guards=guards)
        os.utime(path, (stamp.timestamp(), stamp.timestamp()))
        label = {"red": "RED", "green-partial": "GREEN-PARTIAL"}.get(case, "GREEN")
        stdout = (f"{label} tree={data['tree'][:7]} tests: 35 passed, 15.1s; receipt={path}\n"
                  "note: dirty tree, this receipt will not be reused")
    agent.post(cmd, stdout=stdout, exit_code=0)
    assert _outcome() == expected


def test_a_green_line_without_a_proven_receipt_is_not_a_pass(check_worktree):  # noqa: F811
    main, target, _ = check_worktree
    (main / "Artifacts" / "receipts").mkdir(parents=True)
    agent = Agent(main)
    cmd = f'python scripts/run_checks.py --root="{target}" --tests tests/test_api.py 2>&1 | tail -4'
    agent.pre(cmd)
    fake = main / "Artifacts" / "receipts" / ("tests_" + "a" * 40 + "_20261130T182010_000001.json")
    agent.post(cmd, stdout=f"GREEN tree=aaaaaaa tests: 35 passed, 15.1s; receipt={fake}", exit_code=0)
    assert _outcome() == "unknown"

"""False PASS found by the audit of 1.2.6 (28.11.2026): a compound command of checks that failed was
recorded PASSED. Live rows #63 and #79 (`pytest ... && ruff check ...`, exit 1, "Found N errors.") and #35
("ok" followed by a Traceback, exit 1). Each test below failed on the code before the fix, except the controls."""

import sys

import pytest
from conftest import Agent
from test_checkrun import PY, aieff, rows

pytestmark = pytest.mark.real_verdict

PYTEST_PASS = ("........                                                                 [100%]\n"
               "19 passed in 30.10s\n")
RUFF_FAIL = ("src/a.py:3:5: F841 Local variable `x` is assigned to but never used\n"
             "Found 1 error.\n")


def test_compound_nonzero_exit_wins_over_a_passing_test_summary():
    from aiefficiency.verdict import judge

    out = PYTEST_PASS + RUFF_FAIL
    assert judge("uv run pytest -q 2>&1 | tail -8 && ruff check src", out, 1)[0] == "fail"
    assert judge("uv run pytest -q; ruff check src", out, 1)[0] == "fail"
    # The exit code alone is a sign of failure too, with no failure line in the kept output.
    assert judge("uv run pytest -q; ruff check src | tail -1", PYTEST_PASS, 1)[0] == "fail"


def test_compound_failure_line_wins_over_a_passing_test_summary():
    from aiefficiency.verdict import judge

    # exit 0 from a last part that prints (here an echo): the ruff line above still decides.
    assert judge("uv run pytest -q; ruff check src; echo done", PYTEST_PASS + RUFF_FAIL + "done\n", 0)[0] == "fail"


def test_ok_line_does_not_reach_into_the_next_line():
    from aiefficiency.verdict import judge

    out = "ok\nTraceback (most recent call last):\n  File \"x.py\", line 3\nImportError: no\n"
    assert judge("python tools/review.py && python -m pytest -q 2>&1 | tail -4", out, None)[0] != "pass"
    assert judge("python tools/review.py && python -m pytest -q 2>&1 | tail -4", out, 1)[0] == "fail"


def test_controls_still_pass():
    from aiefficiency.verdict import judge

    assert judge("uv run pytest -q 2>&1 | tail -3", PYTEST_PASS, 0)[0] == "pass"
    assert judge("uv run pytest -q && ruff check src", PYTEST_PASS + "All checks passed!\n", 0)[0] == "pass"
    go_output = "ok  \texample.com/pkg\t0.012s\n"
    assert judge("go test ./... | tail -2", go_output, 0)[0] == "unknown"
    assert judge("go test ./...", go_output, 0)[0] == "pass"
    # A single command: its own exit 0 and a complete test summary decide; text in test output does not.
    assert judge("uv run pytest -q -rA", "PASSED test_x - printed: 1 error\n" + PYTEST_PASS, 0)[0] == "pass"


def test_hook_does_not_hold_a_repeat_of_a_failed_compound_check(git_project):
    cmd = "uv run pytest -q 2>&1 | tail -8 && ruff check src"
    a = Agent(git_project)
    a.run(cmd, stdout=PYTEST_PASS + RUFF_FAIL, exit_code=1)
    assert rows()[-1]["outcome"] == "fail"
    pre, _ = Agent(git_project).pre(cmd)
    assert pre is None or pre["hookSpecificOutput"].get("permissionDecision") != "deny"


def test_shell_receipt_of_a_failed_compound_check_is_failed(project):
    (project / "t.py").write_text(f"print({PYTEST_PASS!r}, end='')\n", encoding="utf-8")
    (project / "r.py").write_text(f"import sys\nprint({RUFF_FAIL!r}, end='')\nsys.exit(1)\n", encoding="utf-8")
    # `&` (cmd.exe) / `;`-like: the line's exit code is the last part's, so the code treated it as unreliable.
    sep = "&" if sys.platform == "win32" else ";"
    res = aieff("run", "--shell", "--", PY, "t.py", sep, PY, "r.py", cwd=project)
    assert res.returncode != 0, res.stdout + res.stderr
    assert "FAILED" in res.stdout, res.stdout
    assert rows()[-1]["outcome"] == "fail"

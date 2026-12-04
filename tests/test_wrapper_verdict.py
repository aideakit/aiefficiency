"""A check run through a shell wrapper (03.12.2026, receipts 2153 and 2131 of the deployed 1.6.8): the judge took the
wrapper's exit code as the check's own. `cmd /c start "" /belownormal /b /wait uv run pytest ...` ended with
`4 failed, 1286 passed, 2 skipped` and `start /wait` exit 0, and was recorded PASSED (2153). From Git Bash the switches
became paths (`cmd C:/ start "" "C:/Program Files/Git/belownormal" ...`), cmd printed its banner and exited 0 in 0 s
without running pytest, and that was PASSED too (2131). The wrapped check's own summary decides now; without one the
outcome is unknown."""

import os
import sys

import pytest
from conftest import Agent

from aiefficiency import verdict

pytestmark = pytest.mark.real_verdict

RUN_2153 = ('cmd /c start "" /belownormal /b /wait uv run pytest -q -p no:cacheprovider '
            "--basetemp C:/example/test-temp/AIEFFICIENCY/lfd-full1")
RUN_2131 = ('cmd C:/ start "" "C:/Program Files/Git/belownormal" B:/ "C:/Program Files/Git/wait" uv run pytest -q '
            "-p no:cacheprovider --basetemp C:/example/test-temp/AIEFFICIENCY/lfc-full1")
LOG_2153 = ("FAILED tests/test_v3_input_scope.py::test_external_input_change_through_cli_hook_plan_and_card\n"
            "4 failed, 1286 passed, 2 skipped in 1972.07s (0:32:52)\n")
LOG_2131 = ("Microsoft Windows [Version 10.0.26300.9974]\n(c) Microsoft Corporation. All rights reserved.\n\n"
            "C:\\Tools\\AIEFFICIENCY\\.claude\\worktrees\\loss-finder-codex>")
PYTEST_PASS = "....                                                                     [100%]\n4 passed in 0.50s\n"


@pytest.fixture(autouse=True)
def _no_parser(monkeypatch):
    monkeypatch.setattr(verdict.shutil, "which", lambda _: None)  # the optional node parser stays out of these verdicts


@pytest.mark.parametrize("exit_trusted", [None, True])
def test_a_pytest_failure_behind_cmd_start_wait_is_a_failure(exit_trusted):
    assert verdict.judge(RUN_2153, LOG_2153, 0, exit_trusted=exit_trusted) == (
        "fail", "pytest summary reports failed tests or errors")


def test_cmd_that_ran_no_check_is_unknown_not_pass():
    assert verdict.judge(RUN_2131, LOG_2131, 0, exit_trusted=True) == ("unknown", verdict.NO_FINAL_SUMMARY)


@pytest.mark.parametrize("cmd", [
    "cmd /c uv run pytest -q",
    "cmd.exe /d /s /c \"uv run pytest -q\"",
    "CMD /C start \"\" /b /wait pytest -q",
    "cmd /c start /wait python -m pytest tests",
    "pwsh -NoProfile -Command \"uv run pytest -q\"",
    "powershell -c uv run pytest -q",
    "bash -lc 'uv run pytest -q'",
    "cd E:/x && cmd /c pytest -q",
])
def test_wrapped_pytest_is_judged_by_its_summary(cmd):
    assert verdict.judge(cmd, LOG_2153, 0)[0] == "fail"
    assert verdict.judge(cmd, PYTEST_PASS, 0) == ("pass", "pytest summary: 4 passed in 0.50s")
    assert verdict.judge(cmd, "", 0) == ("unknown", verdict.NO_FINAL_SUMMARY)
    assert verdict.judge(cmd, "anything", 2) == ("fail", "exit 2")


def test_a_wrapped_check_with_a_cut_output_stays_unknown():
    outcome, how = verdict.judge("cmd /c pytest -q", "....", 0, output_complete=False)
    assert outcome == "unknown" and how != verdict.NO_FINAL_SUMMARY


@pytest.mark.parametrize("cmd, text", [
    ("cmd /c dir", " Volume in drive E has no label.\n"),
    ("cmd /c echo pytest", "pytest\n"),
    ("pwsh -File scripts/check.ps1", "done\n"),
    ("bash scripts/run_tests.sh", "done\n"),
    ("cmd /c start \"\" /b /wait notepad", ""),
])
def test_a_wrapper_around_no_recognised_check_keeps_exit_zero(cmd, text):
    assert verdict.judge(cmd, text, 0) == ("pass", "exit 0")


def test_an_unwrapped_pytest_keeps_its_rules():
    assert verdict.judge("uv run pytest -q", PYTEST_PASS, 0)[0] == "pass"
    assert verdict.judge("uv run pytest -q", LOG_2153, 0)[0] == "fail"


def test_the_hook_never_records_a_wrapped_failure_as_a_pass(project):
    """The hook records only commands classify takes as a check, then uses the same judge: a cmd wrapper is not
    recorded at all, so no hook receipt can contradict the `aieff run` verdict."""
    from aiefficiency import store

    Agent(project).run(RUN_2153, stdout=LOG_2153)
    con = store.connect()
    try:
        outcomes = [r["outcome"] for r in con.execute("SELECT outcome FROM runs")]
    finally:
        con.close()
    assert "pass" not in outcomes


@pytest.mark.skipif(sys.platform != "win32", reason="cmd start /wait is Windows-only")
def test_aieff_run_records_the_wrapped_failure(project, tmp_path):
    from test_checkrun import aieff, rows

    fake = tmp_path / "bin" / "pytest.cmd"
    fake.parent.mkdir()
    fake.write_text("@echo F.\n@echo 1 failed, 1 passed in 0.50s\n@exit /b 1\n", encoding="utf-8")
    res = aieff("run", "--", "cmd", "/c", "start", "", "/b", "/wait", os.fspath(fake), "-q", cwd=project)
    assert rows()[-1]["outcome"] == "fail", res.stdout + res.stderr

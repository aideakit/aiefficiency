"""Observer findings 7-9 of the a multi-agent integration exercise run (02.12.2026, reproduced on master e5ec337).

7: a node test failure seen through `| head` was recorded `unknown` (receipts 1797, 1761): the failure runner was
   found only behind a `| tail` window. 8: the `unrecorded_check` tip offered `aieff run -- time ...`,
   `aieff run -- NAME=value ...` and `aieff run -- (...`, which cannot start. 9: the `time` footer (real/user/sys)
   after a pytest summary hid the summary (receipts 1780, 1783, 1828, 1842, 1844)."""

import pytest
from conftest import Agent, context

from aiefficiency import verdict

pytestmark = pytest.mark.real_verdict

NODE_FAIL = ("✖ src\\chat\\routemap.test.ts (199.2483ms)\nℹ tests 1\nℹ suites 0\nℹ pass 0\nℹ fail 1\nℹ cancelled 0\n"
             "ℹ skipped 0\nℹ todo 0\nℹ duration_ms 208.6\n\n✖ failing tests:\n  'test failed'\n")
PYTEST_PASS = "..................................                                       [100%]\n34 passed in 4.23s\n"
TIME_FOOTER = "\nreal\t0m4.550s\nuser\t0m0.015s\nsys\t0m0.016s\n"
PYTHON = "/e/x/.venv/Scripts/python.exe"


@pytest.fixture(autouse=True)
def _no_parser(monkeypatch):
    monkeypatch.setattr(verdict.shutil, "which", lambda _: None)  # the optional node parser stays out of these verdicts


@pytest.mark.parametrize("window", [" 2>&1 | head -30", " | head -n 30", " | head", " | Select-Object -First 20"])
def test_a_reported_node_failure_behind_a_head_window_is_a_failure(window):
    cmd = "cd E:/x/ui && node --test src/chat/routemap.test.ts" + window
    assert verdict.judge(cmd, NODE_FAIL, 0) == ("fail", "Node test report contains failures or cancellations")


def test_a_reported_pytest_failure_behind_a_head_window_is_a_failure():
    text = "F.                                                                       [100%]\n1 failed, 1 passed in 0.50s\n"
    assert verdict.judge(f"{PYTHON} -m pytest tests -q 2>&1 | head -40", text, 0)[0] == "fail"


def test_a_head_window_never_proves_a_pass():
    spec = "✔ fixture (1ms)\nℹ tests 1\nℹ suites 0\nℹ pass 1\nℹ fail 0\nℹ cancelled 0\nℹ skipped 0\nℹ todo 0\nℹ duration_ms 9\n"
    assert verdict.judge("node --test x.test.ts | head -30", spec, 0)[0] == "unknown"


@pytest.mark.parametrize("footer", [TIME_FOOTER, "real 4.55\nuser 0.01\nsys 0.02\n", "\nreal\t0m4,550s\nuser\t0m0,015s\nsys\t0m0,016s"])
def test_a_time_footer_after_the_pytest_summary_keeps_the_summary(footer):
    cmd = f"cd /e/x/wt && time {PYTHON} -m pytest tests/unit/test_a.py -p no:cacheprovider 2>&1 | tail -15"
    assert verdict.judge(cmd, PYTEST_PASS + footer, 0) == ("pass", "pytest summary: 34 passed in 4.23s")


def test_a_time_footer_is_skipped_only_for_a_timed_command():
    cmd = f"cd /e/x/wt && {PYTHON} -m pytest tests/unit/test_a.py 2>&1 | tail -15"
    assert verdict.judge(cmd, PYTEST_PASS + TIME_FOOTER, 0)[0] == "unknown"


def test_a_failure_with_a_time_footer_is_still_a_failure():
    cmd = f"time {PYTHON} -m pytest tests -q 2>&1 | tail -5"
    assert verdict.judge(cmd, "F.  [100%]\n1 failed, 1 passed in 0.50s\n" + TIME_FOOTER, 0)[0] == "fail"


def _tip(project, command):
    _, (out, action) = Agent(project).run(command, stdout="34 passed in 4.23s\nOn branch master")
    assert action == "unrecorded-check"
    return context(out)


def test_tip_drops_a_leading_time_keyword(project):
    text = _tip(project, "time python -m pytest -q; git status")
    assert "run -- python -m pytest -q" in text and "run -- time" not in text, text


def test_tip_moves_leading_variable_settings_before_aieff(project):
    text = _tip(project, "EXAMPLE_PYTEST_TMP=C:/example/test-temp/x PYTHONUTF8=1 python -m pytest -q; git status")
    assert "EXAMPLE_PYTEST_TMP=C:/example/test-temp/x PYTHONUTF8=1 " in text, text
    assert "run -- python -m pytest -q" in text and "run -- EXAMPLE_PYTEST_TMP" not in text, text


@pytest.mark.parametrize("command", [
    f"({PYTHON} -m pytest -q; git status)",  # a subshell: the part keeps `(` (live: toolu_014PoDKXNADwc5twhtQLFe3D)
    "git status && (cd sub && python -m pytest -q)",  # the part keeps `)`
])
def test_tip_for_shell_syntax_names_a_placeholder(project, command):
    text = _tip(project, command)
    assert "run -- <check with its original arguments>" in text, text

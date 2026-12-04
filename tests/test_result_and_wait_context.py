"""Observer finding 12 (a multi-agent integration exercise, 03.12.2026): `ruff check ... 2>&1 | head -30` whose output shows
violations was recorded `unknown` (receipts 1978, 1837): only the final `Found N errors` line counted as a reported
ruff failure, and a head window cuts it off. A ruff diagnostic itself is now a reported failure, like the node
failure lines of finding 7."""

import pytest

from aiefficiency import verdict

pytestmark = pytest.mark.real_verdict

LIVE_1978 = (  # the start of the live output of run 1978, as recorded
    "F811 Redefinition of unused `env` from line 18\n"
    "  --> tests\\unit\\test_p6_reject_wake.py:48:10\n"
    "   |\n"
    "48 | def _end(env, key) -> None:\n"
    "   |          ^^^ `env` redefined here\n"
    "help: Remove definition: `env`\n"
)


@pytest.fixture(autouse=True)
def _no_parser(monkeypatch):
    monkeypatch.setattr(verdict.shutil, "which", lambda _: None)


@pytest.mark.parametrize("cmd", [
    "cd C:/example/worktree && ruff check src tests scripts 2>&1 | head -30",
    "ruff check src tests bin 2>&1 | head -12",  # receipt 1837
    "ruff check src | Select-Object -First 20",
    "ruff check src 2>&1 | tail -5",
])
def test_a_ruff_diagnostic_behind_a_window_is_a_failure(cmd):
    assert verdict.judge(cmd, LIVE_1978, 0) == ("fail", "ruff reports violations")


def test_a_concise_ruff_diagnostic_is_a_failure():
    text = "tests\\unit\\test_x.py:3:8: F401 [*] `os` imported but unused\n"
    assert verdict.judge("ruff check --output-format concise . | head -5", text, 0)[0] == "fail"


@pytest.mark.parametrize("cmd, text", [
    ("ruff check src 2>&1 | head -30", "All checks passed!\n"),  # a clean report through head proves nothing
    ("python -m pytest -q 2>&1 | head -30", LIVE_1978),  # another runner: ruff's lines are not its report
    ("ruff format --check src | head -5", "Would reformat: src/a.py\n"),  # not `ruff check`
])
def test_other_output_is_not_a_ruff_failure(cmd, text):
    assert verdict.judge(cmd, text, 0)[0] == "unknown"

"""Hints for a project's own runner.

- A running `run_checks.py` showed "Progress is unknown" while its pytest log grew in the
  shared receipt folder: `aieff result` now shows that log's last line, and the line without progress names
  `--progress-file`.
- 23 probe runs over Git-ignored `Artifacts/` ended "validity unknown" with no hint that `aieff run --input` covers them.
"""

import os
import time
from contextlib import closing
from datetime import datetime

import pytest

from aiefficiency import checkrun, procwin, project_receipts, store
from aiefficiency.paths import project_id

TREE = "a" * 40
FULL = "python scripts/run_checks.py --full --ui --workers 8"


@pytest.fixture
def receipts(git_project):
    folder = git_project / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    (git_project / "scripts").mkdir()
    (git_project / "scripts" / "run_checks.py").write_text("", encoding="utf-8")
    return folder


def _stamp(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%Y%m%dT%H%M%S_%f")


def _log(folder, mode: str, begun: float, text: str = "....  [ 40%]\n", tree: str = TREE):
    path = folder / f"{mode}_{tree}_{_stamp(begun)}.pytest.log"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_one_pytest_log_begun_after_the_start_is_found(git_project, receipts):
    started = time.time() - 60
    _log(receipts, "full", started - 3600)  # an earlier run's log
    _log(receipts, "tests", started + 5)  # another mode
    mine = _log(receipts, "full", started + 10)
    found = project_receipts.live_pytest_log(FULL, str(git_project), started, time.time())
    assert found is not None and os.path.normcase(found) == os.path.normcase(str(mine))


def test_a_finished_or_a_second_run_is_not_guessed(git_project, receipts):
    started = time.time() - 60
    first = _log(receipts, "full", started + 10)
    (receipts / first.name.replace(".pytest.log", ".json")).write_text("{}", encoding="utf-8")
    assert project_receipts.live_pytest_log(FULL, str(git_project), started, time.time()) is None
    _log(receipts, "full", started + 20, tree="b" * 40)
    _log(receipts, "full", started + 30, tree="c" * 40)
    assert project_receipts.live_pytest_log(FULL, str(git_project), started, time.time()) is None, "two candidates"


def test_other_commands_and_receipt_folders_get_no_log(git_project, receipts):
    started = time.time() - 60
    _log(receipts, "full", started + 10)
    assert project_receipts.live_pytest_log("python -m pytest", str(git_project), started, time.time()) is None
    other = f"{FULL} --receipts-dir elsewhere"
    assert project_receipts.live_pytest_log(other, str(git_project), started, time.time()) is None


def _running(con, root, command: str, started: float) -> int:
    return con.execute(
        "INSERT INTO runs (project,root,kind,cwd,cmd_key,loose_key,t_start,outcome,source,pid,pid_created,"
        "identity_key,cwd_key,receipt_version,fp_pre,env) "
        "VALUES (?,?,'git',?,?,?,?,'running','run',111,1.0,'command',?,?,'fp','env')",
        (project_id(str(root)), str(root), str(root), command, command, started, checkrun.cwd_key(str(root)),
         checkrun.RECEIPT_VERSION),
    ).lastrowid


def test_result_of_a_running_run_checks_shows_its_pytest_log(git_project, receipts, monkeypatch):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    started = time.time() - 60
    log = _log(receipts, "full", started + 10, "...........  [ 12%]\n..........  [ 63%]\n")
    with closing(store.connect()) as con:
        run_id = _running(con, git_project, FULL, started)
        text = checkrun.render(checkrun.describe(con, checkrun.find(con, run_id), lines=0, reconcile=False))
    assert f"progress: ..........  [ 63%] (written just now; {os.path.normcase(str(log))})" in os.path.normcase(text)
    assert "Progress is unknown" not in text


def test_progress_unknown_names_the_progress_file_option(git_project, receipts, monkeypatch):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        run_id = _running(con, git_project, FULL, time.time() - 60)
        text = checkrun.render(checkrun.describe(con, checkrun.find(con, run_id), lines=0, reconcile=False))
    assert "Progress is unknown: start a long check with `aieff run --progress-file <log> -- <command>`" in text


def _rendered(detail: str) -> str:
    d = {"id": 1, "status": "pass", "outcome": "pass", "how": "", "outcome_reason": None, "expected_red": False,
         "expected_red_note": "", "exit_code": 0, "command": "python probe.py", "cwd": "E:/p", "root": "E:/p",
         "started": time.time() - 30, "ended": time.time() - 20, "duration_ms": 10_000,
         "by": {"client": "codex", "session": "", "agent": ""}, "label": "", "scope": "", "background": False,
         "note": "", "project_state_at_start": "unknown", "validity": {"state": "unknown", "detail": detail},
         "log": "", "tail": "", "signals": [], "measurement": None, "junit_counts": None, "state": "PASSED"}
    return checkrun.render(d)


@pytest.mark.parametrize("gap", checkrun.NAMED_INPUT_GAPS)
def test_a_named_input_gap_points_to_aieff_run_input(gap):
    text = _rendered(f"project state was unknown when it ran (unknown ({gap}))")
    assert "`aieff run --input <path> -- <command>`" in text


def test_other_unknown_states_get_no_input_hint():
    text = _rendered("project state was unknown when it ran (unknown (incomplete Git snapshot))")
    assert "--input" not in text

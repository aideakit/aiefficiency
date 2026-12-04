from __future__ import annotations

import json
import subprocess
from contextlib import closing
from datetime import UTC, datetime

import pytest

from aiefficiency import checkrun, cli, period_summary, store
from aiefficiency.paths import cwd_key, project_id

START = datetime.fromisoformat("2026-11-30T16:20:00Z").timestamp()
TREE = "0123456789abcdef0123456789abcdef01234567"


def _iso(offset):
    return datetime.fromtimestamp(START + offset, UTC).isoformat()


def _receipt(folder, worktree, seq, begin, end, *, mode="full", workers="8", verdict="green", duration=None, reasons=()):
    path = folder / f"{mode}_{TREE}_20261130T182010_{seq:06}.json"
    path.write_text(json.dumps({
        "schema": 1, "tree": TREE, "copy": str(worktree), "mode": mode, "verdict": verdict,
        "started": _iso(begin), "finished": _iso(end), "duration_s": end - begin if duration is None else duration,
        "workers": workers, "partial": False, "reasons": reasons,
        "pytest": {"tests": 3, "passed": 3, "failed": 0, "errors": 0, "skipped": 0},
    }), encoding="utf-8")
    return path


def _run(con, worktree, begin, end, *, mode=None, outcome="pass", verdict=None, tail="", elapsed=None):
    command = subprocess.list2cmdline(
        ["python", "scripts/run_checks.py", *mode]
        if mode else ["python", "-m", "pytest"]
    )
    return con.execute(
        "INSERT INTO runs (root,project,kind,cwd,cmd_key,t_start,t_end,outcome,source,duration_ms,duration_source,verdict,out_tail)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cwd_key(str(worktree)), project_id(str(worktree)), "git", str(worktree), command, START + begin,
         START + end if end is not None else None, outcome, "hook", elapsed, "hook_interval", verdict, tail),
    ).lastrowid


def _link(path, mode, verdict):
    return f"{verdict} tree={TREE[:7]} {mode}: 3 tests, 1m30s; receipt={path}"


def _run_report(git_project, *args):
    return cli.main(["report", "--summary", "--from", _iso(0), "--to", _iso(240), "--project", str(git_project), *args])


def test_summary_unions_clipped_intervals_and_keeps_project_lock_evidence_separate(git_project, capsys):
    folder = git_project / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    sibling = git_project.parent / "another checkout"
    subprocess.run(["git", "worktree", "add", "--detach", str(sibling)], cwd=git_project, check=True, capture_output=True)
    full = _receipt(folder, git_project, 1, -20, 100)
    tests = _receipt(folder, sibling, 2, 40, 130, mode="tests", workers="off", verdict="red")
    _receipt(folder, sibling, 3, 40, 130, mode="tests", workers="off", verdict="red")
    _receipt(folder, sibling, 4, 180, 260, mode="changed")
    after_window = _receipt(folder, sibling, 5, 241, 260, mode="tests", workers="off")
    _receipt(folder, git_project, 6, -20, 0)
    _receipt(folder, git_project, 7, 240, 260)
    with closing(store.connect()) as con:
        lock_pull = (
            "waiting: machine lock (parallel run) held by pid 491 (alive), copy unrelated-path, "
            "since 2026-11-30T18:20:20+02:00; lock file unrelated-lock\n"
            "waiting: machine lock (parallel run) queued behind pid 392 (alive), copy unrelated-path, "
            "since 2026-11-30T18:20:20+02:00; lock file unrelated-lock\n"
        )
        mode = ["--tests", "tests/test_a.py", "--root", str(sibling)]
        # A wrapper with a wider interval contributes only its linked project execution interval.
        expected = _run(con, git_project, 12, 135, mode=mode, outcome="fail", tail=lock_pull + _link(tests, "tests", "RED"))
        checkrun.mark_expected_red(con, expected)
        _run(con, git_project, 39, 133, mode=mode)  # Possibly the same attempt, omitted from the total.
        _run(con, git_project, 237, 263, mode=mode, tail=_link(after_window, "tests", "GREEN"))
        _run(con, git_project, 120, 155, elapsed=35000)
        _run(con, git_project, 30, 40, outcome="fail", elapsed=10000)
        _run(con, git_project, 165, 167, mode=["--full"], tail=f"already verified: {full}")
        con.execute(
            "INSERT INTO measurements(t,project,version,event,action,worktree,elapsed_ms) VALUES (?,?,?,?,?,?,?)",
            (START + 90, project_id(str(git_project)), "test", "receipt_wait", "join_done", str(git_project), 12000),
        )
        con.execute(
            "INSERT INTO measurements(t,project,version,event,action,worktree,elapsed_ms) VALUES (?,?,?,?,?,?,?)",
            (START + 240, project_id(str(git_project)), "test", "receipt_wait", "join_done", str(git_project), 6000),
        )
    receipt_bytes = {path.name: path.read_bytes() for path in folder.iterdir()}
    db_bytes = store.db_path().read_bytes()

    assert _run_report(git_project, "--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["totals"] == {
        "runs": 5, "wall_s": 215.0, "runs_with_intervals": 5, "tests": 9, "runs_with_test_counts": 3,
    }
    assert result["outcomes"] == {"pass": 3, "fail": 1, "expected_red": 1}
    assert {row["mode"]: row["wall_s"] for row in result["modes"]} == {
        "full": 100.0, "changed": 60.0, "tests": 90.0, "other": 45.0,
    }
    assert {(row["mode"], row["workers"]) for row in result["workers"]} == {
        ("full", "8"), ("changed", "8"), ("tests", "off"), ("other", "unknown"),
    }
    # 1.6.6: the one linked --tests attempt was launched at 12 s and its runner started at 40 s: 28 s in the queue
    # out of 118 s from launch to the end (observer case 03.12.2026). No receipt records lock.waited_s here.
    assert result["project_lock_wait"] == {
        "wait_s": 28.0, "runs_with_held_notice": 1, "runs_with_queue_notice": 1, "observed_holder_pids": [491],
        "stopped": [],
        "queue": [
            {"mode": "full", "runs": 1, "timed": 0, "from_receipt": 0, "queued_s": None, "span_s": None},
            {"mode": "changed", "runs": 1, "timed": 0, "from_receipt": 0, "queued_s": None, "span_s": None},
            {"mode": "tests", "runs": 1, "timed": 1, "from_receipt": 0, "queued_s": 28.0, "span_s": 118.0},
        ],
    }
    assert result["aieff_receipt_waits"] == 1
    assert result["project_receipts"]["duplicates"] == 1

    assert _run_report(git_project) == 0
    text = capsys.readouterr().out
    assert "wall 3.58 min" in text
    assert ("Minutes in the project machine-lock queue: --tests 0.5 min of 2.0 min (1/1 runs timed; "
            "launch to runner start).") in text
    assert "Stopped project runs (launched under aieff run, ended without a project receipt): none." in text
    assert "Holder PIDs: 491" in text
    assert "unrelated-path" not in text
    assert len(text.splitlines()) <= 30
    assert receipt_bytes == {path.name: path.read_bytes() for path in folder.iterdir()}
    assert db_bytes == store.db_path().read_bytes()


def test_summary_preserves_unknown_intervals_and_can_run_without_state(git_project, capsys):
    folder = git_project / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    _receipt(folder, git_project, 1, 180, 220, duration=5, verdict="incomplete",
             reasons=["tree changed during run", "pytest: no tests collected (pytest exit 5)", "private output"])

    assert _run_report(git_project, "--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["native_state_available"]
    assert not store.db_path().exists()
    assert result["totals"]["wall_s"] is None
    assert result["totals"]["runs_with_intervals"] == 0
    assert result["totals"]["runs"] == 1

    with closing(store.connect()) as con:
        _run(con, git_project, 204, None, outcome="incomplete", verdict="no_response")
        _run(con, git_project, 220, 240, elapsed=3000)
        _run(con, git_project, 238, 238, elapsed=0)
        _run(con, git_project, 240, 241, elapsed=1000)
    assert _run_report(git_project, "--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["totals"]["runs"] == 4
    assert result["totals"]["runs_with_intervals"] == 1
    assert result["totals"]["wall_s"] == 0
    assert result["outcomes"]["incomplete"] == 2
    assert result["outcome_reasons"] == {"tree_changed": 1, "no_tests_collected": 1, "no_response": 1}


def test_summary_rolling_and_explicit_windows_are_consistent(monkeypatch, git_project, capsys):
    monkeypatch.setattr(period_summary.time, "time", lambda: START + 240)
    args = ["report", "--summary", "--days", "1", "--project", str(git_project), "--json"]
    assert cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["from"] == _iso(240 - 86400)
    assert result["to"] == _iso(240)
    assert "default project receipt directory was not found" in result["project_receipts"]["diagnostics"]
    local = datetime.fromisoformat("2026-11-30").timestamp()
    assert period_summary.bounds(None, "2026-11-30", "2026-12-01")[0] == local


@pytest.mark.parametrize("args", [
    ["--summary", "--days", "0"],
    ["--summary", "--days", "nan"],
    ["--summary", "--from", "2026-11-30"],
    ["--summary", "--from", "2026-12-02", "--to", "2026-12-01"],
    ["--summary", "--from", "bad", "--to", "2026-12-01"],
    ["--summary", "--days", "1", "--from", "2026-11-30", "--to", "2026-12-01"],
    ["--summary", "--durations"],
    ["--from", "2026-11-30", "--to", "2026-12-01"],
])
def test_summary_rejects_invalid_windows_and_scope_combinations(args, capsys):
    assert cli.main(["report", *args]) == 2
    assert capsys.readouterr().err.startswith("error: ")

"""1.6.6, observer case 03.12.2026 (a multi-agent integration exercise): the time a run_checks call stood in the machine-lock queue
was invisible (run #1839 waited 25.7 min for 2.9 min of tests), and full runs that were started and then stopped
(#1874, #1886, #1906, #1914, #1921, #2031) stayed `running` in the database and showed nowhere. Now a finished
`aieff run` names its queue time, and `aieff report --summary` gives minutes in the queue per mode and the stopped
runs as separate lines. The receipt's own `lock.waited_s` (the project runner from 03.12.2026) wins over launch-to-start."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from contextlib import closing

import pytest
from conftest import ENTRY
from test_period_summary import START, TREE, _iso, _receipt, _run_report
from test_worktree_check_hooks import check_worktree  # noqa: F401 - fixture

from aiefficiency import project_receipts, store
from aiefficiency.paths import cwd_key, project_id, state_dir


def _record(**lock):
    data = {"schema": 1, "tree": TREE, "copy": "C:/w", "mode": "full", "verdict": "green", "partial": False,
            "started": _iso(1500), "finished": _iso(1670), "duration_s": 170, "workers": "8",
            "pytest": {"tests": 3, "passed": 3, "failed": 0, "errors": 0, "skipped": 0}}
    if lock:
        data["lock"] = lock
    match = project_receipts._RECEIPT.fullmatch(f"full_{TREE}_20261130T182010_000001.json")
    return project_receipts._normalized_record(data, match, "C:/repo")[0]


@pytest.mark.parametrize("lock, expected", [
    ({"door": "fast", "waited_s": 1542.4, "machine": "x.lock"}, (1542.4, "receipt", "fast")),
    ({"door": "main", "waited_s": 0}, (0.0, "receipt", "main")),
    ({"door": "side", "waited_s": 12}, (12.0, "receipt", None)),
    ({"waited_s": -1}, (None, None, None)),
    ({"waited_s": "12"}, (None, None, None)),
    ({"waited_s": True}, (None, None, None)),
    ({"machine": "x.lock"}, (None, None, None)),   # receipts before 03.12.2026
])
def test_the_receipt_lock_record_is_read_strictly(lock, expected):
    record = _record(**lock)
    assert (record["wait_s"], record["wait_source"], record["door"]) == expected


def test_wait_text_prefers_the_receipt_and_stays_quiet_under_30_seconds():
    launched = START + 0
    assert (project_receipts.wait_text(_record(door="main", waited_s=1542), launched - 999, START + 1700)
            == "queued 25.7 min of 29.0 min (lock.waited_s, main door)")
    plain = _record()
    assert plain["wait_source"] is None
    assert (project_receipts.wait_text(plain, launched, START + 1700)
            == "queued 25.0 min of 28.3 min (launch to runner start)")
    assert project_receipts.wait_text(plain, START + 1480, START + 1700) == ""
    assert project_receipts.wait_text(plain) == ""
    assert project_receipts.wait_text(_record(door="fast", waited_s=29.9)) == ""


RUNNER = '''import json, os, pathlib, sys
from datetime import UTC, datetime

root = pathlib.Path(next(a for a in sys.argv if a.startswith("--root=")).split("=", 1)[1])
tree = "a" * 40
folder = pathlib.Path(__file__).resolve().parent.parent / "Artifacts" / "receipts"
folder.mkdir(parents=True, exist_ok=True)
now = datetime.now(UTC).isoformat()
path = folder / f"full_{tree}_20261203T010623_000001.json"
data = {"schema": 1, "tree": tree, "copy": str(root), "mode": "full", "verdict": "green", "partial": False,
        "started": now, "finished": now, "duration_s": 0, "workers": "off",
        "options": {"ui": False, "slow_recovery": False},
        "pytest": {"tests": 3, "passed": 3, "failed": 0, "errors": 0, "skipped": 0}}
if os.environ.get("FAKE_WAITED_S"):
    data["lock"] = {"door": "main", "waited_s": float(os.environ["FAKE_WAITED_S"]), "machine": "x.lock"}
path.write_text(json.dumps(data), encoding="utf-8")
print(f"GREEN tree={tree[:7]} full: 3 passed, 0.1s; receipt={path}")
'''


@pytest.mark.parametrize("waited, shown", [("1500", "; queued 25.0 min of 25.0 min (lock.waited_s, main door)"),
                                           ("", "")])
def test_a_finished_run_names_its_queue_time(check_worktree, isolated_state, waited, shown):  # noqa: F811
    main, target, _ = check_worktree
    (main / "scripts" / "run_checks.py").write_text(RUNNER, encoding="utf-8")
    env = {**os.environ, "AIEFF_HOME": str(isolated_state.parent), "FAKE_WAITED_S": waited}
    cmd = [sys.executable, "-I", "-B", str(ENTRY), "run", "--force", "--",
           "python", "scripts/run_checks.py", "--full", f"--root={target}"]
    result = subprocess.run(cmd, cwd=main, env=env, capture_output=True, encoding="utf-8", timeout=60, check=False)
    run_id = re.search(r"check #(\d+)", result.stdout).group(1)
    shown_json = subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "result", run_id, "--json"], cwd=main,
                                env=env, capture_output=True, encoding="utf-8", timeout=60, check=False)
    note = json.loads(shown_json.stdout)["note"]
    assert note.startswith("project receipt of this run: GREEN full tree=aaaaaaa; "), note
    if shown:
        assert note.endswith(".json" + shown), note
    else:
        assert note.endswith(".json") and "queued" not in note, note


def _wrapped(con, worktree, begin, end, mode, *, outcome="pass", tail="", pid=None, log=None):
    command = subprocess.list2cmdline(["python", "scripts/run_checks.py", *mode])
    return con.execute(
        "INSERT INTO runs (root,project,kind,cwd,cmd_key,t_start,t_end,outcome,source,duration_ms,duration_source,"
        "out_tail,pid,out_file) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cwd_key(str(worktree)), project_id(str(worktree)), "git", str(worktree), command, START + begin,
         START + end if end is not None else None, outcome, "run",
         (end - begin) * 1000 if end is not None else None, "runner" if end is not None else None, tail, pid,
         str(log) if log else None),
    ).lastrowid


def _log(name, text):
    folder = state_dir() / "out" / "test"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


WAIT = ("waiting: full-run machine lock queued behind pid 57476 (alive), copy C:/w, since 2026-12-02T21:50:58+02:00; "
        "lock file C:/example/aiefficiency_machine_slot.lock\n")


def _dead_pid():
    probe = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True,
                           check=True)
    return int(probe.stdout)


def test_summary_gives_queue_minutes_and_stopped_runs_on_separate_lines(git_project, capsys):
    folder = git_project / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    full = _receipt(folder, git_project, 1, 100, 200)                       # launched at 10: 90 s before start
    tests = _receipt(folder, git_project, 2, 50, 60, mode="tests", workers="off")
    data = json.loads(tests.read_text(encoding="utf-8"))
    data["lock"] = {"door": "fast", "waited_s": 40.0}                        # the receipt's own wait wins
    tests.write_text(json.dumps(data), encoding="utf-8")
    dead = _dead_pid()
    with closing(store.connect()) as con:
        _wrapped(con, git_project, 10, 201, ["--full"], tail=WAIT + f"GREEN tree={TREE[:7]} full: 3 tests, 1m30s; receipt={full}")
        _wrapped(con, git_project, 5, 61, ["--tests", "tests/test_a.py"],
                 tail=f"GREEN tree={TREE[:7]} tests: 3 tests, 10.0s; receipt={tests}")
        queued = _wrapped(con, git_project, 20, None, ["--full", "--ui"], outcome="running", pid=dead,
                          log=_log("q.log", WAIT))
        started = _wrapped(con, git_project, 30, None, ["--full"], outcome="running", pid=dead,
                           log=_log("s.log", WAIT + "warning: watchdog: 4.12 of 16 logical CPUs free before the run\n"))
        cancelled = _wrapped(con, git_project, 40, 70, ["--tests", "tests/test_b.py"], outcome="interrupted")
        _wrapped(con, git_project, 50, None, ["--full"], outcome="running", pid=os.getpid())  # live runner: not stopped
        _wrapped(con, git_project, 60, 90, ["--full"], outcome="fail")                        # ended with a result
    db_bytes = store.db_path().read_bytes()

    assert _run_report(git_project, "--json") == 0
    waits = json.loads(capsys.readouterr().out)["project_lock_wait"]
    by_mode = {item["mode"]: item for item in waits["queue"]}
    assert by_mode["full"] == {"mode": "full", "runs": 1, "timed": 1, "from_receipt": 0, "queued_s": 90.0, "span_s": 190.0}
    assert by_mode["tests"] == {"mode": "tests", "runs": 1, "timed": 1, "from_receipt": 1, "queued_s": 40.0, "span_s": 50.0}
    assert waits["wait_s"] == 130.0
    assert waits["stopped"] == [
        {"id": queued, "mode": "full", "outcome": "running", "state_at_stop": "queued"},
        {"id": started, "mode": "full", "outcome": "running", "state_at_stop": "started"},
        {"id": cancelled, "mode": "tests", "outcome": "interrupted", "state_at_stop": "unknown"},
    ]

    assert _run_report(git_project) == 0
    text = capsys.readouterr().out
    assert ("Minutes in the project machine-lock queue: full 1.5 min of 3.2 min (1/1 runs timed; launch to runner "
            "start); --tests 0.7 min of 0.8 min (1/1 runs timed; 1 from lock.waited_s).") in text
    assert (f"Stopped project runs (launched under aieff run, ended without a project receipt): full 2 (1 still in the "
            f"lock queue; #{queued}, #{started}); --tests 1 (0 still in the lock queue; #{cancelled}).") in text
    assert db_bytes == store.db_path().read_bytes()  # read-only: nothing is marked lost


def test_a_log_outside_the_state_folder_is_not_read(tmp_path):
    from aiefficiency import period_summary

    outside = tmp_path / "elsewhere.log"
    outside.write_text(WAIT, encoding="utf-8")
    assert period_summary._state_at_stop({"out_file": str(outside)}) == "unknown"
    assert period_summary._state_at_stop({"out_file": str(_log("empty.log", ""))}) == "unknown"
    assert period_summary._state_at_stop({"out_file": None}) == "unknown"

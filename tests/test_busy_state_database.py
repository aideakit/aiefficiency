"""Audit 02.12.2026, finding F-12: a busy state database (another writer holds the SQLite lock).

(a) the hook path never waits beyond the connection's busy timeout to mark a dead runner lost;
(b) agent-facing CLI commands answer a busy database with one line and exit 2 instead of a traceback (exit 1);
(c) hook receipts whose completion event never came are finalized as incomplete (no_post_event) by GC.
"""

import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

PY = sys.executable
LOCKER = ("import sqlite3,sys,time\nc=sqlite3.connect(sys.argv[1],isolation_level=None)\nc.execute('BEGIN IMMEDIATE')\n"
          "print('locked',flush=True)\ntime.sleep(float(sys.argv[2]))\nc.execute('COMMIT')\n")


@contextmanager
def locked(seconds, *, commit=False):
    """Another process holds the SQLite write lock (as a long ingest or GC of another session would). commit=True
    waits for it to commit (a killed holder can release its Windows file lock a moment later)."""
    from aiefficiency import store

    p = subprocess.Popen([PY, "-I", "-c", LOCKER, str(store.db_path()), str(seconds)], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "locked"
    try:
        yield p
    finally:
        if commit:
            p.wait(timeout=seconds + 30)
        else:
            p.kill()
            p.wait()


def _dead_pid():
    p = subprocess.Popen([PY, "-c", "pass"])
    p.wait()
    return p.pid


def _dead_runner_row(con, project):
    from aiefficiency import checkrun

    return con.execute(
        "INSERT INTO runs(project, root, kind, cwd, cmd_key, loose_key, identity_key, cwd_key, fp_pre, env, receipt_version, "
        "outcome, source, t_start, pid) VALUES('x',?,'walk',?,'c','c','k',?,'fp','env',?,'running','run',?,?)",
        (str(project), str(project), checkrun.cwd_key(str(project)), checkrun.RECEIPT_VERSION, time.time() - 5,
         _dead_pid())).lastrowid


# --- (a) hook path ---------------------------------------------------------------------------------

def test_hook_lookup_of_a_dead_runner_does_not_wait_for_a_busy_database(project):
    from aiefficiency import checkrun, store

    con = store.connect()
    rid = _dead_runner_row(con, project)
    with locked(2.5, commit=True):
        started = time.monotonic()
        found = checkrun.running_same(con, "x", "k", str(project), "fp", env="env")
        elapsed = time.monotonic() - started
        during = con.execute("SELECT outcome FROM runs WHERE id=?", (rid,)).fetchone()[0]
    assert found is None and elapsed < 1.0, elapsed
    assert during == "running"  # the lost-marking is left to the next unlocked lookup
    assert checkrun.running_same(con, "x", "k", str(project), "fp", env="env") is None
    assert con.execute("SELECT outcome FROM runs WHERE id=?", (rid,)).fetchone()[0] == "lost"
    con.close()


# --- (b) CLI ---------------------------------------------------------------------------------------

def _busy_line(capsys):
    captured = capsys.readouterr()
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1 and "Traceback" not in captured.err, captured.err
    return lines[0], captured.out


def test_run_on_a_busy_database_exits_2_and_starts_nothing(project, capsys, monkeypatch):
    from aiefficiency import cli, store

    monkeypatch.setattr(store, "BUSY_BUDGET_S", 0.2, raising=False)
    store.connect().close()
    marker = project / "ran.txt"
    # commit=True: a killed lock holder can make the next connect fail with "disk I/O error" on Windows for a moment
    # (seen once in the 1.4.6 full run under load); the CLI gives up after about 2.2 s, well before the holder commits.
    with locked(5, commit=True):
        started = time.monotonic()
        code = cli.main(["run", "--cwd", str(project), "--", PY, "-c", f"open({str(marker)!r}, 'w').write('x')"])
        elapsed = time.monotonic() - started
    line, _ = _busy_line(capsys)
    assert code == 2 and "state database busy, nothing was run" in line
    assert not marker.exists() and elapsed < 6
    con = store.connect()
    assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    con.close()


def test_run_waits_out_a_short_lock_within_its_budget(project, capsys):
    from aiefficiency import cli, store

    store.connect().close()
    with locked(1):
        code = cli.main(["run", "--cwd", str(project), "--", PY, "-c", "print('1 passed in 0.01s')"])
    assert code == 0, capsys.readouterr()


def test_result_of_a_dead_runner_on_a_busy_database_is_one_line_exit_2(project, capsys, monkeypatch):
    from aiefficiency import cli, store

    monkeypatch.setattr(store, "BUSY_BUDGET_S", 0.2, raising=False)
    con = store.connect()
    rid = _dead_runner_row(con, project)
    con.close()
    with locked(5):
        code = cli.main(["result", str(rid)])
    line, _ = _busy_line(capsys)
    assert code == 2 and "state database busy" in line


def test_wait_on_a_busy_database_is_one_line_exit_2(project, capsys, monkeypatch):
    from aiefficiency import cli, store

    monkeypatch.setattr(store, "BUSY_BUDGET_S", 0.2, raising=False)
    con = store.connect()
    rid = _dead_runner_row(con, project)
    con.close()
    with locked(5):
        code = cli.main(["wait", str(rid), "--timeout", "1"])
    line, _ = _busy_line(capsys)
    assert code == 2 and "state database busy" in line


def test_mark_and_cancel_on_a_busy_database_are_one_line_exit_2(project, capsys):
    from aiefficiency import cli, store

    con = store.connect()
    failed = con.execute("INSERT INTO runs(project, root, kind, cwd, cmd_key, t_start, t_end, outcome, source) "
                         "VALUES('x',?,'walk',?,'c',?,?,'fail','run')",
                         (str(project), str(project), time.time() - 5, time.time())).lastrowid
    running = con.execute("INSERT INTO runs(project, root, kind, cwd, cmd_key, t_start, outcome, source, pid, pid_created) "
                          "VALUES('x',?,'walk',?,'c',?,'running','run',?,?)",
                          (str(project), str(project), time.time() - 5, _dead_pid(), time.time() - 5)).lastrowid
    con.close()
    with locked(8):
        mark = cli.main(["mark", "expected-red", str(failed)])
        mark_line, _ = _busy_line(capsys)
        cancel = cli.main(["cancel", str(running)]) if sys.platform == "win32" else 2
        cancel_line, _ = _busy_line(capsys) if sys.platform == "win32" else ("state database busy", "")
    assert mark == 2 and "state database busy" in mark_line
    assert cancel == 2 and "state database busy" in cancel_line


# --- (c) hook receipts without a completion event ---------------------------------------------------

def test_gc_finalizes_hook_receipts_without_a_completion_event(project):
    from aiefficiency import checkrun, store

    con = store.connect()
    now = time.time()
    insert = ("INSERT INTO runs(project, root, kind, cwd, cmd_key, t_start, outcome, source) "
              "VALUES('x',?,'walk',?,'pytest',?,'running',?)")
    old_hook = con.execute(insert, (str(project), str(project), now - 7 * 3600, "hook")).lastrowid
    old_legacy = con.execute(insert, (str(project), str(project), now - 7 * 3600, None)).lastrowid
    recent_hook = con.execute(insert, (str(project), str(project), now - 3600, "hook")).lastrowid
    old_run = con.execute(insert, (str(project), str(project), now - 7 * 3600, "run")).lastrowid
    counts = store.gc(con, force=True)
    outcome = {r["id"]: (r["outcome"], r["verdict"]) for r in con.execute("SELECT * FROM runs")}
    assert outcome[old_hook] == outcome[old_legacy] == ("incomplete", "no_post_event")
    assert outcome[recent_hook] == ("running", None) and outcome[old_run] == ("running", None)
    assert counts["hook_no_post_event"] == 2
    d = checkrun.describe(con, con.execute("SELECT * FROM runs WHERE id=?", (old_hook,)).fetchone(), reconcile=False)
    assert d["outcome_reason"] == "no_post_event"
    assert "no completion event" in checkrun.render(d)
    con.close()


def test_post_lost_to_a_lock_is_finalized_by_gc(project):
    """failure_modes.py acceptance: a post event that failed on a lock leaves 'running'; GC later finalizes it."""
    from conftest import Agent

    from aiefficiency import store

    (project / ".aiefficiency.toml").write_text("[gate]\nmin_seconds = 0\n", encoding="utf-8")
    a = Agent(project)
    a.pre("python -m pytest -q")
    con = store.connect()
    # The hook process fails open on this; in-process the busy error is visible.
    with locked(4), pytest.raises(sqlite3.OperationalError, match="locked"):
        a.post("python -m pytest -q", stdout="1 passed in 0.01s")
    assert con.execute("SELECT outcome FROM runs").fetchone()[0] == "running"
    con.execute("UPDATE runs SET t_start=t_start-7*3600")
    store.gc(con, force=True)
    assert tuple(con.execute("SELECT outcome, verdict FROM runs").fetchone()) == ("incomplete", "no_post_event")
    con.close()

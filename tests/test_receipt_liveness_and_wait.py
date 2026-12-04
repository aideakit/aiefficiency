"""Defects found by the audit of 27.11.2026.

Each test failed on the code before its fix."""

import os
import sys
import time

from test_checkrun import PY, aieff, rows

WIN = sys.platform == "win32"


def _running_receipt(con, source="run", pid=None, created=None, cwd="."):
    cur = con.execute(
        "INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, agent, "
        "fp_pre, fp_desc, t_start, outcome, source, pid, pid_created) "
        "VALUES(?,?,?,?,?,?,?,0,'claude','s','',?,?,?,'running',?,?,?)",
        ("p", cwd, "walk", cwd, "pytest -q", "pytest -q", "pytest -q", "w:x", "d", time.time(), source, pid, created))
    return cur.lastrowid


# A0. "Access denied" is not "dead": in a Codex agent sandbox OpenProcess on a runner started outside it fails
# with ERROR_ACCESS_DENIED, and the live runner's receipt was marked 'lost' (its real result then discarded).
def test_a0_access_denied_is_not_dead(monkeypatch):
    from aiefficiency import procwin

    if not WIN:
        return
    monkeypatch.setattr(procwin, "_open_err", lambda pid, access: (None, procwin.ERROR_ACCESS_DENIED))
    monkeypatch.setattr(procwin, "_process_table", lambda: {4321: (1, "pythonw.exe")})
    assert procwin.alive(4321, 123.0) is None, "listed but not openable: unknown, never dead"
    assert procwin.alive(9999, 123.0) is False, "not in the process list: gone"
    monkeypatch.setattr(procwin, "_process_table", dict)
    assert procwin.alive(4321, 123.0) is None


def test_a0_reader_without_access_keeps_a_live_receipt_running(monkeypatch):
    from aiefficiency import checkrun, procwin, store

    con = store.connect()
    rid = _running_receipt(con, pid=os.getpid(), created=procwin.own_created())
    monkeypatch.setattr(procwin, "alive", lambda pid, created=None: None)
    row = checkrun.mark_lost_if_dead(con, con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
    con.close()
    assert row["outcome"] == "running"


# A1. A cancel that could not stop the runner must not close the receipt (Codex sandbox: PROCESS_TERMINATE denied).
def test_a1_cancel_that_cannot_stop_the_runner_keeps_the_receipt_open(monkeypatch):
    from aiefficiency import checkrun, procwin, store

    con = store.connect()
    rid = _running_receipt(con, pid=os.getpid(), created=procwin.own_created())
    monkeypatch.setattr(procwin, "terminate", lambda pid, created: False)
    res = checkrun.cancel(con, rid, "codex test")
    row = con.execute("SELECT outcome, note FROM runs WHERE id=?", (rid,)).fetchone()
    con.close()
    assert res["cancelled"] is False
    assert row["outcome"] == "running", "the runner still works: its result must still be recorded"


# A2. Waiting on a runner whose handle cannot be opened for SYNCHRONIZE (Codex sandbox) must not spin.
def test_a2_wait_exit_without_synchronize_access_waits_by_liveness(monkeypatch):
    from aiefficiency import procwin

    if not WIN:
        return
    calls = {"alive": 0}

    def fake_alive(pid, created=None):
        calls["alive"] += 1
        return calls["alive"] < 3  # alive twice, then gone

    monkeypatch.setattr(procwin, "_open_err", lambda pid, access: (None, procwin.ERROR_ACCESS_DENIED))
    monkeypatch.setattr(procwin, "alive", fake_alive)
    t0 = time.monotonic()
    assert procwin.wait_exit(1234, None, 10) is True
    assert calls["alive"] >= 3, "returned before the process was seen gone"
    assert time.monotonic() - t0 < 5


def test_a2_wait_exit_on_a_missing_process_returns_at_once(monkeypatch):
    from aiefficiency import procwin

    if not WIN:
        return
    monkeypatch.setattr(procwin, "_open_err", lambda pid, access: (None, 87))  # ERROR_INVALID_PARAMETER: no such pid
    t0 = time.monotonic()
    assert procwin.wait_exit(1234, None, 10) is True
    assert time.monotonic() - t0 < 1


# A3. "EXIT=0" printed after a pipe is the pipe's code: a failure line in the output must still win.
def test_a3_failure_line_beats_exit_zero_of_a_pipe():
    from aiefficiency import verdict

    out = "src/a.py:1:1: F401 `os` imported but unused\nFound 1 error.\nEXIT=0"
    assert verdict.judge("ruff check . | tail -5; echo EXIT=$?", out, 0)[0] == "fail"
    out = "src/x.ts(3,7): error TS2322: Type 'string' is not assignable to type 'number'.\nEXIT=0"
    assert verdict.judge("npx tsc --noEmit | tail -20; echo EXIT=$?", out, 0)[0] == "fail"
    # The trailing echo can succeed even when the verifier failed. Its printed marker is not a runner exit.
    assert verdict.judge("ruff check . | tail -5; echo EXIT=$?", "All checks passed!\nEXIT=0", 0)[0] == "unknown"
    assert verdict.judge("ruff check .", "All checks passed!", 0)[0] == "pass"


# A4. A FAILED receipt never ends `aieff run` with exit code 0 (a compound --shell line exits with its last part).
def test_a4_failed_receipt_is_a_nonzero_exit(project):
    line = "echo Found 2 errors. & echo done" if WIN else "echo 'Found 2 errors.'; echo done"
    res = aieff("run", "--shell", "--", line, cwd=project)
    assert "FAILED" in res.stdout, res.stdout + res.stderr
    assert res.returncode != 0


# A5. Python 3.11 (pyproject: requires-python >= 3.11) has no DirEntry.is_junction (added in 3.12).
def test_a5_walk_works_without_is_junction():
    from aiefficiency import fingerprint

    class Entry311:  # what os.scandir gives on Python 3.11: no is_junction()
        def is_symlink(self):
            return False

    assert fingerprint._is_junction(Entry311()) is False


# A6. `aieff wait` without an id waits for `aieff run` checks only: a hook-recorded start may never get its end.
def test_a6_wait_without_id_skips_hook_rows(project):
    from aiefficiency import fingerprint, store
    from aiefficiency.paths import project_id

    root, _ = fingerprint.resolve_root(str(project))
    con = store.connect()
    con.execute(
        "INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, agent, "
        "fp_pre, fp_desc, t_start, outcome, source) VALUES(?,?,?,?,?,?,?,0,'claude','s','',?,?,?,'running','hook')",
        (project_id(root), root, "walk", str(project), "pytest -q", "pytest -q", "pytest -q", "w:x", "d", time.time()))
    con.close()
    t0 = time.monotonic()
    res = aieff("wait", "--timeout", "8", cwd=project)
    assert "nothing running" in res.stdout, res.stdout
    assert time.monotonic() - t0 < 6


# A7. Without git, `aieff plan` stops listing (and walking) after 2000 changed files, across all folders.
def test_a7_plan_walk_bound_holds_across_folders(tmp_path):
    from aiefficiency import plan, store

    root = tmp_path / "big"
    (root / "a").mkdir(parents=True)
    con = store.connect()
    _running_receipt(con, cwd=str(root))
    con.execute("UPDATE runs SET outcome='pass', project='big', t_start=? ", (time.time() - 100,))
    for i in range(2001):
        (root / "a" / f"f{i}.txt").write_text("x", encoding="utf-8")
    for d in range(40):
        (root / f"d{d:02}").mkdir()
        (root / f"d{d:02}" / "f.txt").write_text("x", encoding="utf-8")
    files, _ = plan.changed_files(str(root), "walk", None, con, "big")
    con.close()
    assert len(files) <= 2001


# A8. The repeat-output advice does not claim "no edits in between": the installed hooks do not see Edit/apply_patch.
def test_a8_repeat_output_text_makes_no_claim_about_edits():
    from aiefficiency import messages

    assert "edit" not in messages.repeat_output("This shell command", 3, 10).lower()


def test_a4_pass_keeps_exit_zero(project):
    res = aieff("run", "--", PY, "-c", "print('Ran 1 test in 0.0s'); print(); print('OK')", cwd=project)
    assert res.returncode == 0 and rows()[0]["outcome"] == "pass"

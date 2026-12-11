"""The slot record of every heavy `aieff run` (1.8.9): table `slot_runs`, one row per run that decided about the
machine slot, zero waits included; the shared lock and ticket formats stay as they were."""

import threading
import time

import pytest
from test_machine_slot import (
    HOLDER,
    LONG_HOLDER,
    PASS_CMD,
    PY,
    SRC,
    XDIST_PASS_CMD,
    aieff,
    receipt,
    start_holder,
)

from aiefficiency import machine_slot


def slot_rows():
    from aiefficiency import store

    con = store.connect()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM slot_runs ORDER BY run_id")]
    finally:
        con.close()


def test_a_heavy_run_that_got_the_slot_at_once_leaves_a_zero_wait_record(project):
    before = time.time()
    res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    (row,) = slot_rows()
    assert (row["run_id"], row["project"], row["mode"], row["lane"], row["outcome"]) == (
        1, receipt(1)["project"], "heavy", "main", "ran")
    assert row["waited_s"] < 1 and row["promoted"] == 0 and row["bypass"] is None and row["behind"] is None
    assert before - 1 <= row["t"] <= row["t_start"] <= row["t_end"] <= time.time() + 1
    assert row["root"] and row["expected_s"] is None


def test_a_waited_run_records_the_wait_the_holder_and_its_arrival(project):
    holder = start_holder(HOLDER, SRC, "2.5")
    try:
        res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
    finally:
        holder.wait(timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    (row,) = slot_rows()
    assert row["outcome"] == "ran" and row["lane"] == "main" and row["promoted"] == 0
    assert row["waited_s"] >= 1.0 and "test holder" in row["behind"]
    assert row["t_start"] - row["t"] >= 1.0 and abs((row["t_start"] - row["t"]) - row["waited_s"]) < 1.0
    assert row["t_end"] >= row["t_start"]


def test_a_long_wait_records_the_promotion_by_max_wait_min(project):
    (project / ".aiefficiency.toml").write_text("[slot]\nmax_wait_min = 0.01\n", encoding="utf-8")
    holder = start_holder(HOLDER, SRC, "3.5")
    try:
        res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
    finally:
        holder.wait(timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    (row,) = slot_rows()
    assert row["promoted"] == 1 and "promoted after waiting" in row["reason"] and row["waited_s"] >= 2


def test_a_short_check_on_the_side_lane_is_recorded_as_side(project):
    holder = start_holder(LONG_HOLDER, SRC, "300")
    try:
        res = aieff("run", "--expect", "1", "--", *XDIST_PASS_CMD, cwd=project)  # --heavy would never go on the side
    finally:
        holder.kill()
        holder.wait(timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    (row,) = slot_rows()
    assert (row["lane"], row["outcome"], row["expected_s"]) == ("side", "ran", 60.0)
    assert "side lane beside long test holder" in row["reason"] and row["waited_s"] < 1


def test_a_declared_full_check_that_is_light_by_history_is_recorded_as_a_bypass(project):
    from aiefficiency.checkrun import display_command

    (project / "ok.py").write_text("print('Ran 3 tests in 0.1s'); print(); print('OK')\n", encoding="utf-8")
    command = display_command([PY, "ok.py"]).replace("\\", "\\\\").replace('"', '\\"')
    (project / ".aiefficiency.toml").write_text(f'[checks]\nfull = "{command}"\n', encoding="utf-8")
    for _ in range(3):  # [slot] min_runs earlier green runs; each is a full check in the slot
        assert aieff("run", "--force", "--", PY, "ok.py", cwd=project).returncode == 0
    assert [(r["outcome"], r["mode"]) for r in slot_rows()] == [("ran", "full")] * 3
    holder = start_holder(HOLDER, SRC, "30")  # a held slot would make a full check wait; this one must not
    try:
        started = time.monotonic()
        res = aieff("run", "--force", "--", PY, "ok.py", cwd=project)
        assert time.monotonic() - started < 20 and res.returncode == 0, res.stdout + res.stderr
    finally:
        holder.kill()
        holder.wait(timeout=30)
    row = slot_rows()[-1]
    assert (row["run_id"], row["outcome"], row["bypass"], row["lane"], row["mode"]) == (
        4, "bypass", "light_history", "none", "full")
    assert "light_full_s" in row["reason"] and row["waited_s"] < 1 and row["t_start"] <= row["t_end"]


def test_a_plain_light_check_leaves_no_slot_record(project):
    assert aieff("run", "--", *PASS_CMD, cwd=project).returncode == 0
    assert slot_rows() == []


def test_a_check_nested_in_the_holders_process_tree_is_recorded_as_a_bypass(project):
    held = machine_slot.acquire(machine_slot.holder_info("full", ".", "external holder"), poll_s=0.1)
    try:
        assert aieff("run", "--heavy", "--", *PASS_CMD, cwd=project).returncode == 0
        assert aieff("run", "--force", "--", *PASS_CMD, cwd=project).returncode == 0  # light: not recorded
    finally:
        held.close()
    (row,) = slot_rows()
    assert (row["outcome"], row["bypass"], row["lane"], row["mode"]) == ("bypass", "nested_tree", "none", "heavy")
    assert "process tree" in row["reason"]


def test_an_unusable_lock_file_is_recorded_as_unavailable(project, tmp_path):
    blocked = tmp_path / "lock-is-a-folder"
    blocked.mkdir()
    res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project, env={"AIEFF_MACHINE_LOCK": str(blocked)})
    assert res.returncode == 0, res.stdout + res.stderr
    (row,) = slot_rows()
    assert (row["outcome"], row["bypass"], row["lane"], row["mode"]) == ("bypass", "unavailable", "none", "heavy")
    assert "machine slot unavailable" in row["reason"]


def test_a_wait_that_reaches_the_time_limit_is_recorded_as_timeout(project):
    holder = start_holder(HOLDER, SRC, "300")
    try:
        res = aieff("run", "--heavy", "--timeout", "1", "--", *PASS_CMD, cwd=project)
    finally:
        holder.kill()
        holder.wait(timeout=30)
    assert receipt(1)["verdict"] == "timeout", res.stdout + res.stderr
    (row,) = slot_rows()
    assert (row["outcome"], row["lane"], row["t_start"]) == ("timeout", "none", None)
    assert row["waited_s"] >= 1 and row["t_end"] >= row["t"] and "test holder" in row["behind"]


def test_an_interrupted_wait_is_recorded_and_a_failed_record_never_fails_the_check(project, monkeypatch):
    from aiefficiency import checkrun, config, store

    def interrupted(info, *, trace=None, **_):
        trace.update(queued_at=time.time() - 5, behind="someone else", promoted=True)
        raise KeyboardInterrupt

    monkeypatch.setattr(machine_slot, "acquire", interrupted)
    decision = {}
    spec = checkrun.RunSpec(list(PASS_CMD), str(project), heavy=True)
    with pytest.raises(checkrun._SlotStop) as stop:
        checkrun._take_machine_slot(7, spec, config.load(str(project)), (None, 0), decision)
    assert stop.value.how == "interrupted"
    con = store.connect()
    try:
        checkrun.record_slot_run(con, {"id": 7, "project": "demo", "root": str(project)}, decision)
        row = dict(con.execute("SELECT * FROM slot_runs WHERE run_id=7").fetchone())
    finally:
        con.close()
    assert (row["outcome"], row["lane"], row["promoted"], row["behind"]) == ("interrupted", "none", 1, "someone else")
    assert row["waited_s"] >= 5 and row["t_start"] is None and row["t_end"] >= row["t"]
    closed = store.connect()
    closed.close()
    checkrun.record_slot_run(closed, {"id": 8, "project": "demo", "root": "x"}, decision)  # swallowed, no row


def test_the_trace_is_only_in_memory_the_lock_and_ticket_files_keep_their_fields(project):
    first = {}
    held = machine_slot.acquire(machine_slot.holder_info("full", ".", "format holder", 600), poll_s=0.05, trace=first)
    waiter_trace = {}

    def wait():
        with pytest.raises(machine_slot.SlotTimeout):
            machine_slot.acquire(machine_slot.holder_info("heavy", ".", "w"), poll_s=0.05, timeout_s=1.5,
                                 trace=waiter_trace)

    waiter = threading.Thread(target=wait, daemon=True)
    try:
        keys = {"pid", "started", "copy", "mode", "since", "by", "aieff_mode", "since_ts", "expected_s"}
        assert set(machine_slot._read(machine_slot.lock_path())) == keys  # the lock record, as before 1.8.9
        assert set(first) == {"queued_at", "started_at"}
        waiter.start()
        deadline = time.monotonic() + 10
        while not machine_slot.waiters() and time.monotonic() < deadline:
            time.sleep(0.05)
        ticket = machine_slot.waiters()[0][2]
        assert set(ticket) == (keys - {"expected_s"}) | {"queued"}  # a ticket: the record plus "queued"
        waiter.join(timeout=30)
        assert waiter_trace["behind"].startswith("format holder") and "started_at" not in waiter_trace
    finally:
        held.close()


# A holder that writes the external runner FileLock record (no "by", no "aieff_mode", no "since_ts").
EXTERNAL_FORMAT_HOLDER = (
    "import os, sys, time; sys.path.insert(0, sys.argv[1]); from aiefficiency import machine_slot as m, procwin; "
    "lock = m._FileLock(m.lock_path()); "
    "assert lock.try_acquire({'pid': os.getpid(), 'started': procwin.own_created_ticks(), 'copy': 'demo-project', "
    "'mode': 'full', 'since': time.strftime('%Y-%m-%dT%H:%M:%S%z')}); print('held', flush=True); "
    "time.sleep(float(sys.argv[2])); lock.release()"
)


def test_an_external_format_lock_record_is_read_and_waited_for(project):
    holder = start_holder(EXTERNAL_FORMAT_HOLDER, SRC, "2.5")
    try:
        res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
    finally:
        holder.wait(timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    (row,) = slot_rows()
    assert row["outcome"] == "ran" and row["waited_s"] >= 1 and "external runner (full)" in row["behind"]


def test_the_v9_database_gets_slot_runs_and_keeps_its_rows(tmp_path):
    import sqlite3

    from aiefficiency import store

    path = tmp_path / "old.sqlite3"
    con = store.connect(path)
    con.execute("INSERT INTO runs(id, project, outcome) VALUES(5, 'old', 'pass')")
    con.execute("DROP TABLE slot_runs")
    con.execute("PRAGMA user_version=9")
    con.close()
    con = store.connect(path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION == 11
        assert tuple(con.execute("SELECT project, outcome FROM runs WHERE id=5").fetchone()) == ("old", "pass")
        assert con.execute("SELECT COUNT(*) FROM slot_runs").fetchone()[0] == 0
    finally:
        con.close()
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 11


def test_a_run_checks_full_under_its_own_lock_is_recorded_as_a_runner_lock_bypass(project):
    """1.10.0: a run_checks wrapper that owns the slot (AIEFF_RUN_CHECKS_OWNS_SLOT=1) takes its own lock, so the slot
    leaves it alone, yet its full mode is a heavy run of the machine: the slot history records it. Its other modes stay
    unrecorded, like any light check."""
    owns = {"AIEFF_RUN_CHECKS_OWNS_SLOT": "1"}
    (project / "scripts").mkdir()
    (project / "scripts" / "run_checks.py").write_text("print('Ran 3 tests in 0.1s'); print(); print('OK')\n",
                                                        encoding="utf-8")
    assert aieff("run", "--", PY, "scripts/run_checks.py", "--tests", "x.py", cwd=project, env=owns).returncode == 0
    assert slot_rows() == []
    res = aieff("run", "--", PY, "scripts/run_checks.py", "--full", cwd=project, env=owns)
    assert res.returncode == 0, res.stdout + res.stderr
    (row,) = slot_rows()
    assert (row["run_id"], row["outcome"], row["bypass"], row["lane"], row["mode"]) == (
        2, "bypass", "runner_lock", "none", "full")
    assert "run_checks takes the machine lock itself" in row["reason"] and row["t_start"] <= row["t_end"]

"""Heavy checks share the machine slot with compatible runners. Light checks run independently."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from conftest import ENTRY

from aiefficiency import machine_slot

PY = sys.executable
# A uv venv python.exe is a redirector that starts the base interpreter as a child: holders run on the base one, so
# their pid is the holder's and kill() ends the holder.
BASE_PY = getattr(sys, "_base_executable", PY)
PASS_CMD = [PY, "-c", "print('Ran 3 tests in 0.1s'); print(); print('OK')"]

# A process that takes the slot with AIEFFICIENCY's own code and keeps it until killed (or for `hold` seconds).
HOLDER = (
    "import sys, time; sys.path.insert(0, sys.argv[1]); from aiefficiency import machine_slot as m; "
    "h = m.acquire(m.holder_info('full', '.', 'test holder')); print('held', flush=True); "
    "time.sleep(float(sys.argv[2])); h.close()"
)
EXTERNAL_HOLDER = """
import json
import os
import sys
import time

with open(os.environ["AIEFF_MACHINE_LOCK"], "w+b") as lock:
    if os.name == "nt":
        import msvcrt
        lock.seek(1 << 30)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        lock.seek(0)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    lock.write(json.dumps({"pid": os.getpid(), "mode": "full", "since": time.time()}).encode())
    lock.flush()
    print("held", flush=True)
    time.sleep(float(sys.argv[1]))
    lock.truncate(0)
"""
SRC = str(Path(machine_slot.__file__).resolve().parents[1])


def aieff(*args, cwd, env=None, timeout=120):
    full = {**os.environ, "AIEFF_MACHINE_SLOT_POLL": "0.2", **(env or {})}
    full.pop("CLAUDE_CODE_SESSION_ID", None)
    full.pop("CLAUDECODE", None)
    return subprocess.run([PY, "-I", "-B", str(ENTRY), *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=full, timeout=timeout, check=False)


def start_holder(code, *args):
    proc = subprocess.Popen([BASE_PY, "-c", code, *args], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    return proc


def receipt(run_id):
    from aiefficiency import store

    con = store.connect()
    try:
        return dict(con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    finally:
        con.close()


def test_which_checks_are_heavy(tmp_path, monkeypatch):
    from aiefficiency import config

    cfg = config.load(str(tmp_path))
    mode = lambda display, heavy=False: machine_slot.mode_for(display, display.split(), str(tmp_path), cfg,
                                                             heavy=heavy)[0]
    assert mode("uv run pytest -q -n 8") == "heavy"
    assert mode("pytest -n auto tests") == "heavy"
    assert mode("python -m pytest --numprocesses=4") == "heavy"
    assert mode("pytest -n 1 tests/test_x.py") is None
    assert mode("pytest -n0") is None
    assert mode("pytest tests/test_x.py") is None
    assert mode("python bench.py", heavy=True) == "heavy"
    # Review of 1.7.4: -n of another command of a pipeline or list, or inside a quoted value, is not pytest's.
    assert mode("uv run pytest tests/test_a.py -q 2>&1 | tail -n 30") is None
    assert mode("uv run pytest -q | head -n 50") is None
    assert mode("git log -n 5; uv run pytest -q") is None
    assert mode('pytest -q -k "-n 3"') is None
    assert mode("uv run pytest -q -n 4 2>&1 | tail -n 30") == "heavy"
    (tmp_path / ".aiefficiency.toml").write_text('[checks]\nfull = "python -m unittest"\n', encoding="utf-8")
    assert machine_slot.mode_for("python -m unittest", ["python", "-m", "unittest"], str(tmp_path),
                                 config.load(str(tmp_path)), heavy=False)[0] == "full"
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "run_checks.py").write_text("", encoding="utf-8")
    assert mode("python scripts/run_checks.py --full") == "full"
    monkeypatch.setenv("AIEFF_RUN_CHECKS_OWNS_SLOT", "1")
    assert mode("python scripts/run_checks.py --full") is None


def test_heavy_check_waits_for_the_holder_and_counts_the_wait_apart(project):
    holder = start_holder(HOLDER, SRC, "2.5")
    try:
        started = time.monotonic()
        res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
        took = time.monotonic() - started
    finally:
        holder.wait(timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "waits for the machine slot: held by test holder" in res.stdout
    r = receipt(1)
    assert r["outcome"] == "pass"
    assert "machine slot: waited" in r["note"] and "test holder" in r["note"]
    assert took >= 1.5 and r["duration_ms"] < 1500  # the wait is not counted as the check's own duration
    assert machine_slot.holder() is None  # released after the check


def test_an_edit_during_the_wait_is_the_receipts_start_state(project):
    holder = start_holder(HOLDER, SRC, "3")
    try:
        edit = threading.Timer(1.0, lambda: (project / "mod.py").write_text("x = 2\n", encoding="utf-8"))
        edit.start()
        res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
    finally:
        holder.wait(timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    r = receipt(1)
    assert r["outcome"] == "pass" and r["fp_post"] == r["fp_pre"], r
    assert "project state taken after the wait" in r["note"] and "Git-ignored" not in r["note"]
    assert "does not describe a single state" not in res.stdout


def test_the_checks_time_limit_also_bounds_the_wait(project):
    holder = start_holder(HOLDER, SRC, "300")
    try:
        res = aieff("run", "--heavy", "--timeout", "1", "--", *PASS_CMD, cwd=project)
    finally:
        holder.kill()
        holder.wait(timeout=30)
    r = receipt(1)
    assert (r["outcome"], r["verdict"]) == ("interrupted", "timeout"), res.stdout + res.stderr
    assert "not started" in r["note"] and "machine slot" in r["note"]
    assert machine_slot.waiters() == []


def test_a_check_inside_the_holders_process_tree_does_not_wait(project):
    held = machine_slot.acquire(machine_slot.holder_info("full", ".", "external runner"), poll_s=0.1)
    try:  # this test process holds the slot without AIEFF_MACHINE_SLOT, as run_checks would; aieff run is its child
        started = time.monotonic()
        res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
        assert time.monotonic() - started < 20 and res.returncode == 0, res.stdout + res.stderr
        assert "machine slot" not in (receipt(1)["note"] or "")
    finally:
        held.close()


def test_an_unusable_lock_file_is_said_and_the_check_still_runs(project, tmp_path):
    blocked = tmp_path / "lock-is-a-folder"
    blocked.mkdir()
    res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project, env={"AIEFF_MACHINE_LOCK": str(blocked)})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "machine slot unavailable" in res.stdout and "machine slot unavailable" in receipt(1)["note"]


def test_light_check_runs_while_the_slot_is_held(project):
    holder = start_holder(HOLDER, SRC, "30")
    try:
        started = time.monotonic()
        res = aieff("run", "--", *PASS_CMD, cwd=project)
        assert time.monotonic() - started < 15
        assert res.returncode == 0, res.stdout + res.stderr
        assert "machine slot" not in res.stdout and not receipt(1)["note"]
    finally:
        holder.kill()
        holder.wait(timeout=30)


def test_killed_holder_and_waiter_leave_nothing_taken():
    holder = start_holder(HOLDER, SRC, "300")
    waiter = subprocess.Popen([BASE_PY, "-c", HOLDER, SRC, "300"], stdout=subprocess.PIPE, text=True)
    path = machine_slot.lock_path()
    deadline = time.monotonic() + 20
    while not machine_slot.waiters(path) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert machine_slot.waiters(path), "the waiter queued a ticket"
    assert machine_slot.holder(path)["by"] == "test holder"
    holder.kill()
    waiter.kill()
    holder.wait(timeout=30)
    waiter.wait(timeout=30)
    assert machine_slot.holder(path) is None
    assert machine_slot.waiters(path) == []  # the dead waiter's ticket is removed
    held = machine_slot.acquire(machine_slot.holder_info("heavy", ".", "test"), poll_s=0.1)
    assert held.waited_s < 1
    held.close()


def test_cancel_while_waiting_frees_the_queue(project):
    holder = start_holder(HOLDER, SRC, "300")
    try:
        res = aieff("run", "--background", "--heavy", "--", *PASS_CMD, cwd=project)
        assert res.returncode == 0, res.stdout + res.stderr
        deadline = time.monotonic() + 30
        while not machine_slot.waiters() and time.monotonic() < deadline:
            time.sleep(0.2)
        shown = aieff("result", "1", cwd=project)
        assert "waits for the machine slot" in shown.stdout and "test holder" in shown.stdout, shown.stdout
        cancelled = aieff("cancel", "1", cwd=project)
        assert receipt(1)["outcome"] == "interrupted", cancelled.stdout + cancelled.stderr
        deadline = time.monotonic() + 10
        while machine_slot.waiters() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert machine_slot.waiters() == []
    finally:
        holder.kill()
        holder.wait(timeout=30)


def test_nested_aieff_run_inside_a_holding_check_does_not_wait(project):
    inner = f"{PY} -I -B {ENTRY} run --heavy -- {PY} -c \"print('Ran 1 test in 0.1s'); print(); print('OK')\""
    res = aieff("run", "--heavy", "--shell", "--timeout", "60", "--", inner, cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    assert receipt(2)["outcome"] == "pass" and "machine slot" not in (receipt(2)["note"] or "")
    assert receipt(1)["outcome"] == "pass"


def test_slot_is_handed_to_a_waiter_started_inside_the_check(monkeypatch):
    monkeypatch.setattr(machine_slot, "HANDOFF_POLL_S", 0.2)
    held = machine_slot.acquire(machine_slot.holder_info("full", ".", "outer"), poll_s=0.1)
    held.watch_nested()
    try:
        child = subprocess.run([BASE_PY, "-c", HOLDER, SRC, "0"], check=False, capture_output=True, text=True, timeout=60,
                               env={**os.environ, "AIEFF_MACHINE_SLOT_POLL": "0.1"})
        assert child.stdout.strip() == "held"
        assert held.handed_to and "test holder" in held.handed_to
        assert "released for a nested run" in held.note()
    finally:
        held.close()


def test_external_runner_and_aieff_share_one_slot(project):
    holder = start_holder(EXTERNAL_HOLDER, "2.5")
    try:
        record = machine_slot.holder()
        assert record and record["pid"] == holder.pid and record["mode"] == "full"
        res = aieff("run", "--heavy", "--", *PASS_CMD, cwd=project)
    finally:
        holder.wait(timeout=30)
    assert "external runner (full)" in res.stdout and "machine slot: waited" in receipt(1)["note"]


def test_slot_command_reports_holder_and_free(project):
    assert "free" in aieff("slot", cwd=project).stdout
    holder = start_holder(HOLDER, SRC, "300")
    try:
        out = aieff("slot", cwd=project).stdout
        assert "held by test holder" in out and f"pid {holder.pid}" in out
    finally:
        holder.kill()
        holder.wait(timeout=30)

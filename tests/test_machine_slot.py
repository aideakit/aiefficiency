"""Heavy checks share the machine slot with compatible runners. Light checks run independently."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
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


# --- queue policy ---------------------------------------------------------------------------------------

def _ticket(name, record):
    """A live ticket held by this test process, as a waiter would hold it."""
    queue = Path(machine_slot.lock_path() + ".queue")
    queue.mkdir(parents=True, exist_ok=True)
    ticket = machine_slot._FileLock(str(queue / name))
    assert ticket.try_acquire(record)
    return ticket


def _our_order():
    return [os.path.basename(t) for _, t, _ in machine_slot.waiters()]


def test_a_promoted_ticket_goes_before_an_earlier_external_full_run():
    me = os.getpid()
    external = {"pid": me, "started": None, "copy": "/work/other", "mode": "full",
                "since": "2026-12-06T05:00:00+03:00", "queued": 200.0}
    heavy = {"pid": me, "copy": ".", "mode": "heavy", "aieff_mode": "heavy", "by": "aieff run #1", "queued": 100.0}
    later = {"pid": me, "copy": ".", "mode": "heavy", "aieff_mode": "heavy", "by": "aieff run #2", "queued": 300.0}
    tickets = [_ticket("a_external.json", external), _ticket("b_heavy.json", heavy), _ticket("c_later.json", later)]
    try:
        # Before promotion: the external runner's later full run (a merge gate) goes first.
        assert _our_order() == ["a_external.json", "b_heavy.json", "c_later.json"]
        assert tickets[1].rewrite({**heavy, "mode": "full", "queue_reason": "promoted"})
        # After it: the old heavy ticket is first, and its real mode is still shown.
        assert _our_order() == ["b_heavy.json", "a_external.json", "c_later.json"]
        assert machine_slot.real_mode(machine_slot.waiters()[0][2]) == "heavy"
    finally:
        for t in tickets:
            t.release()


def test_a_long_waiting_heavy_ticket_is_served_before_a_later_full_run():
    held = machine_slot.acquire(machine_slot.holder_info("full", ".", "long full holder"), poll_s=0.05)
    got = {}

    def wait():
        got["held"] = machine_slot.acquire(machine_slot.holder_info("heavy", ".", "old heavy"), poll_s=0.05,
                                           promote_after_s=0.3, timeout_s=60)

    waiter = threading.Thread(target=wait, daemon=True)
    later = None
    try:
        waiter.start()
        deadline = time.monotonic() + 20
        while not machine_slot.waiters() and time.monotonic() < deadline:
            time.sleep(0.05)
        later = _ticket("zz_later_full.json", {"pid": os.getpid(), "copy": "/work/other", "mode": "full",
                                               "since": "x", "queued": time.time() + 1})
        while time.monotonic() < deadline:
            head = machine_slot.waiters()[0][2]
            if head.get("by") == "old heavy":
                break
            time.sleep(0.05)
        head = machine_slot.waiters()[0][2]
        assert head.get("by") == "old heavy" and head["mode"] == "full" and head["aieff_mode"] == "heavy"
        assert "promoted after waiting" in head["queue_reason"]
        held.close()
        waiter.join(timeout=30)
        assert "held" in got, "the promoted ticket took the slot, the later full run still waits"
        assert machine_slot.holder()["by"] == "old heavy" and machine_slot.holder()["mode"] == "heavy"
        assert [d.get("mode") for _, _, d in machine_slot.waiters()] == ["full"]
        assert "promoted after waiting" in got["held"].queue_note
    finally:
        held.close()
        if "held" in got:
            got["held"].close()
        if later is not None:
            later.release()


def test_a_light_full_check_skips_the_slot_by_its_median(tmp_path):
    from aiefficiency import config

    (tmp_path / ".aiefficiency.toml").write_text('[checks]\nfull = "python -m unittest"\n', encoding="utf-8")
    cfg = config.load(str(tmp_path))
    mode = lambda display, history, heavy=False: machine_slot.mode_for(display, display.split(), str(tmp_path), cfg,
                                                                       heavy=heavy, history=history)
    assert mode("python -m unittest", (12.0, 3)) == (None, mode("python -m unittest", (12.0, 3))[1])
    assert "light_full_s = 60 s" in mode("python -m unittest", (12.0, 3))[1]
    assert mode("python -m unittest", (12.0, 2))[0] == "full"   # too few runs
    assert mode("python -m unittest", (75.0, 9))[0] == "full"   # too long
    assert mode("python -m unittest", (12.0, 3), heavy=True)[0] == "full"  # --heavy keeps it in the slot
    (tmp_path / ".aiefficiency.toml").write_text('[checks]\nfull = "pytest -q -n 4"\n', encoding="utf-8")
    cfg = config.load(str(tmp_path))
    assert machine_slot.mode_for("pytest -q -n 4", None, str(tmp_path), cfg, heavy=False,
                                 history=(10.0, 5))[0] == "full"  # xdist workers: never light


def test_slot_settings_and_a_wrong_value(tmp_path):
    from aiefficiency import config

    cfg = config.load(str(tmp_path))
    assert (cfg.slot_light_full_s, cfg.slot_max_wait_min, cfg.slot_side_max_s, cfg.slot_side_holder_min,
            cfg.slot_min_runs) == (60, 20, 120, 30, 3)
    (tmp_path / ".aiefficiency.toml").write_text("[slot]\nlight_full_s = 30\nmax_wait_min = 0\nmin_runs = 5\n",
                                                 encoding="utf-8")
    cfg = config.load(str(tmp_path))
    assert (cfg.slot_light_full_s, cfg.slot_max_wait_min, cfg.slot_min_runs, cfg.slot_error) == (30, 0, 5, "")
    (tmp_path / ".aiefficiency.toml").write_text('[slot]\nside_max_s = "fast"\n', encoding="utf-8")
    cfg = config.load(str(tmp_path))
    assert "[slot] side_max_s" in cfg.slot_error and cfg.slot_side_max_s == 120 and not cfg.error


def test_light_full_check_does_not_wait_for_a_held_slot(project):
    import json

    for _ in range(3):
        assert aieff("run", "--force", "--", *PASS_CMD, cwd=project).returncode == 0
    full = receipt(3)["cmd_key"]
    (project / ".aiefficiency.toml").write_text(f"[checks]\nfull = {json.dumps(full)}\n", encoding="utf-8")
    holder = start_holder(HOLDER, SRC, "300")
    try:
        res = aieff("run", "--force", "--", *PASS_CMD, cwd=project)
    finally:
        holder.kill()
        holder.wait(timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "waits for the machine slot" not in res.stdout
    assert "full check is light" in res.stdout and "full check is light" in receipt(4)["note"]


def test_queue_place_holder_and_expected_end_are_shown(project):
    now = 1_000_000.0
    ours = {"pid": 7, "by": "aieff run #5", "mode": "full", "aieff_mode": "full", "copy": "E:/P",
            "since": "x", "since_ts": now - 60, "expected_s": 300}
    text = machine_slot.holder_text(ours, now)
    assert "aieff run #5 (full)" in text and "running 1.0 min of ~5.0 min expected" in text and "in 4.0 min" in text
    assert "over its expected" in machine_slot.holder_text({**ours, "since_ts": now - 400}, now)
    external = {"pid": 8, "mode": "full", "copy": "/work/other", "since": "2026-12-06T05:00:00+03:00"}
    assert "external runner (full)" in machine_slot.holder_text(external) and "end unknown" in (
        machine_slot.holder_text(external))
    promoted = {"pid": 9, "by": "aieff run #6", "mode": "full", "aieff_mode": "heavy", "copy": "E:/P",
                "queued": now - 1500, "queue_reason": "promoted after waiting 25.0 min (> [slot] max_wait_min)",
                "expected_s": 3}
    line = machine_slot.waiter_text(promoted, now)
    assert "aieff run #6 (heavy)" in line and "queued as full: promoted" in line
    assert "waiting 25.0 min" in line and "expected run ~3 s" in line
    # aieff slot: the holder with its expected end, then the queue in serving order with place and real mode.
    holder = start_holder(HOLDER, SRC, "300")
    ticket = _ticket("1_waiter.json", {**promoted, "pid": os.getpid(), "queued": time.time() - 90})
    try:
        out = aieff("slot", cwd=project).stdout
        assert "held by test holder (full)" in out and "end unknown" in out, out
        assert "waiting: 1, in serving order" in out and "1. pid" in out and "aieff run #6 (heavy)" in out, out
        assert machine_slot.position_of(os.getpid()) == (1, 1)
        assert machine_slot.queue_text(os.getpid()).startswith("place 1 of 1 in the queue; slot held by test holder")
    finally:
        ticket.release()
        holder.kill()
        holder.wait(timeout=30)


# --- side lane: one short check beside a long holder ------------------------------------

def _long_holder(expected_s):
    return machine_slot.acquire(machine_slot.holder_info("full", ".", "long holder", expected_s), poll_s=0.05)


def _side_try(timeout_s=1.0, expected_s=60):
    return machine_slot.acquire(machine_slot.holder_info("heavy", ".", "short job", expected_s), poll_s=0.05,
                                timeout_s=timeout_s, side_lane_after_s=30 * 60)


def test_expected_run_time_comes_from_history_else_expect():
    from aiefficiency.checkrun import expected_run_s

    assert expected_run_s((50.0, 3), 600, 3) == 50.0   # the median of enough green runs wins
    assert expected_run_s((50.0, 2), 90, 3) == 90      # too few runs: the declared --expect
    assert expected_run_s((None, 0), 0, 3) is None     # neither: unknown, never on the side lane


def test_a_short_check_starts_on_the_side_lane_beside_a_long_holder():
    held = _long_holder(3600)
    side = None
    try:
        side = _side_try(timeout_s=10)
        assert side.lane == "side" and "long holder" in side.beside
        assert machine_slot.holder()["by"] == "long holder"         # the main slot stays with the holder
        assert machine_slot.status()["side"]["by"] == "short job"
        assert "side lane beside long holder" in side.note()
        assert machine_slot.inherited_holder() is None              # (no env here) and a nested check sees its holder:
        os.environ[machine_slot.HELD_ENV] = side.env[machine_slot.HELD_ENV]
        try:
            assert machine_slot.inherited_holder() == f"pid {os.getpid()}"
        finally:
            del os.environ[machine_slot.HELD_ENV]
        with pytest.raises(machine_slot.SlotTimeout):               # never two side jobs at once
            _side_try(timeout_s=0.5)
    finally:
        if side is not None:
            side.close()
        held.close()
    assert machine_slot.status()["side"] is None


@pytest.mark.parametrize("holder_expected", [600, None])
def test_no_side_lane_beside_a_short_or_unknown_holder(holder_expected):
    held = _long_holder(holder_expected)
    try:
        with pytest.raises(machine_slot.SlotTimeout):
            _side_try(timeout_s=0.5)
        assert machine_slot.status()["side"] is None
    finally:
        held.close()


LONG_HOLDER = (
    "import sys, time; sys.path.insert(0, sys.argv[1]); from aiefficiency import machine_slot as m; "
    "h = m.acquire(m.holder_info('full', '.', 'long test holder', 3600)); print('held', flush=True); "
    "time.sleep(float(sys.argv[2])); h.close()"
)


def test_aieff_run_with_expect_uses_the_side_lane_and_without_it_waits(project):
    holder = start_holder(LONG_HOLDER, SRC, "300")
    try:
        side = aieff("run", "--heavy", "--expect", "1", "--", *PASS_CMD, cwd=project)
        assert side.returncode == 0, side.stdout + side.stderr
        assert "side lane beside long test holder" in side.stdout and "side lane" in receipt(1)["note"]
        plain = aieff("run", "--heavy", "--force", "--timeout", "2", "--", *PASS_CMD, cwd=project)
        assert (receipt(2)["outcome"], receipt(2)["verdict"]) == ("interrupted", "timeout"), plain.stdout
        long = aieff("run", "--heavy", "--force", "--expect", "45", "--timeout", "2", "--", *PASS_CMD, cwd=project)
        assert (receipt(3)["outcome"], receipt(3)["verdict"]) == ("interrupted", "timeout"), long.stdout
    finally:
        holder.kill()
        holder.wait(timeout=30)


def test_slot_command_shows_the_side_lane(project):
    held = _long_holder(3600)
    side = _side_try(timeout_s=10)
    try:
        out = aieff("slot", cwd=project).stdout
        assert "held by long holder (full)" in out and "of ~60.0 min expected" in out, out
        assert "side lane: short job (heavy)" in out, out
    finally:
        side.close()
        held.close()

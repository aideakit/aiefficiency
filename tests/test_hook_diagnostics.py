"""1.7.4: a HookDeadline, a busy database and a long write leave enough in errors.log to find the cause."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from conftest import ENTRY

SRC = Path(__file__).resolve().parents[1] / "src"


def _log(state: Path) -> list[str]:
    log = state / "errors.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_deadline_line_names_where_the_hook_stood_and_when_stdin_was_read(isolated_state):
    script = (f"import sys, time\nsys.path.insert(0, {str(SRC)!r})\nfrom aiefficiency import hook\n"
              "def stuck_in_sqlite(*args):\n    time.sleep(30)\n"
              "hook.run = stuck_in_sqlite\n"
              "sys.exit(hook.main(['--client', 'claude', '--event', 'post']))\n")
    env = {**os.environ, "AIEFF_STATE_DIR": str(isolated_state), "AIEFF_HOOK_DEADLINE_S": "1"}
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", script], env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = proc.communicate(json.dumps({"hook_event_name": "PostToolUse"}).encode(), timeout=20)
    assert (proc.returncode, out) == (0, b""), err
    lines = _log(isolated_state)
    assert len(lines) == 1 and "HookDeadline" in lines[0], lines
    assert "stdin read after" in lines[0] and "at <string>:5 stuck_in_sqlite <- hook.py:" in lines[0], lines
    assert " pid " in lines[0]  # the hook's own pid (a venv redirector's child here, so not proc.pid)


def test_an_error_line_says_how_long_after_the_hook_start(isolated_state, monkeypatch):
    from aiefficiency import hook

    monkeypatch.setitem(hook._ACTIVE, "event", "PostToolUse")
    monkeypatch.setitem(hook._ACTIVE, "t0", time.monotonic() - 2.04)
    try:
        raise RuntimeError("database is locked")
    except RuntimeError as exc:
        hook._log_error(exc)
    assert "(hook PostToolUse, 2.0 s after start)" in _log(isolated_state)[-1]


def test_slow_write_is_logged_only_past_the_threshold(isolated_state):
    from aiefficiency import store

    store.note_slow_write("JUnit import", time.perf_counter(), "run #1, 3 test rows")
    assert _log(isolated_state) == []
    store.note_slow_write("JUnit import", time.perf_counter() - 2.5, "run #1, 6115 test rows")
    line = _log(isolated_state)[-1]
    assert "SlowWrite: JUnit import held the state database write lock 2.5 s; run #1, 6115 test rows" in line


def test_status_counts_hook_losses_of_the_last_week(isolated_state, tmp_path):
    now, old = time.strftime("%Y-%m-%d %H:%M:%S"), "2020-01-01 00:00:00"
    isolated_state.mkdir(parents=True, exist_ok=True)
    (isolated_state / "errors.log").write_text(
        f"{old} HookDeadline at hook.py: claude PostToolUse still running after 6 s\n"
        f"{now} HookDeadline at hook.py: claude PostToolUse still running after 6 s\n"
        f"{now} OperationalError at store.py:266: database is locked\n"
        f"{now} SlowWrite: JUnit import held the state database write lock 1.2 s\n", encoding="utf-8")
    res = subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "status"], cwd=str(tmp_path), capture_output=True,
                         text=True, encoding="utf-8", check=False, timeout=120)
    assert json.loads(res.stdout)["hook_losses_7d"] == {"deadline": 1, "database_busy": 1, "slow_writes": 1}

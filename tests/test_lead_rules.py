"""What lead agents read from AIEFFICIENCY.

The first line of `aieff result` and of the wait line names the state in words (RUNNING, QUEUED, ...), because
`pwsh -Command` turns exit codes 2 and 3 into 1, and in one project 9 of 15 red status cards were such artefacts.
`aieff run --progress-file <path>` shows the last line of that file and its age while the check runs.
"""

import json
import os
import subprocess
import sys
import time
from contextlib import closing

import pytest

from aiefficiency import checkrun, cli, procwin, store
from aiefficiency.paths import project_id

CHECK = "python -m pytest"


def _receipt(con, project, *, pid=111, started=None, outcome="running", exit_code=None, out_file=None):
    root = str(project)
    return con.execute(
        "INSERT INTO runs (project,root,kind,cwd,cmd_key,loose_key,t_start,t_end,outcome,exit_code,source,pid,"
        "pid_created,identity_key,cwd_key,receipt_version,fp_pre,env,out_file,duration_ms) "
        "VALUES (?,?,'walk',?,?,?,?,?,?,?,'run',?,?,'command',?,?,'fp','env',?,?)",
        (project_id(root), root, root, CHECK, CHECK, time.time() if started is None else started,
         None if outcome == "running" else time.time(), outcome, exit_code, pid, 1.0 if pid else None,
         checkrun.cwd_key(root), checkrun.RECEIPT_VERSION, out_file, None if outcome == "running" else 1000),
    ).lastrowid


def _first_line(con, run_id) -> tuple[dict, str]:
    d = checkrun.describe(con, checkrun.find(con, run_id), lines=0, reconcile=False)
    return d, checkrun.render(d).splitlines()[0]


# --- the state in words -------------------------------------------------------------------------------------

def test_running_first_line_names_the_state_and_the_exit_code(project, monkeypatch):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        d, line = _first_line(con, _receipt(con, project))
    assert d["state"] == "RUNNING"
    assert line.startswith(f"[AIEFFICIENCY] check #{d['id']}: RUNNING")
    assert "exit code 3" in line and "not a failure" in line


def test_a_check_waiting_for_the_machine_slot_is_queued(project, monkeypatch):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    monkeypatch.setattr(checkrun, "_machine_slot_ahead", lambda row: "Ahead of it: #7 (other project)")
    with closing(store.connect()) as con:
        d, line = _first_line(con, _receipt(con, project))
    assert d["state"] == "QUEUED"
    assert line.startswith(f"[AIEFFICIENCY] check #{d['id']}: QUEUED")
    assert "exit code 3" in line


@pytest.mark.parametrize(("outcome", "code", "state"), [
    ("pass", 0, "PASSED"), ("fail", 1, "FAILED"), ("interrupted", 130, "INTERRUPTED"), ("lost", None, "LOST"),
    ("unknown", 0, "UNPROVEN"),
])
def test_finished_states_are_named(project, monkeypatch, outcome, code, state):
    monkeypatch.setattr(checkrun, "validity", lambda row, snapshots=None: {"state": "holds", "detail": "same files"})
    with closing(store.connect()) as con:
        d, line = _first_line(con, _receipt(con, project, pid=None, outcome=outcome, exit_code=code))
    assert d["state"] == state
    assert "exit code 3" not in line and "STALE" not in line


def test_a_stale_pass_says_stale_and_that_exit_4_is_not_a_failure(project, monkeypatch):
    monkeypatch.setattr(checkrun, "validity",
                        lambda row, snapshots=None: {"state": "changed_since", "detail": "mod.py changed"})
    with closing(store.connect()) as con:
        d, line = _first_line(con, _receipt(con, project, pid=None, outcome="pass", exit_code=0))
    assert d["state"] == "STALE" and checkrun.exit_for(d) == checkrun.EXIT["stale"]
    assert "PASSED" in line and "STALE" in line and "exit code 4" in line and "not a failure" in line


def test_result_json_carries_the_state(project, monkeypatch, capsys):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        run_id = _receipt(con, project)
    assert cli.main(["result", str(run_id), "--json"]) == checkrun.EXIT["running"]
    assert json.loads(capsys.readouterr().out)["state"] == "RUNNING"


def test_wait_line_names_the_state_and_the_timeout_code(project, monkeypatch, capsys):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        run_id = _receipt(con, project)
    assert cli.main(["wait", str(run_id), "--timeout", "0"]) == checkrun.EXIT["timeout"]
    line = capsys.readouterr().out.splitlines()[0]
    assert line.startswith(f"[AIEFFICIENCY] check #{run_id}: RUNNING after waiting")
    assert "exit code 124" in line and "not a failure" in line


# --- progress file ------------------------------------------------------------------------------------------

def _with_progress(tmp_path, con, project, text: str | None, age_s: float = 0.0):
    log = tmp_path / "run.log"
    log.write_text("", encoding="utf-8")
    run_id = _receipt(con, project, out_file=str(log))
    progress = tmp_path / "donor" / "progress.log"
    progress.parent.mkdir()
    if text is not None:
        progress.write_text(text, encoding="utf-8")
        stamp = time.time() - age_s
        os.utime(progress, (stamp, stamp))
    checkrun.write_progress_pointer(str(log), str(progress))
    return run_id, progress


def test_result_shows_the_last_progress_line_and_its_age(tmp_path, project, monkeypatch):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        run_id, progress = _with_progress(tmp_path, con, project, "step 1/10\nstep 7/10 (70 %)\n\n", age_s=125)
        d = checkrun.describe(con, checkrun.find(con, run_id), lines=0, reconcile=False)
    assert d["progress"]["file"] == str(progress)
    assert d["progress"]["line"] == "step 7/10 (70 %)"
    text = checkrun.render(d)
    assert "progress: step 7/10 (70 %)" in text and "2 min ago" in text
    assert "Progress is unknown" not in text


def test_missing_progress_file_is_said_not_hidden(tmp_path, project, monkeypatch):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        run_id, progress = _with_progress(tmp_path, con, project, None)
        d = checkrun.describe(con, checkrun.find(con, run_id), lines=0, reconcile=False)
    assert d["progress"]["line"] is None
    assert f"progress file not written yet: {progress}" in checkrun.render(d)


def test_progress_line_is_redacted_and_shortened(tmp_path, project, monkeypatch):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        run_id, _ = _with_progress(tmp_path, con, project, "x" * 1000 + "\n")
        d = checkrun.describe(con, checkrun.find(con, run_id), lines=0, reconcile=False)
    assert len(d["progress"]["line"]) <= checkrun.PROGRESS_LINE_CHARS + 1


def test_wait_line_shows_progress(tmp_path, project, monkeypatch, capsys):
    monkeypatch.setattr(procwin, "alive", lambda *_: True)
    with closing(store.connect()) as con:
        run_id, _ = _with_progress(tmp_path, con, project, "copied 40 of 97 GB\n")
    cli.main(["wait", str(run_id), "--timeout", "0"])
    assert "progress: copied 40 of 97 GB" in capsys.readouterr().out


def test_finished_receipt_does_not_show_progress(tmp_path, project, monkeypatch):
    log = tmp_path / "run.log"
    log.write_text("", encoding="utf-8")
    progress = tmp_path / "p.log"
    progress.write_text("done\n", encoding="utf-8")
    checkrun.write_progress_pointer(str(log), str(progress))
    monkeypatch.setattr(checkrun, "validity", lambda row, snapshots=None: {"state": "holds", "detail": "same"})
    with closing(store.connect()) as con:
        run_id = _receipt(con, project, pid=None, outcome="pass", exit_code=0, out_file=str(log))
        d = checkrun.describe(con, checkrun.find(con, run_id), lines=0, reconcile=False)
    assert "progress:" not in checkrun.render(d)


def test_run_keeps_the_progress_file_next_to_its_log(project, capsys):
    progress = project / "out" / "progress.txt"
    code = cli.main(["run", "--cwd", str(project), "--progress-file", "out/progress.txt", "--force", "--",
                     sys.executable, "-c", "print('1 passed in 0.01s')"])
    assert code in (0, checkrun.EXIT["other"])
    with closing(store.connect()) as con:
        log = con.execute("SELECT out_file FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert checkrun.read_progress_pointer(log) == str(progress)


def test_background_runner_gets_the_progress_file(project, monkeypatch):
    seen = {}

    class _Popen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            self.pid = 1

    monkeypatch.setattr(subprocess, "Popen", _Popen)
    spec = checkrun.RunSpec(["pytest"], str(project), background=True, progress_file="p.txt")
    checkrun.spawn_background(5, spec)
    cmd = seen["cmd"]
    assert cmd[cmd.index("--progress-file") + 1] == str(project / "p.txt")

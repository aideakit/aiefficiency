"""Receipt reconciliation on the normal wait and equivalent-run lookup paths."""

import json
import os
import sys
import time
from contextlib import closing

import pytest

from aiefficiency import checkrun, cli, fingerprint, procwin, store
from aiefficiency.paths import project_id

CHECK = "python -m pytest"


def _receipt(con, project, *, pid=None, started=None, source="run", cancel_requested=None):
    root = str(project)
    return con.execute(
        "INSERT INTO runs (project,root,kind,cwd,cmd_key,loose_key,t_start,outcome,source,pid,pid_created,"
        "identity_key,cwd_key,receipt_version,fp_pre,env,cancel_requested) "
        "VALUES (?,?,'walk',?,?,?,?,'running',?,?,?, 'command',?,?,'fp','env',?)",
        (project_id(root), root, root, CHECK, CHECK, time.time() if started is None else started, source, pid,
         1.0 if pid else None, checkrun.cwd_key(root), checkrun.RECEIPT_VERSION, cancel_requested),
    ).lastrowid


def test_wait_by_project_reconciles_newer_lost_before_selecting_live(project, monkeypatch, capsys):
    now = time.time()
    with closing(store.connect()) as con:
        live = _receipt(con, project, pid=111, started=now - 100)
        dead = _receipt(con, project, pid=112, started=now - 90)
    monkeypatch.setattr(procwin, "alive", lambda pid, *_: pid == 111)

    result = cli.main(["wait", "--project", str(project), "--command", CHECK, "--timeout", "0", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert result == checkrun.EXIT["timeout"] and not data["finished"]
    assert [item["id"] for item in data["checks"]] == [live]
    with closing(store.connect()) as con:
        assert tuple(con.execute("SELECT outcome,exit_code,verdict FROM runs WHERE id=?", (dead,)).fetchone()) == (
            "lost", None, None,
        )


def test_equivalent_lookup_reconciles_lost_but_keeps_unknown_and_starting(project, monkeypatch):
    now = time.time()
    monkeypatch.setattr(procwin, "alive", lambda pid, *_: False if pid == 112 else None)
    root = str(project)
    with closing(store.connect()) as con:
        starting = _receipt(con, project, started=now - 5)
        unknown = _receipt(con, project, pid=113, started=now - 4)
        dead = _receipt(con, project, pid=112, started=now - 3)
        prior = checkrun.running_same(con, project_id(root), "command", root, "fp", env="env")

        assert prior["id"] == starting
        assert dict(con.execute("SELECT id,outcome FROM runs")) == {
            starting: "running", unknown: "running", dead: "lost",
        }


@pytest.mark.parametrize(("pid", "live", "source", "cancel", "reason"), [
    (111, True, "run", False, "runner_active"),
    (None, None, "run", False, "runner_starting"),
    (111, False, "run", True, "cancellation_pending"),
    (111, None, "run", False, "unknown"),
    (None, None, "hook", False, "unknown"),
])
def test_pending_wait_reason_uses_only_observed_state(project, monkeypatch, pid, live, source, cancel, reason):
    monkeypatch.setattr(procwin, "alive", lambda *_: live)
    with closing(store.connect()) as con:
        run_id = _receipt(con, project, pid=pid, source=source,
                          cancel_requested=f"{time.time()}:fixture" if cancel else None)
        item = checkrun.describe(con, checkrun.find(con, run_id), lines=0)
        assert item["outcome"] == "running" and item["wait_reason"] == reason
        assert item["exit_code"] is None
        assert checkrun.wait_reason_text(reason) in checkrun.render(item)


def test_wait_rechecks_the_receipt_before_the_full_handle_timeout(project, monkeypatch):
    with closing(store.connect()) as con, closing(store.connect()) as writer:
        run_id = _receipt(con, project, pid=111)
        con.execute("UPDATE runs SET runner_created_ticks=123 WHERE id=?", (run_id,))
        monkeypatch.setattr(procwin, "alive", lambda *_args, **_kwargs: True)

        def wait_exit(pid, created, timeout_s, *, created_ticks=None):
            assert (pid, created_ticks) == (111, 123)
            assert 0 < timeout_s <= 2
            writer.execute("UPDATE runs SET outcome='pass',exit_code=0 WHERE id=?", (run_id,))
            return False  # The runner has recorded the result and is still alive.

        monkeypatch.setattr(procwin, "wait_exit", wait_exit)
        rows, done = checkrun.wait(con, [run_id], 30)
        assert done and rows[0]["outcome"] == "pass"


def test_wait_keeps_its_snapshot_when_runner_exits_during_output(project, monkeypatch):
    with closing(store.connect()) as con:
        run_id = _receipt(con, project, pid=111)
        monkeypatch.setattr(procwin, "alive", lambda *_: True)
        rows, done = checkrun.wait(con, [run_id], 0)
        assert not done

        monkeypatch.setattr(procwin, "alive", lambda *_: False)
        item = checkrun.describe(con, rows[0], lines=0, reconcile=False)
        assert item["outcome"] == "running" and item["wait_reason"] == "unknown"
        result = checkrun.describe(con, checkrun.find(con, run_id), lines=0)
        assert result["outcome"] == "lost" and "wait_reason" not in result


def test_unavailable_final_snapshot_is_reported_without_claiming_files_changed(project, tmp_path, monkeypatch, capsys):
    unavailable = tmp_path / "snapshot-unavailable"
    snapshot_inputs = checkrun.snapshot_inputs

    def snapshot(root, kind, *args, **kwargs):
        if unavailable.exists():
            return fingerprint.Fingerprint(root, kind, None, note="incomplete Git snapshot (TimeoutExpired)"), ""
        return snapshot_inputs(root, kind, *args, **kwargs)

    monkeypatch.setattr(checkrun, "snapshot_inputs", snapshot)
    test_body = f"from pathlib import Path; Path({str(unavailable)!r}).touch(); print('2 passed')"
    assert cli.main(["run", "--cwd", str(project), "--force", "--", sys.executable, "-c", test_body]) == 0
    capsys.readouterr()

    assert cli.main(["result", "1", "--json"]) == checkrun.EXIT["stale"]
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["outcome"] == "pass" and receipt["validity"]["state"] == "changed_during"
    assert "project snapshot unavailable at completion" in receipt["note"]
    assert "TimeoutExpired" in receipt["note"]


@pytest.mark.skipif(not procwin.IS_WIN, reason="Windows process identities")
def test_windows_wait_distinguishes_reused_pid_from_the_same_live_process():
    pid = os.getpid()
    created_ticks = procwin.own_created_ticks()
    assert procwin.wait_exit(pid, None, 0, created_ticks=created_ticks - 1) is True
    assert procwin.wait_exit(pid, None, 0, created_ticks=created_ticks) is False


@pytest.mark.skipif(not procwin.IS_WIN, reason="Windows process handles")
def test_windows_wait_does_not_infer_exit_from_unexpected_open_error(monkeypatch):
    monkeypatch.setattr(procwin, "_open_err", lambda *_: (None, 6))
    monkeypatch.setattr(procwin, "_process_table", dict)
    assert procwin.wait_exit(111, 1.0, 0) is False


@pytest.mark.skipif(not procwin.IS_WIN, reason="Windows process identities")
def test_legacy_pid_without_creation_time_does_not_prove_a_live_runner(project):
    with closing(store.connect()) as con:
        run_id = _receipt(con, project, pid=os.getpid())
        con.execute("UPDATE runs SET pid_created=NULL WHERE id=?", (run_id,))
        item = checkrun.describe(con, checkrun.find(con, run_id), lines=0)
        assert item["outcome"] == "running" and item["runner_alive"] is None

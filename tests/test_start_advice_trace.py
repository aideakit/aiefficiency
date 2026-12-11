"""Each pre-start advice leaves a start_advice signal, and the period report counts it."""

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

from conftest import ENTRY, Agent, context
from test_long_checks import _long_history, commit, repo
from test_project_receipts import write_receipt
from test_worktree_check_hooks import _git, check_worktree  # noqa: F401 - fixture

from aiefficiency import paths, report, store

LONG = "uv run pytest -q"


def _rows(sql, *args):
    con = store.connect()
    try:
        return [tuple(row) for row in con.execute(sql, args).fetchall()]
    finally:
        con.close()



def test_stale_advice_leaves_a_start_advice_signal_counted_by_the_report(tmp_path):
    p = repo(tmp_path)
    # About the advice trace, not holds: since 1.5.0 the last identical call would be a held repeat.
    commit(p, ".aiefficiency.toml", "[checks]\ndefault_inputs = false\n")
    con = store.connect()
    _long_history(con, paths.project_id(str(p)), "uv run pytest")
    con.close()
    commit(p, "other.py", "Y = 7\n")
    commit(p, "other.py", "Y = 8\n")
    agent = Agent(p)
    out, action = agent.pre(LONG)
    assert "may be outdated" in context(out) and action.endswith("+stale")
    run_id = _rows("SELECT id FROM runs WHERE tool_use_id=?", agent.last_id)[0][0]
    assert _rows("SELECT key, run_id, tool_use_id, session, status FROM signals WHERE type='start_advice'") == [
        ("stale", run_id, agent.last_id, agent.session, "shown")]
    agent.post(LONG, stdout="3 passed in 0.10s")
    rep = report.build(1)
    assert rep["start_advice"] == {"shown": 1, "kinds": {"stale": 1}, "run_finished": 1, "run_stopped": 0,
                                   "run_running": 0, "run_unlinked": 0}
    assert ("Start advice: 1 shown (stale 1); the run after it: finished 1, stopped 0, still running 0, "
            "not linked 0") in report.render_text(rep)
    assert Agent(p).pre(LONG)[1] == "allow", "no advice, no signal"
    assert len(_rows("SELECT id FROM signals WHERE type='start_advice'")) == 1


def test_hook_before_aieff_run_records_its_stale_advice_without_a_run_yet(tmp_path):
    from test_checkrun import PY

    p = repo(tmp_path)
    con = store.connect()
    _long_history(con, paths.project_id(str(p)), "uv run pytest")
    con.close()
    commit(p, "other.py", "Y = 7\n")
    commit(p, "other.py", "Y = 8\n")
    agent = Agent(p)
    out, action = agent.pre(f'& "{PY}" -I -B C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.py run -- uv run pytest -q')
    assert action == "aieff-run-stale" and "may be outdated" in context(out)
    assert _rows("SELECT key, run_id, tool_use_id FROM signals WHERE type='start_advice'") == [
        ("stale", None, agent.last_id)]
    assert report.build(1)["start_advice"]["run_unlinked"] == 1, "the receipt is started later by aieff run"


def test_hook_before_a_short_aieff_run_takes_no_snapshot(tmp_path, monkeypatch):
    """The stale advice is for long checks only; the snapshot it needs cost 0.5 s of the hook in a large project
    (15 advices in 2 059 calls), and `aieff run` takes its own snapshot right after."""
    from test_checkrun import PY

    from aiefficiency import fingerprint

    p = repo(tmp_path)
    commit(p, "other.py", "Y = 7\n")
    commit(p, "other.py", "Y = 8\n")
    calls = []
    real = fingerprint.compute
    monkeypatch.setattr(fingerprint, "compute", lambda *a, **k: calls.append(a) or real(*a, **k))
    out, action = Agent(p).pre(f'& "{PY}" -I -B C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.py run -- uv run pytest -q')
    assert (out, action, calls) == (None, "aieff-run", []), "no history: not a long check"
    con = store.connect()
    _long_history(con, paths.project_id(str(p)), "uv run pytest")
    con.close()
    out, action = Agent(p).pre(f'& "{PY}" -I -B C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.py run -- uv run pytest -q')
    assert action == "aieff-run-stale" and "may be outdated" in context(out) and len(calls) == 1


def test_last_comparable_line_leaves_a_signal_with_its_receipt(check_worktree):  # noqa: F811
    main, target, _ = check_worktree
    folder = main / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    now = datetime.now(UTC)
    step = subprocess.list2cmdline(["python", "-m", "pytest", "--junitxml=results.xml", "tests/test_api.py"])
    path, _ = write_receipt(folder, target, 1, mode="tests", workers="off", duration_s=660,
                            started=(now - timedelta(seconds=781)).isoformat(),
                            finished=(now - timedelta(seconds=121)).isoformat(),
                            options={"workers": "off", "ui": False, "slow_recovery": False},
                            steps=[{"name": "pytest", "command": step}])
    agent = Agent(main)
    argv = ["python", "scripts/run_checks.py", "--root", str(target), "--workers", "off", "--tests", "tests/test_api.py"]
    assert "Last comparable" in context(agent.pre(argv)[0])
    rows = _rows("SELECT key, detail, tool_use_id FROM signals WHERE type='start_advice' AND key='last_comparable'")
    assert rows == [("last_comparable", path.name, agent.last_id)]


def test_cli_preflight_leaves_a_start_advice_signal_for_its_run(check_worktree, isolated_state):  # noqa: F811
    main, target, _ = check_worktree
    _git(target, "commit", "--allow-empty", "-qm", "recent target change")
    _git(target, "commit", "--allow-empty", "-qm", "another recent target change")
    cmd = [sys.executable, "-I", "-B", str(ENTRY), "run", "--force", "--",
           "python", "scripts/run_checks.py", "--full", "--root=Temp/clean candidate"]
    env = {**os.environ, "AIEFF_HOME": str(isolated_state.parent)}
    result = subprocess.run(cmd, cwd=main, env=env, capture_output=True, encoding="utf-8", timeout=30, check=False)
    assert result.returncode == 0 and "the branch got 2 commits" in result.stdout, result.stdout + result.stderr
    run_id = _rows("SELECT id FROM runs WHERE source='run'")[0][0]
    assert _rows("SELECT key, run_id FROM signals WHERE type='start_advice'") == [("stale", run_id)]

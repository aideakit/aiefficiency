"""Release 1.4.7, audit F-23: the period summary places runner receipts by their child-process start.
The acceptance tests failed on the code before the fix."""

from contextlib import closing
from datetime import datetime

from aiefficiency import period_summary, store
from aiefficiency.paths import cwd_key, project_id

START = datetime.fromisoformat("2026-11-30T16:20:00Z").timestamp()
EPOCH_100NS = 116444736000000000


def _runner(con, worktree, begin, end, seconds, child_offset):
    ticks = None if child_offset is None else round((START + begin + child_offset) * 1e7) + EPOCH_100NS
    con.execute(
        "INSERT INTO runs (root,project,kind,cwd,cmd_key,t_start,t_end,outcome,source,duration_ms,duration_source,"
        "child_pid,child_created_ticks) VALUES (?,?,'git',?,'python -m pytest -q',?,?,'pass','run',?,'runner',?,?)",
        (cwd_key(str(worktree)), project_id(str(worktree)), str(worktree), START + begin, START + end,
         int(seconds * 1000), 77 if ticks else None, ticks))


def test_period_summary_places_runner_receipts_by_child_start(git_project):
    with closing(store.connect()) as con:
        _runner(con, git_project, 10, 72.2, 60, 0.6)     # snapshots took 2.2 s around a 60 s child
        _runner(con, git_project, 100, 128.5, 28, 0.2)  # within the old 1 s tolerance
        _runner(con, git_project, 150, 172.2, 20, None)  # no child start: the old rule still applies
        _runner(con, git_project, 200, 222.2, 20, 5)     # child start outside the bracket: not trusted
        rep = period_summary.build(con, str(git_project), START, START + 240)
    assert rep["totals"]["runs"] == 4
    assert rep["totals"]["runs_with_intervals"] == 2
    assert rep["totals"]["wall_s"] == 88.0

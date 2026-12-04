"""Stream L (audit 02.12, section 8.1 "Advice before a long run"): fast tests that failed full runs in the last
24 h are named before a selective run too (--tests, --changed), at most once per session and failure set."""

from datetime import UTC, datetime

from conftest import Agent, context
from test_worktree_check_hooks import check_worktree  # noqa: F401 - fixture

from aiefficiency import store
from aiefficiency.results import repo_common_dir

# Two synthetic failed checks with different recency and test duration.
FAILED_RUNS = (
    (101, 5000, "tests.unit.test_parser::test_reads_options", "tests/unit/test_parser.py", 0.055),
    (102, 200, "tests.unit.test_io::test_preserves_encoding", "tests/unit/test_io.py", 5.701),
)
PARSER = "tests/unit/test_parser.py::test_reads_options (#101)"
ENCODING = "tests/unit/test_io.py::test_preserves_encoding (#102)"


def _failed_full_runs(target):
    repo = repo_common_dir(str(target))
    now = datetime.now(UTC).timestamp()
    con = store.connect()
    try:
        for rid, age, test, file, seconds in FAILED_RUNS:
            receipt = f"full_{'0' * 40}_20261130T233904_{rid:06}.json"
            con.execute("INSERT INTO runs(id, outcome) VALUES(?,'fail')", (rid,))
            con.execute("INSERT INTO run_meta(run_id, repo, t, receipt, ingest_status) VALUES(?,?,?,?,'complete')",
                        (rid, repo, now - age, receipt))
            con.execute("INSERT INTO tests(run_id, test, outcome, seconds, file) VALUES(?,?,'fail',?,?)",
                        (rid, test, seconds, file))
    finally:
        con.close()


def _trace():
    con = store.connect()
    try:
        return [tuple(r) for r in con.execute(
            "SELECT session, detail, tool_use_id FROM signals WHERE type='start_advice' AND key='recent_failures' "
            "ORDER BY id").fetchall()]
    finally:
        con.close()


def test_selective_runs_name_guard_failures_once_per_session(check_worktree):  # noqa: F811
    main, target, _ = check_worktree
    _failed_full_runs(target)
    runner = ["python", "scripts/run_checks.py", "--root", str(target)]
    agent = Agent(main)
    advice = context(agent.pre([*runner, "--tests", "tests/unit/test_api.py"])[0])
    assert PARSER in advice and ENCODING in advice, advice
    assert "Fast tests that failed full runs here in the last 24 h" in advice
    assert _trace() == [(agent.session, "102,101", agent.last_id)]
    # Same session, same failure set: not again, whatever the selection.
    assert "Fast tests" not in context(agent.pre([*runner, "--changed"])[0])
    assert "Fast tests" not in context(agent.pre([*runner, "--tests", "tests/unit/test_other.py"])[0])
    assert len(_trace()) == 1
    # Another session sees it once, before --changed.
    other = Agent(main)
    assert ENCODING in context(other.pre([*runner, "--changed"])[0])
    assert [row[0] for row in _trace()] == [agent.session, other.session]


def test_full_run_keeps_its_hint_in_the_same_session(check_worktree):  # noqa: F811
    main, target, _ = check_worktree
    _failed_full_runs(target)
    runner = ["python", "scripts/run_checks.py", "--root", str(target)]
    agent = Agent(main)
    assert PARSER in context(agent.pre([*runner, "--tests", "tests/unit/test_api.py"])[0])
    assert PARSER in context(agent.pre([*runner, "--full"])[0]), "before --full the hint is shown as before"

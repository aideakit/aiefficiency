"""Stream L: fast tests that failed full runs in the last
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


def _passed_later(target, rid, test, age, file=""):
    repo = repo_common_dir(str(target))
    now = datetime.now(UTC).timestamp()
    con = store.connect()
    try:
        con.execute("INSERT INTO runs(id, outcome) VALUES(?,'pass')", (rid,))
        con.execute("INSERT INTO run_meta(run_id, repo, t, receipt, ingest_status) VALUES(?,?,?,?,'complete')",
                    (rid, repo, now - age, f"tests_{'0' * 40}_20261201T011000_{rid:06}.json"))
        con.execute("INSERT INTO tests(run_id, test, outcome, seconds, file) VALUES(?,?,'pass',1.0,?)",
                    (rid, test, file))
    finally:
        con.close()


def test_a_test_that_passed_later_is_not_named_again(check_worktree):  # noqa: F811
    """A failure was still named after a later run had passed the same test, including a run whose JUnit report
    names no file."""
    main, target, _ = check_worktree
    _failed_full_runs(target)
    # The encoding test passed 100 s after its failure (#102 at age 200), in a run whose JUnit names no file.
    _passed_later(target, 1321, FAILED_RUNS[1][2], 100)
    # A pass before the failure does not clear it: #101 failed at age 5000, this pass is older.
    _passed_later(target, 1100, FAILED_RUNS[0][2], 6000, FAILED_RUNS[0][3])
    runner = ["python", "scripts/run_checks.py", "--root", str(target)]
    advice = context(Agent(main).pre([*runner, "--full"])[0])
    assert PARSER in advice and ENCODING not in advice, advice
    assert _trace()[-1][1] == "101"


def test_a_later_green_full_run_clears_a_renamed_test(check_worktree):  # noqa: F811
    """A fix renamed a parametrized case, which then never passed under its old name; the advice kept naming it
    before later runs, all after a green full run."""
    main, target, _ = check_worktree
    _failed_full_runs(target)
    repo = repo_common_dir(str(target))
    con = store.connect()
    try:  # a green full run 100 s ago, after #102 (age 200) and #101 (age 5000), with neither test name in it
        con.execute("INSERT INTO runs(id, outcome) VALUES(1400,'pass')")
        con.execute("INSERT INTO run_meta(run_id, repo, t, receipt, ingest_status) VALUES(1400,?,?,?,'complete')",
                    (repo, datetime.now(UTC).timestamp() - 100, f"full_{'0' * 40}_20261201T013000_001400.json"))
        con.execute("INSERT INTO tests(run_id, test, outcome, seconds, file) VALUES(1400,'renamed::test_x','pass',1,'a.py')")
    finally:
        con.close()
    runner = ["python", "scripts/run_checks.py", "--root", str(target)]
    advice = context(Agent(main).pre([*runner, "--full"])[0])
    assert PARSER not in advice and ENCODING not in advice, advice


def test_full_run_keeps_its_hint_in_the_same_session(check_worktree):  # noqa: F811
    main, target, _ = check_worktree
    _failed_full_runs(target)
    runner = ["python", "scripts/run_checks.py", "--root", str(target)]
    agent = Agent(main)
    assert PARSER in context(agent.pre([*runner, "--tests", "tests/unit/test_api.py"])[0])
    assert PARSER in context(agent.pre([*runner, "--full"])[0]), "before --full the hint is shown as before"

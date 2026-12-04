"""Cost of a red long check caused by an unstable test (1.7.5). Case: the project runner 04.12, full runs #2221 (17.5 min) and
#2374 (13.7 min) each failed on one test that passed on the same tree (#2211, #2393): 31 min of the day's 116 min of
full runs. AIEFFICIENCY flagged the tests as unstable but never said what the red runs cost."""

import time

from test_long_checks import commit, git, record, repo


def cases(fail=(), absent=()):
    out = [("tests.test_api", n, "fail" if n in fail else "pass", 5.0, "AssertionError: timing")
           for n in ("test_race", "test_other")]
    return [c for c in out if c[1] not in absent] + [("tests.test_b", f"test_fast{i}", "pass", 1.0, "") for i in range(20)]


def _repeat(lines):
    return [line for line in lines if "went to an unstable test" in line]


def test_a_green_rerun_on_the_same_files_names_the_cost_of_the_red_check(tmp_path):
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    red, lines = record(p, tmp_path, 1, "a", tree, cases(fail=("test_race",)), time.time() - 700)
    assert not _repeat(lines), lines  # nothing to compare with yet
    _, lines = record(p, tmp_path, 2, "a", tree, cases(), time.time())
    found = _repeat(lines)
    assert len(found) == 1, lines
    assert f"Check #{red} (10.2 min) failed only on test_race, which passed here" in found[0], found
    assert "in the last 24 h: 1 (10.2 min)" in found[0], found


def test_a_red_check_after_a_green_one_on_the_same_files_names_its_own_cost(tmp_path):
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    green, _ = record(p, tmp_path, 1, "a", tree, cases(), time.time() - 700)
    _, lines = record(p, tmp_path, 2, "a", tree, cases(fail=("test_race",)), time.time())
    found = _repeat(lines)
    assert len(found) == 1 and f"This check (10.2 min) failed only on test_race, which passed in check #{green}" in found[0], lines


def test_the_day_sum_counts_each_red_check_once_across_trees(tmp_path):
    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    record(p, tmp_path, 1, "a", t1, cases(fail=("test_race",)), time.time() - 3000)
    record(p, tmp_path, 2, "a", t1, cases(), time.time() - 2300)
    t2 = commit(p, "other.py", "Y = 2\n")
    record(p, tmp_path, 3, "a", t2, cases(fail=("test_race",)), time.time() - 1500)
    _, lines = record(p, tmp_path, 4, "a", t2, cases(), time.time())
    assert "in the last 24 h: 2 (20.3 min)" in _repeat(lines)[0], lines


def test_no_cost_line_when_another_failure_is_unexplained_or_the_check_is_short(tmp_path):
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    # test_other failed in the red check and did not run in the green one: not proven unstable.
    record(p, tmp_path, 1, "a", tree, cases(fail=("test_race", "test_other")), time.time() - 700)
    _, lines = record(p, tmp_path, 2, "a", tree, cases(absent=("test_other",)), time.time())
    assert not _repeat(lines), lines
    q = repo(tmp_path / "short")
    (q / ".aiefficiency.toml").write_text("[signals]\nlong_check_minutes = 20\n", encoding="utf-8")
    tree = git(q, "rev-parse", "HEAD^{tree}")
    record(q, tmp_path, 3, "a", tree, cases(fail=("test_race",)), time.time() - 700)
    _, lines = record(q, tmp_path, 4, "a", tree, cases(), time.time())
    assert not _repeat(lines), lines

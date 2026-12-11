"""1.9.7: `aieff report --compare N M` gives a before/after verdict on two receipts the lead names, and
`failure_count` counts the failures of named tests around a flaky-test fix. Case: two receipts of a project's runner,
the same test (0.1 s -> 0.0 s) with steps ruff/hygiene/pytest where pytest went 69.268 s -> 0.697 s after the remedy
(a fresh pytest temp root cut the tail after JUnit)."""

import json

from aiefficiency import cli, run_compare, store

REAL_BEFORE = [{"name": "ruff", "seconds": 1.1}, {"name": "hygiene", "seconds": 0.4}, {"name": "pytest", "seconds": 69.268}]
REAL_AFTER = [{"name": "ruff", "seconds": 1.0}, {"name": "hygiene", "seconds": 0.4}, {"name": "pytest", "seconds": 0.697}]
TEST = "tests.test_a::test_x"


def check(con, repo="repo-a", outcome="pass", t_end=1000.0, wall=70.0, steps=None, tests=((TEST, "pass", 0.1),),
          busy=None, cpus=None, receipt=None, file="tests/test_a.py"):
    """One finished check with its run_meta, steps and per-test rows."""
    rid = con.execute(
        "INSERT INTO runs(project, root, kind, t_start, t_end, duration_ms, outcome, source, machine_busy_cores, "
        "logical_cpus) VALUES('p', 'r', 'git', ?, ?, ?, ?, 'run', ?, ?)",
        (t_end - wall, t_end, wall * 1000, outcome, busy, cpus)).lastrowid
    con.execute("INSERT INTO run_meta(run_id, repo, wall_s, steps, receipt, ingest_status) VALUES(?, ?, ?, ?, ?, 'complete')",
                (rid, repo, wall, json.dumps(steps or []), receipt))
    con.executemany("INSERT INTO tests(run_id, test, outcome, seconds, file) VALUES(?, ?, ?, ?, ?)",
                    [(rid, t, o, s, file) for t, o, s in tests])
    con.commit()
    return rid


def pytest_pair(con, before_s, after_s, **kw):
    """Two checks of one repository whose only step is pytest."""
    first = check(con, steps=[{"name": "pytest", "seconds": before_s}], wall=before_s + 1, t_end=1000.0, **{
        k[7:]: v for k, v in kw.items() if k.startswith("before_")})
    second = check(con, steps=[{"name": "pytest", "seconds": after_s}], wall=after_s + 1, t_end=2000.0, **{
        k[6:]: v for k, v in kw.items() if k.startswith("after_")})
    return first, second


def test_the_real_pair_helped_on_the_pytest_step():
    con = store.connect()
    n = check(con, steps=REAL_BEFORE, wall=71.0, t_end=1000.0)
    m = check(con, steps=REAL_AFTER, wall=2.3, t_end=2000.0, tests=((TEST, "pass", 0.0),))
    v = run_compare.verdict(con, n, m)
    assert v["verdict"] == "helped" and v["metric"] == "step:pytest", v
    assert (v["before_s"], v["after_s"], v["delta_s"]) == (69.268, 0.697, -68.571), v
    assert v["share"] == -0.9899 and v["runs"] == [n, m] and v["load"] is None, v
    assert v["basis"] == "step pytest 69.3 → 0.7 s (−99 %)", v["basis"]
    d = run_compare.build(con, n, m)
    assert d["verdict"] == v and d["tests_available"] is True, d
    assert [s["name"] for s in d["steps"]] == ["ruff", "hygiene", "pytest"], d["steps"]
    assert d["steps"][2] == {"name": "pytest", "before_s": 69.268, "after_s": 0.697, "delta_s": -68.571}, d["steps"]
    assert d["wall"] == {"before_s": 71.0, "after_s": 2.3, "delta_s": -68.7}, d["wall"]
    assert d["totals"]["tests_before"] == 1 and d["totals"]["shared"] == 1  # the existing fields stay
    text = run_compare.render(d)
    assert "Steps (" in text and "pytest: 69.3 → 0.7 s (-68.6)" in text, text
    assert "ruff:" not in text and "hygiene:" not in text, text  # 0.1 s and 0 s are no change
    assert text.rstrip().splitlines()[-1] == "Verdict: helped — step pytest 69.3 → 0.7 s (−99 %)", text
    con.close()


def test_the_verdict_reaches_the_cli_json_and_text(capsys):
    con = store.connect()
    n = check(con, steps=REAL_BEFORE, wall=71.0)
    m = check(con, steps=REAL_AFTER, wall=2.3, t_end=2000.0)
    con.close()
    assert cli.main(["report", "--compare", str(n), str(m), "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["verdict"]["verdict"] == "helped" and d["tests_available"] is True, d
    assert {"steps", "wall", "load", "files", "totals", "threshold"} <= d.keys(), d.keys()
    assert cli.main(["report", "--compare", str(n), str(m)]) == 0
    assert capsys.readouterr().out.rstrip().splitlines()[-1].startswith("Verdict: helped — step pytest")


def test_a_change_within_noise_is_not_visible():
    con = store.connect()
    for before_s, after_s in ((60.0, 55.0), (0.5, 0.9), (60.0, 66.0)):  # -8 %, a 0.4 s change, +10 %
        n, m = pytest_pair(con, before_s, after_s)
        v = run_compare.verdict(con, n, m)
        assert v["verdict"] == "not visible", (before_s, after_s, v)
    n, m = pytest_pair(con, 10.0, 14.0)  # +40 % and 4 s
    assert run_compare.verdict(con, n, m)["verdict"] == "worse"
    n, m = pytest_pair(con, 0.5, 0.2)  # -60 % but 0.3 s: below the 1 s floor
    assert run_compare.verdict(con, n, m)["verdict"] == "not visible"
    con.close()


def test_a_red_check_after_a_green_one_is_worse_even_when_it_is_faster():
    con = store.connect()
    n, m = pytest_pair(con, 60.0, 5.0, after_outcome="fail")
    v = run_compare.verdict(con, n, m)
    assert v["verdict"] == "worse" and any("failed" in note for note in v["notes"]), v
    con.close()


def test_one_side_under_load_needs_a_gain_of_half():
    con = store.connect()
    # 30 % gain: helped on an idle machine, not visible when only the after check ran under load (6 of 10 CPUs busy)
    n, m = pytest_pair(con, 100.0, 70.0)
    assert run_compare.verdict(con, n, m)["verdict"] == "helped"
    n, m = pytest_pair(con, 100.0, 70.0, after_busy=6.0, after_cpus=10)
    v = run_compare.verdict(con, n, m)
    assert v["verdict"] == "not visible" and v["load"] == {"before": None, "after": 0.6}, v
    assert any("under load" in note and "50 %" in note and "20 %" in note for note in v["notes"]), v["notes"]
    # a 60 % gain survives it; both checks under load keep the usual 20 %
    n, m = pytest_pair(con, 100.0, 40.0, before_busy=1.0, before_cpus=10, after_busy=6.0, after_cpus=10)
    assert run_compare.verdict(con, n, m)["verdict"] == "helped"
    n, m = pytest_pair(con, 100.0, 70.0, before_busy=7.0, before_cpus=10, after_busy=6.0, after_cpus=10)
    v = run_compare.verdict(con, n, m)
    assert v["verdict"] == "helped" and not v["notes"], v
    con.close()


def test_another_repository_unfinished_or_unknown_checks_are_insufficient_data():
    con = store.connect()
    n = check(con, repo="repo-a", steps=REAL_BEFORE)
    other = check(con, repo="repo-b", steps=REAL_AFTER)
    v = run_compare.verdict(con, n, other)
    assert v["verdict"] == "insufficient data" and "repositor" in v["basis"] and v["notes"], v
    running = check(con, outcome="running", steps=REAL_AFTER)
    assert run_compare.verdict(con, n, running)["verdict"] == "insufficient data"
    assert run_compare.verdict(con, n, 999)["verdict"] == "insufficient data"
    # a metric one side lacks
    m = check(con, steps=[{"name": "ruff", "seconds": 1.0}])
    v = run_compare.verdict(con, n, m, "step:pytest")
    assert v["verdict"] == "insufficient data" and "pytest" in v["notes"][0], v
    assert run_compare.verdict(con, n, m)["metric"] == "step:ruff"  # without a metric: the steps both have
    con.close()


def test_without_per_test_results_the_steps_and_the_wall_time_are_compared(capsys):
    con = store.connect()
    n = check(con, steps=REAL_BEFORE, wall=71.0, tests=())
    m = check(con, steps=REAL_AFTER, wall=2.3, t_end=2000.0, tests=())
    d = run_compare.build(con, n, m)
    assert d["tests_available"] is False and d["files"] == [] and d["verdict"]["verdict"] == "helped", d
    text = run_compare.render(d)
    assert "by steps and wall time only" in text and "Tests:" not in text and "Verdict: helped" in text, text
    # the sum of test times is the metric when there are no steps; the wall time when there are neither
    a = check(con, steps=[], wall=50.0, tests=((TEST, "pass", 40.0),))
    b = check(con, steps=[], wall=20.0, t_end=2000.0, tests=((TEST, "pass", 12.0),))
    v = run_compare.verdict(con, a, b)
    assert v["metric"] == "tests_total" and v["verdict"] == "helped" and v["basis"].startswith("summed test time"), v
    c = check(con, steps=[], wall=50.0, tests=())
    e = check(con, steps=[], wall=20.0, t_end=2000.0, tests=())
    assert run_compare.verdict(con, c, e)["metric"] == "wall"
    # nothing to compare at all: the old refusal
    f = check(con, steps=[], tests=())
    try:
        run_compare.build(con, c, f)
    except ValueError as exc:
        assert "per-test" in str(exc), exc
    else:
        raise AssertionError("expected ValueError")
    con.close()


def test_after_junit_s_of_the_project_receipt_is_compared(tmp_path):
    def receipt(name, after_junit):
        path = tmp_path / name
        path.write_text(json.dumps({"steps": [{"name": "pytest", "duration_s": 1, "after_junit_s": after_junit}]}),
                        encoding="utf-8")
        return str(path)

    con = store.connect()
    n = check(con, steps=REAL_BEFORE, wall=71.0, receipt=receipt("a.json", 68.0))
    m = check(con, steps=[*REAL_AFTER[:2], {"name": "pytest", "seconds": 0.697, "after_junit_s": 0.1}], wall=2.3,
              t_end=2000.0, receipt=receipt("b.json", 9.9))
    d = run_compare.build(con, n, m)
    extra = d["steps"][2]["extra"]["after_junit_s"]
    # the step's own value wins over the receipt file; the file fills in where run_meta.steps lacks it
    assert extra == {"before_s": 68.0, "after_s": 0.1, "delta_s": -67.9}, extra
    assert "after JUnit 68.0 → 0.1 s" in run_compare.render(d)
    con.close()


def failing_history(con, fails_before, total_before, fails_after, total_after, since=5000.0, repo="repo-a"):
    for i in range(total_before):
        check(con, repo=repo, t_end=since - 1000 + i, outcome="fail" if i < fails_before else "pass",
              tests=((TEST, "fail" if i < fails_before else "pass", 0.1), ("tests.test_b::test_y", "pass", 0.1)))
    for i in range(total_after):
        check(con, repo=repo, t_end=since + 10 + i, outcome="fail" if i < fails_after else "pass",
              tests=((TEST, "fail" if i < fails_after else "pass", 0.1),))
    return since


def test_failure_count_helped_when_the_failures_stop():
    con = store.connect()
    since = failing_history(con, 3, 10, 0, 5)
    check(con, repo="repo-b", t_end=since + 1, outcome="fail", tests=((TEST, "fail", 0.1),))  # another repository
    check(con, t_end=since + 2, outcome="fail", tests=(("tests.other::test_z", "fail", 0.1),))  # another test
    d = run_compare.failure_count(con, "repo-a", [TEST], since)
    assert d["verdict"] == "helped" and d["before"] == {"checks": 10, "failed": 3}, d
    assert d["after"] == {"checks": 5, "failed": 0} and "3 failed of 10" in d["basis"], d
    con.close()


def test_failure_count_needs_enough_checks_after_and_a_failure_before():
    con = store.connect()
    since = failing_history(con, 3, 10, 0, 3)
    d = run_compare.failure_count(con, "repo-a", [TEST], since)
    assert d["verdict"] == "insufficient data" and d["after"]["checks"] == 3 and d["notes"], d
    assert run_compare.failure_count(con, "repo-a", [TEST], since, after_min=3)["verdict"] == "helped"
    con.close()
    # a test that never failed before cannot be said to have been fixed
    con = store.connect()
    since = failing_history(con, 0, 10, 0, 6, repo="repo-c")
    d = run_compare.failure_count(con, "repo-c", [TEST], since)
    assert d["verdict"] == "not visible" and d["before"]["failed"] == 0 and d["notes"], d
    con.close()


def test_failure_count_worse_not_visible_and_the_window_of_before_checks():
    con = store.connect()
    since = failing_history(con, 2, 20, 3, 6)  # 2 of 20, but the last 10 hold none of them: the window is the last 10
    d = run_compare.failure_count(con, "repo-a", [TEST], since)
    assert d["before"] == {"checks": 10, "failed": 0}, d
    con.close()
    con = store.connect()
    since = failing_history(con, 2, 10, 3, 6, repo="repo-w")  # 20 % before, 50 % after
    assert run_compare.failure_count(con, "repo-w", [TEST], since)["verdict"] == "worse"
    con.close()
    con = store.connect()
    since = failing_history(con, 5, 10, 3, 6, repo="repo-n")  # 50 % before, 50 % after
    assert run_compare.failure_count(con, "repo-n", [TEST], since)["verdict"] == "not visible"
    con.close()


def test_failure_count_names_match_a_test_id_a_file_or_a_class_prefix():
    con = store.connect()
    for name in (TEST, "tests/test_a.py", "tests.test_a"):
        assert run_compare.failure_count(con, "repo-a", [name], 5000.0)["before"]["checks"] == 0
    check(con, t_end=100.0, outcome="fail", tests=((TEST, "fail", 0.1),), file="tests/test_a.py")
    for name in (TEST, "tests/test_a.py", "tests.test_a"):
        assert run_compare.failure_count(con, "repo-a", [name], 5000.0)["before"] == {"checks": 1, "failed": 1}, name
    assert run_compare.failure_count(con, "repo-a", ["tests.test"], 5000.0)["before"]["checks"] == 0  # no half names
    assert run_compare.failure_count(con, "repo-a", [], 5000.0)["verdict"] == "insufficient data"
    con.close()

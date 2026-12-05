"""1.8.3: a red check whose failures are asserts on measured real time against a fixed bound is named so: the receipt's
signal line and the speed report (advisor input) say that machine load can turn such a test red with no defect.
The messages are shaped like failures recorded in a real project."""

import time

from test_long_checks import git, record, repo

from aiefficiency.results import realtime_bound

GRACE = "AssertionError: 6.034174300002633\nassert (106865.9852518 - 106859.9510775) < 5.4"
JOB = ("assert (608952.741628 - 608888.251057) < 30\n +  where 608952.741628 = <built-in function monotonic>()\n"
       " +    where <built-in function monotonic> = time.monotonic")
CLOCK_NAMED = "assert 6.034 < 5.4\n +  where 6.034 = elapsed(<built-in function perf_counter>)"


def test_real_time_asserts_are_recognised():
    assert realtime_bound(GRACE) and realtime_bound(JOB) and realtime_bound(CLOCK_NAMED)
    assert realtime_bound("assert (1733400000.25 - 1733399990.5) <= 9.5")  # time.time() readings


def test_ordinary_failures_are_not():
    for message in ("assert 27 == 26", "assert [] == [5]", "assert False\n +  where False = any(<generator>)",
                    "assert 4 < 3", "assert 0.75 < 0.5",
                    "assert 25.099999999999998 <= 25.0",  # a fake-clock deadline (24.9 + 0.2)
                    "assert (25.0 - 0.0) < 5",  # a fake clock starts near zero
                    "AssertionError: 6.03", "", None):
        assert not realtime_bound(message), message


def _xml(message):
    return message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "&#10;")


def test_red_check_names_the_real_time_bound_in_its_signals_and_speed_report(tmp_path):
    from aiefficiency import speed, store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    cases = [("tests.test_dev", "test_grace_counts_from_the_first_command", "fail", 6.1, _xml(GRACE)),
             ("tests.test_api", "test_a", "pass", 0.4, "")]
    red, lines = record(p, tmp_path, 1, "a", tree, cases, now - 100, session="lead")
    text = "\n".join(lines)
    assert "1 failed test(s) compare measured real time with a fixed bound" in text, text
    assert "test_grace_counts_from_the_first_command" in text
    con = store.connect()
    report = speed.render_markdown(speed.analyse(con, red, 420), "t")
    con.close()
    assert "Real-time bound under load: test_grace_counts_from_the_first_command compare measured" in report, report


def test_red_check_with_an_ordinary_assert_gets_no_hint(tmp_path):
    from aiefficiency import speed, store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    cases = [("tests.test_api", "test_a", "fail", 0.4, "assert 27 == 26"), ("tests.test_b", "test_b", "pass", 0.3, "")]
    red, lines = record(p, tmp_path, 1, "a", tree, cases, time.time() - 100, session="lead")
    assert not any("real time" in ln for ln in lines), lines
    con = store.connect()
    report = speed.render_markdown(speed.analyse(con, red, 420), "t")
    con.close()
    assert "Real-time bound" not in report

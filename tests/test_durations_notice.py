"""A long finished check reports test durations once a day per repository and session."""

import time

from test_long_checks import commit, git, record, repo


def cases():
    slow = [("tests.test_copies", f"test_slow{i}", "pass", 100.0, "") for i in range(3)]
    return slow + [("tests.test_b", f"test_fast{i}", "pass", 1.0, "") for i in range(100)]


def test_a_long_check_gets_one_durations_line_with_the_report_commands(tmp_path):
    p = repo(tmp_path)  # the receipt of record() says 610 s: above the default 10 minutes
    rid, lines = record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time(), workers=4)
    text = "\n".join(lines)
    assert "This check took 10.2 min for 103 tests" in text, text
    assert "4 workers busy 16% of it" in text, text  # 400 s of tests / (610 s x 4 workers)
    assert "test_copies 75.0%, test_b.py 25.0%" in text and "3 tests of 10 s and more take 75.0%" in text, text
    assert "a slow set would cut about 1 min" in text, text  # 300 s / 4 workers
    # 1.7.5: the project runner --full runs -m "not slow", so a slow set is less coverage, not a faster check.
    assert "this check would stop running them: an owner decision on coverage, not a speed-up" in text, text
    assert f"aieff report --durations --run {rid}" in text and f"aieff report --speed --run {rid}" in text, text


def test_the_line_comes_once_a_day_per_project_and_stays_on_its_own_receipt(tmp_path):
    from aiefficiency import signals, store

    p = repo(tmp_path)
    first, _ = record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time() - 60, workers=4)
    tree = commit(p, "other.py", "Y = 2\n")
    _, lines = record(p, tmp_path, 2, "a", tree, cases(), time.time(), workers=4)
    assert not any("This check took" in line for line in lines), lines
    con = store.connect()
    assert first is not None
    again = signals.note_lines(signals.notes_of(con, first))  # `aieff result` of the first check still shows it
    con.close()
    assert any("This check took" in line for line in again), again


def test_once_a_day_counts_all_worktrees_of_a_repository_and_another_repository_gets_its_own(tmp_path):
    """Linked worktrees have distinct project IDs but share a repository limit."""
    from aiefficiency import store

    p = repo(tmp_path)
    first, _ = record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time() - 60, workers=4)
    con = store.connect()
    con.execute("UPDATE runs SET project='another-worktree' WHERE id=?", (first,))
    con.close()
    _, lines = record(p, tmp_path, 2, "a", commit(p, "other.py", "Y = 2\n"), cases(), time.time(), workers=4)
    assert not any("This check took" in line for line in lines), lines
    q = repo(tmp_path / "second")
    _, lines = record(q, tmp_path, 3, "a", git(q, "rev-parse", "HEAD^{tree}"), cases(), time.time(), workers=4)
    assert any("This check took" in line for line in lines), lines


def test_another_session_in_the_same_repository_gets_its_own_line(tmp_path):
    """A different session can get its own notice in the same repository."""
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    record(p, tmp_path, 1, "a", tree, cases(), time.time() - 120, workers=4, session="maintenance")
    _, lines = record(p, tmp_path, 2, "a", tree, cases(), time.time() - 60, workers=4, session="lead")
    assert any("This check took" in line for line in lines), lines
    _, lines = record(p, tmp_path, 3, "a", tree, cases(), time.time(), workers=4, session="lead")
    assert not any("This check took" in line for line in lines), lines


def test_the_durations_report_names_the_coverage_cost_of_a_slow_set(tmp_path):
    from aiefficiency import report, store

    p = repo(tmp_path)
    rid, _ = record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time(), workers=4)
    con = store.connect()
    text = report.render_durations(report.durations(con, rid))
    con.close()
    assert "moving them to a slow set would cut about" in text and "an owner decision on coverage" in text, text


def test_a_short_check_and_a_project_that_turned_it_off_get_no_line(tmp_path):
    p = repo(tmp_path)
    (p / ".aiefficiency.toml").write_text("[signals]\nlong_check_minutes = 20\n", encoding="utf-8")
    _, lines = record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time(), workers=4)
    assert not any("This check took" in line for line in lines), lines
    (p / ".aiefficiency.toml").write_text("[signals]\ndurations_notice = false\n", encoding="utf-8")
    _, lines = record(p, tmp_path, 2, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time(), workers=4)
    assert not any("This check took" in line for line in lines), lines


def test_a_wrong_switch_value_is_a_configuration_error(tmp_path):
    from aiefficiency import config

    p = repo(tmp_path)
    (p / ".aiefficiency.toml").write_text('[signals]\ndurations_notice = "yes"\n', encoding="utf-8")
    assert "durations_notice" in config.load(str(p)).error

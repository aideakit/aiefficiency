"""F-26 (audit 02.12.2026): the per-test table (tests) held 224 844 rows, 68.6 MiB of a 98 MB state database, after
three days; at that rate the 30-day retention keeps about 2 million rows. The daily gc now drops fast passes of runs
older than store.PASS_KEEP_DAYS and slow passes older than store.SLOW_PASS_KEEP_DAYS, keeps failures and skips for
RETENTION_DAYS and keeps every row of a test that still has a failure on record. Each reader must give the same answer
from the thinned table: common cause, the card's open shared failures, unstable tests and the durations report."""

import json
import os
import time

from test_long_checks import V38, commit, git, junit, repo

DAY = 86400.0


def record(p, tmp_path, n, branch, tree, cases, t_end):
    """A finished `aieff run` receipt (the project runner format) whose junit and receipt were written during the run, as
    test_long_checks.record does, but dated so that runs days in the past import (results._overlap reads mtimes)."""
    from aiefficiency import checkrun, config, store

    j = tmp_path / f"r{n}.junit.xml"
    junit(j, cases)
    rec = tmp_path / f"r{n}.json"
    rec.write_text(json.dumps({"tree": tree, "branch": branch, "clean": True, "tree_changed_during_run": False,
                               "pytest": {"junit": [str(j)]}, "workers": 8, "steps": [{"name": "pytest", "duration_s": 600}],
                               "duration_s": 610, "python": {"packages_sha256": "pk"}}), encoding="utf-8")
    log = tmp_path / f"r{n}.log"
    log.write_text(f"RED tree={tree[:7]}; receipt={rec}\n", encoding="utf-8")
    for f in (j, rec, log):
        os.utime(f, (t_end - 5, t_end - 5))
    con = store.connect()
    rid = con.execute(
        "INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, agent, fp_pre, "
        "fp_post, t_start, t_end, duration_ms, outcome, source, out_file) VALUES(?, ?, 'git', ?, 'run_checks --changed', "
        "'run_checks --changed', 'run_checks --changed', 0, 'claude', 's', '', 'g:x', 'g:x', ?, ?, 610000, ?, 'run', ?)",
        (project_id(p), str(p), str(p), t_end - 610, t_end, "fail" if any(c[2] == "fail" for c in cases) else "pass",
         str(log))).lastrowid
    checkrun.analyse(con, rid, config.load(str(p)))
    assert tuple(con.execute("SELECT ingest_status, ingest_detail FROM run_meta WHERE run_id=?", (rid,)).fetchone()) == (
        "complete", None)
    con.close()
    return rid


def project_id(p):
    from aiefficiency.paths import project_id as pid

    return pid(str(p))


def case(name, outcome, seconds, cls="tests.test_b"):
    return (cls, name, outcome, seconds, V38 if outcome == "fail" else "")


def readers(con, p, ids, now):
    from aiefficiency import report, signals

    return {
        "common": signals.common_cause(con, ids["b_old"], 48),
        "card_open": signals.card_line(con, str(p), 6 * 24, now - 4.85 * DAY),
        "card_now": signals.card_line(con, str(p), 6 * 24, now),
        "slowest": report.durations(con, None, str(p), 7)["slowest_tests"][0],
    }


def test_gc_thins_old_passes_and_every_reader_keeps_its_answer(tmp_path, monkeypatch):
    from aiefficiency import signals, store

    pruning, prune = {"on": False}, store.prune_tests  # build the full history first: imports prune too
    monkeypatch.setattr(store, "prune_tests", lambda *a, **k: prune(*a, **k) if pruning["on"] else 0)

    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    t2 = commit(p, "other.py", "Y = 2\n")  # another branch's change; the tests' code is the same
    t3 = commit(p, "other.py", "Y = 3\n")
    now = time.time()
    shared = [case("test_a", "fail", 0.4, "tests.test_api"), case("test_d", "fail", 0.3)]
    fixed = [case("test_a", "pass", 0.4, "tests.test_api"), case("test_d", "pass", 0.3)]
    ids = {
        # beyond SLOW_PASS_KEEP_DAYS: even the slow pass goes
        "ancient": record(p, tmp_path, 0, "a", t1, [case("test_slow", "pass", 30.0), case("test_c", "pass", 0.2)],
                          now - 10 * DAY),
        # the same failures on two branches, fixed by a later check: the card needs that later pass
        "a_old": record(p, tmp_path, 1, "a", t1, [*shared, case("test_b", "pass", 0.3), case("test_slow", "pass", 30.0),
                                                  case("test_c", "pass", 0.2)], now - 5 * DAY),
        "b_old": record(p, tmp_path, 2, "b", t2, [*shared, case("test_b", "pass", 0.3), case("test_c", "pass", 0.2)],
                        now - 4.9 * DAY),
        "fixed": record(p, tmp_path, 3, "c", t2, [*fixed, case("test_b", "pass", 0.3), case("test_skip", "skip", 0.0)],
                        now - 4.8 * DAY),
        # within PASS_KEEP_DAYS: everything stays
        "recent1": record(p, tmp_path, 4, "a", t1, [case("test_c", "pass", 0.2), case("test_slow", "pass", 30.0)], now - DAY),
        "recent2": record(p, tmp_path, 5, "a", t1, [case("test_c", "pass", 0.2), case("test_b", "pass", 0.3)], now - 0.5 * DAY),
    }
    con = store.connect()
    before = readers(con, p, ids, now)
    assert before["common"] and before["card_open"] and before["card_now"] is None, before
    assert before["slowest"]["test"].endswith("::test_slow") and before["slowest"]["seconds"] == 30.0, before
    total = con.execute("SELECT COUNT(*) FROM tests").fetchone()[0]
    pruning["on"] = True

    counts = store.gc(con, force=True)

    def rows(name):
        return sorted((r[0].split("::")[-1], r[1]) for r in con.execute(
            "SELECT test, outcome FROM tests WHERE run_id=?", (ids[name],)))

    assert rows("ancient") == []
    assert rows("a_old") == [("test_a", "fail"), ("test_d", "fail"), ("test_slow", "pass")]  # fast passes went
    assert rows("b_old") == [("test_a", "fail"), ("test_d", "fail")]
    assert rows("fixed") == [("test_a", "pass"), ("test_d", "pass"), ("test_skip", "skip")]  # failures on record: kept
    assert rows("recent1") == [("test_c", "pass"), ("test_slow", "pass")]
    assert rows("recent2") == [("test_b", "pass"), ("test_c", "pass")]
    assert counts["tests_pass"] == 7 and con.execute("SELECT COUNT(*) FROM tests").fetchone()[0] == total - 7, counts
    assert readers(con, p, ids, now) == before
    assert store.gc(con, force=True)["tests_pass"] == 0
    con.close()

    # test_c fails for the first time on a new state after the daily gc: its passes of the last PASS_KEEP_DAYS still
    # make it an unstable-test candidate
    new = record(p, tmp_path, 6, "d", t3, [case("test_c", "fail", 0.2), case("test_b", "pass", 0.3)], now - 60)
    con = store.connect()
    u = signals.unstable(con, new)
    con.close()
    seen = [i for i in u["history"] + u["soft"] if i["test"].endswith("::test_c")]
    assert seen and seen[0]["passes"] == 2 and seen[0]["latest"] == ids["recent2"], u


def _old_runs(con, sizes, age_days):
    """Runs of age_days with `n` fast passes each (tests that never failed): what the retention drops first."""
    ids = []
    for k, n in enumerate(sizes):
        t0 = time.time() - age_days * DAY + k
        rid = con.execute("INSERT INTO runs(project, t_start, t_end, outcome) VALUES('old', ?, ?, 'pass')",
                          (t0, t0 + 1)).lastrowid
        con.executemany("INSERT INTO tests(run_id, test, outcome, seconds) VALUES(?,?,'pass',0.1)",
                        [(rid, f"tests.test_old::test_{i}") for i in range(n)])
        ids.append(rid)
    return ids


def _left(con, ids):
    return [con.execute("SELECT COUNT(*) FROM tests WHERE run_id=?", (i,)).fetchone()[0] for i in ids]


def _old_indexes(con):
    """A database of 1.3.0-1.4.8: tests_run(run_id) and tests_test(test, outcome)."""
    con.execute("DROP INDEX tests_run_test")
    con.execute("DROP INDEX tests_fail")
    con.execute("CREATE INDEX tests_run ON tests(run_id)")
    con.execute("CREATE INDEX tests_test ON tests(test, outcome)")


def _indexes(con):
    return sorted(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tests'"))


def test_each_import_removes_at_most_its_own_size_or_2000_old_rows_oldest_first(tmp_path):
    from aiefficiency import store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    con = store.connect()
    old = _old_runs(con, [1500, 1500, 1500], 5)
    con.close()
    record(p, tmp_path, 1, "a", tree, [case("test_b", "pass", 0.3)], time.time() - 60)
    con = store.connect()
    assert _left(con, old) == [0, 1000, 1500]  # max(1 row imported, IMPORT_PRUNE_MIN=2000), oldest run first
    con.close()
    record(p, tmp_path, 2, "a", tree, [case(f"test_{i}", "pass", 0.01) for i in range(2500)], time.time() - 30)
    con = store.connect()
    assert _left(con, old) == [0, 0, 0]  # 2 500 rows imported: up to 2 500 removed
    assert con.execute("SELECT COUNT(*) FROM tests WHERE run_id NOT IN (?,?,?)", old).fetchone()[0] == 2501
    con.close()


def test_daily_gc_prunes_at_most_gc_prune_max_rows(tmp_path, monkeypatch):
    from aiefficiency import store

    con = store.connect()
    old = _old_runs(con, [500, 500], 5)
    monkeypatch.setattr(store, "GC_PRUNE_MAX", 700)
    counts = store.gc(con)
    assert counts["tests_pass"] == 700 and _left(con, old) == [0, 300], counts
    assert "tests_indexes" not in counts
    con.close()


def test_hooks_never_convert_or_prune_an_old_database_and_aieff_gc_converts_it(tmp_path):
    """Until `aieff gc` or `aieff deploy` converts it, a database with the 1.3.0-1.4.8 indexes is used as it is: the
    daily gc and the JUnit import (hook paths) neither change the indexes nor delete with the old, slow ones."""
    from aiefficiency import store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    con = store.connect()
    _old_indexes(con)
    old = _old_runs(con, [300], 5)
    assert store.gc(con)["tests_pass"] == 0
    con.close()
    record(p, tmp_path, 1, "a", tree, [case("test_b", "pass", 0.3)], time.time() - 60)
    con = store.connect()
    assert _indexes(con) == ["tests_run", "tests_test"] and _left(con, old) == [300]
    con.close()

    con = store.connect()
    counts = store.gc(con, force=True)  # `aieff gc`
    assert counts["tests_indexes"]["converted"] and counts["tests_pass"] == 300, counts
    assert _indexes(con) == ["tests_fail", "tests_run_test"] and _left(con, old) == [0]
    assert con.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION == 9
    assert not con.in_transaction
    plan = " ".join(r[3] for r in con.execute(
        "EXPLAIN QUERY PLAN SELECT test FROM tests WHERE run_id=? AND outcome='fail'", (old[0],)))
    assert "tests_fail" in plan, plan
    assert store.gc(con, force=True)["tests_indexes"] == {"converted": False}
    con.close()


def test_deploy_converts_the_active_database(tmp_path):
    from aiefficiency import install, store

    state = tmp_path / "state"
    state.mkdir()
    con = store.connect(state / "aieff.sqlite3")
    _old_indexes(con)
    _old_runs(con, [10], 5)
    con.close()
    result = install._convert_tests(state)
    assert result["converted"] and result["pruned"] == 10, result
    con = store.connect(state / "aieff.sqlite3")
    assert _indexes(con) == ["tests_fail", "tests_run_test"]
    con.close()
    assert install._convert_tests(tmp_path / "none") == "no database"

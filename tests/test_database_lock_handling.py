"""In one day's log, 45 `database is locked` errors in hooks, every one of them the insert of the `seen` duplicate guard at the
start of the hook, each while a JUnit import held the writer lock for 8-38 s (one to two test rows). A copy of the
database showed the import's SQL takes ~50 ms warm but reads ~4 300 pages on a fresh connection, all under the lock:
the overlap scan of runs and the retention pick of prune_tests.

Here: a hook whose guard meets a busy database still records its check once, and the import keeps the pick of the
retention outside its transaction. Outcomes and counts only, no real-time bounds."""

import sqlite3
import threading

from conftest import Agent

from aiefficiency import store


class HeldWriter:
    """A second writer that holds the SQLite writer lock until the hook's guard has met it (no timing involved)."""

    def __init__(self):
        self.taken, self.release = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._hold, daemon=True)

    def _hold(self):
        con = sqlite3.connect(str(store.db_path()), isolation_level=None)
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT OR REPLACE INTO seen(tool_use_id, kind, t) VALUES('other-writer', 'post', 0)")
        self.taken.set()
        self.release.wait(30)
        con.execute("COMMIT")
        con.close()

    def __enter__(self):
        self.thread.start()
        assert self.taken.wait(30)
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(30)


def _busy_guard(monkeypatch):
    """Count the guards that met a busy database; the held writer lets go as soon as one did."""
    original, met = store.first_time, []

    def first_time(con, key, kind):
        result = original(con, key, kind)
        if result is None:
            met.append(kind)
            for writer in HeldWriter.active:
                writer.release.set()
        return result

    monkeypatch.setattr(store, "first_time", first_time)
    monkeypatch.setattr(store, "SEEN_BUSY_MS", 0, raising=False)
    return met


HeldWriter.active = []


def _held():
    writer = HeldWriter()
    HeldWriter.active[:] = [writer]
    return writer


def _errors():
    path = store.state_dir() / "errors.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_guard_on_a_busy_database_neither_loses_nor_doubles_the_check(project, monkeypatch):
    met = _busy_guard(monkeypatch)
    store.connect().close()
    agent = Agent(project)
    command = "python -m pytest -q"
    with _held():
        pre = agent.pre(command)
    with _held():
        again = agent.call({**agent._base("PreToolUse"), "tool_name": "Bash", "tool_use_id": agent.last_id,
                            "tool_input": {"command": command}})
    with _held():
        post = agent.post(command, stdout="1 passed in 0.1s")
    with _held():
        post_again = agent.post(command, stdout="1 passed in 0.1s")

    assert met == ["pre", "pre", "post", "post"]  # every guard met the other writer
    assert pre[1] == "allow" and again[1] == "duplicate"
    assert post[1].startswith("recorded-pass") and post_again[1] == "duplicate"
    con = store.connect()
    rows = con.execute("SELECT outcome FROM runs WHERE tool_use_id=?", (agent.last_id,)).fetchall()
    con.close()
    assert [r["outcome"] for r in rows] == ["pass"]
    assert "database is locked" not in _errors()


def test_guard_returns_none_only_for_a_busy_database(project, monkeypatch):
    monkeypatch.setattr(store, "SEEN_BUSY_MS", 0, raising=False)
    con = store.connect()
    assert store.first_time(con, "call-1", "pre") is True
    assert store.first_time(con, "call-1", "pre") is False
    writer = HeldWriter()
    with writer:
        assert store.first_time(con, "call-2", "pre") is None
        assert int(con.execute("PRAGMA busy_timeout").fetchone()[0]) == 2000  # the connection's own wait is restored
    assert store.first_time(con, "call-2", "pre") is True
    con.close()


def test_prune_picks_outside_the_writer_lock_and_keeps_a_test_that_failed_since(project):
    """The pick reads without the lock; a failure recorded between the pick and the delete keeps that test's passes,
    and rows past the retention go whatever their outcome."""
    import time

    con = store.connect()
    now = time.time()
    old = con.execute("INSERT INTO runs(project, t_start, t_end, outcome) VALUES('p', ?, ?, 'pass')",
                      (now - 5 * 86400, now - 5 * 86400)).lastrowid
    expired = con.execute("INSERT INTO runs(project, t_start, t_end, outcome) VALUES('p', ?, ?, 'fail')",
                          (now - (store.RETENTION_DAYS + 1) * 86400, now - (store.RETENTION_DAYS + 1) * 86400)).lastrowid
    con.executemany("INSERT INTO tests(run_id, test, outcome, seconds) VALUES(?,?,?,0.01)",
                    [(old, "t_keep", "pass"), (old, "t_go", "pass"), (expired, "t_old_fail", "fail")])
    picked = []
    real = con.execute

    class Spy:
        """Records whether a transaction was open at the pick, and records a failure of t_keep right after it."""

        def execute(self, sql, args=()):
            cur = real(sql, args)
            if not sql.startswith("SELECT rowid"):
                return cur
            picked.append(con.in_transaction)
            rows = cur.fetchall()
            real("INSERT INTO tests(run_id, test, outcome) VALUES(?, 't_keep', 'fail')", (expired + 100,))
            return type("Rows", (), {"fetchall": lambda self: rows})()

    assert store.prune_tests(Spy(), 10, now) == 2
    left = sorted((r[0], r[1]) for r in con.execute("SELECT run_id, test FROM tests"))
    con.close()
    assert picked == [False]
    assert left == [(old, "t_keep"), (expired + 100, "t_keep")]


def test_junit_import_prunes_after_its_transaction(project, monkeypatch, tmp_path):
    from test_long_checks import git, repo
    from test_tests_table_retention import case, record

    seen = []
    real = store.prune_tests
    monkeypatch.setattr(store, "prune_tests", lambda con, *a, **k: (seen.append(con.in_transaction), real(con, *a, **k))[1])
    p = repo(tmp_path)
    import time

    record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), [case("test_b", "pass", 0.3)], time.time() - 60)
    assert seen == [False]


def test_prune_past_its_budget_keeps_the_rows_and_releases_the_connection(project):
    """1.10.0: a spent budget interrupts the retention pick (a cold pick inside a post hook once took 6 s on a loaded
    machine), the rows stay for the next import or the daily gc, and the connection works as before. No real-time
    bound: the budget is already spent."""
    import time

    con = store.connect()
    now = time.time()
    expired = con.execute("INSERT INTO runs(project, t_start, t_end, outcome) VALUES('p', ?, ?, 'pass')",
                          (now - (store.RETENTION_DAYS + 1) * 86400, now - (store.RETENTION_DAYS + 1) * 86400)).lastrowid
    con.executemany("INSERT INTO tests(run_id, test, outcome, seconds) VALUES(?,?,'pass',0.01)",
                    [(expired, f"t{i}") for i in range(50)])
    assert store.prune_tests(con, 100, now, budget_s=-1) == 0
    assert con.execute("SELECT COUNT(*) FROM tests").fetchone()[0] == 50  # the handler is gone: this read is not cut
    assert store.prune_tests(con, 100, now) == 50
    con.close()

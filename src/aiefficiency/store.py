"""SQLite runtime store shared by all sessions and subagents (WAL, short busy timeout).

Holds only what AIEFFICIENCY itself records: verification runs, signals, repeat streaks,
per-context counters and hook timings. Rows older than the retention period are
expired by `gc()` (at most once a day, from SessionStart, or `aieff gc`).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from .paths import state_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, project TEXT, root TEXT, kind TEXT, cwd TEXT, cmd_key TEXT, base_key TEXT, loose_key TEXT,
  windowed INTEGER, client TEXT, session TEXT, agent TEXT, tool_use_id TEXT,
  fp_pre TEXT, fp_post TEXT, fp_desc TEXT, t_start REAL, t_end REAL, duration_ms INTEGER,
  outcome TEXT, verdict TEXT, exit_code INTEGER, out_hash TEXT, out_tail TEXT, out_file TEXT);
CREATE INDEX IF NOT EXISTS runs_lookup ON runs(project, cmd_key, t_end);
CREATE INDEX IF NOT EXISTS runs_base ON runs(project, base_key, t_end);
CREATE INDEX IF NOT EXISTS runs_loose ON runs(project, loose_key, t_end);
CREATE INDEX IF NOT EXISTS runs_tuid ON runs(tool_use_id);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY, t REAL, project TEXT, client TEXT, session TEXT, agent TEXT,
  type TEXT, key TEXT, fp TEXT, run_id INTEGER, status TEXT, saved_ms INTEGER, detail TEXT);
CREATE INDEX IF NOT EXISTS signals_lookup ON signals(session, agent, type, key, t);
CREATE TABLE IF NOT EXISTS streaks(
  session TEXT, agent TEXT, epoch INTEGER, tool TEXT, input_hash TEXT, out_hash TEXT,
  count INTEGER, edits INTEGER, advised INTEGER, t REAL,
  PRIMARY KEY(session, agent, epoch, tool, input_hash));
CREATE TABLE IF NOT EXISTS ctx(
  session TEXT, agent TEXT, epoch INTEGER, edits INTEGER, t REAL, PRIMARY KEY(session, agent));
CREATE TABLE IF NOT EXISTS perf(t REAL, client TEXT, event TEXT, tool TEXT, ms REAL, action TEXT);
CREATE TABLE IF NOT EXISTS measurements(
  t REAL NOT NULL, project TEXT, version TEXT NOT NULL, client TEXT, session TEXT,
  event TEXT NOT NULL, tool TEXT, ms REAL, action TEXT, run_id INTEGER);
CREATE INDEX IF NOT EXISTS measurements_project ON measurements(project,t);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS seen(tool_use_id TEXT, kind TEXT, t REAL, PRIMARY KEY(tool_use_id, kind));
CREATE TABLE IF NOT EXISTS run_meta(
  run_id INTEGER PRIMARY KEY, repo TEXT, branch TEXT, tree TEXT, state TEXT, packages TEXT, changed_during INTEGER,
  workers INTEGER, wall_s REAL, steps TEXT, receipt TEXT, junit TEXT, notes TEXT, t REAL);
CREATE INDEX IF NOT EXISTS run_meta_repo ON run_meta(repo, t);
CREATE TABLE IF NOT EXISTS tests(
  run_id INTEGER, test TEXT, outcome TEXT, seconds REAL, sig TEXT, file TEXT, code TEXT, deep TEXT);
CREATE INDEX IF NOT EXISTS tests_run_test ON tests(run_id, test);
CREATE INDEX IF NOT EXISTS tests_fail ON tests(run_id, test) WHERE outcome='fail';
CREATE TABLE IF NOT EXISTS marks(
  id INTEGER PRIMARY KEY, repo TEXT, branch TEXT, kind TEXT, t REAL, until REAL, done REAL, by TEXT);
CREATE TABLE IF NOT EXISTS slot_runs(
  run_id INTEGER PRIMARY KEY, t REAL, project TEXT, root TEXT, mode TEXT, lane TEXT, expected_s REAL, t_start REAL,
  waited_s REAL, t_end REAL, promoted INTEGER, outcome TEXT, bypass TEXT, reason TEXT, behind TEXT);
CREATE INDEX IF NOT EXISTS slot_runs_t ON slot_runs(t);
"""

# Version 7 (long checks, 1.3.0): per-test results of a run read from junit (tests), the run's repository, branch, tree
# and project receipt (run_meta), and review marks (marks).
# Version 10 (1.8.9): slot_runs, one row per `aieff run` that decided about the machine slot (checkrun.record_slot_run):
# t = arrival (queued) time, t_start = when the check got the slot (or, without it, started), waited_s (0 included),
# t_end = when the slot was given back (the end of the check), lane main|side|none, mode full|heavy, promoted by
# [slot] max_wait_min, outcome ran|timeout|interrupted|bypass, bypass slot_off|nested|nested_tree|light_history|
# unavailable with its reason. A new table only: the migration keeps every existing row. Rows expire with RETENTION_DAYS.
# Version 11 (1.9.4): the machine load of every `aieff run` (checkrun.run_load) in runs: machine_busy_cores (average busy
# logical CPUs of the whole machine over the check), own_cpu_s (CPU seconds of the check's processes) and logical_cpus.
# New columns only, NULL in older rows and in hook receipts.
SCHEMA_VERSION = 11
# Columns added after schema version 1; applied when missing (older databases keep their rows).
# Version 5 (check receipts): source 'hook' (NULL in older rows) or 'run' (`aieff run`); the runner's pid and
# creation time (liveness without PID reuse); label/scope given by the caller; bg = started detached;
# note = why a run ended early or what changed during it; env = fingerprint.env_signature() of the program.
ADDED_COLUMNS = {"kind": "TEXT", "loose_key": "TEXT", "verdict": "TEXT", "source": "TEXT", "pid": "INTEGER",
                 "pid_created": "REAL", "label": "TEXT", "scope": "TEXT", "bg": "INTEGER", "note": "TEXT", "env": "TEXT",
                 "receipt_version": "INTEGER DEFAULT 0", "identity_key": "TEXT", "cwd_key": "TEXT",
                 "env_post": "TEXT", "cancel_requested": "TEXT", "junit_hint": "TEXT", "git_branch": "TEXT"}
RETENTION_DAYS = int(os.environ.get("AIEFF_RETENTION_DAYS", "30") or 30)
# A hook receipt still 'running' this long after its start never got its completion event (a command the client moved
# or dropped, or a post event lost to a busy database): gc() closes it as incomplete with verdict 'no_post_event'.
HOOK_NO_POST_S = 6 * 3600
# Per-test rows: a 5 000-test full run adds 5 000 rows; after three days the table held 224 844
# rows, 68.6 MiB of a 98 MB database, ~99.6 % of them passes. Kept: every row of a test that has a failure on record
# (shared-cause card, unstable-test history), failures and skips for RETENTION_DAYS, passes for PASS_KEEP_DAYS (the
# default 48 h common_window_hours; same-state comparisons are hours apart), passes of report.SLOW_S and more for
# SLOW_PASS_KEEP_DAYS (`aieff report --durations`, 7 days by default). Each JUnit import deletes up to
# max(its own rows, IMPORT_PRUNE_MIN) rows the policy no longer keeps, oldest runs first; the daily gc() at most
# GC_PRUNE_MAX, so neither makes a hook noticeably slower (~12 ms per 5 000 rows on a real copy).
PASS_KEEP_DAYS = 2
SLOW_PASS_KEEP_DAYS = 7
IMPORT_PRUNE_MIN = 2_000
IMPORT_PRUNE_BUDGET_S = 0.5  # 1.9.10: retention work of an import (often inside a post hook); lock waits not counted
GC_PRUNE_MAX = 15_000  # 20 000 took 150-204 ms on a real copy; keep the daily gc under ~200 ms
# The per-test indexes: a run's rows and one test of a run (all readers look tests up run by run through
# run_meta), and the failures of a run. They replace tests_run(run_id) and tests_test(test, outcome), whose random
# inserts and deletes over long test names took ~95 % of a 5 004-row import (350-550 ms -> 15-90 ms) and ~85 % of a
# delete. Only `aieff gc` and `aieff deploy` convert an existing database (convert_tests);
# hooks keep working on the old indexes without pruning until then. Older releases run unchanged on the new indexes:
# their schema DDL runs only below version 9, which stays.
TESTS_INDEXES = ("CREATE INDEX IF NOT EXISTS tests_run_test ON tests(run_id, test)",
                 "CREATE INDEX IF NOT EXISTS tests_fail ON tests(run_id, test) WHERE outcome='fail'")
# How long an agent-facing CLI write (aieff run before it starts a check, result, wait) waits for another writer
# before it answers "state database busy"; each attempt may add the connection's own busy timeout (2 s).
BUSY_BUDGET_S = 4.0
ACTOR_COLUMNS = {"agent_role": "TEXT", "surface": "TEXT", "task_id": "TEXT", "turn_id": "TEXT"}


# A write transaction of AIEFFICIENCY itself that holds the SQLite writer lock this long is logged (1.7.4): hooks wait
# at most 2 s for the lock, and once four hook writes failed with no record of who held it.
SLOW_WRITE_S = 1.0


def note_slow_write(label: str, started: float, detail: str = "") -> None:
    """Append a SlowWrite line to errors.log when perf_counter() - started reached SLOW_WRITE_S; else nothing."""
    held = time.perf_counter() - started
    if held < SLOW_WRITE_S:
        return
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        with open(state_dir() / "errors.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} SlowWrite: {label} held the state database write lock "
                    f"{held:.1f} s{'; ' + detail if detail else ''} (pid {os.getpid()})\n")
    except OSError:
        pass


def db_path() -> Path:
    return state_dir() / "aieff.sqlite3"


def _version(con: sqlite3.Connection) -> int:
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"unsupported AIEFFICIENCY database version {version}; this release supports {SCHEMA_VERSION}")
    return version


def _enable_wal(con: sqlite3.Connection) -> None:
    deadline = time.monotonic() + 2
    while True:
        try:
            con.execute("PRAGMA journal_mode=WAL").fetchone()
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _migrate(con: sqlite3.Connection) -> None:
    statements = [sql for sql in SCHEMA.split(";") if sql.strip()]
    for sql in statements:
        if "CREATE TABLE" in sql:
            con.execute(sql)
    additions = {
        "runs": ADDED_COLUMNS | ACTOR_COLUMNS | {"child_pid": "INTEGER", "runner_created_ticks": "INTEGER",
                                                "child_created_ticks": "INTEGER", "duration_source": "TEXT",
                                                "invocation_key": "TEXT", "independent": "INTEGER",
                                                "machine_busy_cores": "REAL", "own_cpu_s": "REAL",
                                                "logical_cpus": "INTEGER"},
        "signals": ACTOR_COLUMNS | {"tool_use_id": "TEXT", "cwd_key": "TEXT"},
        "measurements": ACTOR_COLUMNS | {
            "agent": "TEXT", "tool_use_id": "TEXT", "worktree": "TEXT", "activity_key": "TEXT",
            "elapsed_ms": "REAL", "duration_source": "TEXT", "event_key": "TEXT", "receipt_ids": "TEXT",
        },
        "run_meta": {"ingest_status": "TEXT NOT NULL DEFAULT 'pending'", "ingest_detail": "TEXT", "artifact_key": "TEXT"},
    }
    for table, columns in additions.items():
        existing = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for col, typ in columns.items():
            if col not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    for sql in statements:
        if "CREATE INDEX" in sql:
            con.execute(sql)
    con.execute("CREATE INDEX IF NOT EXISTS runs_identity ON runs(project,identity_key,cwd_key,t_end)")
    con.execute("CREATE INDEX IF NOT EXISTS runs_session ON runs(project,client,session,t_start)")
    con.execute("CREATE INDEX IF NOT EXISTS runs_process ON runs(pid,runner_created_ticks)")
    con.execute("CREATE INDEX IF NOT EXISTS runs_child_process ON runs(child_pid,child_created_ticks)")
    con.execute("CREATE INDEX IF NOT EXISTS measurements_session ON measurements(project,client,session,t)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS measurements_event ON measurements(event_key) WHERE event_key IS NOT NULL")
    con.execute("CREATE INDEX IF NOT EXISTS signals_session ON signals(project,client,session,type,t)")
    con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path if path is not None else db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=2.0, isolation_level=None)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA synchronous=NORMAL")
        if _version(con) < SCHEMA_VERSION:
            _enable_wal(con)
            con.execute("BEGIN IMMEDIATE")
            # Another process may have migrated while this connection waited for the write lock.
            if _version(con) < SCHEMA_VERSION:
                _migrate(con)
            con.execute("COMMIT")
    except BaseException:
        con.close()  # Isolate all uncommitted DDL and the version stamp.
        raise
    return con


def connect_readonly(*, timeout: float = 2.0) -> sqlite3.Connection:
    path = db_path().resolve()
    if not path.is_file():
        raise RuntimeError("no AIEFFICIENCY state database")
    con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)
    try:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        if _version(con) < SCHEMA_VERSION:
            raise RuntimeError(f"session analysis requires SQLite schema {SCHEMA_VERSION}; open it with the candidate writer first")
    except BaseException:
        con.close()
        raise
    return con


def is_busy(exc: BaseException) -> bool:
    """Another connection holds the lock (SQLITE_BUSY / SQLITE_LOCKED)."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    text = str(exc).lower()
    return "database is locked" in text or "database is busy" in text


def write_now(con: sqlite3.Connection, sql: str, args: tuple = ()) -> bool:
    """One optional write that never waits for another writer (hook path): False when the database is busy."""
    previous = int(con.execute("PRAGMA busy_timeout").fetchone()[0])
    con.execute("PRAGMA busy_timeout=0")
    try:
        con.execute(sql, args)
        return True
    except sqlite3.OperationalError as exc:
        if not is_busy(exc):
            raise
        return False
    finally:
        con.execute(f"PRAGMA busy_timeout={previous}")


def write_within(con: sqlite3.Connection, sql: str, args: tuple = (), budget_s: float | None = None) -> sqlite3.Cursor:
    """A write of an agent-facing command: retry while busy for at most BUSY_BUDGET_S, then raise the busy error."""
    deadline = time.monotonic() + (BUSY_BUDGET_S if budget_s is None else budget_s)
    while True:
        try:
            return con.execute(sql, args)
        except sqlite3.OperationalError as exc:
            if not is_busy(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def write_retry(con: sqlite3.Connection, sql: str, args: tuple, attempts: int = 40) -> sqlite3.Cursor:
    """A write that must not be lost (a finished run's receipt): retry while the database is busy."""
    delay = 0.1
    for i in range(attempts):
        try:
            return con.execute(sql, args)
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower() or i == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 1.5, 2.0)
    raise ValueError("attempts must be positive")


def get_ctx(con: sqlite3.Connection, session: str, agent: str) -> tuple[int, int]:
    row = con.execute("SELECT epoch, edits FROM ctx WHERE session=? AND agent=?", (session, agent)).fetchone()
    return (row["epoch"], row["edits"]) if row else (0, 0)


def bump_ctx(con: sqlite3.Connection, session: str, agent: str, epoch: int = 0, edits: int = 0) -> None:
    con.execute(
        "INSERT INTO ctx(session, agent, epoch, edits, t) VALUES(?,?,?,?,?) "
        "ON CONFLICT(session, agent) DO UPDATE SET epoch=epoch+excluded.epoch, "
        "edits=edits+excluded.edits, t=excluded.t",
        (session, agent, epoch, edits, time.time()),
    )


def bump_epoch_all_agents(con: sqlite3.Connection, session: str) -> None:
    """A compaction or /clear of the main context: reset the main agent's view."""
    bump_ctx(con, session, "", epoch=1)


# How long the duplicate guard below waits for the writer lock; the check record the hook writes next keeps the
# connection's own 2 s.
SEEN_BUSY_MS = 500


def first_time(con: sqlite3.Connection, tool_use_id: str, kind: str) -> bool | None:
    """True for the first hook process that handles this tool call and event. Since 1.2.10 the installer writes one
    handler per event, so a second process means the hooks were registered twice (an old layout with `if` handlers,
    or a manual copy in another settings file); the guard keeps that from recording a call twice.

    None when another writer holds the database (in one day's log all 45 `database is locked` errors of hooks were this
    insert, and the hook lost the check it was about to record); the caller then decides from its own records."""
    if not tool_use_id:
        return True
    previous = int(con.execute("PRAGMA busy_timeout").fetchone()[0])
    con.execute(f"PRAGMA busy_timeout={min(previous, SEEN_BUSY_MS)}")
    try:
        cur = con.execute("INSERT OR IGNORE INTO seen(tool_use_id, kind, t) VALUES(?,?,?)", (tool_use_id, kind, time.time()))
    except sqlite3.OperationalError as exc:
        if not is_busy(exc):
            raise
        return None
    finally:
        con.execute(f"PRAGMA busy_timeout={previous}")
    return cur.rowcount == 1


def log_perf(con, client, event, tool, ms, action, project=None, session=None, run_id=None, *,
             actor=None, worktree=None, activity_key=None, elapsed_ms=None, duration_source=None,
             event_key=None, receipt_ids=None) -> None:
    from . import __version__

    con.execute(
        "INSERT INTO measurements(t,project,version,client,session,event,tool,ms,action,run_id,"
        "agent,agent_role,surface,task_id,turn_id,tool_use_id,worktree,activity_key,elapsed_ms,duration_source,event_key,receipt_ids) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_key) WHERE event_key IS NOT NULL DO NOTHING",
        (time.time(), project, __version__, client, session, event, tool, ms, action, run_id,
         *((actor.agent, actor.role, actor.surface, actor.task, actor.turn, actor.call) if actor else (None,) * 6),
         worktree, activity_key, elapsed_ms, duration_source, event_key, receipt_ids),
    )


def _tests_indexes(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tests'")}


def tests_converted(con: sqlite3.Connection) -> bool:
    """The per-test indexes are the converted ones (convert_tests ran, or the database was created by this release)."""
    return "tests_fail" in _tests_indexes(con)


def _prune(con: sqlite3.Connection, limit: int | None, now: float) -> int:
    from .report import SLOW_S

    pick = ("SELECT rowid FROM tests WHERE run_id IN (SELECT id FROM runs WHERE t_start<?) AND ("
            "run_id IN (SELECT id FROM runs WHERE t_start<?) OR outcome='pass' AND (COALESCE(seconds, 0)<? "
            "OR run_id IN (SELECT id FROM runs WHERE t_start<?)) "
            "AND test NOT IN (SELECT test FROM tests WHERE outcome='fail' AND test IS NOT NULL))")
    args = [now - PASS_KEEP_DAYS * 86400, now - RETENTION_DAYS * 86400, SLOW_S, now - SLOW_PASS_KEEP_DAYS * 86400]
    if limit is None:
        return con.execute(f"DELETE FROM tests WHERE rowid IN ({pick})", args).rowcount
    return con.execute(f"DELETE FROM tests WHERE rowid IN ({pick} ORDER BY run_id LIMIT ?)", [*args, limit]).rowcount


def prune_tests(con: sqlite3.Connection, limit: int, now: float | None = None, budget_s: float | None = None) -> int:
    """Delete at most `limit` per-test rows the retention no longer keeps, oldest runs first (hook paths: JUnit import,
    daily gc). Optional work: 0 on a database with the old indexes (there the same delete costs several times more;
    `aieff gc` or `aieff deploy` converts it) and on any SQLite error; one statement, so an error leaves the caller's
    transaction intact.

    The rows are picked by a read outside the writer lock (it reads ~8.5 MB on a fresh connection; under
    the lock, on a loaded machine, it kept hooks out for up to 38 s). The delete then only re-checks what can change in
    between: a new failure of the test keeps its passes, as the pick itself would have done. Age only grows.

    1.9.10: `budget_s` bounds the SQLite work of the call (pick and delete; a wait for the writer lock is not counted,
    the progress handler does not run then); past it SQLite interrupts the statement and 0 is
    returned, the rows stay for the next import or the daily gc. On a loaded machine a cold pick inside a post hook
    took 6 s and hit the hook deadline (warm: ~40 ms on 280 000 rows)."""
    from .report import SLOW_S

    if budget_s is not None:
        stop = time.monotonic() + budget_s
        con.set_progress_handler(lambda: time.monotonic() > stop, 1000)
    try:
        if limit <= 0 or not tests_converted(con):
            return 0
        now = time.time() if now is None else now
        pick = ("SELECT rowid, run_id IN (SELECT id FROM runs WHERE t_start<?) FROM tests "
                "WHERE run_id IN (SELECT id FROM runs WHERE t_start<?) AND ("
                "run_id IN (SELECT id FROM runs WHERE t_start<?) OR outcome='pass' AND (COALESCE(seconds, 0)<? "
                "OR run_id IN (SELECT id FROM runs WHERE t_start<?)) "
                "AND test NOT IN (SELECT test FROM tests WHERE outcome='fail' AND test IS NOT NULL)) "
                "ORDER BY run_id LIMIT ?")
        expired = now - RETENTION_DAYS * 86400
        rows = con.execute(pick, (expired, now - PASS_KEEP_DAYS * 86400, expired, SLOW_S,
                                  now - SLOW_PASS_KEEP_DAYS * 86400, limit)).fetchall()
        if not rows:
            return 0
        return con.execute(
            "DELETE FROM tests WHERE rowid IN (SELECT value FROM json_each(?)) OR rowid IN (SELECT value FROM json_each(?)) "
            "AND test NOT IN (SELECT test FROM tests WHERE outcome='fail' AND test IS NOT NULL)",
            (json.dumps([r[0] for r in rows if r[1]]), json.dumps([r[0] for r in rows if not r[1]])),
        ).rowcount
    except sqlite3.Error:
        return 0
    finally:
        if budget_s is not None:
            con.set_progress_handler(None, 0)


def convert_tests(con: sqlite3.Connection) -> dict:
    """Maintenance only (`aieff gc`, `aieff deploy`), never a hook: replace the 1.3.0 per-test indexes with
    TESTS_INDEXES and drop every row the retention no longer keeps, in one transaction. The old index goes before the
    delete (it would take most of its time); the new ones are built on the thinned table."""
    if _tests_indexes(con) >= {"tests_run_test", "tests_fail"} and not _tests_indexes(con) & {"tests_run", "tests_test"}:
        return {"converted": False}
    start = time.perf_counter()
    con.execute("SAVEPOINT convert_tests")
    try:
        con.execute("DROP INDEX IF EXISTS tests_test")
        pruned = _prune(con, None, time.time())
        for sql in TESTS_INDEXES:
            con.execute(sql)
        con.execute("DROP INDEX IF EXISTS tests_run")
    except BaseException:
        con.execute("ROLLBACK TO convert_tests")
        raise
    finally:
        con.execute("RELEASE convert_tests")
    return {"converted": True, "pruned": pruned, "ms": round((time.perf_counter() - start) * 1000)}


def gc(con: sqlite3.Connection, force: bool = False) -> dict:
    """Expire AIEFFICIENCY's own rows and saved outputs older than RETENTION_DAYS and per-test rows the retention no
    longer keeps (PASS_KEEP_DAYS); close hook receipts that never got their completion event (HOOK_NO_POST_S). Runs at
    most once a day (SessionStart), deleting at most GC_PRUNE_MAX per-test rows. force=True is the explicit maintenance
    call (`aieff gc`): it also converts the per-test indexes and has no row limit. Freed pages are reused by later
    rows; the file does not shrink."""
    now = time.time()
    row = con.execute("SELECT v FROM meta WHERE k='last_gc'").fetchone()
    if not force and row and now - float(row["v"]) < 86400:
        return {"skipped": True}
    started = time.perf_counter()
    # Here rather than on every SessionStart: the query scans runs (2-3 ms on a 1 467-row real copy), and a stuck
    # hook row no longer blocks JUnit import (results._overlap ignores it after 30 min), so a daily pass suffices.
    no_post = con.execute(
        "UPDATE runs SET outcome='incomplete', verdict='no_post_event', t_end=? "
        "WHERE outcome='running' AND COALESCE(source, 'hook')='hook' AND t_start<?", (now, now - HOOK_NO_POST_S)).rowcount
    cutoff = now - RETENTION_DAYS * 86400
    # The newest receipt stays even when it is old: SQLite gives a new row max(id)+1, so deleting it would hand its
    # number (and `aieff result N` / `cancel N` given earlier) to the next check.
    top = con.execute("SELECT COALESCE(MAX(id), 0) FROM runs").fetchone()[0]
    old_files = [r["out_file"] for r in con.execute(
        "SELECT out_file FROM runs WHERE t_start < ? AND id < ? AND out_file IS NOT NULL", (cutoff, top))]
    counts = {"runs": con.execute("DELETE FROM runs WHERE t_start < ? AND id < ?", (cutoff, top)).rowcount}
    if force:
        counts["tests"] = con.execute("DELETE FROM tests WHERE run_id NOT IN (SELECT id FROM runs)").rowcount
        counts["tests_indexes"] = convert_tests(con)
        counts["tests_pass"] = counts["tests_indexes"].get("pruned")
        if counts["tests_pass"] is None:
            counts["tests_pass"] = _prune(con, None, now)
    else:
        counts["tests"] = con.execute("DELETE FROM tests WHERE rowid IN (SELECT rowid FROM tests WHERE run_id NOT IN "
                                      "(SELECT id FROM runs) LIMIT ?)", (GC_PRUNE_MAX,)).rowcount
        counts["tests_pass"] = prune_tests(con, GC_PRUNE_MAX - counts["tests"], now)
    counts["run_meta"] = con.execute("DELETE FROM run_meta WHERE run_id NOT IN (SELECT id FROM runs)").rowcount
    for table, col in (("signals", "t"), ("streaks", "t"), ("ctx", "t"), ("perf", "t"), ("seen", "t"), ("marks", "t"),
                       ("measurements", "t"), ("slot_runs", "t")):
        counts[table] = con.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,)).rowcount
    removed = 0
    out_root = (state_dir() / "out").resolve()
    for f in old_files:
        try:
            p = Path(f).resolve()
            if out_root in p.parents and p.exists():
                p.unlink()
                removed += 1
            pointer = p.with_name(p.name + ".progress")  # `aieff run --progress-file` (checkrun.write_progress_pointer)
            if out_root in pointer.parents and pointer.exists():
                pointer.unlink()
        except OSError:
            continue
    con.execute("INSERT INTO meta(k, v) VALUES('last_gc', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(now),))
    # Autocommit statements, each holding the writer lock on its own: the total bounds the longest of them.
    note_slow_write("daily gc" if not force else "aieff gc", started,
                    "total of autocommit statements, waits for other writers included")
    counts["output_files"] = removed
    counts["hook_no_post_event"] = no_post
    return counts

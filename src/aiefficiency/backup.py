"""Daily backup of the state database and project lessons (1.7.3).

The live database (receipts, signals, per-test rows) and the owner-confirmed project lessons exist only in the active
state folder; until 1.7.3 the only copy was the generation backup taken at a schema change (1.4.0, 30.11).

- `run()` copies <state>/aieff.sqlite3 with the SQLite backup API in one step (one read transaction: in WAL mode hook
  writers go on, and the copy is a consistent snapshot; a stepwise copy restarts on every write and may never end),
  checks the copy with PRAGMA quick_check, copies <state>/projects/*/lessons.jsonl, and publishes the folder
  <state>/db-backups/<YYYYMMDD-HHMMSS> by renaming it from .partial. Then it keeps the KEEP newest backups: the tool
  rotates its own copies, nothing else in the state folder is touched.
- The daily start rides on the daily cleanup of SessionStart (store.gc): the hook only starts a detached process
  (`aieff backup --if-due`), so the 6 s hook limit never waits for a 100 MB copy. A database under MIN_BYTES is not
  worth a process; AIEFF_BACKUP=0 switches the automatic start off. `aieff backup` runs it by hand.
- Restore: stop the hooks (`aieff disable`), copy the backup's aieff.sqlite3 over <state>/aieff.sqlite3 (and the
  lessons back into projects/), remove the -wal and -shm files of the old database, `aieff enable`.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from .paths import state_dir

FOLDER = "db-backups"
DATABASE = "aieff.sqlite3"
KEEP = 3
DUE_S = 20 * 3600
MIN_BYTES = 1 << 20
PARTIAL = ".partial"


def _root() -> Path:
    return state_dir() / FOLDER


def _backups(root: Path) -> list[Path]:
    """Finished backups, oldest first (names are timestamps)."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir()
                  if p.is_dir() and not p.name.endswith(PARTIAL) and (p / DATABASE).is_file())


def latest() -> dict | None:
    """The newest finished backup: {"name", "path", "age_h"}; None without one."""
    found = _backups(_root())
    if not found:
        return None
    newest = found[-1]
    try:
        made = time.mktime(time.strptime(newest.name[:15], "%Y%m%d-%H%M%S"))
    except ValueError:
        made = (newest / DATABASE).stat().st_mtime
    return {"name": newest.name, "path": str(newest), "age_h": round((time.time() - made) / 3600, 1)}


def run(*, keep: int = KEEP, if_due: bool = False) -> dict:
    """Make one backup; with if_due only when the newest is older than DUE_S. Never raises for an expected failure:
    {"ok": False, "error": ...}."""
    root = _root()
    newest = latest()
    if if_due and newest and newest["age_h"] * 3600 < DUE_S:
        return {"ok": True, "skipped": "a backup younger than 20 h exists", "latest": newest["name"]}
    source = state_dir() / DATABASE
    if not source.is_file():
        return {"ok": False, "error": f"no database at {source}"}
    stamp = name = time.strftime("%Y%m%d-%H%M%S")
    n = 1
    while (root / name).exists() or (root / (name + PARTIAL)).exists():  # two runs in one second
        n += 1
        name = f"{stamp}-{n}"
    partial = root / (name + PARTIAL)
    start = time.perf_counter()
    try:
        partial.mkdir(parents=True, exist_ok=False)
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as reader, \
                closing(sqlite3.connect(partial / DATABASE)) as writer:
            reader.backup(writer)  # one step: a consistent snapshot of committed data, WAL included
            writer.execute("PRAGMA journal_mode=DELETE")
            integrity = writer.execute("PRAGMA quick_check").fetchone()[0]
        if integrity != "ok":
            return {"ok": False, "error": f"the copy failed quick_check: {integrity}", "folder": str(partial)}
        lessons = 0
        for path in sorted((state_dir() / "projects").glob("*/lessons.jsonl")):
            target = partial / "projects" / path.parent.name / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            lessons += 1
        final = root / name
        partial.rename(final)
    except (OSError, sqlite3.Error) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "folder": str(partial)}
    removed = [old.name for old in _backups(root)[:-keep]] if keep > 0 else []
    for old in removed:
        shutil.rmtree(root / old, ignore_errors=True)
    return {"ok": True, "name": name, "path": str(final), "integrity": integrity, "lessons": lessons,
            "bytes": (final / DATABASE).stat().st_size, "seconds": round(time.perf_counter() - start, 2),
            "removed": removed}


def wanted() -> bool:
    """The daily cleanup should start a backup: not switched off and a database worth copying."""
    if os.environ.get("AIEFF_BACKUP", "").strip() == "0":
        return False
    try:
        return (state_dir() / DATABASE).stat().st_size >= MIN_BYTES
    except OSError:
        return False


def spawn() -> None:
    """Start `aieff backup --if-due` detached, with this process's environment (the same state folder)."""
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from aiefficiency.cli import main; "
            "sys.exit(main(sys.argv[2:]))")
    py = sys.executable
    if os.name == "nt":
        w = os.path.join(os.path.dirname(py), "pythonw.exe")
        py = w if os.path.isfile(w) else py
    cmd = [py, "-I", "-B", "-c", code, pkg_parent, "backup", "--if-due"]
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                "cwd": str(state_dir().parent if state_dir().parent.is_dir() else Path.home()), "close_fds": True}
    if os.name == "nt":
        base = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        try:
            subprocess.Popen(cmd, creationflags=base | 0x01000000, **kw)  # + CREATE_BREAKAWAY_FROM_JOB
        except OSError:
            subprocess.Popen(cmd, creationflags=base, **kw)  # the caller's job forbids breakaway
    else:
        subprocess.Popen(cmd, start_new_session=True, **kw)

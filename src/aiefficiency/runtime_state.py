"""Prepare separate state generations for releases with incompatible SQLite schemas."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

from . import store

DATABASE = "aieff.sqlite3"
BACKUP_INFO = "state-backup.json"
RESTORE_INFO = "state-restored.json"
STATE_FILES = ("out", "projects", "backups", "DISABLED", "errors.log", "speed")
# 1.9.7: the speed advisor's state (its cases, ledger, reports, notices and the repositories' priority
# tasks) moves to a new generation with the rest; before, each generation started without it. Hooks and the speed job
# change it during a copy: a file that goes away meanwhile is skipped, and locks and half-written files stay behind (a
# copied lock would hold the new generation's case).
LIVE_FOLDERS = ("speed",)
TRANSIENT = ("*.lock", "*.partial", "*.taken", "*.claimed")


def _ordinary(path: Path) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:  # Windows reparse point
        raise RuntimeError(f"state snapshot cannot copy a linked path: {path}")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise RuntimeError(f"state snapshot cannot copy a special file: {path}")


def _copy_aux(source: Path, destination: Path) -> None:
    def checked_names(folder: str, names: list[str]) -> list[str]:
        for name in names:
            _ordinary(Path(folder) / name)
        return []

    for name in STATE_FILES:
        item = source / name
        if not item.exists() and not item.is_symlink():
            continue
        _ordinary(item)
        if name in LIVE_FOLDERS and item.is_dir():
            _copy_live(item, destination / name)
        elif item.is_dir():
            shutil.copytree(item, destination / name, ignore=checked_names)
        else:
            shutil.copy2(item, destination / name)


def _copy_live(source: Path, destination: Path) -> None:
    for folder, dirs, files in os.walk(source):
        here = Path(folder)
        for name in dirs:
            _ordinary(here / name)
        target = destination / here.relative_to(source)
        target.mkdir(parents=True, exist_ok=True)
        for name in files:
            if any(fnmatch.fnmatch(name, pattern) for pattern in TRANSIENT):
                continue
            try:
                _ordinary(here / name)
                shutil.copy2(here / name, target / name)
            except FileNotFoundError:
                continue


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)


def _verify(con: sqlite3.Connection) -> None:
    if con.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or con.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("SQLite state failed its integrity checks")


def _backup(source: Path, destination: Path) -> int:
    deadline = time.monotonic() + 30

    def progress(status: int, _remaining: int, _total: int) -> None:
        if status != sqlite3.SQLITE_DONE and time.monotonic() > deadline:
            raise RuntimeError("timed out taking the SQLite state snapshot")

    with closing(_read_only(source)) as reader, closing(sqlite3.connect(destination)) as writer:
        reader.backup(writer, pages=128, progress=progress)
        writer.execute("PRAGMA journal_mode=DELETE")
        _verify(writer)
        return writer.execute("PRAGMA user_version").fetchone()[0]


def _manifest(folder: Path) -> dict[str, str]:
    files = {}
    for name in (DATABASE, *STATE_FILES):
        top = folder / name
        if not top.exists() and not top.is_symlink():
            continue
        _ordinary(top)
        paths = sorted(top.rglob("*")) if top.is_dir() else [top]
        for path in paths:
            _ordinary(path)
            if path.is_file():
                with path.open("rb") as file:
                    files[path.relative_to(folder).as_posix()] = hashlib.file_digest(file, "sha256").hexdigest()
    return files


def snapshot(source: Path, backup: Path) -> None:
    """Capture committed data including WAL; the reserved lock excludes other SQLite writers."""
    backup.mkdir(parents=True, exist_ok=False)
    database = source / DATABASE
    version = 0
    if database.exists():
        _ordinary(database)
        with closing(sqlite3.connect(database, timeout=2.0, isolation_level=None)) as barrier:
            barrier.execute("BEGIN IMMEDIATE")
            version = _backup(database, backup / DATABASE)
            _copy_aux(source, backup)
    else:
        _copy_aux(source, backup)
    manifest = {"format": 1, "schema": version, "origin": str(source), "files": _manifest(backup)}
    (backup / BACKUP_INFO).write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")


def _rebase_outputs(con: sqlite3.Connection, origin: Path, destination: Path) -> None:
    for run_id, output in con.execute("SELECT id,out_file FROM runs WHERE out_file IS NOT NULL").fetchall():
        try:
            relative = Path(output).relative_to(origin / "out")
        except ValueError:
            continue
        con.execute("UPDATE runs SET out_file=? WHERE id=?", (str(destination / "out" / relative), run_id))


def _detach_running(con: sqlite3.Connection) -> None:
    # The worker kept its original database and output. Its copied receipt is historical.
    columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
    exact_identity = "".join(f"{column}=NULL," for column in ("runner_created_ticks", "child_pid", "child_created_ticks")
                             if column in columns)
    con.execute("UPDATE runs SET outcome='incomplete',t_end=?,pid=NULL,pid_created=NULL,out_file=NULL, " + exact_identity +
                "note='state generation changed while this receipt was open' WHERE outcome='running'", (time.time(),))


def restore(backup: Path, destination: Path, *, seal: bool = True) -> int:
    """Populate a fresh directory from an intact backup and rebase locally stored output paths."""
    backup, destination = backup.resolve(), destination.resolve()
    if backup == destination or backup in destination.parents or destination in backup.parents:
        raise RuntimeError("restore needs a separate destination")
    try:
        info = json.loads((backup / BACKUP_INFO).read_text(encoding="utf-8"))
        origin = Path(info["origin"])
        version = info["schema"]
        expected = info["files"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"invalid or incomplete state backup: {backup}") from exc
    if info.get("format") != 1 or not origin.is_absolute() or type(version) is not int or version < 0:
        raise RuntimeError(f"invalid state backup metadata: {backup}")
    database = backup / DATABASE
    if not database.is_file() and version:
        raise RuntimeError(f"state backup database is missing: {database}")
    if destination.exists():
        raise RuntimeError(f"restore destination already exists: {destination}")
    if _manifest(backup) != expected:
        raise RuntimeError(f"state backup does not match its file manifest: {backup}")
    if database.is_file():
        _ordinary(database)
        with closing(_read_only(database)) as con:
            if con.execute("PRAGMA user_version").fetchone()[0] != version:
                raise RuntimeError("state backup database does not match its recorded schema")
    destination.mkdir(parents=True, exist_ok=False)
    _copy_aux(backup, destination)
    if database.is_file():
        restored = destination / DATABASE
        if _backup(database, restored) != version:
            raise RuntimeError("state backup database does not match its recorded schema")
        with closing(sqlite3.connect(restored)) as con, con:
            if version:
                _rebase_outputs(con, origin, destination)
            if version >= 7:
                _detach_running(con)
            _verify(con)
    if seal:
        proof = {"schema": version, "files": _manifest(destination)}
        (destination / RESTORE_INFO).write_text(json.dumps(proof, sort_keys=True) + "\n", encoding="utf-8")
    return version


def validate_recovered(state: Path, schema: int) -> None:
    try:
        proof = json.loads((state / RESTORE_INFO).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"recovered state needs a verified restore-state manifest: {state}") from exc
    if not isinstance(proof, dict) or proof.get("schema") != schema or proof.get("files") != _manifest(state):
        raise RuntimeError(f"recovered state has changed since restore-state: {state}")
    database = state / DATABASE
    if not database.is_file():
        raise RuntimeError(f"recovered state database does not exist: {database}")
    with closing(_read_only(database)) as con:
        if con.execute("PRAGMA user_version").fetchone()[0] != schema:
            raise RuntimeError(f"recovered database does not have the required schema {schema}: {database}")
        _verify(con)


def upgrade(source: Path, generation: Path) -> Path:
    backup, active = generation / "backup", generation / "active"
    snapshot(source, backup)
    version = restore(backup, active, seal=False)
    with closing(store.connect(active / DATABASE)) as con:
        if 0 < version < 7:
            _detach_running(con)
    return active

"""Bounded content snapshots for the working tree and the observed check environment."""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import json
import os
import re
import stat
import time

from ._lazy import lazy_module
from .roots import ROOT_MARKERS, find_root, nested_policy_roots

subprocess = lazy_module("subprocess")  # imported on the first git call, not by every hook process
urlparse = lazy_module("urllib.parse")  # with ipaddress, about 4 ms; only a named-input list is quoted

# Skipped at any depth: version control, dependency and cache folders (never edited by hand).
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".ruff_cache", ".mypy_cache", ".tox", ".nox", ".next", ".cache", ".idea", ".vs", ".gradle",
}
# Skipped only directly under the project root: unambiguous build/report outputs and the disposable Temp
# area ("build" is not here: some projects keep sources in it).
SKIP_TOP_DIRS = {"dist", "target", "obj", "coverage", "htmlcov", "temp", "tmp"}
# Usually git-ignored, but they change what tests do: always part of the fingerprint when present at the root.
ROOT_CONFIG_FILES = (".aiefficiency.toml", ".env", ".env.local", ".env.test", ".env.development")
# Changed "ignored" files of these kinds are journals written by agents, not inputs of a check.
JOURNAL_GLOBS = ("*.log", "worklog*.md", "night_decisions*.md", "*journal*.md", "handoff*.md")
# A tracked *.log is a fixture a test may read, not a journal: only the named
# agent journals stay outside the fingerprint when Git tracks them (agents append to a tracked WORKLOG.md all day).
TRACKED_JOURNAL_GLOBS = tuple(g for g in JOURNAL_GLOBS if g != "*.log")
DEFAULT_IGNORE = ("*.md", "*.markdown", "*.rst", "*.log")
MAX_ENTRIES = 20000
MAX_BYTES = 256 * 1024 * 1024
MAX_IGNORED_LISTED = 500
# Git-ignored entries a built-in declaration compares: path, size and change
# time of ignored files and folder entries, at every depth in a folder up to IGNORED_FOLDER_WALK entries, by the first
# level in a larger one (a full walk cost 100-170 ms and hit the limit in 3 of 7 real projects; this costs 0-20 ms). Past the entry or time
# limit the list is incomplete and a built-in declaration gives no hold (no value).
MAX_GIT_IGNORED = 2000
IGNORED_BUDGET_S = 0.3
IGNORED_FOLDER_WALK = 100
# What a check run itself writes into Git-ignored places (coverage and test reports, example databases): not inputs,
# so a run that rewrites them keeps its receipt. A project names its other check outputs in [fingerprint] ignore.
RUN_OUTPUT_GLOBS = (".coverage", ".coverage.*", "coverage.xml", "coverage.json", "lcov.info", "junit*.xml",
                    ".hypothesis", ".benchmarks", "test-results", "playwright-report", ".nyc_output")
# Not inputs of a check when Git ignores them: agent and editor settings, worktrees of agents.
AGENT_DIRS = {".claude", ".codex", ".agents", ".cursor", ".vscode", ".worktrees", ".playwright-mcp"}
# Untracked dependency folders a test reads stay in the
# snapshot; untracked bytecode, test caches, virtual environments (env_signature) and tool folders stay outside.
UNTRACKED_SKIP_DIRS = SKIP_DIRS - {"node_modules"}
# Untracked build output: an untracked file under one of these folders, at any depth, is compared
# by path, size and change time instead of its content (a 100 MB ui/dist or node_modules used up the content scan
# budget), and a change that is confined to such files, or to Git-ignored files that did not exist at the start, is
# taken as written by the check itself (checkrun.own_writes), not as a foreign change during the run.
BUILD_OUTPUT_DIRS = frozenset({"bin", "obj", "dist", "node_modules", "target", "out"})
# Sources outside the project that an installed package links to (editable installs, linked node packages, Cargo
# path dependencies): compared by size and change time, up to this many files.
EXTERNAL_MAX_FILES = 5000
EXTERNAL_BUDGET_S = 0.5
GIT_TIMEOUT_S = 3.0
WALK_BUDGET_S = 1.5
NAMED_BUDGET_S = 10.0  # `aieff run --input` paths: the user named them, so a longer read than the project walk
# Git's racy-clean rule with a margin: a tracked file whose mtime is this close to the index write or
# later may have changed without Git seeing it (Git for Windows compares the index time by whole seconds), so its
# content is read instead of trusting the blob id in the index.
RACY_WINDOW_NS = 2_000_000_000
# Git status trusts size and mtime, which Copy-Item, robocopy, tar and cp -p restore after writing
# new bytes, and CRLF conversion or a clean filter maps different bytes to one blob. The fast path therefore also keys
# a clean file on its change time (NTFS ChangeTime, POSIX ctime): every write moves it and no copy tool sets it back.
# File system clocks tick in milliseconds, so a file changed within this window of the snapshot is read instead.
CHANGE_WINDOW_NS = 2_000_000_000
READ_BLOCK = 256 * 1024


class Fingerprint:
    """kind: git | walk; value None = unknown; files = changed paths (git) or scanned files (walk)."""

    def __init__(self, root: str, kind: str, value: str | None, files: int = 0, head: str = "", ms: float = 0.0,
                 note: str = ""):
        self.root, self.kind, self.value, self.files, self.head, self.ms, self.note = root, kind, value, files, head, ms, note
        self.branch: str | None = None
        self.ignored: list[tuple[str, float]] = []
        self.ignore_globs: tuple[str, ...] = ()
        # Newest mtime among ALL ignored files that are not journals (the list above stops at MAX_IGNORED_LISTED):
        # a doc a check may read changed after time t exactly when docs_mtime > t.
        self.docs_mtime = 0.0
        # Git-ignored inputs: relative path -> (size, mtime_ns); a folder has size -1 and time 0 (its entries count).
        self.git_ignored: dict[str, tuple[int, int]] = {}
        self.git_ignored_complete = True
        # What each input path contributed to the value (16 hex per path; HEAD_PART for Git HEAD and branch), so two
        # complete snapshots can name the paths that differ (changed_paths, 1.8.3); empty when value is None.
        self.parts: dict[str, str] = {}
        # Untracked paths under BUILD_OUTPUT_DIRS (compared by metadata); see checkrun.own_writes.
        self.build_output: set[str] = set()

    def describe(self) -> str:
        if self.value is None:
            return f"unknown ({self.note})"
        if self.kind == "git":
            return f"git HEAD {self.head[:8] or '(none)'} + {self.files} changed/untracked path(s)"
        return f"folder scan of {self.files} file(s)"

    def ignored_digest(self) -> str:
        """Digest of the Git-ignored inputs (checkrun adds it to the value of a built-in declaration); "" when none."""
        if not self.git_ignored:
            return ""
        h = hashlib.sha256()
        for rel, (size, mtime) in sorted(self.git_ignored.items()):
            _hash_fields(h, rel, size, mtime)
        return h.hexdigest()[:16]

    def git_ignored_newest(self) -> tuple[int, str] | None:
        found = [(mtime, rel) for rel, (_, mtime) in self.git_ignored.items() if mtime]
        return max(found) if found else None

    def ignored_changed_after(self, t: float) -> list[str]:
        return sorted(p for p, m in self.ignored if m > t)

    def docs_changed_after(self, t: float) -> bool:
        """A non-journal doc (README, NOTES.md ...) changed after t: a check may read it, so its earlier result
        is not reused without a run."""
        return self.docs_mtime > t

    def _note_ignored(self, rel: str, mtime: float) -> None:
        if len(self.ignored) < MAX_IGNORED_LISTED:
            self.ignored.append((rel, mtime))
        if mtime > self.docs_mtime and not self.is_journal(rel):
            self.docs_mtime = mtime

    @staticmethod
    def is_journal(rel: str) -> bool:
        return _matcher(JOURNAL_GLOBS)(rel)

    @staticmethod
    def is_tracked_journal(rel: str) -> bool:
        return _matcher(TRACKED_JOURNAL_GLOBS)(rel)


def _dir_prefixes(globs: tuple[str, ...]) -> tuple[str, ...]:
    """Entries ending with '/' name output folders (relative to the root) left out completely: not walked,
    not hashed, not listed as changed docs (e.g. "_AI_FIX_OUTPUT/", "reports/out/")."""
    return tuple(g.replace("\\", "/").strip("/").lower() + "/" for g in globs if g.replace("\\", "/").endswith("/"))


def _in_dirs(rel: str, prefixes: tuple[str, ...]) -> bool:
    rel_l = rel.replace("\\", "/").lower()
    return any(rel_l.startswith(p) or rel_l + "/" == p for p in prefixes)


def _in_skipped_dir(rel: str, dirs: set[str] = SKIP_DIRS) -> bool:
    return any(part.lower() in dirs for part in rel.replace("\\", "/").split("/")[:-1])


_run_output = None


def _not_an_input(name: str) -> bool:
    global _run_output
    if _run_output is None:
        _run_output = _matcher(RUN_OUTPUT_GLOBS)
    low = name.lower()
    return low in SKIP_DIRS or low in AGENT_DIRS or _run_output(low)


def _note_git_ignored(fp: Fingerprint, root: str, rel: str, prefixes: tuple[str, ...], excluded, deadline: float) -> None:
    """Record the Git-ignored entries a test may read: a local config, an in-place build product, generated data.
    Caches, dependency folders, agent settings, journals, run outputs and [fingerprint] ignore entries (check outputs a
    project lists there) are not inputs. A folder up to IGNORED_FOLDER_WALK entries counts at every depth, a larger one by
    its first level (sub-folders with their change time). Links are recorded, not followed."""
    if not fp.git_ignored_complete:
        return
    rel = rel.rstrip("/")
    parts = rel.split("/")
    if (any(_not_an_input(p) for p in parts) or parts[0].lower() in SKIP_TOP_DIRS
            or _in_dirs(rel, prefixes) or excluded(rel) or rel in ROOT_CONFIG_FILES):
        return
    try:
        found = _ignored_entries(root, rel, prefixes, excluded, deadline, IGNORED_FOLDER_WALK, deep=True)
        if found is None:
            found = _ignored_entries(root, rel, prefixes, excluded, deadline, MAX_GIT_IGNORED, deep=False)
    except OSError:  # unreadable, or past the time budget (TimeoutError)
        found = None
    if found is None or len(fp.git_ignored) + len(found) > MAX_GIT_IGNORED:
        fp.git_ignored_complete = False
        return
    fp.git_ignored.update(found)


def _ignored_entries(root: str, rel: str, prefixes: tuple[str, ...], excluded, deadline: float, limit: int,
                     *, deep: bool) -> dict[str, tuple[int, int]] | None:
    """(size, mtime_ns) of one Git-ignored path and the entries below it; None past `limit` entries.
    deep: every depth, a folder by its presence only (its entries count); else the first level, folders with their time."""
    out: dict[str, tuple[int, int]] = {}
    stack = [rel]
    while stack:
        item = stack.pop()
        if time.perf_counter() > deadline:
            raise TimeoutError("ignored entries past their time budget")
        try:
            st = os.lstat(os.path.join(root, item))
        except FileNotFoundError:
            continue
        folder = stat.S_ISDIR(st.st_mode) and not getattr(st, "st_file_attributes", 0) & _REPARSE_POINT
        descend = folder and (deep or item == rel)
        out[item] = (-1, 0) if descend else (st.st_size, st.st_mtime_ns)
        if len(out) > limit:
            return None
        if descend:
            with os.scandir(os.path.join(root, item)) as it:
                stack += [f"{item}/{e.name}" for e in it if not _not_an_input(e.name)
                          and not excluded(f"{item}/{e.name}") and not _in_dirs(f"{item}/{e.name}", prefixes)]
    return out


def _own_prefixes(root: str) -> tuple[str, ...]:
    """AIEFFICIENCY's own state and runtime folders inside this project (its database changes at every hook)."""
    from .paths import state_dir_str

    own = [state_dir_str(), os.path.join(os.path.dirname(state_dir_str()), "runtime")]
    out = []
    for folder in own:
        try:
            rel = os.path.relpath(os.path.realpath(folder), os.path.realpath(root))
        except ValueError:
            continue
        if rel != os.curdir and rel != os.pardir and not rel.startswith(os.pardir + os.sep):
            out.append(rel.replace("\\", "/").lower() + "/")
    return tuple(out)

@functools.lru_cache(maxsize=64)
def _matcher(globs: tuple[str, ...]):
    """The name of a path, or the whole path for a glob with '/', matches one of the globs (case-insensitive).
    One regular expression per glob table (fnmatch.fnmatchcase(s, g) is re.match(fnmatch.translate(g), s)): a loop of
    fnmatch calls was 0.45 s of a 1.5 s `aieff run` in one project (128 000 calls)."""
    low = tuple(g.lower() for g in globs if not g.replace("\\", "/").endswith("/"))
    if not low:
        return lambda rel: False
    by_name = re.compile("|".join(f"(?:{fnmatch.translate(g)})" for g in low)).match
    paths = [g for g in low if "/" in g]
    by_path = re.compile("|".join(f"(?:{fnmatch.translate(g)})" for g in paths)).match if paths else None

    def match(rel: str) -> bool:
        rel_l = rel.replace("\\", "/").lower()
        return (by_name(rel_l.rsplit("/", 1)[-1]) is not None
                or (by_path is not None and by_path(rel_l) is not None))

    return match


def _exclusion_matcher(ignore: tuple[str, ...], matches_ignored, *, tracked: bool = False):
    """Generic document patterns still compare documents; explicit exclusions and journals remain policy.
    tracked: the path is in the Git index, where only the named agent journals count as journals."""
    matches_extra = _matcher(tuple(g for g in ignore if g.lower() not in DEFAULT_IGNORE))
    journal = Fingerprint.is_tracked_journal if tracked else Fingerprint.is_journal
    return lambda rel: matches_extra(rel) or (matches_ignored(rel) and journal(rel))


def _git(root: str, *args: str, data: bytes | None = None, index: str | None = None) -> subprocess.CompletedProcess:
    """index: the snapshot's own copy of the index (_private_index), which Git may refresh and write as a plain git
    status does; without it Git takes no optional locks, so the project's own index is never written."""
    if index is None:
        cmd, env = ["git", "--no-optional-locks"], {"GIT_OPTIONAL_LOCKS": "0"}
    else:
        # core.splitIndex=false: a split index would put a sharedindex.* file into the project's Git folder.
        cmd, env = ["git", "-c", "core.splitIndex=false"], {"GIT_OPTIONAL_LOCKS": "1", "GIT_INDEX_FILE": index}
    return subprocess.run([*cmd, "-C", root, *args], input=data, capture_output=True,
                          timeout=GIT_TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          check=False, env={**os.environ, **env, "LC_ALL": "C"})


def _records(raw: bytes) -> list[str]:
    if raw and not raw.endswith(b"\0"):
        raise ValueError("incomplete Git records")
    return raw.decode("utf-8", "surrogateescape").split("\0")[:-1]


def _metadata(st) -> tuple[int, ...]:
    # Windows lstat and fstat can report different creation/change times for the same file.
    return (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev)


class _ContentCache:
    """Content values of files a snapshot had to read, kept between snapshots: in a
    freshly checked-out worktree every tracked file sits in Git's racy window until something rewrites the index (our
    git status runs without optional locks and never refreshes it), so each snapshot read the whole tree (27 MB, 0.7 s
    of the 1.5 s budget on an idle machine) and ran out of time under load; changed and untracked files, folder scans and
    named inputs were read again on every snapshot too. An entry stands for the file only while its _file_key (mode,
    size, mtime and the change time every write moves) and the index blob are the same, and both times lie
    CHANGE_WINDOW_NS before the start of the read that made it (Git's racy rule against our own clock): a same-size edit
    in the same clock tick is read again. One JSON file per snapshot root in <state>/cache/content/, outside the
    per-generation STATE_FILES: a new generation or a rollback starts empty, and a lost or broken file only costs a read."""

    def __init__(self, name: str):
        from .paths import state_dir_str

        self.path = os.path.join(state_dir_str(), "cache", "content", name + ".json")
        self.old: dict | None = None
        self.new: dict = {}
        self.dirty = False

    @classmethod
    def for_root(cls, root: str) -> _ContentCache:
        from .paths import project_id

        return cls(project_id(root))

    def _loaded(self) -> dict:
        if self.old is None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self.old = data["files"] if data.get("v") == 1 and isinstance(data.get("files"), dict) else {}
            except (OSError, ValueError, AttributeError, KeyError):
                self.old = {}
        return self.old

    def get(self, path: str, key: tuple, blob: str | None) -> tuple | None:
        entry = self._loaded().get(path)
        try:
            stored, stored_blob, result, checked = entry
            if (tuple(stored) == key and stored_blob == blob and isinstance(result, list)
                    and max(key[2], key[3]) < checked - CHANGE_WINDOW_NS):
                self.new[path] = entry
                return tuple(result)
        except (TypeError, ValueError):
            pass
        return None

    def put(self, path: str, key: tuple, blob: str | None, result: tuple, checked: int) -> None:
        self._loaded()
        self.new[path] = [list(key), blob, list(result), checked]
        self.dirty = True

    def save(self, complete: bool) -> None:
        """complete: the snapshot read every file it needed, so entries it did not use are dropped; otherwise (past the
        budget) the new entries are added to the old ones and the next snapshot starts further on."""
        if self.old is None:
            return
        files = self.new if complete else {**self.old, **self.new}
        if not self.dirty and len(files) == len(self.old):
            return
        if len(files) > MAX_ENTRIES:
            files = self.new
        tmp = f"{self.path}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"v": 1, "files": files}, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError:  # another snapshot holds or replaced the file: the next one writes it
            try:
                os.remove(tmp)
            except OSError:
                pass


class _Snapshot:
    def __init__(self, cache: _ContentCache | None = None):
        self.deadline = time.perf_counter() + WALK_BUDGET_S
        self.bytes = 0
        self.cache = cache

    def check_budget(self, size: int = 0) -> None:
        self.bytes += size
        if self.bytes > MAX_BYTES or time.perf_counter() > self.deadline:
            raise ValueError("content scan budget exceeded")

    def metadata(self, path: str, missing: bool = False) -> tuple | None:
        """Path metadata instead of content, for untracked build output: no bytes are read, so no budget is used."""
        self.check_budget()
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            if missing:
                return None
            raise
        return "meta", st.st_mode, st.st_size, st.st_mtime_ns

    def content(self, path: str, missing: bool = False, blob: str | None = None, key: tuple | None = None) -> tuple | None:
        """blob: the file's id in the Git index; when the content matches it (as is or with CRLF stored as LF) the
        result is the blob form, the same value the file gets on the fast path once outside the racy windows.
        With a cache, a file unchanged since an earlier read outside the racy window is not read again; key: its
        _file_key when the caller has just read it."""
        if self.cache is None:
            return self._read(path, missing, blob)
        self.check_budget()
        name = os.path.normcase(os.path.abspath(path))
        key = key or _file_key(path)
        if key is not None:
            found = self.cache.get(name, key, blob)
            if found is not None:
                return found
        checked = time.time_ns()
        result = self._read(path, missing, blob)
        if key is not None and result is not None and _file_key(path) == key:
            self.cache.put(name, key, blob, result, checked)
        return result

    def _read(self, path: str, missing: bool, blob: str | None) -> tuple | None:
        self.check_budget()
        try:
            before = os.lstat(path)
        except FileNotFoundError:
            if missing:
                return None
            raise
        if not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & _REPARSE_POINT:
            raise ValueError("non-regular input or unresolved link")
        key = _file_key(path) if blob else None
        h = hashlib.sha256()
        # Streamed for any size (a file over 8 MB had one value inside the racy window and another
        # after it).
        algo = (hashlib.sha256 if len(blob) == 64 else hashlib.sha1) if key is not None else None
        raw = algo(b"blob %d\0" % before.st_size) if algo else None
        crlf, cr_end, matched = 0, False, False
        with open(path, "rb") as stream:
            opened = os.fstat(stream.fileno())
            # On Windows fstat does not report executable suffix permission bits.
            if stat.S_IFMT(before.st_mode) != stat.S_IFMT(opened.st_mode) or _metadata(before)[1:] != _metadata(opened)[1:]:
                raise ValueError("input changed while opening")
            while block := stream.read(READ_BLOCK):
                self.check_budget(len(block))
                h.update(block)
                if raw is not None:
                    raw.update(block)
                    crlf += block.count(b"\r\n") + (cr_end and block[:1] == b"\n")
                    cr_end = block[-1:] == b"\r"
            if raw is not None:
                matched = raw.hexdigest() == blob or bool(crlf) and self._lf_blob(stream, algo, before.st_size - crlf) == blob
            after = os.fstat(stream.fileno())
            if _metadata(opened) != _metadata(after) or opened.st_ctime_ns != after.st_ctime_ns:
                raise ValueError("input changed while reading")
        after = os.lstat(path)
        if _metadata(before) != _metadata(after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError("input changed after reading")
        if matched:
            if _file_key(path) != key:
                raise ValueError("input changed while reading")
            return _blob_form(key, blob)
        return before.st_mode, before.st_mtime_ns, h.hexdigest()

    def _lf_blob(self, stream, algo, size: int) -> str:
        """The blob id of the stream with CRLF stored as LF (core.autocrlf, text attributes)."""
        stream.seek(0)
        h = algo(b"blob %d\0" % size)
        carry = b""
        while block := stream.read(READ_BLOCK):
            self.check_budget(len(block))
            block = carry + block
            carry = b"\r" if block.endswith(b"\r") else b""
            h.update(block[:len(block) - len(carry)].replace(b"\r\n", b"\n"))
        h.update(carry)
        return h.hexdigest()


def _blob_form(key: tuple, oid: str) -> tuple:
    return *key, "blob", oid


_FILETIME_UNIX_EPOCH = 116_444_736_000_000_000  # 100 ns units from 1601-01-01 to 1970-01-01
_windows_key_reader = None


def _file_key(path: str) -> tuple | None:
    """(mode, size, mtime_ns, change_ns) of a regular file that is not a link; None when it is missing, is not such a
    file or its change time is unknown. The change time is the last data or metadata change: POSIX ctime; on Windows
    Python's st_ctime is the creation time, so one kernel32 call reads the NTFS ChangeTime with the size, the mtime
    and the attributes (mode there is the read-only attribute)."""
    if os.name != "nt":
        try:
            st = os.lstat(path)
        except OSError:
            return None
        return (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns) if stat.S_ISREG(st.st_mode) else None
    global _windows_key_reader
    if _windows_key_reader is None:
        _windows_key_reader = _windows_file_key() or False
    return _windows_key_reader(path) if _windows_key_reader else None


def _windows_key(attributes: int, size: int, written: int, changed: int) -> tuple | None:
    if attributes & 0x410 or not changed:  # FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT
        return None
    return attributes & 1, size, (written - _FILETIME_UNIX_EPOCH) * 100, (changed - _FILETIME_UNIX_EPOCH) * 100


def _windows_file_key():
    """A function path -> _file_key on Windows: GetFileInformationByName (Windows 11 24H2; no handle, the call os.stat
    itself makes), else a FILE_READ_ATTRIBUTES handle with FileBasicInfo and FileStandardInfo."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (ImportError, OSError, AttributeError):
        return None

    class _StatBasic(ctypes.Structure):  # FILE_STAT_BASIC_INFORMATION
        _fields_ = [("FileId", ctypes.c_int64), ("CreationTime", ctypes.c_int64), ("LastAccessTime", ctypes.c_int64),
                    ("LastWriteTime", ctypes.c_int64), ("ChangeTime", ctypes.c_int64),
                    ("AllocationSize", ctypes.c_int64), ("EndOfFile", ctypes.c_int64), ("FileAttributes", wintypes.DWORD),
                    ("ReparseTag", wintypes.DWORD), ("NumberOfLinks", wintypes.DWORD), ("DeviceType", wintypes.DWORD),
                    ("DeviceCharacteristics", wintypes.DWORD), ("Reserved", wintypes.DWORD),
                    ("VolumeSerialNumber", ctypes.c_int64), ("FileId128", ctypes.c_ubyte * 16)]

    class _Basic(ctypes.Structure):  # FILE_BASIC_INFO
        _fields_ = [("CreationTime", ctypes.c_int64), ("LastAccessTime", ctypes.c_int64),
                    ("LastWriteTime", ctypes.c_int64), ("ChangeTime", ctypes.c_int64), ("FileAttributes", wintypes.DWORD)]

    class _Standard(ctypes.Structure):  # FILE_STANDARD_INFO
        _fields_ = [("AllocationSize", ctypes.c_int64), ("EndOfFile", ctypes.c_int64), ("NumberOfLinks", wintypes.DWORD),
                    ("DeletePending", wintypes.BOOLEAN), ("Directory", wintypes.BOOLEAN)]

    create = k32.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                       wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    query = k32.GetFileInformationByHandleEx
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    query.restype = wintypes.BOOL
    close = k32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value

    def by_handle(path: str) -> tuple | None:
        # FILE_READ_ATTRIBUTES, share read/write/delete, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT
        handle = create(path, 0x80, 7, None, 3, 0x02000000 | 0x00200000, None)
        if handle in (None, invalid):
            return None
        try:
            basic, standard = _Basic(), _Standard()
            if not (query(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic))  # FileBasicInfo
                    and query(handle, 1, ctypes.byref(standard), ctypes.sizeof(standard))):  # FileStandardInfo
                return None
        finally:
            close(handle)
        return _windows_key(basic.FileAttributes, standard.EndOfFile, basic.LastWriteTime, basic.ChangeTime)

    by_name = getattr(k32, "GetFileInformationByName", None)
    if by_name is None:
        return by_handle
    by_name.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG]
    by_name.restype = wintypes.BOOL
    size = ctypes.sizeof(_StatBasic)

    def read(path: str) -> tuple | None:
        info = _StatBasic()
        if by_name(path, 3, ctypes.byref(info), size):  # FileStatBasicByNameInfo
            return _windows_key(info.FileAttributes, info.EndOfFile, info.LastWriteTime, info.ChangeTime)
        return by_handle(path)  # file systems and paths the call does not support, and missing files

    read.by_handle = by_handle
    return read


def _git_index_file(root: str) -> str | None:
    """The index of a worktree root without running Git: .git/index, or <gitdir>/index for the gitdir: line of a
    linked worktree's .git file. None when Git may read another index (GIT_DIR, GIT_INDEX_FILE)."""
    if os.environ.get("GIT_INDEX_FILE") or os.environ.get("GIT_DIR"):
        return None
    dot = os.path.join(root, ".git")
    try:
        if os.path.isdir(dot):
            return os.path.join(dot, "index")
        with open(dot, encoding="utf-8") as f:
            line = f.readline().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not line.startswith("gitdir:"):
        return None
    return os.path.join(root, line[len("gitdir:"):].strip(), "index")


# Our git status takes no optional locks, so in a worktree whose index nobody has rewritten
# since checkout every tracked file stays in Git's racy window and each snapshot made Git re-read them all (0.26-0.47 s
# idle in fresh clones of two projects, past GIT_TIMEOUT_S under load; 17 ms once refreshed). The snapshot
# therefore gives Git its own copy of the index in <state>/cache/index/, which Git refreshes and writes as a plain
# git status would; the project's index is only read. A copy stands for one version of that index (file id, size,
# mtime) and keeps its mtime, so Git's racy rule and racy_from see the same entries as in the original until Git has
# checked them. Not used for a split index or when the environment points Git at another index.
PRIVATE_INDEX_MAX = 256  # copies kept, about 0.1-0.2 MB each for these projects
PRIVATE_INDEX_IDLE_NS = 14 * 86400 * 1_000_000_000  # a copy made this long ago belongs to an idle or removed worktree
PRIVATE_LOCK_STALE_NS = 60_000_000_000  # a lock left by a Git killed at GIT_TIMEOUT_S would stop every later refresh


def _private_index(index_file: str) -> str | None:
    """The snapshot's own copy of index_file as it is now, made on first use; None: Git reads the project's index."""
    from .paths import state_dir_str

    if os.environ.get("GIT_TEST_SPLIT_INDEX"):
        return None
    try:
        st = os.stat(index_file)
        folder = os.path.join(state_dir_str(), "cache", "index")
        name = os.path.normcase(os.path.abspath(index_file)).encode("utf-8", "surrogatepass")
        prefix = hashlib.sha256(name).hexdigest()[:16]
        target = os.path.join(folder, f"{prefix}-{st.st_ino}-{st.st_size}-{st.st_mtime_ns}")
        if os.path.exists(target):
            lock = target + ".lock"
            try:
                if os.stat(lock).st_mtime_ns < time.time_ns() - PRIVATE_LOCK_STALE_NS:
                    os.remove(lock)
            except OSError:
                pass
            return target
        # A split index keeps its entries in sharedindex.* files next to it, in the project's Git folder.
        if any(entry.startswith("sharedindex.") for entry in os.listdir(os.path.dirname(index_file))):
            return None
        with open(index_file, "rb") as f:
            opened = os.fstat(f.fileno())
            data = f.read()
        if (opened.st_ino, opened.st_size, opened.st_mtime_ns) != (st.st_ino, st.st_size, st.st_mtime_ns) \
                or len(data) != st.st_size:
            return None  # replaced while we read it: the next snapshot copies the new one
        os.makedirs(folder, exist_ok=True)
        tmp = f"{target}.{os.getpid()}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, target)
        except OSError:  # another snapshot made the same copy and Git holds it open
            try:
                os.remove(tmp)
            except OSError:
                pass
            if not os.path.exists(target):
                return None
        _prune_private_indexes(folder, prefix, os.path.basename(target))
        return target
    except (OSError, ValueError):
        return None


def _prune_private_indexes(folder: str, prefix: str, keep: str) -> None:
    """Drops the copies of earlier versions of the same index, copies made PRIVATE_INDEX_IDLE_NS ago and, past
    PRIVATE_INDEX_MAX, the oldest ones. A snapshot whose copy goes away under it reads the project's index instead
    (_git_fingerprint: Git reads a missing index as an empty one)."""
    now = time.time_ns()
    try:
        entries = [(entry, _made_ns(entry.stat())) for entry in os.scandir(folder)
                   if not entry.name.startswith(keep) and entry.is_file()]
    except OSError:
        return
    stale = [entry for entry, made in entries if entry.name.startswith(prefix + "-") or made < now - PRIVATE_INDEX_IDLE_NS]
    rest = sorted(((made, entry.path) for entry, made in entries if entry not in stale), reverse=True)
    for path in [entry.path for entry in stale] + [path for _made, path in rest[PRIVATE_INDEX_MAX - 1:]]:
        try:
            os.remove(path)
        except OSError:  # Git has it open: a later snapshot removes it
            pass


def _made_ns(st) -> int:
    """Creation time where the platform has one (st_birthtime_ns: Windows, Python 3.12+), else the change time."""
    made = getattr(st, "st_birthtime_ns", None)
    return made if made is not None else st.st_ctime_ns


def _hash_fields(h, *fields) -> None:
    h.update(json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")


HEAD_PART = ":HEAD"  # key of Fingerprint.parts for the Git HEAD commit and branch (no path starts with ':')
HEAD_SHOWN = "(Git HEAD or branch)"


def _add_part(parts: dict, key: str, *fields) -> None:
    h = parts.get(key)
    if h is None:
        h = parts[key] = hashlib.sha256()
    _hash_fields(h, *fields)


def _finish_parts(parts: dict) -> dict[str, str]:
    return {key: h.hexdigest()[:16] for key, h in parts.items()}


def changed_paths(before: Fingerprint, after: Fingerprint) -> list[str]:
    """Input paths whose part of the value differs between two complete snapshots of one root, sorted, with a moved
    Git HEAD or branch first as HEAD_SHOWN; [] when either snapshot is incomplete. The exclusions are the snapshot's
    own ([fingerprint] ignore, journals, output folders); Git-ignored inputs are named by checkrun.ignored_changes."""
    a, b = getattr(before, "parts", None) or {}, getattr(after, "parts", None) or {}
    if before.value is None or after.value is None or not a or not b:
        return []
    changed = sorted(key for key in a.keys() | b.keys() if a.get(key) != b.get(key) and key != HEAD_PART)
    return [HEAD_SHOWN, *changed] if a.get(HEAD_PART) != b.get(HEAD_PART) else changed


def _git_fingerprint(root: str, ignore: tuple[str, ...]) -> Fingerprint:
    t0 = time.perf_counter()
    fp = Fingerprint(root=root, kind="git", value=None)
    fp.ignore_globs = ignore
    prefixes = _dir_prefixes(ignore)
    excluded_untracked = _exclusion_matcher(ignore, _matcher(ignore))
    excluded = _exclusion_matcher(ignore, _matcher(ignore), tracked=True)
    ignored_prefixes = prefixes + _own_prefixes(root)
    work_tree = os.environ.get("GIT_WORK_TREE")
    if work_tree and os.path.normcase(os.path.realpath(work_tree)) != os.path.normcase(os.path.realpath(root)):
        # Git status would describe another folder than the one the check reads.
        fp.note = "GIT_WORK_TREE points Git at another folder"
        return fp
    cache = _ContentCache.for_root(root)
    try:
        # Read before Git runs: a later index write only moves the window later, so an older time reads more files.
        index_file = _git_index_file(root)
        private = _private_index(index_file) if index_file else None
        for copy in (private, None) if private else (None,):
            try:
                racy_from = os.stat(copy or index_file).st_mtime_ns - RACY_WINDOW_NS if index_file else None
            except OSError:
                racy_from = None
            status = _git(root, "status", "--porcelain=v2", "-z", "--branch", "--untracked-files=all",
                          "--ignore-submodules=none", "--ignored=matching", index=copy)
            # -v tags entries git status does not compare with the working file: lowercase for assume-unchanged, S
            # for skip-worktree. Only an "H" entry can stand for its content.
            index = _git(root, "ls-files", "--stage", "-v", "-z", index=copy)
            if not (status.returncode or index.returncode) and (copy is None or os.path.exists(copy)):
                break  # else the copy broke or went away under another snapshot: the project's index decides
        if status.returncode or index.returncode:
            raise ValueError(f"git status rc={status.returncode}, git ls-files rc={index.returncode}")
        # The walk of Git-ignored entries gets its own budget from here: counted before `git status` (0.43-0.54 s in
        # one project's copies), it was spent before the walk began and every ignored input read "too many".
        ignored_deadline = time.perf_counter() + IGNORED_BUDGET_S
        h = hashlib.sha256()
        _hash_fields(h, ignore)
        parts: dict = {}
        paths = {}
        blobs = {}  # tracked path -> blob id in the index, for paths git status reports unchanged
        for record in _records(index.stdout):
            meta, path = record.split("\t", 1)
            tag, mode, oid, stage = meta.split()
            if mode == "160000":
                raise ValueError("Git submodule contents are not covered")
            if not _in_dirs(path, prefixes) and not excluded(path):
                paths[path] = True
                if stage == "0" and tag == "H":
                    blobs[path] = oid
                _hash_fields(h, path, meta)
                _add_part(parts, path, meta)
        count = 0
        status_lines = iter(_records(status.stdout))
        for token in status_lines:
            if token.startswith("# branch.oid "):
                fp.head = token.removeprefix("# branch.oid ")
                _hash_fields(h, token)
                _add_part(parts, HEAD_PART, token)
            elif token.startswith("# branch.head "):
                branch = token.removeprefix("# branch.head ")
                fp.branch = None if branch == "(detached)" else branch
                _hash_fields(h, token)
                _add_part(parts, HEAD_PART, token)
            elif token.startswith("! "):
                # Ignored entries enter only a built-in declaration's value (checkrun._input_coverage).
                _note_git_ignored(fp, root, token[2:], ignored_prefixes, excluded_untracked, ignored_deadline)
            elif not token.startswith("#"):
                marker = token[0]
                fields = {"1": 8, "2": 9, "u": 10, "?": 1}.get(marker)
                if fields is None:
                    raise ValueError("unrecognized Git status entry")
                path = token.split(" ", fields)[fields]
                orig = next(status_lines) if marker == "2" else None
                blobs.pop(path, None)
                if orig:
                    blobs.pop(orig, None)
                if path.endswith("/"):
                    # An agent's worktree (.worktrees/x, .claude/worktrees/x) is never an input of the enclosing
                    # project: two untracked ones made every snapshot of the enclosing project unknown.
                    if marker == "?" and any(part.lower() in AGENT_DIRS for part in path.rstrip("/").split("/")):
                        continue
                    raise ValueError("nested repository contents are not covered")
                # An untracked file in a cache or dependency folder (__pycache__ without a .gitignore entry): outside
                # the snapshot as in a folder scan, else a first run that writes bytecode voids its own receipt.
                in_output_dir = _in_dirs(path, prefixes) or marker == "?" and _in_skipped_dir(path, UNTRACKED_SKIP_DIRS)
                if in_output_dir or (excluded_untracked if marker == "?" else excluded)(path):
                    if not in_output_dir:
                        try:
                            fp._note_ignored(path, os.stat(os.path.join(root, path)).st_mtime)
                        except FileNotFoundError:
                            pass
                    if not orig or _in_dirs(orig, prefixes) or excluded(orig):
                        continue
                else:
                    paths[path] = marker != "?"
                    if marker == "?" and _in_skipped_dir(path, BUILD_OUTPUT_DIRS):
                        fp.build_output.add(path)
                _hash_fields(h, token, orig)
                for named in (path, orig) if orig else (path,):
                    _add_part(parts, named, token, orig)
                count += 1
        for name in ROOT_CONFIG_FILES:
            paths.setdefault(name, True)
        if len(paths) > MAX_ENTRIES:
            raise ValueError(f"more than {MAX_ENTRIES} paths")
        scanner = _Snapshot(cache)
        by_folder: dict[str, int] = {}
        changed_before = time.time_ns() - CHANGE_WINDOW_NS
        for path, missing in sorted(paths.items()):
            full = os.path.join(root, path)
            oid = blobs.get(path)
            key = None
            if oid is not None and racy_from is not None:
                # Unchanged per git status, outside the racy window and not changed since: the index blob id stands
                # for the content, and the change time for the bytes that map to it.
                scanner.check_budget()
                key = _file_key(full)
                if key is not None and key[2] < racy_from and key[3] < changed_before:
                    _hash_fields(h, path, _blob_form(key, oid))
                    _add_part(parts, path, _blob_form(key, oid))
                    continue
            if path in fp.build_output:
                content = scanner.metadata(full, missing=missing)
            else:
                folder = "/".join(path.split("/")[:-1][:2]) or "."
                read_before = scanner.bytes
                try:
                    content = scanner.content(full, missing=missing, blob=oid, key=key)
                except ValueError as exc:
                    if str(exc) != "content scan budget exceeded":
                        raise
                    # Name the folder that used the budget: where most bytes went, else the one being read.
                    by_folder[folder] = by_folder.get(folder, 0) + scanner.bytes - read_before
                    top = max(by_folder, key=by_folder.get)
                    raise ValueError(f"content scan budget exceeded; most of it was read in {top}/ "
                                     f"({by_folder[top] // 1024} KiB), now in {folder}/") from exc
                by_folder[folder] = by_folder.get(folder, 0) + scanner.bytes - read_before
            _hash_fields(h, path, content)
            _add_part(parts, path, content)
        fp.files = count
        fp.value = "g4:" + h.hexdigest()
        fp.parts = _finish_parts(parts)
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError, StopIteration) as exc:
        fp.note = f"incomplete Git snapshot ({type(exc).__name__})"
        if isinstance(exc, ValueError):
            fp.note += f": {exc}"
    cache.save(complete=fp.value is not None)
    fp.ms = (time.perf_counter() - t0) * 1000
    return fp


_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT


def _is_junction(entry) -> bool:
    """DirEntry.is_junction() exists from Python 3.12; on 3.11 (pyproject: >= 3.11) look at the reparse-point
    attribute instead. A symlink is not followed either way."""
    fn = getattr(entry, "is_junction", None)
    if fn is not None:
        return bool(fn())
    if entry.is_symlink():
        return True
    try:
        return bool(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & _REPARSE_POINT)
    except (OSError, AttributeError):
        return False


def _walk_fingerprint(root: str, ignore: tuple[str, ...]) -> Fingerprint:
    t0 = time.perf_counter()
    fp = Fingerprint(root=root, kind="walk", value=None)
    fp.ignore_globs = ignore
    prefixes = _dir_prefixes(ignore)
    matches_ignored = _matcher(ignore)
    excluded = _exclusion_matcher(ignore, matches_ignored)
    seen: list[tuple[str, tuple]] = []
    stack = [(root, "")]
    visited = 0
    scanner = _Snapshot(_ContentCache.for_root(root))
    try:
        while stack:
            folder, prefix = stack.pop()
            scanner.check_budget()
            with os.scandir(folder) as entries:
                for entry in entries:
                    scanner.check_budget()
                    visited += 1
                    if visited > MAX_ENTRIES:
                        raise ValueError(f"more than {MAX_ENTRIES} entries")
                    rel = prefix + entry.name.replace("\\", "/")
                    if _in_dirs(rel, prefixes):
                        continue
                    if entry.name.lower() == ".git" and folder != root:
                        raise ValueError("nested repository metadata is not covered")
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.lower() in SKIP_DIRS or (folder == root and entry.name.lower() in SKIP_TOP_DIRS):
                            continue
                        if _is_junction(entry):
                            raise ValueError("unresolved directory link")
                        stack.append((entry.path, rel + "/"))
                    else:
                        if matches_ignored(rel):
                            fp._note_ignored(rel, entry.stat(follow_symlinks=False).st_mtime)
                        if not excluded(rel):
                            seen.append((rel, scanner.content(entry.path)))
        h = hashlib.sha256()
        _hash_fields(h, ignore)
        parts: dict = {}
        for rel, content in sorted(seen):
            _hash_fields(h, rel, content)
            _add_part(parts, rel, content)
        fp.files = len(seen)
        fp.value = "w2:" + h.hexdigest()
        fp.parts = _finish_parts(parts)
    except (OSError, ValueError) as exc:
        fp.note = f"incomplete folder snapshot ({type(exc).__name__})"
        if isinstance(exc, ValueError):
            fp.note += f": {exc}"
    scanner.cache.save(complete=fp.value is not None)
    fp.ms = (time.perf_counter() - t0) * 1000
    return fp


def _git_ignores(root: str, path: str) -> bool | None:
    try:
        result = _git(root, "check-ignore", "-q", "--", path)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {0: True, 1: False}.get(result.returncode)


def resolve_root(start: str, git_root: str | None = None) -> tuple[str, str]:
    """Like find_root, but a folder that its enclosing git repository ignores is not part of that
    repository's state: then use the nearest project marker below the git root (or the folder itself).
    A tracked folder with its own .aiefficiency.toml between the start and the git root is a project with its own
    policy: the nearest such folder, scanned as a folder like an ignored one.
    On Git failure, the requested folder is only an unverified scope for history, never a reusable project."""
    root, kind = (git_root, "git") if git_root is not None else find_root(start)
    if kind != "git":
        return root, kind
    start_abs = os.path.abspath(start)
    if os.path.normcase(start_abs) == os.path.normcase(root):
        return root, kind
    ignored = _git_ignores(root, start_abs)
    if ignored is None:
        return start_abs, "unknown"
    if not ignored:
        nested = next(nested_policy_roots(start_abs, root, ROOT_CONFIG_FILES[0]), None)
        return (nested, "walk") if nested is not None else (root, kind)
    cur = start_abs
    while os.path.normcase(cur) != os.path.normcase(root):
        if any(os.path.exists(os.path.join(cur, m)) for m in ROOT_MARKERS):
            return cur, "walk"
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return start_abs, "walk"


def selected_git_worktree(start: str) -> str | None:
    """Resolve a literal Git selection, including descendants, and reject redirected Git worktrees."""
    overrides = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    if any(key.upper() in overrides for key in os.environ) or not os.path.isdir(start):
        return None
    if os.path.normcase(os.path.realpath(start)) != os.path.normcase(start):
        return None
    root, kind = find_root(start)
    if kind != "git":
        return None
    try:
        found = _git(start, "rev-parse", "--show-toplevel")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    path = os.fsdecode(found.stdout.rstrip(b"\r\n"))
    if found.returncode == 0 and os.path.isabs(path) and os.path.normcase(os.path.normpath(path)) == os.path.normcase(root):
        # A folder the worktree ignores (a plain copy under Temp/) is not part of its state:
        # its scope is unknown rather than the enclosing checkout's.
        if os.path.normcase(os.path.normpath(start)) != os.path.normcase(root) and _git_ignores(root, start) is not False:
            return None
        return root
    return None


def _git_common_dir(worktree: str) -> str | None:
    """The shared Git directory of a worktree root, read from its `.git` entry without running Git."""
    dot = os.path.join(worktree, ".git")
    try:
        if os.path.isdir(dot):
            gitdir = dot
        else:
            with open(dot, encoding="utf-8") as f:
                line = f.readline().strip()
            if not line.startswith("gitdir:"):
                return None
            gitdir = os.path.join(worktree, line[len("gitdir:"):].strip())
        common = os.path.join(gitdir, "commondir")
        if os.path.isfile(common):
            with open(common, encoding="utf-8") as f:
                gitdir = os.path.join(gitdir, f.readline().strip())
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return os.path.normcase(os.path.realpath(gitdir))


def same_git_repository(a: str, b: str) -> bool:
    """Both folders are worktree roots that share one Git repository."""
    common = _git_common_dir(a)
    return common is not None and common == _git_common_dir(b)


RUNNER_MAX_FILES = 256


def runner_digest(folder: str) -> tuple[str, int] | None:
    """SHA-256 over the names and contents of the *.py files directly in a run_checks runner folder."""
    if os.path.normcase(os.path.realpath(folder)) != os.path.normcase(os.path.abspath(folder)):
        return None
    scanner = _Snapshot()
    h = hashlib.sha256()
    try:
        with os.scandir(folder) as entries:
            names = sorted(entry.name for entry in entries if entry.name.lower().endswith(".py"))
        if len(names) > RUNNER_MAX_FILES:
            return None
        for name in names:
            _hash_fields(h, name, scanner.content(os.path.join(folder, name))[2])
    except (OSError, ValueError):
        return None
    return h.hexdigest(), len(names)


EXE_HASH_MAX_BYTES = 1024 * 1024  # larger programs are compared by size and change time (env_signature)
_VENV_LAUNCHERS = {"uv", "uv.exe", "poetry", "pipenv", "hatch", "pdm", "tox", "nox"}
_NODE_LAUNCHERS = {"npm", "npm.cmd", "npx", "npx.cmd", "pnpm", "yarn", "bun", "node", "node.exe"}


def _program(cmd: str) -> str:
    """The program of the check: the first part that is not a setup step, after variable settings and wrappers
    (`timeout 600 python ...` runs python, not timeout; classify.program_and_args)."""
    from .classify import _is_setup, _parts, join_lines, normalize, program_and_args, split_cd

    _, rest = split_cd(join_lines(cmd))
    for part in _parts(rest):
        if _is_setup(normalize(part)):
            continue
        prog, _ = program_and_args(part)
        if prog:
            return prog
    return ""


def _sig(path: str) -> str:
    try:
        st = os.stat(path)
        return f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return "missing"


def _site_packages(venv: str) -> list[str]:
    out = [os.path.join(venv, "Lib", "site-packages")]
    lib = os.path.join(venv, "lib")
    try:
        out += [os.path.join(lib, d, "site-packages") for d in os.listdir(lib) if d.startswith("python")]
    except OSError:
        pass
    return [p for p in out if os.path.isdir(p)]


def input_gap(cmd: str, cwd: str, root: str, kind: str, ignore: tuple[str, ...],
              argv: tuple[str, ...] | None = None, extra_files: tuple[str, ...] = (),
              named: tuple[str, ...] = ()) -> str:
    """Check explicitly named paths against the snapshot's coverage policy. named: absolute paths given with
    `aieff run --input`; they are hashed by input_signature, so the command naming them (or a file under a named
    folder) is covered wherever they are."""
    from . import classify

    if argv is None:
        _, rest = classify.split_cd(classify.join_lines(cmd))
        args = [arg for part in classify._parts(rest) for arg in classify.without_output_values(*classify.program_and_args(part))]
    else:
        args = classify.without_output_values(argv[0] if argv else None, argv[1:])
    paths = set()
    declared = {os.path.normcase(path) for path in extra_files}
    root_key = os.path.normcase(os.path.realpath(root))
    named_real = [os.path.normcase(os.path.realpath(p)) for p in named]
    prefixes = _dir_prefixes(ignore)
    excluded = _exclusion_matcher(ignore, _matcher(ignore))
    for arg in args:
        field, equal, value = arg.partition("=")
        if equal and field.startswith("-"):
            arg = value
        if arg.startswith(("http://", "https://")):
            return "command names a network input"
        name = classify.to_native_path(os.path.expanduser(arg.split("::", 1)[0]))
        if not name or "\0" in name:
            continue
        lexical = os.path.abspath(os.path.join(cwd, name))
        real = os.path.realpath(lexical)
        if named_real and any(_under(real, base) for base in named_real):
            continue
        exists = os.path.exists(lexical)
        outside = os.path.isabs(name) or name.startswith(("../", "..\\")) or exists
        try:
            rel = os.path.relpath(real, root_key).replace("\\", "/")
        except (OSError, ValueError):
            if outside:
                return "command names an input outside the project"
            continue
        if rel == ".." or rel.startswith("../"):
            if outside:
                return "command names an input outside the project"
            continue
        if not exists:
            continue
        if os.path.normcase(lexical) != os.path.normcase(real):
            return "command names a redirected input"
        if rel in ROOT_CONFIG_FILES or rel == "." or os.path.normcase(rel) in declared:
            continue
        parts = rel.lower().split("/")
        if _in_dirs(rel, prefixes) or excluded(rel) or any(
                piece in SKIP_DIRS for piece in parts) or kind == "walk" and parts[0] in SKIP_TOP_DIRS:
            return "command names an input excluded by the project snapshot"
        paths.add(rel)
    if kind == "git" and paths:
        data = b"\0".join(p.encode("utf-8", "surrogateescape") for p in sorted(paths)) + b"\0"
        try:
            ignored = _git(root, "check-ignore", "-z", "--stdin", data=data)
        except (OSError, subprocess.TimeoutExpired):
            return "Git input coverage is unknown"
        if ignored.returncode != 1:
            return "command names a Git-ignored input" if ignored.returncode == 0 else "Git input coverage is unknown"
    return ""


def env_signature(cmd: str, cwd: str, root: str, argv: tuple[str, ...] | None = None) -> str:
    """What the check runs with but the project fingerprint does not cover: the program itself (an interpreter
    outside the project, e.g. C:\\Python313\\python.exe, or a tool on PATH) and the packages installed in its
    virtual environment or the project's .venv / node_modules (folder change times: an install, removal or
    upgrade changes them). Two runs of the same command count as the same check only with the same signature.
    The command's additional local inputs are checked separately by input_signature."""
    import hashlib
    import shutil

    prog = argv[0] if argv else _program(cmd)
    if not prog:
        return ""
    from .classify import to_native_path

    p = prog if argv else to_native_path(prog)
    path = p if os.path.isabs(p) else (os.path.join(cwd or root, p) if ("/" in p or "\\" in p) else shutil.which(p))
    if not path:
        return ""
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
        if stat.S_ISREG(st.st_mode) and st.st_size > EXE_HASH_MAX_BYTES:
            # node.exe (100 MB) took 74 ms to hash on every pre and post: an install or upgrade changes size or time.
            signature = ("size+mtime", st.st_size, st.st_mtime_ns)
        else:
            signature = _Snapshot().content(real)
    except (OSError, ValueError):
        return ""
    parts = [f"exe:{os.path.normcase(os.path.realpath(path))}|{signature}"]
    venvs = []
    if path:
        d = os.path.dirname(path)
        if os.path.basename(d).lower() in ("scripts", "bin") and os.path.isfile(os.path.join(os.path.dirname(d), "pyvenv.cfg")):
            venvs.append(os.path.dirname(d))
    name = os.path.basename(prog).lower()
    if name in _VENV_LAUNCHERS or (name.startswith(("python", "pytest")) and not venvs):
        local = os.path.join(root, ".venv")
        if name.startswith("uv") and os.environ.get("UV_PROJECT_ENVIRONMENT"):
            # uv runs the environment this names, relative to the project.
            local = os.path.join(root, os.environ["UV_PROJECT_ENVIRONMENT"])
        if os.path.isfile(os.path.join(local, "pyvenv.cfg")):
            venvs.append(local)
    if not venvs and name.startswith(("python", "pytest")):
        # An interpreter that is no virtual environment reads its own site-packages.
        d = os.path.dirname(os.path.realpath(path))
        for prefix in (d, os.path.dirname(d)):
            if _site_packages(prefix) and not os.path.isfile(os.path.join(prefix, "pyvenv.cfg")):
                venvs.append(prefix)
                break
    for v in venvs:
        parts.append(f"venv:{os.path.normcase(v)}|{_sig(os.path.join(v, 'pyvenv.cfg'))}")
        for sp in sorted(_site_packages(v)):
            parts.append(f"site:{os.path.normcase(sp)}|{_sig(sp)}")
    external: set[str] = set()
    for v in venvs:
        for sp in _site_packages(v):
            external |= _python_external_dirs(sp, root, v)
    if name in _NODE_LAUNCHERS:
        nm = os.path.join(root, "node_modules")
        parts.append(f"node_modules|{_sig(os.path.join(nm, '.package-lock.json'))}|{_sig(nm)}")
        external |= _node_external_dirs(root)
    if name in ("cargo", "cargo.exe"):
        external |= set(_cargo_external_dirs(root))
    deadline = time.perf_counter() + EXTERNAL_BUDGET_S
    for folder in sorted(external):
        digest = _tree_stat_digest(folder, deadline)
        if digest is None:
            return ""  # too large to compare: the environment counts as unknown, no hold
        parts.append(f"ext:{os.path.normcase(folder)}|{digest}")
    return hashlib.sha256("\n".join(parts).encode("utf-8", "surrogateescape")).hexdigest()


def _outside(path: str, *roots: str) -> bool:
    for base in roots:
        try:
            rel = os.path.relpath(path, os.path.realpath(base))
        except ValueError:
            continue
        if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
            return False
    return True


def _python_external_dirs(site: str, root: str, venv: str) -> set[str]:
    """Source folders outside the project and the venv that site-packages links to: path lines of *.pth files and the
    MAPPING of setuptools' editable finders."""
    import ast
    import re

    found: set[str] = set()
    try:
        entries = [e for e in os.scandir(site) if e.is_file()]
    except OSError:
        return found
    for entry in entries:
        name = entry.name.lower()
        paths: list[str] = []
        try:
            if name.endswith(".pth"):
                with open(entry.path, encoding="utf-8", errors="replace") as f:
                    for line in f.read(65536).splitlines():
                        line = line.strip()
                        if line.startswith(("import ", "import\t")):
                            # An executed line: the absolute folders it names literally (sys.path.append('D:/lib'));
                            # a path it computes stays unseen.
                            paths += _literal_paths(line)
                        elif line and not line.startswith("#"):
                            paths.append(line if os.path.isabs(line) else os.path.join(site, line))
            elif name.startswith("__editable__") and name.endswith("_finder.py"):
                with open(entry.path, encoding="utf-8", errors="replace") as f:
                    m = re.search(r"^MAPPING\s*(?::[^=\n]*)?=\s*(\{.*\})\s*$", f.read(262144), re.MULTILINE)
                if m:
                    mapping = ast.literal_eval(m.group(1))
                    paths += [p for p in mapping.values() if isinstance(p, str)] if isinstance(mapping, dict) else []
        except (OSError, ValueError, SyntaxError):
            continue
        for p in paths:
            real = os.path.realpath(p)
            folder = real if os.path.isdir(real) else os.path.dirname(real)
            if os.path.isdir(folder) and _outside(folder, root, venv):
                found.add(folder)
    return found


def _literal_paths(line: str) -> list[str]:
    import ast

    try:
        tree = ast.parse(line)
    except (SyntaxError, ValueError):
        return []
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and len(n.value) < 1024 and os.path.isabs(n.value)]


def _node_external_dirs(root: str) -> set[str]:
    """Packages in node_modules that link outside the project (npm install ../lib makes a junction on Windows)."""
    found: set[str] = set()
    nm = os.path.join(root, "node_modules")
    try:
        top = list(os.scandir(nm))
    except OSError:
        return found
    candidates = []
    for entry in top:
        if entry.name.startswith("@") and entry.is_dir(follow_symlinks=False):
            try:
                candidates += list(os.scandir(entry.path))
            except OSError:
                continue
        else:
            candidates.append(entry)
    for entry in candidates:
        linked = entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction())
        if linked:
            real = os.path.realpath(entry.path)
            if os.path.isdir(real) and _outside(real, root):
                found.add(real)
    return found


CARGO_MAX_MANIFESTS = 200


def _cargo_manifest_paths(data: dict, folder: str) -> list[str]:
    """Path dependencies of one Cargo.toml: dependency tables, target tables, [patch.*] and [replace]."""
    kinds = ("dependencies", "dev-dependencies", "build-dependencies")
    tables = [data.get(k) for k in kinds]
    tables.append((data.get("workspace") or {}).get("dependencies"))
    for target in (data.get("target") or {}).values():
        if isinstance(target, dict):
            tables += [target.get(k) for k in kinds]
    tables += list((data.get("patch") or {}).values()) + [data.get("replace")]
    out = []
    for table in tables:
        for spec in (table or {}).values() if isinstance(table, dict) else ():
            if isinstance(spec, dict) and isinstance(spec.get("path"), str):
                out.append(os.path.realpath(os.path.join(folder, spec["path"])))
    return out


def _cargo_external_dirs(root: str) -> list[str]:
    """Cargo path dependencies outside the project: of the root Cargo.toml and of its workspace members; a member
    folder outside the project counts itself."""
    import glob
    import tomllib

    def load(folder):
        try:
            with open(os.path.join(folder, "Cargo.toml"), "rb") as f:
                return tomllib.load(f)
        except (OSError, ValueError):
            return None

    data = load(root)
    if data is None:
        return []
    paths = _cargo_manifest_paths(data, root)
    members = (data.get("workspace") or {}).get("members") or []
    folders: list[str] = []
    for pattern in members if isinstance(members, list) else ():
        if isinstance(pattern, str):
            folders += sorted(glob.glob(os.path.join(root, pattern)))
    for folder in folders[:CARGO_MAX_MANIFESTS]:
        member = load(folder)
        if member is not None:
            paths.append(os.path.realpath(folder))
            paths += _cargo_manifest_paths(member, folder)
    return sorted({p for p in paths if _outside(p, root)})


def _tree_stat_digest(folder: str, deadline: float | None = None) -> str | None:
    """Size and change time of the files under an external source folder; None past the entry or time budget."""
    h = hashlib.sha256()
    deadline = time.perf_counter() + EXTERNAL_BUDGET_S if deadline is None else deadline
    count = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in SKIP_DIRS and d.lower() not in SKIP_TOP_DIRS)
        count += 1
        if count > EXTERNAL_MAX_FILES or time.perf_counter() > deadline:
            return None
        for name in sorted(filenames):
            count += 1
            if count > EXTERNAL_MAX_FILES or time.perf_counter() > deadline:
                return None
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            _hash_fields(h, os.path.relpath(os.path.join(dirpath, name), folder), st.st_size, st.st_mtime_ns)
    return h.hexdigest()


def python_stdio(environ=None) -> str | None:
    """What PYTHONIOENCODING does to a Python process: "<encoding>:<error handler>" of its stdio, or None when that is the
    default of the process anyway. Claude Code's PowerShell tool sets
    utf-8:surrogateescape, which UTF-8 mode (PYTHONUTF8=1, set for the user on this machine) uses without it, while the
    hook process has no such variable; `ascii` changes what a child process can print."""
    import codecs

    environ = os.environ if environ is None else environ
    raw = environ.get("PYTHONIOENCODING") or ""
    if not raw.strip():
        return None
    utf8 = environ.get("PYTHONUTF8") == "1"
    default_encoding, default_errors = ("utf-8", "surrogateescape") if utf8 else ("locale", "strict")
    encoding, _, errors = (s.strip() for s in raw.partition(":"))
    if encoding:
        try:
            encoding = codecs.lookup(encoding).name
        except LookupError:
            encoding = encoding.lower()
    value = f"{encoding or default_encoding}:{errors or default_errors}"
    return None if value == f"{default_encoding}:{default_errors}" else value


def input_signature(program: str, root: str, files: tuple[str, ...], env: tuple[str, ...],
                    optional_env: tuple[str, ...] = (), optional_files: tuple[str, ...] = (),
                    stdio: bool = False, named: tuple[str, ...] = ()) -> tuple[str, str]:
    """Hash only declared local inputs. Never include values or paths in the diagnostic.
    optional_env: variables that count with their value or as absent (an absent declared one in env is an error).
    optional_files: absolute paths that count with their content or as absent (the pytest cache, the uv env file).
    stdio: a Python runner, whose PYTHONIOENCODING counts by what it does (python_stdio), only when it changes the default.
    The value is "<sha256>|<parts>": short digests of the program, the files and each variable that is set, so that
    env_difference can name what changed. Equal inputs still give equal strings."""
    if not program:
        return "", "execution environment could not be fingerprinted"
    h = hashlib.sha256()
    _hash_fields(h, program)
    parts = [f"p={program[:8]}"]
    for name in env:
        value = os.environ.get(name)
        if value is None:
            return "", "a declared environment variable is missing"
        _hash_fields(h, "env", name, value)
        parts.append(_part(name, value))
    for name in optional_env:
        value = os.environ.get(name)
        _hash_fields(h, "optional env", name, value)
        if value is not None:
            parts.append(_part(name, value))
    effective = python_stdio() if stdio else None
    if effective is not None:  # absent in the default case, so signatures without it stay as before
        _hash_fields(h, "python stdio", effective)
        parts.append(_part("PYTHONIOENCODING", effective))
    scanner = _Snapshot()
    real_root = os.path.realpath(root)
    files_h = hashlib.sha256()
    try:
        for name in files:
            path = os.path.join(real_root, name)
            if os.path.normcase(os.path.normpath(path)) != os.path.normcase(os.path.realpath(path)):
                return "", "a declared file is redirected"
            _hash_fields(files_h, "file", name, scanner.content(path))
        for path in optional_files:
            _hash_fields(files_h, "optional file", os.path.normcase(path), _optional_content(path))
    except (OSError, ValueError):
        return "", "a declared file is missing, unreadable, or outside the input budget"
    if files or optional_files:
        _hash_fields(h, files_h.hexdigest())
        parts.append(f"f={files_h.hexdigest()[:8]}")
    if named:
        digest, why = named_digest(named)
        if why:
            return "", why
        _hash_fields(h, "named inputs", digest)
        # n: the content digest; i: the paths themselves, so a later read of the receipt hashes the same inputs again.
        parts.append(f"n={digest[:8]}")
        parts.append(NAMED_PART + "=" + ",".join(urlparse.quote(p, safe="") for p in named))
    return h.hexdigest() + "|" + ";".join(parts), ""


NAMED_PART = "i"  # the part of an input signature that lists the named inputs (aieff run --input)
NAMED_MAX_FILES = 20000


def _under(path: str, base: str) -> bool:
    path = os.path.normcase(path)
    return path == base or path.startswith(base.rstrip("\\/") + os.sep)


def normalize_named(paths, cwd: str) -> tuple[str, ...]:
    """The absolute, normalized, sorted and unique form of `aieff run --input` paths (relative ones to cwd)."""
    return tuple(sorted({os.path.normpath(os.path.abspath(os.path.join(cwd, os.path.expanduser(p)))) for p in paths}))


def named_of(env: str | None) -> tuple[str, ...]:
    """The named inputs recorded in an input signature, () when it has none."""
    if not env or "|" not in env:
        return ()
    for part in env.split("|", 1)[1].split(";"):
        if part.startswith(NAMED_PART + "="):
            return tuple(urlparse.unquote(p) for p in part[len(NAMED_PART) + 1:].split(",") if p)
    return ()


def named_digest(named: tuple[str, ...]) -> tuple[str, str]:
    """(SHA-256 over the named files and folders' file contents, "") or ("", why not). A named path is read as the
    user gave it, outside the project snapshot and its ignore rules; a missing or unreadable one is named."""
    key = os.path.normcase("\n".join(named)).encode("utf-8", "surrogateescape")
    scanner = _Snapshot(_ContentCache("named-" + hashlib.sha1(key).hexdigest()[:12]))
    scanner.deadline = time.perf_counter() + NAMED_BUDGET_S
    digest, why = _named_digest(named, scanner)
    scanner.cache.save(complete=not why)
    return digest, why


def _named_digest(named: tuple[str, ...], scanner: _Snapshot) -> tuple[str, str]:
    h = hashlib.sha256()
    count = 0
    for given in named:
        real = os.path.realpath(given)
        try:
            if os.path.isdir(real):
                entries = []
                for folder, dirs, names in os.walk(real):
                    dirs.sort()
                    entries += [os.path.join(folder, n) for n in sorted(names)]
                    if len(entries) > NAMED_MAX_FILES:
                        return "", f"named input {given} has more than {NAMED_MAX_FILES} files"
                _hash_fields(h, "dir", os.path.normcase(given))
                for path in entries:
                    count += 1
                    _hash_fields(h, os.path.relpath(path, real).replace("\\", "/"), _named_value(path, scanner))
            elif os.path.exists(real):
                count += 1
                _hash_fields(h, "file", os.path.normcase(given), _named_value(real, scanner))
            else:
                return "", f"named input {given} is missing"
        except FileNotFoundError:
            return "", f"named input {given} is missing or changed while it was read"
        except ValueError as exc:
            what = "exceeded the content scan budget" if "budget" in str(exc) else f"cannot be hashed ({exc})"
            return "", f"named input {given} {what}"
        except OSError as exc:
            return "", f"named input {given} is unreadable ({type(exc).__name__})"
    return h.hexdigest(), ""


def _named_value(path: str, scanner: _Snapshot):
    """The content value of a named file; a file over MAX_BYTES, which the content scan never reads, by its size and
    change times instead, as env_signature compares a large program (a pinned 417 MB codex.exe named
    with --input made every receipt of its probe unknown)."""
    try:
        large = os.stat(path).st_size > MAX_BYTES
    except OSError:
        large = False
    if large and (key := _file_key(path)) is not None:
        return ["size+times", *key]
    return scanner.content(path)[2]


def _part(name: str, value: str) -> str:
    """name=<6 hex of the value's sha256>; a credential-like name (UV_PUBLISH_TOKEN) is named without a digest."""
    from .config import _SENSITIVE_NAME

    if _SENSITIVE_NAME.search(name):
        return f"{name}=*"
    return f"{name}=" + hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()[:6]


def _optional_content(path: str):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("optional input is not a file")
    if st.st_size > EXE_HASH_MAX_BYTES:
        return ("size+mtime", st.st_size, st.st_mtime_ns)
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def env_difference(before: str | None, now: str | None) -> str:
    """What differs between two input signatures: "environment variable PYTHONPATH", "the program or its installed
    packages", "a declared or cached input file"; "" when either signature predates the parts (1.5.1 and older)."""
    def split(value):
        if not value or "|" not in value:
            return None
        return dict(p.split("=", 1) for p in value.split("|", 1)[1].split(";") if "=" in p)

    a, b = split(before), split(now)
    if a is None and b is not None and before:
        return "the receipt is from a release before 1.5.2, which did not record its inputs one by one"
    if a is None or b is None:
        return ""
    keys = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
    names = [k for k in keys if k not in ("p", "f", "n", NAMED_PART)]
    what = []
    if names:
        what.append(("environment variable " if len(names) == 1 else "environment variables ") + ", ".join(names))
    if "p" in keys:
        what.append("the program or its installed packages")
    if "f" in keys:
        what.append("a declared or cached input file")
    if "n" in keys or NAMED_PART in keys:
        what.append("a named input (aieff run --input)")
    return "; ".join(what)


def compute(root: str, kind: str, ignore: tuple[str, ...] = DEFAULT_IGNORE) -> Fingerprint:
    if kind == "git":
        return _git_fingerprint(root, ignore)
    if kind == "unknown":
        return Fingerprint(root=root, kind=kind, value=None, note="effective Git root is uncertain")
    if os.path.normcase(os.path.abspath(root)) == os.path.normcase(os.path.expanduser("~")):
        return Fingerprint(root=root, kind="walk", value=None, note="home folder is not a project")
    if os.path.dirname(os.path.abspath(root)) == os.path.abspath(root):
        return Fingerprint(root=root, kind="walk", value=None, note="drive root is not a project")
    return _walk_fingerprint(root, ignore)

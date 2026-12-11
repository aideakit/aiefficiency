"""Per-test results of a check (1.3.0): read once when a check ends, kept for the long-check signals.

Sources, in this order (all read-only):
- the project's own receipt named in the run log (`receipt=<path>.json`, for example scripts/run_checks.py) or an
  unambiguous match for [results] receipts globs; its fields are read through [results.receipt]
  (defaults below: a run_checks receipt) - tree, branch, clean, dirty state, changed during the run, junit, steps;
- junit XML named by that receipt, by the log (`generated xml file: <path>`), by `--junitxml=` in the command, or found
  by the [results] junit globs among files written during the run;
- git of the checked folder: repository (shared by its worktrees), branch, the files of the tree.

"Code of a test" (tests.code) compares the test file and its direct repository imports by content. tests.deep
compares the reachable static repository imports when this graph can be read. External inputs can still differ.
"""

from __future__ import annotations

import ast
import glob
import hashlib
import json
import ntpath
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field

from ._lazy import lazy_module, lazy_pattern
from .redact import redact

ET = lazy_module("xml.etree.ElementTree")  # about 4 ms; only reading a JUnit report needs it

RECEIPT_FIELDS = {
    "tree": "tree", "branch": "branch", "clean": "clean", "dirty": "dirty_sha256",
    "changed_during": "tree_changed_during_run", "junit": "pytest.junit", "steps": "steps",
    "packages": "python.packages_sha256", "workers": "workers", "duration": "duration_s",
}
GIT_TIMEOUT_S = 10.0
MAX_TESTS = 50_000
MAX_JUNIT_BYTES = 64 * 1024 * 1024

def _log_pattern(marker: str, ext: str) -> re.Pattern:
    path = rf"[^\r\n\"'<>|]+?\.{ext}"
    return lazy_pattern(rf"""(?:{marker})[ \t]*(?:"({path})"|'({path})'|({path})(?=$|[\s;,]))""", re.IGNORECASE)


_LOG_RECEIPT = _log_pattern(r"\breceipt[=:]", "json")
_LOG_JUNIT = _log_pattern(r"generated xml file:|\bjunit[=:]", "xml")
_CMD_JUNIT = lazy_pattern(r"(?:^|\s)--junit-?xml[= ]([^\s\"']+\.xml)(?=$|\s)", re.IGNORECASE)


def _git(cwd: str, *args: str, data: bytes | None = None, env=None, statuses=(0,)) -> bytes | None:
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", cwd, *args], input=data, capture_output=True,
                           timeout=GIT_TIMEOUT_S, check=False, env=env,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode in statuses else None


def _text(b: bytes | None) -> str:
    return (b or b"").decode("utf-8", "replace").strip()


# --- message signature ------------------------------------------------------------------------------

_SIG_ADDR = lazy_pattern(r"0x[0-9a-fA-F]+")
_SIG_HEX = lazy_pattern(r"\b[0-9a-fA-F]{8,}\b")
_SIG_QUOTED_PATH = lazy_pattern(r"""(?P<quote>["'])(?:[A-Za-z]:)?[\\/][^"'\r\n]+(?P=quote)""")
_SIG_PATH = lazy_pattern(r"(?:[A-Za-z]:)?(?:[\\/][\w.\-~]+){2,}[\\/]?")
_SIG_NUM = lazy_pattern(r"\d+(?:\.\d+)?")


# A failed assert that compares measured real time with a fixed bound (1.8.3). Under machine load such a test goes red
# with no defect in the code (in one project's week of full runs, 5 of 7 unstable red ones, e.g. `assert (106865.99 -
# 106859.95) < 5.4`). Read from the failure message only: pytest shows the two clock readings it subtracted (a reading
# of 1000 s or more; a fake clock starts near 0), or an order comparison with a fractional number and the real clock it
# called (`where ... = <built-in function monotonic>()`). On that project's 955 recorded failures this flags the 5
# real-time asserts and nothing else; a rule on test names (deadline, timeout) also flagged a fake-clock test, so there is none.
_RT_DIFF = lazy_pattern(r"\bassert\s+\(?\s*(\d+\.\d+)\s*-\s*\d+\.\d+\s*\)?\s*[<>]=?\s*\d+(?:\.\d+)?")
_RT_ORDER = lazy_pattern(r"\bassert\b[^\n]*?(?:\d+\.\d+\s*[<>]=?\s*\d|\d\s*[<>]=?\s*\d+\.\d+)")
_RT_CLOCK = lazy_pattern(r"\b(?:monotonic|perf_counter)(?:_ns)?\b|\btime\.time\b")
CLOCK_READING_MIN = 1000.0
REALTIME_LISTED = 10


def realtime_bound(message: str) -> bool:
    """The failure message shows an assert on measured real time against a fixed bound."""
    message = message or ""
    if any(float(m.group(1)) >= CLOCK_READING_MIN for m in _RT_DIFF.finditer(message)):
        return True
    return bool(_RT_ORDER.search(message) and _RT_CLOCK.search(message))


def signature(message: str) -> str:
    """The failure's first line with what differs between machines, copies and runs masked (addresses, hashes, paths,
    numbers): two runs failing for the same reason get the same signature."""
    line = next((ln.strip() for ln in (message or "").splitlines() if ln.strip()), "")
    line = _SIG_ADDR.sub("<a>", line)
    line = _SIG_HEX.sub("<h>", line)
    line = _SIG_QUOTED_PATH.sub(r"\g<quote><p>\g<quote>", line)
    line = _SIG_PATH.sub("<p>", line)
    line = _SIG_NUM.sub("<n>", line)
    return " ".join(line.split())[:200]


# --- sources ----------------------------------------------------------------------------------------

def _get(d, path: str):
    for part in path.split("."):
        d = d.get(part) if isinstance(d, dict) else None
    return d


def _native_report_path(value: str) -> bool:
    """A report path is relative to cwd or fully qualified for the host filesystem."""
    if os.name == "nt":
        drive, tail = ntpath.splitdrive(value)
        return tail.startswith(("/", "\\")) if drive else not value.startswith(("/", "\\"))
    return not value.startswith("\\") and not re.match(r"^[A-Za-z]:", value)


def _paths(values, cwd: str) -> list[str]:
    paths = {}
    for value in values:
        if isinstance(value, str) and value and "\0" not in value and _native_report_path(value) and redact(value) == value:
            path = os.path.realpath(os.path.join(cwd, value))
            paths.setdefault(os.path.normcase(path), path)
    return list(paths.values())


def junit_hint(argv, cwd: str) -> str | None:
    """Persist only an explicit JUnit file path from direct argv, preserving spaces."""
    values = []
    for i, arg in enumerate(argv):
        if arg == "--":
            break
        name, sep, value = arg.partition("=")
        if name in ("--junitxml", "--junit-xml"):
            value = value if sep else (argv[i + 1] if i + 1 < len(argv) else "")
            if value.lower().endswith(".xml") and not value.startswith("-") and not re.search(r'[<>|*?"\r\n]', value):
                values.append(value)
    paths = _paths(values, cwd)
    return os.path.normcase(paths[0]) if len(paths) == 1 else None


def _logged_paths(pattern: re.Pattern, text: str, cwd: str) -> list[str]:
    return _paths((next(part for part in match.groups() if part is not None).strip()
                   for match in pattern.finditer(text)), cwd)


def _written_during(root: str, globs: list[str], t0: float, t1: float) -> list[str]:
    hits = []
    for pattern in globs:
        for path in glob.iglob(os.path.join(root, pattern)):
            try:
                st = os.stat(path)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and t0 <= st.st_mtime <= t1:
                hits.append(path)
    return _paths(hits, root)


@dataclass
class Sources:
    receipt: str | None = None
    junit: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    from_glob: bool = False
    pending: str | None = None
    error: str | None = None


def find_sources(log_text: str, row, cfg) -> Sources:
    """Choose explicit provenance before weak timestamp-based discovery."""
    cwd, root = row["cwd"] or row["root"], row["root"]
    t0, t1 = row["t_start"], row["t_end"]
    sources = Sources()
    receipts = _logged_paths(_LOG_RECEIPT, log_text, cwd)
    if not receipts:
        receipts = _written_during(root, cfg.receipt_globs, t0, t1)
        sources.from_glob = bool(receipts)
    if len(receipts) > 1:
        return Sources(error="ambiguous project receipt")
    if receipts:
        sources.receipt = receipts[0]
        try:
            fresh = os.stat(sources.receipt).st_mtime >= t0
        except OSError:
            fresh = False
        if not fresh:
            sources.pending = "waiting for the named project receipt"
            return sources
        sources.metadata = read_receipt(sources.receipt, cfg)
        if not sources.metadata:
            sources.error = "project receipt is unreadable or malformed"
            return sources
        sources.junit = _paths(sources.metadata.get("junit") or [], cwd)
    if not sources.junit:
        sources.junit = _logged_paths(_LOG_JUNIT, log_text, cwd)
    if not sources.junit and row["junit_hint"]:
        sources.junit = [row["junit_hint"]]
    if not sources.junit and not row["receipt_version"]:
        sources.junit = _paths(_CMD_JUNIT.findall(row["cmd_key"] or ""), cwd)
    if not sources.junit:
        sources.junit = _written_during(root, cfg.junit_globs, t0, t1)
        sources.from_glob |= bool(sources.junit)
        if len(sources.junit) > 1:
            sources.error = "ambiguous JUnit reports matched by the configured paths"
    return sources


def read_receipt(path: str, cfg=None) -> dict:
    fields = {**RECEIPT_FIELDS, **(getattr(cfg, "receipt_fields", None) or {})}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {k: _get(data, v) for k, v in fields.items()}
    # Some project receipts name the same fact `worktree_clean`; only the default mapping falls back to it.
    if out.get("clean") is None and fields.get("clean") == RECEIPT_FIELDS["clean"] and isinstance(data.get("worktree_clean"), bool):
        out["clean"] = data["worktree_clean"]
    if isinstance(out.get("junit"), str):
        out["junit"] = [out["junit"]]
    elif not isinstance(out.get("junit"), list):
        out["junit"] = []
    steps = out.get("steps") if isinstance(out.get("steps"), list) else []
    out["steps"] = [_step(s) for s in steps if isinstance(s, dict)]
    try:
        out["workers"] = int(out["workers"]) if out.get("workers") not in (None, "", "auto") else None
    except (TypeError, ValueError, OverflowError):
        out["workers"] = None
    return out


def _seconds(value) -> float:
    try:
        seconds = float(value or 0)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    return seconds if 0 <= seconds < float("inf") else 0.0


# Per step, the project runner may record when its first failure arrived and how long the step went on after it
# the speed report prices an early stop with them.
_STEP_TIMES = ("first_failure_s", "after_first_failure_s")


def _step(s: dict) -> dict:
    step = {"name": str(s.get("name", "?")), "seconds": _seconds(s.get("duration_s") or s.get("seconds"))}
    for key in _STEP_TIMES:
        value = s.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e7:
            step[key] = round(float(value), 3)
    return step


def _version(st) -> tuple:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def parse_junit(path: str, t0: float) -> tuple[list[tuple[str, str, float, str, str]], str, tuple]:
    """Return all testcases and the identity of the stable file version read."""
    with open(path, "rb") as report:
        st = os.fstat(report.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JUNIT_BYTES:
            raise ValueError("JUnit report is outside the file size or type limits")
        if st.st_mtime < t0:
            raise FileNotFoundError("JUnit report predates the run")
        data = report.read(MAX_JUNIT_BYTES + 1)
        if len(data) > MAX_JUNIT_BYTES or _version(os.stat(path)) != _version(st):
            raise ValueError("JUnit report changed while it was read")
    root = ET.fromstring(data)
    if root.tag not in ("testsuites", "testsuite"):
        raise ValueError("document is not a JUnit report")
    out = []
    for tc in root.iter("testcase"):
        cls, name = tc.get("classname", ""), tc.get("name", "")
        if not name:
            raise ValueError("JUnit testcase has no name")
        bad = tc.find("failure")
        if bad is None:
            bad = tc.find("error")
        if bad is not None:
            outcome, msg = "fail", bad.get("message") or (bad.text or "")
        elif tc.find("skipped") is not None:
            outcome, msg = "skip", ""
        else:
            outcome, msg = "pass", ""
        out.append((f"{cls}::{name}" if cls else name, outcome, _seconds(tc.get("time")), msg, cls))
        if len(out) > MAX_TESTS:
            raise ValueError("JUnit report exceeds the test count limit")
    declared = root.get("tests")
    if declared is not None and int(declared) != len(out):
        raise ValueError("JUnit report has a mismatched testcase count")
    key = hashlib.sha256(repr((os.path.normcase(path), _version(st), hashlib.sha256(data).hexdigest())).encode()).hexdigest()
    return out, key, _version(st)


# --- git: repository, branch, code of the tests ---------------------------------------------------------

def repo_common_dir(root: str, *, env=None) -> str:
    """Canonical shared Git directory, including linked worktrees, or an empty string."""
    raw = _git(root, "rev-parse", "--git-common-dir", env=env)
    common = os.fsdecode(raw or b"").removesuffix("\n")
    if os.name == "nt":
        common = common.removesuffix("\r")
    return os.path.normcase(os.path.abspath(os.path.join(root, common))) if common else ""


def parse_registered_worktrees(raw: bytes) -> tuple[str | None, tuple[str, ...]]:
    """Parse Git's NUL-delimited inventory, keeping the main entry distinct from linked worktrees."""
    if not raw.endswith(b"\0\0"):
        return None, ()
    paths = []
    main = None
    for i, entry in enumerate(raw[:-2].split(b"\0\0")):
        worktree, *fields = entry.split(b"\0")
        if not worktree.startswith(b"worktree "):
            return None, ()
        path = os.fsdecode(worktree.removeprefix(b"worktree "))
        if not os.path.isabs(path):
            return None, ()
        if any(field.split(b" ", 1)[0] in (b"bare", b"prunable") for field in fields):
            continue
        path = os.path.normcase(os.path.abspath(path))
        if i == 0:
            main = path
        paths.append(path)
    return main, tuple(dict.fromkeys(paths))


def _repository_env() -> dict[str, str]:
    # The explicit folder controls repository discovery, even from a shell running Git with overrides.
    return {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}


def repository_root(folder: str) -> str:
    """Select an existing worktree or its non-ignored descendant for repository analytics."""
    from .roots import find_root

    folder = os.path.abspath(folder)
    root, kind = find_root(folder)
    if not os.path.isdir(folder) or kind != "git":
        raise ValueError("repository analysis needs an existing folder in a Git worktree")
    # check-ignore exits 1 only when the path is not ignored, and 128 on errors.
    if (os.path.normcase(root) != os.path.normcase(folder)
            and _git(root, "check-ignore", "-q", "--", folder, env=_repository_env(), statuses=(1,)) is None):
        raise ValueError("repository analysis needs a non-ignored folder in the selected Git worktree")
    return root


def repository_worktrees(root: str, *, members=None) -> tuple[str, tuple[str, ...]]:
    """Resolve the given exact worktree root and confirm the live members of its repository.
    members: confirm only these folders (and root); the others are left out. Each confirmation starts one git process,
    so a hook that asks about one or two folders must not confirm all of them."""
    root = os.path.normcase(os.path.abspath(root))
    wanted = None if members is None else {os.path.normcase(os.path.abspath(m)) for m in members}
    if not os.path.exists(os.path.join(root, ".git")):
        raise ValueError("the selected folder is not a Git worktree root")
    env = _repository_env()
    common = repo_common_dir(root, env=env)
    if not common or not os.path.isdir(common):
        raise ValueError("the selected Git common directory could not be verified")
    common = os.path.normcase(os.path.realpath(common))
    raw = _git(root, "worktree", "list", "--porcelain", "-z", env=env)
    _, registered = parse_registered_worktrees(raw or b"")
    if root not in registered:
        raise ValueError("the selected folder is not a registered Git worktree root")
    live = []
    for path in registered:
        # An old registration can survive replacement of its checkout by a different repository.
        if path == root:
            live.append(path)
        elif (wanted is None or path in wanted) and os.path.exists(os.path.join(path, ".git")):
            member = repo_common_dir(path, env=env)
            if member and os.path.normcase(os.path.realpath(member)) == common:
                live.append(path)
    return common, tuple(live)


def repo_info(root: str) -> dict:
    """repo (the shared .git of all worktrees), main (its main folder), branch, head tree; {} outside git."""
    common = repo_common_dir(root)
    if not common:
        return {}
    main = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    return {"repo": common, "main": main, "branch": _text(_git(root, "rev-parse", "--abbrev-ref", "HEAD")),
            "head_tree": _text(_git(root, "rev-parse", "HEAD^{tree}"))}


def tree_blobs(root: str, tree: str) -> dict[str, str]:
    raw = _git(root, "ls-tree", "-r", "-z", tree)
    out = {}
    for ent in (raw or b"").split(b"\0"):
        if not ent:
            continue
        meta, _, path = ent.partition(b"\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == b"blob":
            out[path.decode("utf-8", "replace")] = parts[2].decode()
    return out


def working_blobs(root: str, head_tree: str) -> dict[str, str]:
    """Blobs of the working copy: the HEAD tree with changed and new files hashed from disk (nothing is written)."""
    blobs = tree_blobs(root, head_tree) if head_tree else {}
    raw = _git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames")
    if raw is None:
        return {}
    changed = []
    for ent in (raw or b"").decode("utf-8", "replace").split("\0"):
        if len(ent) > 3 and ent[3:].endswith(".py"):
            path = ent[3:]
            if os.path.isfile(os.path.join(root, path)):
                changed.append(path)
            else:
                blobs.pop(path, None)
    if changed:
        hashed = _text(_git(root, "hash-object", "--no-filters", "--", *changed)).splitlines()
        if len(hashed) != len(changed):
            return {}
        for p, h in zip(changed, hashed, strict=True):
            blobs[p] = h
    return blobs


def _contents(root: str, blobs: list[str]) -> dict[str, str]:
    if not blobs:
        return {}
    raw = _git(root, "cat-file", "--batch", data=("\n".join(blobs) + "\n").encode())
    out, i, data = {}, 0, raw or b""
    while i < len(data):
        nl = data.find(b"\n", i)
        if nl < 0:
            break
        head = data[i:nl].split()
        if len(head) < 3:
            i = nl + 1
            continue
        size = int(head[2])
        out[head[0].decode()] = data[nl + 1:nl + 1 + size].decode("utf-8", "replace")
        i = nl + 1 + size + 1
    return out


def _import_requests(test_path: str, text: str) -> tuple[list[tuple[list[str], tuple[str, ...], bool]], bool]:
    """What a file imports, independent of which files exist: ([(parts, roots, required)], complete). The same path
    and content always give the same answer, so code_keys keeps it per blob (ast.parse is most of the cost)."""
    try:
        nodes = ast.walk(ast.parse(text))
    except (SyntaxError, ValueError):
        return [], False
    here = test_path.split("/")[:-1]
    requests = []
    complete = True
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                requests.append((alias.name.split("."), ("", "src/"), False))
        elif isinstance(node, ast.ImportFrom):
            parts = node.module.split(".") if node.module else []
            if node.level:
                if node.level > len(here):
                    complete = False
                    continue
                parts = here[:len(here) - node.level + 1] + parts
            roots = ("",) if node.level else ("", "src/")
            requests.append((parts, roots, bool(node.level and node.module)))
            for alias in node.names:
                if alias.name != "*":
                    requests.append((parts + [alias.name], roots, bool(node.level and not node.module)))
        elif isinstance(node, ast.Call) and (
            isinstance(node.func, ast.Name) and node.func.id in ("__import__", "import_module")
            or isinstance(node.func, ast.Attribute) and node.func.attr in ("import_module", "__import__")
        ):
            complete = False
    return requests, complete


def _resolve_imports(test_path: str, requests, complete: bool, files: set[str]) -> tuple[set[str], bool]:
    """Resolve the requests of _import_requests against the repository's Python files; mark uncertain edges."""
    found = set()
    for parts, roots, required in requests:
        relative = "/".join(parts)
        if not relative:
            continue
        matches = 0
        for prefix in roots:
            base = prefix + relative
            terminal = {base + ".py", base + "/__init__.py"} & files
            if not terminal:
                continue
            matches += len(terminal)
            found.update(terminal)
            found.update(prefix + "/".join(parts[:i]) + "/__init__.py" for i in range(1, len(parts))
                         if prefix + "/".join(parts[:i]) + "/__init__.py" in files)
        if matches > 1 or (matches == 0 and required):
            complete = False
    found.discard(test_path)
    return found, complete


def _imported(test_path: str, text: str, files: set[str]) -> tuple[set[str], bool]:
    """Resolve normal, relative and src-layout Python imports; mark uncertain edges."""
    return _resolve_imports(test_path, *_import_requests(test_path, text), files)


# Import requests per (path, blob) of one repository, kept between hook calls (parsing all 653 Python files
# of one project took 2.1-2.9 s of every post hook of a check with JUnit, past the 6 s deadline under load). A blob
# id is the hash of the content, so a kept answer is the answer a new parse would give; the format and the Python version
# are part of the file, and anything unreadable counts as a miss.
IMPORT_CACHE_FORMAT = 1


def _import_cache_path(root: str) -> str:
    from .fingerprint import _git_common_dir
    from .paths import state_dir

    common = _git_common_dir(root) or root
    name = hashlib.sha1(os.path.normcase(os.path.abspath(common)).encode("utf-8", "replace")).hexdigest()[:16]
    return os.path.join(str(state_dir()), "imports", name + ".json")


def _cache_header() -> list:
    return [IMPORT_CACHE_FORMAT, list(sys.version_info[:2])]


def _load_import_cache(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("header") != _cache_header() or not isinstance(data.get("entries"), dict):
        return {}
    return data["entries"]


def _cached_requests(entry):
    """A kept entry as (requests, complete), or None when it is not well formed."""
    try:
        complete, raw = entry
        requests = [([str(p) for p in parts], tuple(str(r) for r in roots), required)
                    for parts, roots, required in raw]
    except (TypeError, ValueError):
        return None
    if type(complete) is not bool or any(type(r[2]) is not bool for r in requests):
        return None
    return requests, complete


def _save_import_cache(path: str, used: dict, old: dict) -> None:
    """Keep this call's entries and as many older ones (other commits and worktrees); last writer wins."""
    entries = dict(used)
    for key, value in old.items():
        if len(entries) >= max(2 * len(used), 1000):
            break
        entries.setdefault(key, value)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"header": _cache_header(), "entries": entries}, f, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def test_file(classname: str, files: set[str]) -> str:
    """tests.unit.test_x(.TestCls) -> tests/unit/test_x.py when that file exists."""
    parts = classname.split(".")
    for k in range(len(parts), 0, -1):
        cand = "/".join(parts[:k]) + ".py"
        exact = {cand, "src/" + cand} & files
        if not exact and k == 1:
            exact = {p for p in files if p.endswith("/" + cand)}
        if exact:
            return next(iter(exact)) if len(exact) == 1 else ""
    return ""


MAX_GRAPH_FILES = 5000


def code_keys(root: str, blobs: dict[str, str], test_files: list[str], working: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    """(direct, deep) per test file: the hash of its blob with the blobs of the repository modules it imports directly
    (direct), and with every module it reaches through imports (deep, "" when the graph is too large to read).
    direct backs "same failures on another branch"; deep backs "probably unstable", where a change anywhere under the
    test must be excluded."""
    files = {p for p in blobs if p.endswith(".py")}
    wanted = [p for p in dict.fromkeys(test_files) if p in blobs]
    graph_files = sorted(files) if len(files) <= MAX_GRAPH_FILES else wanted
    cache_path = _import_cache_path(root)
    kept = _load_import_cache(cache_path)
    used, requests = {}, {}
    for p in graph_files:
        key = p + "\n" + blobs[p]
        if key in kept and (hit := _cached_requests(kept[key])) is not None:
            used[key], requests[p] = kept[key], hit
    hits = len(requests)
    text: dict[str, str] = {}
    fetched = False
    deps = {}

    def dep(p: str) -> tuple[set[str], bool]:
        """A file's resolved imports, parsed only when the walk below reaches it (files no test reaches never are)."""
        nonlocal fetched
        if p in deps:
            return deps[p]
        blob = blobs[p]
        if p not in requests:
            if not fetched:  # one read of every file without a kept answer, and none when all are kept
                text.update(_contents(root, sorted({blobs[q] for q in graph_files if q not in requests})))
                fetched = True
            if working and blob not in text:
                try:
                    with open(os.path.join(root, p), "rb") as f:
                        data = f.read()
                    algo = "sha1" if len(blob) == 40 else "sha256"
                    if hashlib.new(algo, f"blob {len(data)}\0".encode() + data).hexdigest() == blob:
                        text[blob] = data.decode("utf-8", "replace")
                except OSError:
                    pass
            if blob in text:  # an unreadable blob is not kept: the next call tries again
                requests[p] = _import_requests(p, text[blob])
                used[p + "\n" + blob] = [requests[p][1], requests[p][0]]
        deps[p] = _resolve_imports(p, *requests[p], files) if p in requests else (set(), False)
        return deps[p]

    direct, deep = {}, {}
    try:
        _key_walk(wanted, dep, blobs, len(files) > MAX_GRAPH_FILES, direct, deep)
    finally:
        if len(used) > hits:
            _save_import_cache(cache_path, used, kept)
    return direct, deep


def _key_walk(wanted, dep, blobs, too_large: bool, direct: dict, deep: dict) -> None:
    for p in wanted:
        links, complete = dep(p)
        if not complete:
            continue
        direct[p] = hashlib.sha1((blobs[p] + "|" + ",".join(f"{d}:{blobs[d]}" for d in sorted(links))).encode()).hexdigest()[:16]
        if too_large:
            continue
        seen, stack = {p}, list(links)
        while stack:
            q = stack.pop()
            if q not in seen:
                seen.add(q)
                next_links, readable = dep(q)
                complete &= readable
                stack.extend(next_links)
        if complete:
            deep[p] = hashlib.sha1(",".join(f"{q}:{blobs[q]}" for q in sorted(seen)).encode()).hexdigest()[:16]


# --- ingest ---------------------------------------------------------------------------------------------

def _run_metadata(row, sources: Sources, cfg, cases: list) -> tuple:
    from . import fingerprint

    rec = sources.metadata
    # Only the shared .git is used here: repo_info's branch and head tree were two more git processes per import.
    common = repo_common_dir(row["root"]) if row["kind"] == "git" and cases else ""
    info = {"repo": common} if common else {}
    tree = str(rec.get("tree") or "") or None
    dirty = rec.get("dirty") or ("clean" if rec.get("clean") is True else "")
    state = f"{tree}|{dirty}" if tree and dirty else None
    stable_fp = row["fp_pre"] and row["fp_pre"] == row["fp_post"]
    if state is None and stable_fp:
        state = "fp:" + row["fp_post"]
    changed = bool(rec.get("changed_during")) or (bool(row["fp_pre"]) and not stable_fp)
    codes: dict[str, str] = {}
    deeps: dict[str, str] = {}
    files_of: dict[str, str] = {}
    blobs = {}
    # with uncommitted changes the tree's blobs are not the test code that ran, so the code keys stay empty
    # (undetermined) and this run is never taken for "the same test" by a later one.
    dirty_copy = bool(tree) and (bool(rec.get("dirty")) or rec.get("clean") is False)
    if info and cases and not changed and not dirty_copy:
        if tree:
            blobs = tree_blobs(row["root"], tree)
        elif stable_fp:
            snapshot = fingerprint.compute(row["root"], "git", cfg.fp_ignore)
            if snapshot.value == row["fp_post"] and snapshot.head:
                tree = _text(_git(row["root"], "rev-parse", f"{snapshot.head}^{{tree}}")) or None
                if tree:
                    blobs = working_blobs(row["root"], tree)
    names = {p for p in blobs if p.endswith(".py")}
    for cls in {case[4] for case in cases}:
        files_of[cls] = test_file(cls, names)
    if files_of:
        codes, deeps = code_keys(row["root"], blobs, list(files_of.values()), working=not rec.get("tree"))
    tests = [(row["id"], tid, out, sec, signature(msg) if out == "fail" else None, files_of[cls],
              codes.get(files_of[cls], ""), deeps.get(files_of[cls], "")) for tid, out, sec, msg, cls in cases]
    branch = str(row["git_branch"] or rec.get("branch") or "")
    packages = rec.get("packages") or (row["env"] if not row["receipt_version"] or row["env"] == row["env_post"] else "")
    metadata = (info.get("repo") or os.path.normcase(os.path.abspath(row["root"])), branch, tree, state,
                str(packages or ""), int(changed), rec.get("workers"),
                _seconds(rec.get("duration") or (row["duration_ms"] or 0) / 1000), json.dumps(rec.get("steps") or []),
                sources.receipt, json.dumps(sources.junit), row["t_end"])
    return metadata, tests


# A hook receipt still 'running' after this long almost always lost its completion event (store.HOOK_NO_POST_S closes
# it later); it must not keep every later check of the project from claiming its own JUnit reports.
STALE_HOOK_RUNNING_S = 30 * 60


def _overlap_window(con, row, versions: dict) -> tuple[str, int]:
    """The runs that overlap this check in time, read before the writer lock is taken (a full scan of runs, ~8 MB
    on a fresh connection). Overlap only grows: t_start never changes and a run still open now can only end later than
    this check began. So under the lock _overlap reads these rows and the runs added since, by rowid."""
    newest = max(v[3] / 1_000_000_000 for v in versions.values())
    ids = [r[0] for r in con.execute("SELECT id FROM runs WHERE id<>? AND t_start<=? AND (t_end IS NULL OR t_end>=?)",
                                     (row["id"], max(row["t_end"], newest), row["t_start"]))]
    return json.dumps(ids), con.execute("SELECT COALESCE(MAX(id), 0) FROM runs").fetchone()[0]


def _overlap(con, row, sources: Sources, versions: dict, window: tuple[str, int] | None = None) -> tuple[str, str] | None:
    newest = max(v[3] / 1_000_000_000 for v in versions.values())
    names = {os.path.normcase(p) for p in sources.junit}
    stale_before = time.time() - STALE_HOOK_RUNNING_S
    within = ""
    args = [row["id"], row["root"], row["project"], max(row["t_end"], newest), row["t_start"]]
    if window is not None:
        within = "AND (r.id IN (SELECT value FROM json_each(?)) OR r.id>?) "
        args += window
    others = con.execute(
        "SELECT r.root, r.project, r.junit_hint, r.source, r.outcome, r.t_start, m.junit, m.receipt FROM runs r LEFT JOIN run_meta m ON m.run_id=r.id "
        "WHERE r.id<>? AND (r.root=? OR r.project=? OR r.junit_hint IS NOT NULL OR m.junit IS NOT NULL) "
        "AND r.t_start<=? AND (r.t_end IS NULL OR r.t_end>=?) "
        "AND r.outcome IN ('starting','running','pass','fail','unknown','interrupted','lost') " + within,
        args,
    )
    for other in others:
        known = {os.path.normcase(p) for p in json.loads(other["junit"] or "[]")}
        if other["junit_hint"]:
            known.add(other["junit_hint"])
        if names & known or (sources.receipt and sources.receipt == other["receipt"]):
            return "error", "ambiguous JUnit ownership across overlapping checks"
        if (other["outcome"] == "running" and (other["source"] or "hook") == "hook"
                and other["t_start"] is not None and other["t_start"] < stale_before):
            continue  # only a named report of its own (above) still makes ownership ambiguous
        if other["root"] == row["root"] or (row["project"] and other["project"] == row["project"]):
            if sources.from_glob:
                return "error", "ambiguous timestamp-based JUnit ownership across overlapping checks"
            if other["junit"] is None and not known:
                return "pending", "waiting for an overlapping check to identify its reports"
    return None


def _save_import(con, row, sources: Sources, metadata: tuple, tests: list, status: str, detail: str | None,
                 keys: list[str], versions: dict) -> tuple[str, str | None] | None:
    from . import store

    window = None
    duplicate_sql = ("SELECT 1 FROM run_meta m, json_each(m.artifact_key) k WHERE m.ingest_status='complete' "
                     "AND k.value IN (SELECT value FROM json_each(?)) LIMIT 1")
    if status == "complete":
        # Read before the writer lock; on a loaded machine the cold reads under it kept hooks out for 8-38 s.
        window = _overlap_window(con, row, versions)
        con.execute(duplicate_sql, (json.dumps(keys),)).fetchone()  # brings run_meta into the cache for the check below
    con.execute("SAVEPOINT junit_import")
    started = time.perf_counter()
    try:
        # The first write takes the SQLite writer lock before inspecting the competing import.
        con.execute("INSERT OR IGNORE INTO run_meta(run_id) SELECT id FROM runs WHERE id=?", (row["id"],))
        started = time.perf_counter()  # SlowWrite measures the hold, not the wait for another writer
        current = con.execute("SELECT ingest_status FROM run_meta WHERE run_id=?", (row["id"],)).fetchone()
        if current is None or current["ingest_status"] == "complete":
            return None
        if status == "complete":
            collision = _overlap(con, row, sources, versions, window)
            duplicate = con.execute(duplicate_sql, (json.dumps(keys),)).fetchone()
            if duplicate:
                status, detail = "error", "JUnit file version already belongs to another check"
            elif collision:
                status, detail = collision
            elif any(_version(os.stat(path)) != version for path, version in versions.items()):
                status, detail = "error", "JUnit report changed before import was committed"
        con.execute(
            "UPDATE run_meta SET repo=?, branch=?, tree=?, state=?, packages=?, changed_during=?, workers=?, wall_s=?, "
            "steps=?, receipt=?, junit=?, t=?, notes=NULL, ingest_status=?, ingest_detail=?, artifact_key=? WHERE run_id=?",
            (*metadata, status, detail, json.dumps(keys) if status == "complete" else None, row["id"]),
        )
        if status == "complete":
            con.execute("DELETE FROM tests WHERE run_id=?", (row["id"],))
            con.executemany("INSERT INTO tests(run_id, test, outcome, seconds, sig, file, code, deep) VALUES(?,?,?,?,?,?,?,?)", tests)
        return status, detail
    except BaseException:
        con.execute("ROLLBACK TO junit_import")
        raise
    finally:
        con.execute("RELEASE junit_import")
        store.note_slow_write("JUnit import", started, f"run #{row['id']}, {len(tests)} test rows")


def ingest(con, run_id: int, log_text: str | None = None) -> dict | None:
    """Import an entire JUnit set, or persist a retryable pending/error status."""
    from . import config

    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if (row is None or not row["root"] or row["outcome"] not in ("pass", "fail", "unknown")
            or not row["t_start"] or not row["t_end"]):
        return None
    if con.execute("SELECT 1 FROM run_meta WHERE run_id=? AND ingest_status='complete'", (run_id,)).fetchone():
        return None
    cfg = config.load(row["root"])
    if log_text is None:
        log_text = row["out_tail"] or ""
        if row["out_file"]:
            try:
                with open(row["out_file"], "rb") as log:
                    log.seek(max(0, os.fstat(log.fileno()).st_size - 2_000_000))
                    log_text = log.read().decode("utf-8", "replace")
            except OSError:
                pass
    sources = find_sources(log_text, row, cfg)
    cases, keys, versions = [], [], {}
    if not sources.error and not sources.pending and sources.junit:
        try:
            for path in sources.junit:
                tests, key, version = parse_junit(path, row["t_start"])
                cases.extend(tests)
                keys.append(key)
                versions[path] = version
                if len(cases) > MAX_TESTS:
                    raise ValueError("JUnit set exceeds the test count limit")
            if len({c[0] for c in cases}) != len(cases):
                raise ValueError("JUnit set contains duplicate testcase identifiers")
        except FileNotFoundError:
            sources.pending = "waiting for all named JUnit reports from this check"
        except OSError:
            sources.error = "cannot read a named JUnit report"
        except ET.ParseError:
            sources.error = "invalid or incomplete JUnit XML"
        except ValueError as exc:
            sources.error = str(exc)
    if sources.error:
        status, detail = "error", sources.error
    elif sources.pending or not sources.junit:
        status, detail = "pending", sources.pending or "no attributable JUnit report yet"
    else:
        status, detail = "complete", None
    metadata, tests = _run_metadata(row, sources, cfg, cases if status == "complete" else [])
    try:
        saved = _save_import(con, row, sources, metadata, tests, status, detail, keys, versions)
    except (sqlite3.Error, OSError) as exc:
        # Save the failure after the failed transaction has rolled back. A racing success wins.
        detail = "JUnit import failed: " + redact(str(exc))[:300]
        saved = _save_import(con, row, sources, metadata, [], "error", detail, [], {})
    if saved is None:
        return None
    status, detail = saved
    if status == "complete":
        # Retention at the source of growth: each import removes about as many old rows as it adds. After
        # the import is committed, never inside it; prune_tests picks the rows outside the writer lock.
        from . import store

        store.prune_tests(con, max(len(tests), store.IMPORT_PRUNE_MIN), budget_s=store.IMPORT_PRUNE_BUDGET_S)
        realtime = [c[0] for c in cases if c[1] == "fail" and realtime_bound(c[3])]
        if realtime:  # signals.evaluate keeps this key when it writes its notes
            con.execute("UPDATE run_meta SET notes=? WHERE run_id=?",
                        (json.dumps({"realtime": {"tests": realtime[:REALTIME_LISTED], "count": len(realtime)}}), run_id))
    return {"receipt": sources.receipt, "junit": sources.junit, "tests": len(tests) if status == "complete" else 0,
            "state": metadata[3], "status": status, "detail": detail}

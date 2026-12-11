"""Read finalized project runner receipts without changing run state."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime
from itertools import takewhile
from pathlib import Path

from . import classify, results
from ._lazy import lazy_pattern

SOURCE = "project.run_checks"
MAX_RECEIPT_BYTES = 4 * 1024 * 1024
MAX_SUMMARY_CHARS = 32_000
CLOCK_RESOLUTION_S = 1  # The runner writes timezone-aware timestamps to whole seconds.
_RECEIPT = lazy_pattern(r"(full|changed|tests)_([0-9a-f]{40}|[0-9a-f]{64})_\d{8}T\d{6}_\d{6}\.json")
_NATIVE_COMMAND = lazy_pattern(r"(?:\brun_checks\.py\b|\s-m\s+scripts\.run_checks\b)", re.IGNORECASE)
_SUMMARY = lazy_pattern(r"(GREEN(?:-PARTIAL)?|RED|INCOMPLETE) tree=([0-9a-f]{7}) (full|changed|tests): (.*); receipt=(.+)")
_SUMMARY_START = ("GREEN tree=", "GREEN-PARTIAL tree=", "RED tree=", "INCOMPLETE tree=")
_TEXT_DETAILS = lazy_pattern(r".+, (?:\d+\.\ds|(?:\d+h)?\d+m\d{2}s)")
_REUSED_PREFIX = "already verified: "
_WAIT_PREFIX = tuple(f"waiting: {lock} {state} " for lock in ("full-run machine lock", "machine lock (parallel run)",
                                                              "fast-door lock") for state in ("held by", "queued behind"))
_SELECTION_METHOD = lazy_pattern(r"[a-zA-Z0-9_.-]{1,48}")
_TEST_COUNTS = ("tests", "passed", "failed", "errors", "skipped")
_RUN_MODES = {"--full", "--changed", "--tests"}
# --no-guards: the runner adds no guard tests and records no `guards` field.
# --fail-fast: a diagnostic full run that stops at the first failure and writes a partial
# receipt, never the merge check. Unknown, it made the whole call unrecognized, as --no-guards did before 1.7.8.
_RUN_SWITCHES = {"--full", "--changed", "--slow-recovery", "--ui", "--force", "--no-wait", "--json", "--keep-going",
                 "--no-guards", "--fail-fast"}
_RUN_VALUES = {"--base", "--workers", "--timeout", "--receipts-dir", "--python", "--tests"}


def _path_key(value) -> str | None:
    # Normalize recorded paths lexically. Never traverse a path taken from a receipt or a log.
    if not isinstance(value, str) or not Path(value).is_absolute() or any(c in value for c in "\x00\r\n"):
        return None
    if ".." in Path(value).parts:
        return None
    return os.path.normcase(os.path.normpath(value))


def _read_receipt(path: Path, *, written_between: tuple[float, float] | None = None) -> dict:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECEIPT_BYTES
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or path.resolve(strict=True) != path):
        raise ValueError("unexpected project receipt file type or size")
    if written_between is not None:
        started, ended = written_between
        if info.st_nlink != 1 or not started <= info.st_mtime <= ended:
            raise ValueError("project receipt was not written in the observed interval")
    with path.open("rb") as source:
        if results._version(os.fstat(source.fileno())) != results._version(info):
            raise ValueError("project receipt changed before it could be read")
        data = source.read(MAX_RECEIPT_BYTES + 1)
    if len(data) > MAX_RECEIPT_BYTES or results._version(path.lstat()) != results._version(info):
        raise ValueError("project receipt changed while it was read")
    decoded = json.loads(data)
    if not isinstance(decoded, dict):
        raise TypeError("project receipt is not an object")
    return decoded


def _timestamp(value) -> float:
    if not isinstance(value, str):
        raise TypeError("missing project receipt timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("project receipt timestamp has no timezone")
    return parsed.timestamp()


def _duration(value) -> float:
    if type(value) not in (int, float) or not 0 <= value < math.inf:
        raise ValueError("invalid project receipt duration")
    return float(value)


def _count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _canonical_json(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def _target_set_id(targets) -> str | None:
    if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
        return None
    encoded = json.dumps(sorted(set(targets)), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def _pytest_targets(steps) -> list[str] | None:
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict) or step.get("name") != "pytest":
                continue
            command = step.get("command")
            if not isinstance(command, str) or '\\"' in command:
                break
            program, args = classify.program_and_args(command)
            if not program or subprocess.list2cmdline([program, *args]) != command:
                break
            suffix = next((args[i + 1:] for i, arg in enumerate(args) if arg.startswith("--junitxml=")), [])
            if suffix[:1] == ["-n"]:
                suffix = suffix[4 if suffix[2:3] == ["--dist"] else 2:]
            # The runner appends test selectors after its own pytest and worker flags.
            if suffix and all(arg and not arg.startswith("-") for arg in suffix):
                return suffix
    return None


def _explicit_targets(steps) -> dict:
    targets = _pytest_targets(steps)
    return {"target_count": len(targets) if targets is not None else None, "target_set_id": _target_set_id(targets)}


def _selection(data: dict) -> dict:
    mode = data["mode"]
    selection = data.get("selection")
    escalation = data.get("escalated_from")
    if mode == "full" and isinstance(escalation, dict) and escalation.get("mode") == "changed":
        return {"kind": "full", "requested_mode": "changed",
                "selected_files_before_escalation": _count(escalation.get("selected_files")),
                "total_files": _count(escalation.get("total_files"))}
    if mode == "full":
        return {"kind": "full", "requested_mode": "full"}
    if mode == "changed" and isinstance(selection, dict):
        targets = selection.get("tests")
        method = selection.get("method")
        return {"kind": "changed", "requested_mode": "changed",
                "complete": selection.get("complete") if type(selection.get("complete")) is bool else None,
                "method": method if isinstance(method, str) and _SELECTION_METHOD.fullmatch(method) else None,
                "target_count": len(targets) if isinstance(targets, list) else None,
                "target_set_id": _target_set_id(targets)}
    if mode == "tests":
        return {"kind": "explicit", "requested_mode": "tests", **_explicit_targets(data.get("steps"))}
    return {"kind": "changed", "requested_mode": "changed", "complete": None, "target_count": None}


def _incomplete_reasons(data: dict) -> list[str]:
    if data["verdict"] != "incomplete":
        return []
    reasons = data.get("reasons")
    if not isinstance(reasons, list):
        return ["project_reason_unavailable"]
    codes = set()
    exact = {"interrupted": "interrupted", "tree changed during run": "tree_changed",
             "hygiene output unparsable": "hygiene_output_unparsable"}
    step_reasons = {
        "timeout after ": "timeout",
        "pytest did not finish": "pytest_unfinished",
        "junit xml missing or unparsable ": "junit_unavailable",
        "no tests collected ": "no_tests_collected",
        "no test passed: all ": "all_tests_skipped",
        "pytest exit ": "pytest_junit_mismatch",
    }
    for reason in reasons:
        if not isinstance(reason, str):
            continue
        if reason in exact:
            codes.add(exact[reason])
        step, _, detail = reason.partition(": ")
        if step in ("pytest", "pytest_slow", "ui_test", "ui_typecheck"):
            codes.update(code for prefix, code in step_reasons.items() if detail.startswith(prefix))
    return sorted(codes) or ["project_reason_unavailable"]


def _lock_wait(data: dict) -> tuple[float | None, str | None]:
    """Seconds the runner waited for its machine lock and the door it took, when the receipt records them
    (`lock.waited_s`, `lock.door`: "main" or "fast"). Older receipts: (None, None)."""
    lock = data.get("lock")
    if not isinstance(lock, dict):
        return None, None
    waited, door = lock.get("waited_s"), lock.get("door")
    waited = float(waited) if type(waited) in (int, float) and 0 <= waited < math.inf else None
    return waited, door if door in ("main", "fast") else None


def wait_text(record: dict, launched: float | None = None, ended: float | None = None) -> str:
    """'queued 25.7 min of 28.6 min (...)' for one attempt, or "" when the wait is unknown or under 30 s. The receipt's
    own lock.waited_s wins; otherwise the time from the launch to the runner's start, which includes its startup."""
    began = datetime.fromisoformat(record["started"]).timestamp()
    finished = datetime.fromisoformat(record["finished"]).timestamp()
    wait, how = record.get("wait_s"), "lock.waited_s"
    if record.get("wait_source") != "receipt":
        if launched is None:
            return ""
        wait, how = max(0.0, began - launched), "launch to runner start"
    if wait is None or wait < 30:
        return ""
    total = (ended if ended is not None and ended >= finished else finished) - (began - wait)
    door = f", {record['door']} door" if record.get("door") else ""
    return f"queued {wait / 60:.1f} min of {total / 60:.1f} min ({how}{door})"


def _normalized_record(data: dict, match: re.Match, repository: str) -> tuple[dict, float, float]:
    mode, tree = match.groups()
    if (type(data.get("schema")) is not int or data["schema"] != 1
            or data.get("tree") != tree or data.get("mode") != mode or "reused_from" in data or "receipt" in data
            or data.get("verdict") not in ("green", "red", "incomplete") or type(data.get("partial")) is not bool):
        raise ValueError("unsupported project receipt")
    started, finished = _timestamp(data.get("started")), _timestamp(data.get("finished"))
    duration = _duration(data.get("duration_s"))
    if finished < started or duration > finished - started + CLOCK_RESOLUTION_S:
        raise ValueError("project receipt timestamps and duration disagree")
    worktree = _path_key(data.get("copy"))
    if not worktree:
        raise ValueError("project receipt has no absolute worktree")
    pytest = data.get("pytest")
    if not isinstance(pytest, dict):
        raise TypeError("project receipt has no pytest information")

    # Hash the canonical document so a duplicate copy of the same attempt collapses
    # even if it is reformatted or given another filename in the store.
    content = _canonical_json([SOURCE, repository, data])
    workers = data.get("workers")
    options = data.get("options") if isinstance(data.get("options"), dict) else {}
    has_counts = all(_count(pytest.get(key)) is not None for key in _TEST_COUNTS)
    waited, door = _lock_wait(data)
    record = {
        "source_id": hashlib.sha256(content).hexdigest(),
        "file": match[0],
        "worktree": worktree,
        "mode": mode,
        "tree": tree,
        "started": data["started"],
        "finished": data["finished"],
        "duration_s": duration,
        "workers": workers if isinstance(workers, str) and re.fullmatch(r"off|auto|[1-9][0-9]{0,5}", workers) else None,
        "verdict": data["verdict"],
        "outcome_reasons": _incomplete_reasons(data),
        "partial": data["partial"],
        "selection": _selection(data),
        "ui": options.get("ui") if type(options.get("ui")) is bool else None,
        "slow_recovery": options.get("slow_recovery") if type(options.get("slow_recovery")) is bool else None,
        "pytest": {key: pytest[key] for key in _TEST_COUNTS} if has_counts else None,
        "pytest_status": pytest.get("skipped") if pytest.get("skipped") in ("not run", "no tests selected") else None,
        # The runner starts its timer after it acquires the locks. A receipt with lock.waited_s says how long it waited;
        # otherwise _link_runs takes the launch-to-start time of the one wrapped call ("launch_to_start").
        "wait_s": waited,
        "wait_source": "receipt" if waited is not None else None,
        "door": door,
        "wait_observed": None,
        "correlation": "unlinked",
        "native_run_ids": [],
        "possible_native_run_ids": [],
    }
    return record, started, finished


def _receipt_summary(line):
    if match := _SUMMARY.fullmatch(line):
        return "text", match[5], match
    if line.startswith(_SUMMARY_START):
        return "invalid", None, None
    if line.startswith(_REUSED_PREFIX):
        return "reuse", line[len(_REUSED_PREFIX):], None
    if line.startswith("{"):
        try:
            payload = json.loads(line)
        except (ValueError, RecursionError):
            if '"receipt"' in line or '"reused_from"' in line:
                return "invalid", None, None
        else:
            if isinstance(payload, dict) and ("receipt" in payload or "reused_from" in payload):
                return "json", payload.get("receipt") or payload.get("reused_from"), payload
    return None


def _native_links(row, lookup):
    """Recognize the producer's two summary forms and the explicit reuse messages."""
    links, reuses, waiting = set(), set(), False
    tail = row["out_tail"]
    if not isinstance(tail, str):
        return links, reuses, waiting
    for line in tail[-MAX_SUMMARY_CHARS:].splitlines():
        if line.startswith(_WAIT_PREFIX):
            waiting = True
        summary = _receipt_summary(line)
        if summary is None:
            continue
        kind, path, detail = summary
        receipt = lookup.get(_path_key(path))
        if receipt is None:
            continue
        record, _, _ = receipt
        reusable = record["mode"] == "full" and record["verdict"] == "green" and not record["partial"]
        if kind == "text":
            label = record["verdict"].upper() + ("-PARTIAL" if record["verdict"] == "green" and record["partial"] else "")
            if detail.groups()[:3] == (label, record["tree"][:7], record["mode"]):
                links.add(record["source_id"])
        elif kind == "reuse" and reusable:
            reuses.add(record["source_id"])
        elif kind == "json" and all(detail.get(key) == record[key] for key in ("tree", "mode", "verdict", "partial", "started", "finished")):
            if detail.get("receipt") and not detail.get("reused_from") and _path_key(detail.get("copy")) == record["worktree"]:
                links.add(record["source_id"])
            elif not detail.get("receipt") and reusable:
                reuses.add(record["source_id"])
    return links, reuses, waiting


def _runner_options(args: tuple[str, ...]) -> dict | None:
    """Recognize the canonical spellings of the producer's options for a fresh attempt."""
    flags = {}
    while args:
        flag, eq, value = args[0].partition("=")
        args = args[1:]
        if flag in flags:
            return None
        if flag in _RUN_SWITCHES and not eq:
            flags[flag] = ()
        elif flag in _RUN_VALUES:
            values = (value,) if eq else tuple(takewhile(lambda arg: not arg.startswith("-"), args))
            if not values or not all(values) or flag != "--tests" and len(values) != 1:
                return None
            flags[flag] = values
            if not eq:
                args = args[len(values):]
        else:
            return None
    if len(flags.keys() & _RUN_MODES) != 1:
        return None
    if "--timeout" in flags and not 0 < float(flags["--timeout"][0]) < math.inf:
        return None
    return flags


def _runner_test_args(values: tuple[str, ...], cwd: str, target: str) -> list[str] | None:
    from .checkrun import _run_checks_test_input

    tests = []
    for arg in values:
        path, sep, node = arg.partition("::")
        candidate = Path(path)
        if not path or ".." in candidate.parts:
            return None
        if not candidate.is_absolute() and not Path(_run_checks_test_input(path, cwd, target)).is_absolute():
            candidate = Path(cwd) / candidate
        if candidate.is_absolute():
            candidate = candidate.resolve()
            # The runner keeps an absolute selector when Windows cannot relate two drives.
            if candidate.drive.casefold() == Path(target).drive.casefold():
                candidate = Path(os.path.relpath(candidate, target))
        tests.append(candidate.as_posix() + sep + node)
    return tests


def _receipt_matches_options(flags: dict, data: dict, record: dict, cwd: str, target: str) -> bool:
    if "--" + record["selection"]["requested_mode"] not in flags:
        return False
    for flag, key in (("--ui", "ui"), ("--slow-recovery", "slow_recovery")):
        if (flag in flags or record[key] is not None) and record[key] is not (flag in flags):
            return False
    options = data.get("options")
    options = options if isinstance(options, dict) else {}
    if options.get("workers") != flags.get("--workers", (None,))[0]:
        return False
    if "--base" in flags:
        # The producer stores a resolved commit, which cannot prove a mutable ref's earlier value.
        base = flags["--base"][0].lower()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base) or options.get("base") != base:
            return False
    if "--python" in flags:
        python = _path_key(flags["--python"][0])
        probe = data.get("python")
        if python is None or not isinstance(probe, dict) or _path_key(probe.get("executable")) != python:
            return False
    if "--keep-going" in flags and data["pytest"].get("skipped") == "ruff or hygiene failed (--keep-going runs the tests)":
        return False
    if "--no-guards" in flags and data.get("guards"):
        return False
    fail_fast = options.get("fail_fast")
    if type(fail_fast) is bool and fail_fast is not ("--fail-fast" in flags):
        return False  # a stop-at-first-failure receipt belongs to a --fail-fast call only, and the other way round
    if "--tests" in flags:
        tests = _runner_test_args(flags["--tests"], cwd, target)
        targets = _pytest_targets(data.get("steps"))
        guards = data.get("guards")
        # The runner appends its guard tests to an explicit selection (`guard tests added: 3`): a guard nobody asked
        # for is not part of the request.
        if tests is not None and targets is not None and isinstance(guards, list) and all(isinstance(g, str) for g in guards):
            targets = [t for t in targets if t in tests or t not in guards]
        return tests is not None and tests == targets
    return True


def _known_runner_script(script: Path, worktrees) -> bool:
    root = script.parent.parent
    return _path_key(str(root)) in worktrees and script == root / "scripts" / "run_checks.py"


def _receipt_directory(repository: str) -> Path:
    return Path(repository).parent / "Artifacts" / "receipts"


def _check_receipt_directory(folder: Path) -> None:
    if folder.resolve(strict=True) != folder or not folder.is_dir():
        raise ValueError("receipt directory redirects outside the canonical store")


TREE_RECEIPTS_MAX = 64
_TREE = lazy_pattern(r"[0-9a-f]{40}|[0-9a-f]{64}")


def tree_receipts(root: str, repository: str) -> tuple[str, list[dict]] | None:
    """HEAD's tree and the runner's receipts, from any copy of the repository, that checked the worktree's current
    files, newest first: {"file", "mode", "verdict", "escalated", "parent"}. A receipt counts when its tree is HEAD's tree, or HEAD's parent
    tree on an uncommitted copy ("parent": the change was checked before its commit; the runner names a dirty state by
    its HEAD tree). The worktree's own uncommitted files are not compared. None when the trees or the store are
    unavailable."""
    trees = results._text(results._git(root, "log", "-2", "--first-parent", "--format=%T", "HEAD")).split()
    if not 1 <= len(trees) <= 2 or not all(_TREE.fullmatch(tree) for tree in trees):
        return None
    names = {trees[0]: False, **({trees[1]: True} if len(trees) == 2 and trees[1] != trees[0] else {})}
    folder = _receipt_directory(repository)
    try:
        _check_receipt_directory(folder)
        paths = [path for tree in names for mode in ("changed", "tests", "full") for path in folder.glob(f"{mode}_{tree}_*.json")]
    except (OSError, ValueError, RuntimeError):
        return None
    found = []
    for path in sorted(paths, key=lambda path: path.name[-27:], reverse=True)[:TREE_RECEIPTS_MAX]:
        match = _RECEIPT.fullmatch(path.name)
        if match is None:
            continue
        try:
            data = _read_receipt(path)
        except (OSError, ValueError, TypeError, RuntimeError):
            continue
        parent_tree = names.get(match[2])
        if data.get("tree") != match[2] or parent_tree is None or parent_tree and (data.get("clean") is not False
                                                                                    or match[1] == "full"):
            continue
        found.append({"file": path.name, "mode": match[1], "verdict": data.get("verdict"),
                      "escalated": isinstance(data.get("escalated_from"), dict), "parent": parent_tree})
    return trees[0], found


_LIVE_LOG = lazy_pattern(r"(full|changed|tests|fail-fast)_(?:[0-9a-f]{40}|[0-9a-f]{64})_(\d{8}T\d{6}_\d{6})(.*)\."
                       r"(?:pytest\.log|pytest-fail-fast)")
LIVE_LOG_SLACK_S = 2.0  # the runner names its files with local time to the microsecond, after `aieff run` starts


def live_pytest_log(command: str, cwd: str, started: float, now: float) -> str | None:
    """The pytest log a running `run_checks.py` writes, for `aieff result` without `--progress-file` (before, such
    runs showed "Progress is unknown" while this log grew). The runner names it
    `<mode>_<tree>_<local time>.pytest.log` in the shared receipt folder once it starts pytest, so the one log of
    this mode begun after this run started, without a finished receipt, is this run's. None when there is none or
    more than one (another run of the same mode is going), or the call is not a recognized run_checks call."""
    call = classify.parse_run_checks(command, cwd) if _NATIVE_COMMAND.search(command or "") else None
    flags = _runner_options(call.args) if call else None
    if not flags or "--receipts-dir" in command:  # parse_run_checks drops output options from call.args
        return None  # Another folder (also the runner's receipts env variable, unseen here) is never guessed.
    mode = "fail-fast" if "--fail-fast" in flags else next(iter(flags.keys() & _RUN_MODES)).removeprefix("--")
    repository = results.repo_common_dir(cwd)
    if not repository:
        return None
    folder = _receipt_directory(repository)
    runs: dict[str, tuple[float, Path]] = {}
    try:
        _check_receipt_directory(folder)
        for path in folder.glob(f"{mode}_*.pytest*"):
            match = _LIVE_LOG.fullmatch(path.name)
            if match is None or match[1] != mode:
                continue
            begun = datetime.strptime(match[2], "%Y%m%dT%H%M%S_%f").timestamp()
            stem = path.name[:match.end(2)]
            receipt = f"full_{stem.removeprefix('fail-fast_')}" if mode == "fail-fast" else stem
            if not started - LIVE_LOG_SLACK_S <= begun <= now or (folder / f"{receipt}.json").exists():
                continue
            mtime = path.stat().st_mtime
            if stem not in runs or mtime > runs[stem][0]:
                runs[stem] = (mtime, path)
    except (OSError, ValueError, RuntimeError):
        return None
    return str(next(iter(runs.values()))[1]) if len(runs) == 1 else None


RECEIPT_CACHE_MAX_ENTRIES = 1024
RECEIPT_CACHE_MAX_BYTES = 16 * 1024 * 1024
RECEIPT_CACHE_RACY_NS = 2_000_000_000  # a file written this close to the read may still change within its clock tick
_RECEIPT_CACHE_SCHEMA = 1
_MISS = object()


_RECORD_KEYS = frozenset((
    "source_id", "file", "worktree", "mode", "tree", "started", "finished", "duration_s", "workers", "verdict",
    "outcome_reasons", "partial", "selection", "ui", "slow_recovery", "pytest", "pytest_status", "wait_s", "wait_source",
    "door", "wait_observed", "correlation", "native_run_ids", "possible_native_run_ids"))  # what _normalized_record builds


def _entry_is_sound(entry) -> bool:
    """A stored entry has the shape _candidate_entry writes; anything else (a hand-edited or half-written file that is
    still valid JSON) is read again instead of failing the hook."""
    record = entry["record"]
    return (isinstance(record, dict) and record.keys() == _RECORD_KEYS and isinstance(record["worktree"], str)
            and isinstance(record["selection"], dict) and isinstance(record["partial"], bool)
            and (record["pytest"] is None or isinstance(record["pytest"], dict))
            and type(entry["ended"]) is float and entry.keys() == {"record", "ended", "fail_fast", "workers_set",
                                                                    "clean", "base"}
            and all(type(entry[flag]) is bool for flag in ("fail_fast", "workers_set", "clean")))


class _ReceiptCache:
    """What last_comparable_run learned from each receipt file, kept between calls (reading and
    validating up to 512 receipts took 0.5 s of a 1 s hook before a direct run_checks call). An entry holds only what
    follows from the file itself: its name, its bytes and the repository (in source_id); the worktree, mode, flags and
    `now` of a call are applied afterwards, on every call. An entry stands for the file only while the file's identity
    (mode, size, mtime, inode, device, attributes) is the same and its mtime lay RECEIPT_CACHE_RACY_NS before the read
    that made it. One JSON file per receipt folder and mode in <state>/cache/receipts/, outside the per-generation
    state files: a new release starts empty, and a lost, broken or oversized file only costs a read."""

    def __init__(self, folder: Path, mode: str):
        from . import __version__
        from .paths import state_dir_str

        name = hashlib.sha1(os.path.normcase(str(folder)).encode("utf-8", "surrogatepass")).hexdigest()[:16]
        self.path = os.path.join(state_dir_str(), "cache", "receipts", f"{name}-{mode}.json")
        self.stamp = f"{_RECEIPT_CACHE_SCHEMA}:{__version__}"
        self.old: dict | None = None
        self.new: dict = {}
        self.dirty = False

    def _loaded(self) -> dict:
        if self.old is None:
            self.old = {}
            try:
                if os.stat(self.path).st_size <= RECEIPT_CACHE_MAX_BYTES:
                    with open(self.path, encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and data.get("v") == self.stamp and isinstance(data.get("files"), dict):
                        self.old = data["files"]
            except (OSError, ValueError, RecursionError):
                pass
        return self.old

    @staticmethod
    def key(info) -> list[int]:
        return [info.st_mode, info.st_size, info.st_mtime_ns, info.st_ino, info.st_dev,
                getattr(info, "st_file_attributes", 0)]

    def get(self, name: str, key: list[int]):
        """The stored entry (None inside means a receipt that is never a candidate), or a miss."""
        try:
            stored_key, entry = self._loaded()[name]
            if stored_key != key:
                return _MISS
            if entry is not None and not _entry_is_sound(entry):
                return _MISS
            self.new[name] = [stored_key, entry]
            return entry
        except (KeyError, TypeError, ValueError):
            return _MISS

    def put(self, name: str, key: list[int], entry: dict | None, checked_ns: int) -> None:
        if key[2] < checked_ns - RECEIPT_CACHE_RACY_NS:
            self.new[name] = [key, entry]
            self.dirty = True

    def save(self) -> None:
        if self.old is None or len(self.new) > RECEIPT_CACHE_MAX_ENTRIES:
            return
        if not self.dirty and self.new.keys() == self.old.keys():
            return
        tmp = f"{self.path}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"v": self.stamp, "files": self.new}, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except (OSError, ValueError, TypeError, RecursionError):  # another call holds or replaced the file: the next one writes it
            try:
                os.remove(tmp)
            except OSError:
                pass


def _candidate_entry(path: Path, match: re.Match, repository: str, cache: _ReceiptCache | None):
    """The part of one receipt that does not depend on the call, as last_comparable_run needs it: None for a receipt
    that is never a candidate (unreadable, unsupported, or neither green nor red), else {"record", "ended", "fail_fast",
    "workers_set", "clean", "base"}. Raises what _read_receipt raises when the file cannot be read now."""
    key = checked_ns = None
    if cache is not None:
        try:
            checked_ns = time.time_ns()
            key = cache.key(path.lstat())
        except OSError:
            cache = None  # _read_receipt reports the same failure below
        else:
            entry = cache.get(path.name, key)
            if entry is not _MISS:
                return entry
    entry = None
    try:
        try:
            data = _read_receipt(path)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
            data = {}  # the file was read whole and is not a JSON object: that stays so until the file changes
        except OSError:
            return None  # not cached: a lock or a sharing violation may be gone on the next call
        if data.get("verdict") in ("green", "red"):
            record, _, ended = _normalized_record(data, match, repository)
            options = data.get("options")
            if isinstance(options, dict):
                base = options.get("base")
                entry = {"record": record, "ended": ended, "fail_fast": options.get("fail_fast") is True,
                         "workers_set": options.get("workers") is not None, "clean": data.get("clean") is True,
                         "base": base if isinstance(base, str) else None}
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
        entry = None
    if cache is not None:
        try:
            if cache.key(path.lstat()) == key:  # the file did not change while it was read
                cache.put(path.name, key, entry, checked_ns)
        except OSError:
            pass
    return entry


def last_comparable_run(root: str, cwd: str, flags: dict, repository: str, now: float) -> dict | None:
    """Find a finalized attempt on the selected worktree with a comparable runner mode."""
    mode, = flags.keys() & _RUN_MODES
    expected_workers = flags.get("--workers", (None,))[0]
    if expected_workers in ("0", "off"):
        expected_workers = "off"
    elif expected_workers is not None and not re.fullmatch(r"[1-9][0-9]{0,5}", expected_workers):
        return None  # The worker count behind auto is unavailable.
    worktree = _path_key(root)
    test_set = None
    tree = None
    if mode == "--tests":
        test_set = _target_set_id(_runner_test_args(flags[mode], cwd, root))
        if test_set is None:
            return None
    if mode == "--changed":
        base = flags.get("--base", ("",))[0].lower()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
            return None
        if results._git(root, "status", "--porcelain", "--untracked-files=normal") != b"":
            return None
        tree = results._text(results._git(root, "rev-parse", "HEAD^{tree}"))
        if not tree:
            return None
    folder = _receipt_directory(repository)
    try:
        _check_receipt_directory(folder)
        paths = sorted(folder.glob(mode[2:] + "_*.json"), key=lambda path: path.name[-27:], reverse=True)
    except (OSError, ValueError, RuntimeError):
        return None
    prior = None
    completed = now - 30 * 86400
    try:
        cache = _ReceiptCache(folder, mode[2:])
    except (OSError, ValueError, ImportError):  # the cache never fails a call
        cache = None
    for path in paths[:512]:
        match = _RECEIPT.fullmatch(path.name)
        if match is None:
            continue
        try:
            entry = _candidate_entry(path, match, repository, cache)
            if entry is None or entry["record"]["worktree"] != worktree:
                continue
            record, ended = entry["record"], entry["ended"]
            if (not completed < ended <= now or not record["pytest"]
                    or not record["pytest"]["tests"] or record["selection"]["requested_mode"] != mode[2:]):
                continue
            if any(record[key] is not (flag in flags) for key, flag in (("ui", "--ui"), ("slow_recovery", "--slow-recovery"))):
                continue
            if record["partial"] or entry["fail_fast"]:
                continue  # a run stopped early (--fail-fast) says nothing about how long the check takes
            if expected_workers is None:
                # Only a full run has a fixed default. Other modes can select workers from current test history.
                if mode != "--full" or entry["workers_set"]:
                    continue
            elif record["workers"] != expected_workers:
                continue
            if record["workers"] in (None, "auto"):
                continue
            if test_set is not None and record["selection"]["target_set_id"] != test_set:
                continue
            if tree is not None and (not entry["clean"] or tree != record["tree"]
                                     or entry["base"] != base or record["selection"].get("complete") is not True):
                continue
            prior, completed = record, ended
        except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
            continue
    if cache is not None:
        cache.save()
    return prior


def has_recorded_check(cwd: str, command_part: str, output: str, started: float, ended: float, *,
                       argv: tuple[str, ...] | None = None) -> bool:
    """Prove this attempt wrote a project receipt. The caller supplies complete output and a verified tool interval."""
    return recorded_check(cwd, command_part, output, started, ended, argv=argv) is not None


def run_note(cwd: str, argv: tuple[str, ...], display: str, output: str, started: float, ended: float) -> str:
    """One line naming the project receipt a finished `aieff run` of run_checks is proven to have written, or "".
    The wrapper cannot see every input of that command (no declaration), so its own validity stays unknown; the
    project's per-tree receipt is what carries the tree, the mode and the verdict."""
    try:
        record = recorded_check(cwd, display, output, started, ended, argv=argv, diagnostic=True)
        paths = [summary[1] for line in output.splitlines() if (summary := _receipt_summary(line)) is not None]
        if record is None or len(paths) != 1:
            return ""
        verdict = record["verdict"].upper() + ("-PARTIAL" if record["partial"] else "")
        if record["partial"] and record["verdict"] != "green":
            # a link for diagnosis only. The note lacks PROJECT_RECEIPT_NOTE, so the result is not
            # presented as confirmed, and nothing here makes the receipt usable for a merge gate or a reuse.
            return (f"stopped project receipt of this run, for diagnosis only, not usable for a merge gate or reuse: "
                    f"{verdict} {record['mode']} tree={record['tree'][:7]}; {paths[0]}")
        from .checkrun import PROJECT_RECEIPT_NOTE

        note =f"{PROJECT_RECEIPT_NOTE}{verdict} {record['mode']} tree={record['tree'][:7]}; {paths[0]}"
        # 1.6.6: the time this check stood in the machine-lock queue.
        queued = wait_text(record, started, ended)
        return f"{note}; {queued}" if queued else note
    except Exception:  # noqa: BLE001 - a note must never fail or hide the receipt
        return ""


def recorded_check(cwd: str, command_part: str, output: str, started: float, ended: float, *,
                   argv: tuple[str, ...] | None = None, diagnostic: bool = False) -> dict | None:
    """The normalized project receipt this attempt is proven to have written (has_recorded_check), or None.
    diagnostic=True also names a stopped (partial) RED or INCOMPLETE receipt, checked the same way; only run_note asks
    for it, to link the receipt in a note. It never proves a merge gate or a reuse."""
    if (type(started) not in (int, float) or type(ended) not in (int, float)
            or not -math.inf < started < ended < math.inf or not 0 < len(output) <= MAX_SUMMARY_CHARS):
        return None
    cwd_key = _path_key(cwd)
    if cwd_key is None:
        return None
    summaries = [summary for line in output.splitlines() if (summary := _receipt_summary(line)) is not None]
    if len(summaries) != 1:
        return None
    kind, reported_path, detail = summaries[0]
    key = _path_key(reported_path)
    if kind not in ("text", "json") or key is None:
        return None
    path = Path(reported_path)
    match = _RECEIPT.fullmatch(path.name)
    if (match is None or kind == "json" and ("reused_from" in detail or not detail.get("receipt"))
            or kind == "text" and not _TEXT_DETAILS.fullmatch(detail[4])):
        return None
    try:
        from . import checkrun

        invocation = classify.parse_run_checks(command_part, cwd_key, argv=argv)
        flags = _runner_options(invocation.args) if invocation is not None else None
        if flags is None or (kind == "json") != ("--json" in flags):
            return None
        if Path(cwd_key).resolve(strict=True) != Path(cwd_key):
            return None
        launch_root = results.repository_root(cwd_key)
        target_root = launch_root
        if invocation.target is not None:
            target_root, target_kind = checkrun.run_scope(cwd_key, command_part, argv)
            if target_kind != "git":
                return None
        target = _path_key(target_root)
        script = Path(invocation.script) if invocation.script is not None else Path(cwd_key) / "scripts" / "run_checks.py"
        # Only the target and the runner's own worktree are asked about below.
        repo, worktrees = results.repository_worktrees(target_root, members=(target_root, str(script.parent.parent)))
        if (target not in worktrees or not _known_runner_script(script, {*worktrees, _path_key(launch_root)})
                or script.resolve(strict=True) != script or not script.is_file()):
            return None
        if invocation.script is None:
            if checkrun._run_checks_input_argv(cwd_key, invocation) is None:
                return None
            initializer = script.with_name("__init__.py")
            if initializer.resolve(strict=True) != initializer or not initializer.is_file():
                return None
        folder = _receipt_directory(repo)
        if Path(key).parent != folder:
            return None
        if "--receipts-dir" in flags and Path(os.path.abspath(os.path.join(cwd_key, flags["--receipts-dir"][0]))) != folder:
            return None
        _check_receipt_directory(folder)
        data = _read_receipt(path, written_between=(started, ended))
        item = _normalized_record(data, match, repo)
        record, began, finished = item
        if (record["worktree"] != target or not started - CLOCK_RESOLUTION_S <= began <= finished <= ended
                or record["partial"] and record["verdict"] != "green" and not diagnostic
                or not _receipt_matches_options(flags, data, record, cwd_key, target)):
            return None
        if kind == "json" and _canonical_json({key: value for key, value in detail.items() if key != "receipt"}) != _canonical_json(data):
            return None
        linked, reused, _ = _native_links({"out_tail": output}, {key: item})
        return record if linked == {record["source_id"]} and not reused else None
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
        return None


def _native_target(command: str, root: str, cwd, worktrees: set[str]) -> str | None:
    """Resolve the target of a single literal invocation without touching recorded paths."""
    launch = _path_key(cwd) if cwd else root
    if launch is None:
        return None
    invocation = classify.parse_run_checks(command, launch)
    if invocation is None or invocation.script is not None and not _known_runner_script(Path(invocation.script), worktrees):
        return None
    launch_root = max((tree for tree in worktrees if Path(launch).is_relative_to(tree)), key=len, default=None)
    if launch_root is None:
        return None
    return _path_key(invocation.target) if invocation.target is not None else launch_root


def _link_runs(runs, worktrees: set, all_receipts: dict, lookup: dict) -> list[int]:
    confirmed_reuse = set()
    launches = {}
    for row in runs:
        wrap_root = _path_key(row["root"])
        if wrap_root not in worktrees or row["source"] not in ("run", "hook"):
            continue
        command = row["cmd_key"] or ""
        if not _NATIVE_COMMAND.search(command):
            continue
        native_start, native_end = row["t_start"], row["t_end"]
        if native_start is None:
            continue
        linked, reused, waiting = _native_links(row, lookup)
        target = _native_target(command, wrap_root, row["cwd"], worktrees)
        if (native_end is not None and target in worktrees and len(reused) == 1 and not linked
                and all_receipts[next(iter(reused))][2] <= native_start + CLOCK_RESOLUTION_S):
            confirmed_reuse.add(row["id"])
            continue

        hinted = lookup.get(_path_key(row["receipt"]))
        if native_end is not None and len(linked) == 1 and not reused:
            record, began, ended = all_receipts[next(iter(linked))]
            if target == record["worktree"] and native_start - CLOCK_RESOLUTION_S <= began <= ended <= native_end + CLOCK_RESOLUTION_S:
                record["native_run_ids"].append(row["id"])
                launches[row["id"]] = native_start
                if waiting:
                    record["wait_observed"] = True
                continue

        # A timestamp/glob import and an overlap show possible duplication only.
        # --root can point at a different registered worktree from the wrapper cwd.
        for record, began, ended in all_receipts.values():
            identified = (hinted is not None and hinted[0] is record) or record["source_id"] in linked
            overlaps = native_start - CLOCK_RESOLUTION_S <= ended and (
                native_end is None or began <= native_end + CLOCK_RESOLUTION_S)
            if identified or overlaps and (target is None or record["worktree"] == target):
                record["possible_native_run_ids"].append(row["id"])

    for record, began, _ in all_receipts.values():
        native_ids = sorted(set(record["native_run_ids"]))
        possible = sorted(set(record["possible_native_run_ids"]))
        if len(native_ids) > 1:
            possible = sorted(set(native_ids + possible))
            native_ids = []
            record["wait_observed"] = None
        if len(native_ids) == 1 and record["wait_source"] is None:
            # Launch to runner start: the machine-lock queue plus the runner's own startup.
            record["wait_s"] = round(max(0.0, began - launches[native_ids[0]]), 3)
            record["wait_source"] = "launch_to_start"
        record["native_run_ids"] = native_ids
        record["possible_native_run_ids"] = possible
        record["correlation"] = "wrapped" if native_ids else "uncertain" if possible else "unlinked"
    return sorted(confirmed_reuse)


def _totals(records: list[dict]) -> dict:
    return {"runs": len(records), "duration_s": round(math.fsum(record["duration_s"] for record in records), 3),
            "pytest_tests": sum(record["pytest"]["tests"] for record in records if record["pytest"] is not None),
            "pytest_runs_with_counts": sum(record["pytest"] is not None for record in records),
            "known_waits": sum(record["wait_s"] is not None for record in records),
            "wait_s": round(math.fsum(record["wait_s"] for record in records if record["wait_s"] is not None), 3)}


def collect(project: str, cutoff: float, runs, *, inventory=None, until: float | None = None, overlap: bool = False) -> dict:
    """Collect a report projection of the default project runner receipt store.

    Each native row provides id, root, cwd, source, cmd_key, t_start, t_end, out_tail, and receipt
    (the optional run_meta path). Missing, stale, and ambiguous links stay out of additive sums.
    """
    repo, paths = results.repository_worktrees(project) if inventory is None else inventory
    worktrees = set(paths)
    folder = _receipt_directory(repo)
    counters = Counter(scanned=0, invalid=0, unverified_worktree=0, duplicates=0, outside_window=0,
                       unlinked=0, wrapped=0, uncertain=0)
    diagnostics = []
    lookup, all_receipts = {}, {}
    try:
        # Keep discovery in the producer's default directory. Include no symlink or junction.
        _check_receipt_directory(folder)
        entries = sorted(folder.iterdir(), key=lambda p: p.name)
    except FileNotFoundError:
        entries = []
        diagnostics.append("default project receipt directory was not found")
    except (OSError, ValueError, RuntimeError):
        entries = []
        diagnostics.append("default project receipt directory could not be read as a canonical directory")

    for path in entries:
        match = _RECEIPT.fullmatch(path.name)
        if match is None:
            continue
        counters["scanned"] += 1
        try:
            item = _normalized_record(_read_receipt(path), match, repo)
        except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
            counters["invalid"] += 1
            continue
        record, _, _ = item
        if record["worktree"] not in worktrees:
            counters["unverified_worktree"] += 1
            continue
        key = record["source_id"]
        if key in all_receipts:
            counters["duplicates"] += 1
        item = all_receipts.setdefault(key, item)
        lookup[_path_key(str(path))] = item

    reused_ids = _link_runs(runs, worktrees, all_receipts, lookup)
    ordered = sorted(all_receipts.values(), key=lambda item: (-item[1], item[0]["file"]))
    records = []
    groups = defaultdict(list)
    for record, began, ended in ordered:
        before_window = began < cutoff and (not overlap or ended <= cutoff)
        if before_window or until is not None and began >= until:
            counters["outside_window"] += 1
            continue
        records.append(record)
        counters[record["correlation"]] += 1
        groups[(record["mode"], record["workers"], record["verdict"], record["partial"])].append(record)
    if counters["unverified_worktree"]:
        diagnostics.append("excluded receipts whose worktree is absent from the current Git inventory")
    if counters["invalid"]:
        diagnostics.append("excluded malformed or unreadable project receipts")
    report = {
        "source": SOURCE, "repository": repo, "directory": str(folder),
        "records": records, "counts": dict(counters), "totals": _totals(records),
        "groups": [{"mode": mode, "workers": workers, "verdict": verdict, "partial": partial, **_totals(items)}
                   for (mode, workers, verdict, partial), items in sorted(groups.items(), key=lambda item: repr(item[0]))],
        "diagnostics": diagnostics, "reused_native_ids": reused_ids,
    }
    if overlap:
        report["correlated_native_ids"] = sorted({
            run_id for record, _, _ in ordered for key in ("native_run_ids", "possible_native_run_ids")
            for run_id in record[key]
        })
    return report

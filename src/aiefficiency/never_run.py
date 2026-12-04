"""Tests that no recorded check executed in a window: `aieff report --never-run` (read-only, no hook output).

A test counts as never executed when every row the per-test history (`tests`, read from JUnit when a check ends)
holds for it in the window is a skip. The checks are those of all worktrees of the selected Git repository, chosen
exactly as `aieff report --repository` chooses them. The skip reason is not kept in the database: it is read from the
JUnit file of the newest check that skipped the test, and only when that file is still the version that was imported.
Reasons that name an operating system are listed apart: such a test cannot run on this machine by design.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import xml.etree.ElementTree as ET

from . import results
from .paths import project_id
from .redact import redact
from .repository_report import _candidate_runs, _recorded_path, _run_membership

# A reason that names an operating system: a skipif for a platform, or a skip forced by a Windows error.
_PLATFORM = re.compile(r"win32|windows|winerror|\bposix\b|linux|darwin|mac ?os|sys\.platform|os\.name", re.IGNORECASE)
# The newest skipping check usually names every reason; the cap keeps the report bounded on a large history.
MAX_JUNIT_READS = 40
NO_REASON = "reason not available (JUnit file missing, unreadable or changed since import)"


def _junit_reasons(path: str, keys: set[str] | None, wanted: set[str]) -> dict[str, tuple[str, str]]:
    """{test: (skip type, message)} for the wanted tests skipped in this JUnit file; {} when it is not the imported version."""
    with open(path, "rb") as report:
        st = os.fstat(report.fileno())
        if st.st_size > results.MAX_JUNIT_BYTES:
            return {}
        data = report.read(results.MAX_JUNIT_BYTES + 1)
    if keys is not None:
        key = hashlib.sha256(repr((os.path.normcase(path), results._version(st),
                                   hashlib.sha256(data).hexdigest())).encode()).hexdigest()
        if key not in keys:
            return {}
    found = {}
    for tc in ET.fromstring(data).iter("testcase"):
        cls, name = tc.get("classname", ""), tc.get("name", "")
        test = f"{cls}::{name}" if cls else name
        skipped = tc.find("skipped")
        if test in wanted and skipped is not None:
            found[test] = (skipped.get("type") or "", skipped.get("message") or (skipped.text or ""))
    return found


def _reasons(con, run_ids: list[int], wanted: set[str]) -> tuple[dict[str, tuple[str, str]], int]:
    """Skip reasons of the wanted tests from the newest checks that skipped them; (reasons, JUnit files read)."""
    reasons: dict[str, tuple[str, str]] = {}
    reads = 0
    for run_id in run_ids:  # newest first
        left = wanted - reasons.keys()
        if not left or reads >= MAX_JUNIT_READS:
            break
        here = {row[0] for row in con.execute(
            "SELECT test FROM tests WHERE run_id=? AND outcome='skip' AND test IN (SELECT value FROM json_each(?))",
            (run_id, json.dumps(sorted(left))))}
        meta = con.execute("SELECT junit, artifact_key FROM run_meta WHERE run_id=?", (run_id,)).fetchone()
        if not here or meta is None:
            continue
        try:
            paths = json.loads(meta[0] or "[]")
            keys = set(json.loads(meta[1])) if meta[1] else None  # None: a historical import without a file identity
        except (ValueError, TypeError):
            continue
        for path in paths if isinstance(paths, list) else []:
            if not isinstance(path, str) or not here - reasons.keys():
                continue
            reads += 1
            try:
                reasons.update(_junit_reasons(path, keys, here - reasons.keys()))
            except (OSError, ValueError, ET.ParseError):
                continue
    return reasons, reads


def _kind(kind: str, message: str) -> str:
    if kind == "pytest.xfail":
        return "xfail"
    return "platform" if _PLATFORM.search(message) else "skip"


def build(con, folder: str, days: float) -> dict:
    if not math.isfinite(days) or days <= 0:
        raise ValueError("--never-run needs --days > 0")
    if con is None:
        raise ValueError("--never-run needs an AIEFFICIENCY state database")
    root = results.repository_root(folder)
    common, roots = results.repository_worktrees(root)
    until = time.time()
    since = until - days * 86400
    live = set(roots)
    candidates = [(row, _recorded_path(row["root"]))
                  for row in _candidate_runs(con, common, {project_id(p) for p in roots}, until, False)]
    conflicts = {path for row, path in candidates if path in live and row["repository"]
                 and _recorded_path(row["repository"]) not in (path, common)}
    missing: dict[str, bool] = {}
    ids, worktrees, unverifiable = [], set(), 0
    for row, path in candidates:
        if row["t_start"] < since:
            continue
        if _run_membership(row, path, common, live, conflicts, missing) is None:
            unverifiable += 1
            continue
        ids.append(row["id"])
        worktrees.add(path)
    with_tests = [r[0] for r in con.execute(
        "SELECT value FROM json_each(?) WHERE EXISTS(SELECT 1 FROM tests t WHERE t.run_id=value)", (json.dumps(ids),))]
    order = {rid: i for i, rid in enumerate(ids)}
    with_tests.sort(key=order.__getitem__)
    seen = 0
    only_skipped: dict[str, int] = {}
    for test, skipped, executed in con.execute(
        "SELECT test, SUM(outcome='skip'), SUM(outcome<>'skip') FROM tests "
        "WHERE run_id IN (SELECT value FROM json_each(?)) GROUP BY test", (json.dumps(with_tests),)):
        seen += 1
        if not executed:
            only_skipped[test] = skipped
    reasons, reads = _reasons(con, with_tests, set(only_skipped))
    groups: dict[tuple[str, str], list[dict]] = {}
    for test in sorted(only_skipped):
        kind, message = reasons.get(test, ("", ""))
        key = (_kind(kind, message), redact(results.signature(message))) if test in reasons else ("unknown", NO_REASON)
        groups.setdefault(key, []).append({"test": test, "skipped_checks": only_skipped[test]})
    rank = {"skip": 0, "platform": 1, "unknown": 2, "xfail": 3}
    ordered = sorted(groups.items(), key=lambda kv: (rank[kv[0][0]], -len(kv[1]), kv[0][1]))
    limits = [
        ("Only tests named in JUnit reports of recorded checks are seen: a deselected (-m, -k) or uncollected test, "
         "or a check without JUnit output, leaves no row."),
        "A reason is read from the newest check that skipped the test, only while its JUnit file is the imported version.",
        ("Platform: the reason names an operating system (Windows, win32, WinError, POSIX, Linux, macOS, "
         "sys.platform, os.name). Expected failures (xfail) are stored as skips, but they ran: they are listed apart "
         "and not counted."),
    ]
    if reads >= MAX_JUNIT_READS and any(key[0] == "unknown" for key in groups):
        limits.append(f"Stopped after reading {MAX_JUNIT_READS} JUnit files; the remaining reasons were not read.")
    never = sum(len(v) for (kind, _), v in groups.items() if kind != "xfail")
    return {
        "scope": "repository", "project": root, "repository": common, "days": days,
        "checks": len(ids), "checks_with_tests": len(with_tests), "worktrees": len(worktrees),
        "unverifiable_candidate_runs": unverifiable, "tests_seen": seen, "never_executed": never,
        "junit_files_read": reads,
        "groups": [{"kind": kind, "reason": reason, "tests": tests} for (kind, reason), tests in ordered],
        "limits": limits,
    }


_TITLES = {"skip": "Skipped", "platform": "Skipped for the platform (cannot run on this operating system)",
           "unknown": "Skipped, reason not available", "xfail": "Ran as expected failures (xfail), not counted"}


def render(rep: dict) -> str:
    lines = [
        f"AIEFFICIENCY never-executed tests — last {rep['days']:g} day(s)",
        f"Git common directory: {rep['repository']}",
        (f"{rep['checks_with_tests']} of {rep['checks']} checks in {rep['worktrees']} worktree(s) have per-test "
         f"results; {rep['tests_seen']} tests seen; {rep['never_executed']} only skipped."),
    ]
    if not rep["checks_with_tests"]:
        lines.append("No check of this repository in the window has per-test results (JUnit).")
    shown = set()
    for group in rep["groups"]:
        if group["kind"] not in shown:
            shown.add(group["kind"])
            lines.append(_TITLES[group["kind"]] + ":")
        n = len(group["tests"])
        lines.append(f"  {n} test{'s' if n != 1 else ''}: {group['reason'] or '(no message)'}")
        lines.extend(f"    {t['test']} (skipped in {t['skipped_checks']} checks)" for t in group["tests"])
    if "platform" not in shown and rep["never_executed"]:
        lines.append("Skipped for the platform: none.")
    lines.append("Limits: " + " ".join(rep["limits"]))
    return "\n".join(lines)

"""Compact repository analytics derived from observed, deduplicated check intervals."""

from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime

from . import procwin, project_receipts, repository_report, results

_PROJECT_OUTCOMES = {"green": "pass", "red": "fail", "incomplete": "incomplete"}
_NATIVE_OUTCOMES = {"pass", "fail", "unknown", "incomplete", "interrupted", "lost"}
_WAIT_NOTICE = re.compile(
    r"waiting: (?:full-run machine lock|machine lock \(parallel run\)|fast-door lock) (held by|queued behind) "
    r"pid ([1-9][0-9]{0,9}|None) \((alive|pid not alive)\), copy .+, since [^;]+; lock file .+"
)


def _iso(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def bounds(days: float | None, start: str | None, end: str | None) -> tuple[float, float]:
    if start is not None or end is not None:
        if days is not None or start is None or end is None:
            raise ValueError("use either --days or both --from and --to")
        try:
            since, until = datetime.fromisoformat(start).timestamp(), datetime.fromisoformat(end).timestamp()
        except (ValueError, OverflowError, OSError):
            raise ValueError("--from and --to need ISO dates or timestamps") from None
    else:
        days = 7 if days is None else days
        if not math.isfinite(days) or days <= 0:
            raise ValueError("--days needs a finite positive number")
        until = time.time()
        since = until - days * 86400
    if not since < until:
        raise ValueError("--from must precede --to")
    try:
        _iso(since)
        _iso(until)
    except (ValueError, OverflowError, OSError):
        raise ValueError("summary window is outside the supported date range") from None
    return since, until


def _clip(start: float, end: float, since: float, until: float) -> tuple[float, float] | None:
    if start == end:
        return (start, end) if since <= start < until else None
    return (max(start, since), min(end, until)) if start < until and end > since else None


def _native_interval(row: dict, since: float, until: float) -> tuple[float, float] | None:
    start, end = row["t_start"], row["t_end"]
    if not repository_report._verified_attempt(row) or not all(math.isfinite(x) for x in (start, end, row["duration_ms"])):
        return None
    seconds = row["duration_ms"] / 1000
    # The runner brackets its child with two project snapshots, so t_end - t_start exceeds the child's duration by
    # the snapshot time (audit F-23). The child's creation time places the measured duration inside that bracket.
    child = procwin.created_seconds(row.get("child_created_ticks")) if row["duration_source"] == "runner" else None
    if child is not None and start - 1 <= child and child + seconds <= end + 1:
        return _clip(child, child + seconds, since, until)
    # Hook/runner endpoints bracket the tool activity. An inconsistent elapsed measurement
    # cannot identify the execution interval inside that bracket.
    if not math.isclose(end - start, seconds, abs_tol=1, rel_tol=0):
        return None
    return _clip(start, end, since, until)


def _project_interval(record: dict, since: float, until: float) -> tuple[float, float] | None:
    start = datetime.fromisoformat(record["started"]).timestamp()
    end = datetime.fromisoformat(record["finished"]).timestamp()
    tolerance = project_receipts.CLOCK_RESOLUTION_S + 0.001  # Whole-second timestamps and millisecond duration.
    if not math.isclose(end - start, record["duration_s"], abs_tol=tolerance, rel_tol=0):
        return None
    return _clip(start, end, since, until)


def _union_seconds(intervals: list[tuple[float, float]]) -> float | None:
    if not intervals:
        return None
    merged = []
    start, end = intervals[0]
    for next_start, next_end in intervals[1:]:
        if next_start > end:
            merged.append(end - start)
            start, end = next_start, next_end
        else:
            end = max(end, next_end)
    merged.append(end - start)
    return round(math.fsum(merged), 3)


def _stats(attempts: list[dict]) -> dict:
    intervals = sorted(item["interval"] for item in attempts if item["interval"] is not None)
    tests = [item["tests"] for item in attempts if item["tests"] is not None]
    return {
        "runs": len(attempts), "wall_s": _union_seconds(intervals), "runs_with_intervals": len(intervals),
        "tests": sum(tests) if tests else None, "runs_with_test_counts": len(tests),
    }


def _lock_notices(rows) -> dict:
    held, queued, holders = set(), set(), set()
    for row in rows:
        for line in (row["out_tail"] or "").splitlines():
            match = _WAIT_NOTICE.fullmatch(line)
            if not match:
                continue
            state, pid, liveness = match.groups()
            if state == "queued behind":
                queued.add(row["id"])
                continue
            held.add(row["id"])
            if pid != "None" and liveness == "alive":
                holders.add(int(pid))
    return {
        "wait_s": None, "runs_with_held_notice": len(held), "runs_with_queue_notice": len(queued),
        "observed_holder_pids": sorted(holders),
    }


LOG_HEAD_BYTES = 64 * 1024


def _runner_mode(row: dict) -> str:
    """full, changed or tests from the literal run_checks call; "unknown" when its options are not recognized."""
    from . import classify

    launch = project_receipts._path_key(row["cwd"]) or project_receipts._path_key(row["root"])
    invocation = classify.parse_run_checks(row["cmd_key"] or "", launch) if launch else None
    flags = project_receipts._runner_options(invocation.args) if invocation is not None else None
    modes = flags.keys() & project_receipts._RUN_MODES if flags else set()
    return next(iter(modes))[2:] if len(modes) == 1 else "unknown"


def _state_at_stop(row: dict) -> str:
    """'queued' when the run's own log holds only machine-lock notices (the runner never got the lock), 'started'
    when it printed anything else, 'unknown' without a readable log inside the AIEFFICIENCY state folder."""
    from pathlib import Path

    from .paths import state_dir

    try:
        path = Path(row.get("out_file") or "")
        if not path.is_absolute() or not path.resolve().is_relative_to(state_dir().resolve()):
            return "unknown"
        with path.open("rb") as log:
            head = log.read(LOG_HEAD_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError, RuntimeError):
        return "unknown"
    lines = [line.strip() for line in head.splitlines() if line.strip()]
    if not lines:
        return "unknown"
    return "queued" if all(line.startswith(project_receipts._WAIT_PREFIX) for line in lines) else "started"


def _stopped(row: dict) -> bool:
    """A project runner call under `aieff run` that ended without a result: cancelled, lost, or still recorded as
    running while its runner process is gone (a stopped background task leaves that; read-only, nothing is marked)."""
    from .checkrun import STARTING_GRACE_S, runner_alive

    if row["source"] != "run":
        return False
    if row["outcome"] in ("interrupted", "lost"):
        return True
    if row["outcome"] != "running" or "pid" not in row:
        return False
    live = runner_alive(row)
    return live is False or live is None and not row["pid"] and time.time() - row["t_start"] > STARTING_GRACE_S


def _attempts(projection: list[dict], external: dict, roots: tuple[str, ...], since: float, until: float) -> tuple[list[dict], dict]:
    from .checkrun import outcome_reason

    attempts, lock_evidence = [], []
    stopped = []
    rows = {row["id"]: row for row in projection}
    reused = set(external["reused_native_ids"])
    correlated = set(external["correlated_native_ids"])
    linked = {run_id for record in external["records"] for run_id in record["native_run_ids"]}
    worktrees = set(roots)
    for record in external["records"]:
        linked = [rows[run_id] for run_id in record["native_run_ids"]]
        lock_evidence.extend(linked)
        outcome = _PROJECT_OUTCOMES[record["verdict"]]
        if outcome == "fail" and any(row["expected_red"] for row in linked):
            outcome = "expected_red"
        attempts.append({
            "mode": record["mode"], "workers": record["workers"], "outcome": outcome,
            "interval": _project_interval(record, since, until),
            "tests": record["pytest"]["tests"] if record["pytest"] is not None else None,
            "reasons": record["outcome_reasons"],
            "queued_s": record["wait_s"], "wait_source": record["wait_source"], "duration_s": record["duration_s"],
            # For the loss report (losses.py): the queue interval ends at the runner start; the linked calls name the agent.
            "started": datetime.fromisoformat(record["started"]).timestamp(), "run_ids": tuple(record["native_run_ids"]),
        })

    for row in projection:
        start, end = row["t_start"], row["t_end"]
        if not (since <= start < until or start < since and end is not None and end > since):
            continue
        command = row["cmd_key"] or ""
        is_project_runner = (
            row["source"] in ("run", "hook")
            and project_receipts._NATIVE_COMMAND.search(command)
            and project_receipts._native_target(command, row["root"], row["cwd"], worktrees) in worktrees
        )
        # A stopped call has no receipt of its own; overlapping another attempt's receipt (a possible link) does not
        # make it one. Only an exact link or a reuse message excludes it.
        if is_project_runner and row["id"] not in linked and row["id"] not in reused and _stopped(row):
            stopped.append({"id": row["id"], "mode": _runner_mode(row), "outcome": row["outcome"],
                            "state_at_stop": _state_at_stop(row)})
        if row["id"] in correlated:
            continue
        if is_project_runner:
            lock_evidence.append(row)
        if row["id"] in reused or row["outcome"] not in _NATIVE_OUTCOMES:
            continue
        reason = outcome_reason(row)
        attempts.append({
            "mode": "other", "workers": str(row["workers"]) if row["workers"] is not None else None,
            "outcome": "expected_red" if row["expected_red"] else row["outcome"],
            "interval": None if is_project_runner else _native_interval(row, since, until),
            "tests": None, "reasons": (reason,) if reason else (),
            "queued_s": None, "wait_source": None, "duration_s": None, "started": None, "run_ids": (row["id"],),
        })
    notices = _lock_notices(lock_evidence)
    notices["stopped"] = sorted(stopped, key=lambda item: item["id"])
    return attempts, notices


def _queue(attempts: list[dict]) -> list[dict]:
    """Per runner mode: minutes in the machine-lock queue out of the minutes from launch to the end, over attempts
    whose wait is known (the receipt's lock.waited_s, else launch to runner start of the one wrapped call)."""
    out = []
    for mode in ("full", "changed", "tests"):
        items = [item for item in attempts if item["mode"] == mode]
        timed = [item for item in items if item["queued_s"] is not None]
        out.append({
            "mode": mode, "runs": len(items), "timed": len(timed),
            "from_receipt": sum(item["wait_source"] == "receipt" for item in timed),
            "queued_s": round(math.fsum(item["queued_s"] for item in timed), 3) if timed else None,
            "span_s": round(math.fsum(item["queued_s"] + item["duration_s"] for item in timed), 3) if timed else None,
        })
    return out


def build(con, folder: str, since: float, until: float) -> dict:
    root = results.repository_root(folder)
    common, roots = results.repository_worktrees(root)
    native, projection = repository_report._native(
        con, common, roots, since, math.nextafter(until, -math.inf), 1, True,
        correlation_cutoff=since - project_receipts.CLOCK_RESOLUTION_S,
    )
    external = project_receipts.collect(root, since, projection, inventory=(common, roots), until=until, overlap=True)
    attempts, lock_wait = _attempts(projection, external, roots, since, until)
    lock_wait["queue"] = _queue(attempts)
    known = [item["queued_s"] for item in lock_wait["queue"] if item["queued_s"] is not None]
    lock_wait["wait_s"] = round(math.fsum(known), 3) if known else None
    modes, workers = defaultdict(list), defaultdict(list)
    for attempt in attempts:
        modes[attempt["mode"]].append(attempt)
        workers[(attempt["mode"], attempt["workers"] or "unknown")].append(attempt)
    return {
        "scope": "repository_period", "repository": common, "project": root,
        "from": _iso(since), "to": _iso(until),
        "totals": _stats(attempts), "outcomes": dict(Counter(item["outcome"] for item in attempts)),
        "outcome_reasons": dict(Counter(reason for item in attempts for reason in item["reasons"])),
        "modes": [{"mode": mode, **_stats(modes[mode])} for mode in ("full", "changed", "tests", "other")],
        "workers": [{"mode": mode, "workers": worker, **_stats(items)}
                    for (mode, worker), items in sorted(workers.items(), key=lambda item: (-len(item[1]), item[0]))],
        "project_lock_wait": lock_wait,
        "aieff_receipt_waits": sum(group["count"] for group in native["totals"]["wait_time"]),
        "native_state_available": native["coverage"]["state_available"],
        "project_receipts": {
            **external["counts"], "diagnostics": external["diagnostics"],
            "escalated_changed": sum(record["mode"] == "full" and record["selection"]["requested_mode"] == "changed"
                                     for record in external["records"]),
        },
    }


def _render_stats(stats: dict) -> str:
    wall_s = stats["wall_s"]
    wall = "unavailable" if wall_s is None else f"{wall_s / 60:.2f} min"
    text = f"{stats['runs']} runs, wall {wall} ({stats['runs_with_intervals']}/{stats['runs']} with intervals)"
    if stats["tests"] is not None:
        text += f", {stats['tests']} tests reported"
    return text


_RUNNER_LABELS = {"full": "full", "changed": "--changed", "tests": "--tests", "unknown": "mode unknown"}


def _render_queue(queue: list[dict]) -> str:
    parts = []
    for item in queue:
        if not item["timed"]:
            continue
        source = f"{item['from_receipt']} from lock.waited_s" if item["from_receipt"] else "launch to runner start"
        if 0 < item["from_receipt"] < item["timed"]:
            source += ", others launch to runner start"
        parts.append(f"{_RUNNER_LABELS[item['mode']]} {item['queued_s'] / 60:.1f} min of {item['span_s'] / 60:.1f} min "
                     f"({item['timed']}/{item['runs']} runs timed; {source})")
    if not parts:
        return "Minutes in the project machine-lock queue: unavailable (no receipt records lock.waited_s or links to one launch)."
    return "Minutes in the project machine-lock queue: " + "; ".join(parts) + "."


def _render_stopped(stopped: list[dict]) -> str:
    if not stopped:
        return "Stopped project runs (launched under aieff run, ended without a project receipt): none."
    groups = defaultdict(list)
    for item in stopped:
        groups[item["mode"]].append(item)
    parts = []
    for mode in ("full", "changed", "tests", "unknown"):
        items = groups.get(mode)
        if not items:
            continue
        queued = sum(item["state_at_stop"] == "queued" for item in items)
        ids = ", ".join(f"#{item['id']}" for item in items[:8]) + (", more in --json" if len(items) > 8 else "")
        parts.append(f"{_RUNNER_LABELS[mode]} {len(items)} ({queued} still in the lock queue; {ids})")
    return "Stopped project runs (launched under aieff run, ended without a project receipt): " + "; ".join(parts) + "."


def render(summary: dict) -> str:
    outcomes = summary["outcomes"]
    receipts = summary["project_receipts"]
    labels = {"full": "full", "changed": "--changed", "tests": "--tests", "other": "other / mode unavailable"}
    worker_labels = {"off": "off (serial)", "auto": "auto (count unavailable)"}
    lines = [
        "AIEFFICIENCY repository period summary",
        f"Repository: {summary['repository']}",
        f"Window: {summary['from']} to {summary['to']} (end excluded)",
        f"Observed: {_render_stats(summary['totals'])}",
        "Outcomes: " + ", ".join(f"{key} {outcomes.get(key, 0)}" for key in ("pass", "fail", "expected_red"))
        + "".join(f", {key} {outcomes[key]}" for key in sorted(outcomes.keys() - {"pass", "fail", "expected_red"})),
    ]
    for item in summary["modes"]:
        escalation = receipts["escalated_changed"] if item["mode"] == "full" else 0
        suffix = f", {escalation} escalated from --changed" if escalation else ""
        lines.append(f"  {labels[item['mode']]}: {_render_stats(item)}{suffix}")
    for item in summary["workers"][:8]:
        workers = worker_labels.get(item["workers"], item["workers"])
        lines.append(f"    {labels[item['mode']]}, workers {workers}: {_render_stats(item)}")
    if len(summary["workers"]) > 8:
        lines.append(f"  {len(summary['workers']) - 8} more worker groups in --json.")
    if reasons := summary["outcome_reasons"]:
        lines.append("Outcome details: " + ", ".join(f"{key} ({value})" for key, value in sorted(reasons.items())))
    waits = summary["project_lock_wait"]
    holders = ", ".join(map(str, waits["observed_holder_pids"][:8])) or "unavailable"
    if len(waits["observed_holder_pids"]) > 8:
        holders += ", more in --json"
    lines.append(_render_queue(waits["queue"]))
    lines.append(_render_stopped(waits["stopped"]))
    lines.extend((
        f"  Notices on included calls: {waits['runs_with_held_notice']} held, {waits['runs_with_queue_notice']} queued. Holder PIDs: {holders}.",
        f"AIEFFICIENCY receipt wait events: {summary['aieff_receipt_waits']}.",
    ))
    if not summary["native_state_available"]:
        lines.append("Native AIEFFICIENCY history is unavailable.")
    if receipts["uncertain"]:
        lines.append(f"Uncertain project receipt links: {receipts['uncertain']}.")
    lines.extend(receipts["diagnostics"])
    lines.append("Wall time merges recorded start/end intervals clipped to the window. Recorded durations check interval consistency.")
    lines.append("Wall times for different groups can overlap.")
    return "\n".join(lines)

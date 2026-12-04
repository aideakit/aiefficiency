"""Read-only analytics for the checkouts sharing one Git common directory."""

from __future__ import annotations

import json
import math
import os
import time
from collections import defaultdict
from itertools import chain

from . import results
from .attribution import UNKNOWN
from .paths import cwd_key, project_id
from .redact import redact


def _recorded_path(path: str | None) -> str | None:
    return cwd_key(path) if path and "\0" not in path and os.path.isabs(path) else None


def _missing(path: str) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _run_membership(row, path: str | None, common: str, live: set[str], conflicts: set[str],
                    missing: dict[str, bool]) -> str | None:
    if path is None or project_id(path) != row["project"]:
        return None
    # Older metadata could store the worktree root itself as a fallback for an unresolved Git directory.
    recorded = _recorded_path(row["repository"])
    if recorded == common:
        if path not in live:
            if path not in missing:
                missing[path] = _missing(path)
            if not missing[path]:
                return None
        return "recorded_repository"
    if path in live and path not in conflicts and (not row["repository"] or recorded == path):
        return "current_registered_path"
    return None


def _candidate_runs(con, common: str, projects: set[str], until: float, include_project_receipts: bool):
    from .checkrun import EXPECTED_RED_JOIN

    # Match the indexed repository metadata and the live project IDs. Verify exact paths after selection.
    # pid fields and the log: period_summary tells a stopped runner from a live one without writing (1.6.6).
    extra = (", r.cwd, r.out_tail, m.receipt, m.workers, r.pid, r.pid_created, r.runner_created_ticks, r.out_file"
             if include_project_receipts else "")
    return con.execute(
        "WITH candidates AS (SELECT id FROM runs WHERE project IN (SELECT value FROM json_each(?)) "
        "UNION SELECT run_id FROM run_meta WHERE repo=?) "
        "SELECT r.id,r.root,r.project,r.cmd_key,r.outcome,r.verdict,r.note,r.duration_ms,r.duration_source,r.source,"
        "r.t_start,r.t_end,r.child_created_ticks,r.client,r.session,r.agent,r.agent_role,r.task_id,r.turn_id,r.tool_use_id,"
        "(marked.run_id IS NOT NULL AND r.outcome='fail') AS expected_red,"
        f"m.repo AS repository{extra} FROM candidates c JOIN runs r ON r.id=c.id "
        "LEFT JOIN run_meta m ON m.run_id=r.id "
        + EXPECTED_RED_JOIN + " WHERE r.kind='git' AND r.t_start<=? ORDER BY r.t_start DESC,r.id DESC",
        (json.dumps(sorted(projects)), common, until),
    )


def _receipt_ids(row) -> set[int]:
    try:
        refs = json.loads(row["receipt_ids"] or "null")
    except (ValueError, RecursionError):
        refs = None
    ids = {value for value in refs if type(value) is int and value > 0} if isinstance(refs, list) else set()
    if row["run_id"] is not None:
        ids.add(row["run_id"])
    return ids


def _identity_fields(row) -> dict:
    return {key: row[key] or UNKNOWN for key in ("client", "session", "agent", "agent_role", "task_id", "turn_id", "tool_use_id")}


def _wait_fields(row, linked: list[int]) -> dict:
    action = row["action"] or UNKNOWN
    return {
        "action": action,
        "reason": "equivalent_running_check" if action in ("join_done", "join_timeout", "join_interrupted") else UNKNOWN,
        "elapsed_ms": row["elapsed_ms"],
        "duration_source": row["duration_source"] or UNKNOWN,
        "receipt_ids": linked,
        "recorded_at": row["t"],
        **_identity_fields(row),
    }


def _run_fields(row, basis: str) -> dict:
    from .checkrun import outcome_reason

    return {
        "id": row["id"], "command": redact(row["cmd_key"] or "")[:120], "outcome": row["outcome"] or UNKNOWN,
        "expected_red": bool(row["expected_red"]), "outcome_reason": outcome_reason(row),
        "source": row["source"] or UNKNOWN, "duration_ms": row["duration_ms"],
        "duration_source": row["duration_source"] or UNKNOWN, "t_start": row["t_start"], "t_end": row["t_end"],
        "membership_basis": basis, **_identity_fields(row),
    }


def _timings(rows, keys: tuple[str, ...], time_key: str) -> list[dict]:
    groups = {}
    for row in rows:
        values = tuple("expected_red" if key == "outcome" and row["expected_red"] else row[key] or UNKNOWN for key in keys)
        group = groups.setdefault(values, {**dict(zip(keys, values)), "count": 0, "timed": 0, "ms": None})
        group["count"] += 1
        if row[time_key] is not None:
            group["timed"] += 1
            group["ms"] = (group["ms"] or 0) + row[time_key]
    for group in groups.values():
        if group["ms"] is not None:
            group["ms"] = round(group["ms"], 2)
    return [groups[key] for key in sorted(groups)]


def _metrics(runs, waits) -> dict:
    return {
        "receipt_time": _timings(runs, ("outcome", "duration_source"), "duration_ms"),
        "wait_time": _timings(waits, ("reason", "action", "duration_source"), "elapsed_ms"),
    }


def _native(con, common: str, roots: tuple[str, ...], since: float, until: float, top: int, include_project_receipts: bool,
            *, correlation_cutoff: float | None = None):
    live = set(roots)
    projects = {project_id(path) for path in roots}
    runs_by_path = defaultdict(list)
    waits_by_path = defaultdict(list)
    memberships = {}
    missing = {}
    verified = {}
    projection = []
    coverage = dict.fromkeys(("recorded_repository", "current_registered_path", "unverifiable_candidate_runs",
                              "unverifiable_waits"), 0)
    coverage.update(state_available=con is not None, live_worktrees=len(live))
    if con is not None:
        candidates = [(row, _recorded_path(row["root"]))
                      for row in _candidate_runs(con, common, projects, until, include_project_receipts)]
        conflicts = {path for row, path in candidates if path in live and row["repository"]
                     and _recorded_path(row["repository"]) not in (path, common)}
        for row, path in candidates:
            basis = _run_membership(row, path, common, live, conflicts, missing)
            in_window = row["t_start"] >= since
            if basis is None:
                coverage["unverifiable_candidate_runs"] += int(in_window)
                continue
            verified[row["id"]] = (path, row["t_start"])
            projects.add(row["project"])
            if in_window:
                coverage[basis] += 1
                memberships[row["id"]] = basis
                runs_by_path[path].append(row)
            ends_in_correlation_window = (
                correlation_cutoff is not None and row["t_end"] is not None and row["t_end"] >= correlation_cutoff
            )
            if include_project_receipts and (in_window or ends_in_correlation_window):
                projection.append(dict(row))
        for row in con.execute(
            "SELECT action,elapsed_ms,duration_source,run_id,receipt_ids,t,worktree,project,"
            "client,session,agent,agent_role,task_id,turn_id,tool_use_id "
            "FROM measurements WHERE event='receipt_wait' AND t>=? AND t<=? "
            "AND project IN (SELECT value FROM json_each(?)) ORDER BY t DESC,rowid DESC",
            (since, until, json.dumps(sorted(projects))),
        ):
            path = _recorded_path(row["worktree"])
            linked = sorted(run_id for run_id in _receipt_ids(row) if run_id in verified and verified[run_id][1] <= row["t"])
            fallback = path in live and path not in conflicts
            anchored = any(verified[run_id][0] == path for run_id in linked)
            if path is None or project_id(path) != row["project"] or not (fallback or anchored):
                coverage["unverifiable_waits"] += 1
                continue
            waits_by_path[path].append(_wait_fields(row, linked))
    worktrees = []
    for path in sorted(runs_by_path.keys() | waits_by_path.keys()):
        runs, waits = runs_by_path[path], waits_by_path[path]
        worktrees.append({
            "worktree": path, "project_id": project_id(path), "status": "live" if path in live else "historical",
            **_metrics(runs, waits),
            "receipts": [_run_fields(row, memberships[row["id"]]) for row in runs[:top]],
            "receipt_waits": waits[:top],
        })
    totals = _metrics(chain.from_iterable(runs_by_path.values()), chain.from_iterable(waits_by_path.values()))
    return {"coverage": coverage, "totals": totals, "worktrees": worktrees}, projection


def _verified_attempt(row: dict) -> bool:
    return (
        row["t_end"] is not None and row["t_end"] >= row["t_start"]
        and row["duration_ms"] is not None and row["duration_ms"] >= 0
        and row["outcome"] in ("pass", "fail", "unknown", "interrupted")
        and row["duration_source"] in ("runner", "client_duration", "hook_interval")
    )


def _combined_attempts(rows: list[dict], external: dict) -> dict:
    records = external["records"]
    wrapped = {rid: row["worktree"] for row in records if row["correlation"] == "wrapped" for rid in row["native_run_ids"]}
    uncertain = [row for row in records if row["correlation"] == "uncertain"]
    possible = {rid for row in records for rid in row["possible_native_run_ids"]} - wrapped.keys()
    reused = set(external["reused_native_ids"])
    excluded = reused | possible
    native = [row for row in rows if row["id"] not in excluded and
              (_verified_attempt(row) or row["id"] in wrapped)]
    additions = [row for row in records if row["correlation"] != "wrapped"]
    worktrees = defaultdict(lambda: {"native_attempts": 0, "project_receipt_additions": 0})
    for row in native:
        path = wrapped[row["id"]] if row["id"] in wrapped else cwd_key(row["root"])
        worktrees[path]["native_attempts"] += 1
    for row in additions:
        worktrees[row["worktree"]]["project_receipt_additions"] += 1
    return {
        "observed_attempts": len(native) + len(additions), "native_attempts": len(native),
        "project_receipt_additions": len(additions), "uncertain_project_receipts": len(uncertain),
        "wrapped_native_run_ids": sorted(wrapped), "reused_native_run_ids": sorted(reused),
        "uncertain_native_run_ids": sorted(possible),
        "worktrees": [{"worktree": path, **counts, "observed_attempts": sum(counts.values())}
                      for path, counts in sorted(worktrees.items())],
    }


def build(con, folder: str, days: float, top: int, *, include_project_receipts: bool = False) -> dict:
    if not math.isfinite(days) or days <= 0 or not 1 <= top <= 100:
        raise ValueError("repository report needs --days > 0 and --top between 1 and 100")
    if con is None and not include_project_receipts:
        raise ValueError("repository report needs an AIEFFICIENCY state database")
    root = results.repository_root(folder)
    common, roots = results.repository_worktrees(root)
    until = time.time()
    since = until - days * 86400
    native, projection = _native(con, common, roots, since, until, top, include_project_receipts)
    report = {
        "scope": "repository", "project": root, "repository": common, "days": days, "top": top,
        "native": native,
        "limits": [
            "Run outcomes are historical observations. Check current applicability with aieff result.",
            ("Current path matches infer repository membership for rows without stored repository identity. "
             "Conflicting retained repository identities disable path inference."),
            "Missing or moved paths need retained Git repository metadata. Unrecognized history can be absent from coverage counts.",
            "Waits are recorded where they were requested. Linked IDs include only retained runs verified in this repository.",
            "Timing sums can overlap across worktrees and are not wall time. Details show the most recent rows per worktree.",
        ],
    }
    if include_project_receipts:
        from . import project_receipts

        external = project_receipts.collect(root, since, projection, inventory=(common, roots), until=until)
        report["project_receipts"] = external
        report["combined_attempts"] = _combined_attempts(projection, external)
        report["limits"].append(
            "Combined attempts count each project receipt once. Native executions contribute when supported by timing "
            "or an exact project-receipt link. Native records that may duplicate a project receipt, and recorded reuse, "
            "are omitted from the combined count."
        )
    return report


def _ms(value) -> str:
    return f"{value:g} ms" if value is not None else UNKNOWN


def _render_metrics(metrics: dict) -> list[str]:
    lines = []
    for row in metrics["receipt_time"]:
        lines.append(f"  Runs {row['outcome']} ({row['duration_source']}): {row['count']}, "
                     f"{row['timed']} timed, {_ms(row['ms'])}")
    for row in metrics["wait_time"]:
        lines.append(f"  Waits {row['action']} ({row['reason']}, {row['duration_source']}): {row['count']}, "
                     f"{row['timed']} timed, {_ms(row['ms'])}")
    return lines


def _render_combined(rep: dict) -> list[str]:
    combined = rep["combined_attempts"]
    external = rep["project_receipts"]
    totals = external["totals"]
    lines = [
        "",
        (f"Observed attempts: {combined['observed_attempts']} "
         f"({combined['native_attempts']} native, {combined['project_receipt_additions']} added by project receipts)."),
        f"Project receipts with uncertain links: {combined['uncertain_project_receipts']}.",
        (f"Project receipt totals: {totals['runs']} runs, {totals['duration_s']:g} s recorded run duration, "
         f"{totals['pytest_tests']} tests over {totals['pytest_runs_with_counts']} runs with test counts, "
         f"{totals['known_waits']} timed waits."),
    ]
    for row in combined["worktrees"]:
        lines.append(f"  {row['worktree']}: {row['native_attempts']} native, {row['project_receipt_additions']} added")
    for row in external["groups"]:
        partial = " partial" if row["partial"] else ""
        lines.append(f"  {row['mode']}, workers {row['workers'] or UNKNOWN}, {row['verdict']}{partial}: "
                     f"{row['runs']} runs, {row['duration_s']:g} s")
    for row in external["records"][:rep["top"]]:
        linked = ", ".join(f"#{rid}" for rid in row["native_run_ids"])
        suffix = f" ({linked})" if linked else ""
        reasons = ", ".join(row["outcome_reasons"])
        outcome = f"{row['verdict']} ({reasons})" if reasons else row["verdict"]
        lines.append(f"  Project receipt {row['file']}: {outcome}, {row['duration_s']:g} s, "
                     f"{row['correlation']}{suffix}")
    lines.extend(f"  {item}" for item in external["diagnostics"])
    return lines


def render(rep: dict) -> str:
    native = rep["native"]
    coverage = native["coverage"]
    lines = [
        f"AIEFFICIENCY repository report — last {rep['days']} day(s)",
        f"Git common directory: {rep['repository']}",
        f"Selected worktree: {rep['project']}",
        (f"Native coverage: {coverage['live_worktrees']} live worktrees, "
         f"{coverage['recorded_repository']} runs matched by stored repository, "
         f"{coverage['current_registered_path']} by live path, "
         f"{coverage['unverifiable_candidate_runs']} unverified candidate runs, "
         f"{coverage['unverifiable_waits']} unverified candidate waits."),
    ]
    if not coverage["state_available"]:
        lines.append("Native AIEFFICIENCY history is unavailable.")
    lines.extend(_render_metrics(native["totals"]) or ["  No native runs or waits observed."])
    for worktree in native["worktrees"]:
        lines += ["", f"Worktree {worktree['worktree']} ({worktree['status']})", *_render_metrics(worktree)]
        for row in worktree["receipts"]:
            outcome = "expected_red" if row["expected_red"] else row["outcome"]
            reason = f" ({row['outcome_reason']})" if row["outcome_reason"] else ""
            lines.append(f"  #{row['id']} {outcome}{reason} {_ms(row['duration_ms'])}: {row['command']}")
        for row in worktree["receipt_waits"]:
            ids = ", ".join(f"#{run_id}" for run_id in row["receipt_ids"]) or UNKNOWN
            lines.append(f"  Wait {row['action']}: {_ms(row['elapsed_ms'])}, checks {ids}")
    if "combined_attempts" in rep:
        lines.extend(_render_combined(rep))
    return "\n".join([*lines, "", *rep["limits"]])

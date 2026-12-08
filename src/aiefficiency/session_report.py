"""Read-only session analysis of retained AIEFFICIENCY measurements, receipts and signals."""

from __future__ import annotations

import json
import math
import time

from . import signals
from .attribution import UNKNOWN, scoped
from .fingerprint import resolve_root
from .paths import cwd_key, project_id
from .redact import redact
from .screen import NOT_SAMPLED_SQL


def _worktrees(root: str, kind: str) -> tuple[str, ...]:
    """Live worktrees sharing this worktree's Git common directory; only this root outside Git or when unverifiable."""
    if kind != "git":
        return (root,)
    from .results import repository_worktrees

    try:
        _, roots = repository_worktrees(root)
    except (ValueError, OSError):
        return (root,)
    return roots or (root,)


def build(con, folder: str, client: str, session: str, days: float, top: int) -> dict:
    if not math.isfinite(days) or days <= 0 or not 1 <= top <= 100:
        raise ValueError("session report needs --days > 0 and --top between 1 and 100")
    root, kind = resolve_root(folder)
    project, worktree = scoped(root, kind)
    if not project:
        raise ValueError("project scope is unknown; give a folder in a Git worktree or with a project marker")
    since = time.time() - days * 86400
    # One session can work in several worktrees of one repository: each worktree root is its own project ID.
    roots = _worktrees(root, kind)
    project_ids = sorted({project, *(project_id(path) for path in roots)})
    projects = json.dumps(project_ids)
    match = "project IN (SELECT value FROM json_each(?)) AND client=? AND session=?"
    params = (projects, client, session, since)
    events = match + " AND t>=?"
    direct_events = events + f" AND {NOT_SAMPLED_SQL}"
    runs = match + " AND t_start>=?"
    sample = con.execute(
        f"SELECT COUNT(*) AS observations,MIN(t) AS first_observation,MAX(t) AS last_observation, "
        "COUNT(CASE WHEN event IN ('pre','post','postfail') AND tool_use_id IS NULL THEN 1 END) AS missing_tool_call, "
        "COUNT(CASE WHEN agent_role IS NULL THEN 1 END) AS missing_agent_role, "
        "COUNT(CASE WHEN task_id IS NULL AND turn_id IS NULL THEN 1 END) AS missing_task_and_turn, "
        "COUNT(CASE WHEN surface IS NULL THEN 1 END) AS missing_client_surface, "
        f"COUNT(CASE WHEN worktree IS NULL THEN 1 END) AS missing_worktree FROM measurements WHERE {direct_events}", params,
    ).fetchone()
    completed_events = [dict(row) for row in con.execute(
        "SELECT event,COALESCE(tool,'unknown') AS tool,COALESCE(duration_source,'unknown') AS source,"
        f"COUNT(*) AS count,COUNT(elapsed_ms) AS timed,ROUND(SUM(elapsed_ms),2) AS ms FROM measurements WHERE {direct_events} "
        "AND event IN ('post','postfail','receipt_wait') GROUP BY event,tool,duration_source ORDER BY ms DESC,event,tool,source",
        params,
    )]
    receipt_stats = [dict(row) for row in con.execute(
        f"SELECT outcome,COALESCE(duration_source,'unknown') AS source,COUNT(*) AS count,COUNT(duration_ms) AS timed,"
        f"SUM(duration_ms) AS ms FROM runs WHERE {runs} GROUP BY outcome,duration_source ORDER BY ms DESC,outcome,source", params,
    )]
    receipts = [{
        **dict(row), "command": redact(row["command"] or "")[:120],
        **{field: row[field] or UNKNOWN for field in ("agent", "role", "task_id", "turn_id", "tool_use_id", "surface")},
        "worktree": cwd_key(row["worktree"]) if row["kind"] == "git" and row["worktree"] else UNKNOWN,
    } for row in con.execute(
        f"SELECT id,root AS worktree,kind,cmd_key AS command,outcome,duration_ms,COALESCE(duration_source,'unknown') AS duration_source,"
        f"pid AS runner_pid,runner_created_ticks,child_pid,child_created_ticks,surface,agent,agent_role AS role,"
        f"task_id,turn_id,tool_use_id,t_start,t_end FROM runs WHERE {runs} ORDER BY t_start DESC,id DESC LIMIT ?",
        (*params, top),
    )]
    for row in receipts:
        del row["kind"]
        for field in ("runner_pid", "runner_created_ticks", "child_pid", "child_created_ticks"):
            if row[field] is None:
                row[field] = UNKNOWN
            elif field.endswith("_ticks"):
                row[field] = str(row[field])
    repeats = [dict(row) for row in con.execute(
        "SELECT CASE WHEN event='postfail' THEN 'post' ELSE event END AS event, "
        "COALESCE(tool,'unknown') AS tool,activity_key,COALESCE(agent_role,'unknown') AS role,"
        f"COALESCE(agent,'unknown') AS agent,COUNT(*) AS count,ROUND(SUM(elapsed_ms),2) AS ms FROM measurements WHERE {direct_events} "
        "AND activity_key IS NOT NULL AND (event='run_decision' OR (event IN ('post','postfail') AND tool_use_id IS NOT NULL)) "
        "GROUP BY CASE WHEN event='postfail' THEN 'post' ELSE event END, tool, activity_key,agent_role,agent "
        "HAVING COUNT(*)>1 ORDER BY count DESC,tool,activity_key LIMIT ?", (*params, top),
    )]
    notices = [dict(row) for row in con.execute(
        f"SELECT type,status,COUNT(*) AS count FROM signals WHERE {events} "
        "AND status IN ('shown','suppressed','overridden') GROUP BY type,status ORDER BY count DESC,type,status", params,
    )]
    decisions = dict(con.execute(
        f"SELECT action,COUNT(*) FROM measurements WHERE {events} AND event='run_decision' GROUP BY action", params,
    ))
    from .repository_report import _receipt_ids

    waits = []
    for row in con.execute(
        f"SELECT action,elapsed_ms,run_id,receipt_ids,t FROM measurements WHERE {events} AND event='receipt_wait' "
        "ORDER BY t DESC,rowid DESC LIMIT ?", (*params, top),
    ):
        linked = [dict(r) for r in con.execute(
            "SELECT id,CASE WHEN session IS NULL OR session='' THEN 'unknown' WHEN client=? AND session=? "
            "THEN 'same_session' ELSE 'external' END AS provenance FROM runs "
            "WHERE project IN (SELECT value FROM json_each(?)) AND id IN (SELECT value FROM json_each(?)) ORDER BY id",
            (client, session, projects, json.dumps(sorted(_receipt_ids(row)))),
        )]
        ms = row["elapsed_ms"]
        waits.append({"action": row["action"], "ms": round(ms, 2) if ms is not None else None, "receipts_in_project": linked,
                      "recorded_at": row["t"]})
    held = con.execute(
        f"SELECT SUM(saved_ms) FROM signals WHERE {events} AND type='rerun_hold' AND status='shown' AND saved_ms>0", params,
    ).fetchone()[0]
    reused = dict(con.execute(
        "SELECT CASE WHEN r.session IS NULL OR r.session='' THEN 'unknown' "
        "WHEN r.client=m.client AND r.session=m.session THEN 'same_session' ELSE 'external' END AS provenance,"
        "SUM(r.duration_ms) FROM measurements m JOIN runs r ON r.id=m.run_id AND r.project=m.project "
        "WHERE m.project IN (SELECT value FROM json_each(?)) AND m.client=? AND m.session=? AND m.t>=? "
        "AND m.event='run_decision' AND m.action='reuse' "
        "GROUP BY provenance", params,
    ))
    overhead = con.execute(
        f"SELECT COUNT(ms) AS samples,ROUND(SUM(ms),2) AS ms FROM measurements WHERE {direct_events} AND ms IS NOT NULL", params,
    ).fetchone()
    suppressed = next((row["count"] for row in notices
                       if row["type"] == "common_cause_notice" and row["status"] == "suppressed"), 0)
    return {
        "project": root, "project_id": project, "worktree": worktree or UNKNOWN, "client": client, "session": session,
        "worktrees": [cwd_key(path) for path in roots] if kind == "git" else [],
        "days": days, "top": top, "coverage": dict(sample),
        "observed": {"receipt_time": receipt_stats, "tool_and_wait_time": completed_events, "hook_overhead": dict(overhead),
                     "run_decisions": decisions, "receipts": receipts, "receipt_waits": waits, "notices": notices,
                     "quality": {"receipt_outcomes": dict(con.execute(
                         f"SELECT outcome,COUNT(*) FROM runs WHERE {runs} GROUP BY outcome", params)),
                         "impact_on_quality": UNKNOWN},
                     "tokens": dict.fromkeys(("input", "cache_write", "cache_read", "output"), UNKNOWN)},
        "opportunities": {"repeated_activity": repeats,
                          "loop_observations": signals.loop_opportunities(con, project_ids, client, session, since, top)},
        "potential_savings": {"earlier_held_check_ms": held, "earlier_reused_check_ms": reused},
        "proven_savings": {"automatic_notices_suppressed": suppressed, "net_time_ms": UNKNOWN, "tokens": UNKNOWN},
        "limits": [
            ("Sources: AIEFFICIENCY measurements, receipt rows and signal rows in this project and time window. "
             "In Git, the project covers every live worktree of the repository."),
            "Unknown identity stays unassigned. The report covers registered hooks and CLI receipts, not the full client log.",
            "Receipt, tool and wait durations may overlap across sources and agents. Their sums are not session wall time.",
            "Hook intervals include dispatch delay. In-process hook overhead excludes interpreter startup and telemetry insertion.",
            "No model usage or independent control is joined. Earlier check durations only estimate potential savings.",
            "Repeated activity is an observation. It can include intentional independent checks or distinct input states.",
            ("Loop observations use up to 1,000 retained events. Unregistered activity can be missing. "
             "Empty wait responses leave worker progress unknown."),
        ],
    }


def render(rep: dict) -> str:
    def section(r):
        observed, coverage = r["observed"], r["coverage"]
        lines = [f"AIEFFICIENCY session {r['session']} ({r['client']}) in {r['project']}",
                 (f"Observations: {coverage['observations']}. Missing agent role: {coverage['missing_agent_role']}. "
                  f"Missing task and turn: {coverage['missing_task_and_turn']}.")]
        for item in observed["receipt_time"]:
            lines.append(f"  Receipts {item['outcome']} ({item['source']}): {item['count']}, "
                         f"{item['timed']} timed, {item['ms'] if item['ms'] is not None else UNKNOWN} ms")
        for item in observed["tool_and_wait_time"][:r["top"]]:
            lines.append(f"  {item['event']} {item['tool']} ({item['source']}): {item['count']}, "
                         f"{item['timed']} timed, {item['ms'] if item['ms'] is not None else UNKNOWN} ms")
        several = len(r.get("worktrees", ())) > 1
        for row in observed["receipts"]:
            where = f" [{row['worktree']}]" if several else ""
            lines.append(f"  #{row['id']} {row['outcome']}{where}: {row['command']}")
        for row in observed["receipt_waits"]:
            ids = ", ".join(f"#{item['id']} ({item['provenance']})" for item in row["receipts_in_project"]) or UNKNOWN
            lines.append(f"  Wait {row['action']}: {row['ms'] if row['ms'] is not None else UNKNOWN} ms, {ids}")
        lines.extend(f"  {row['type']} {row['status']}: {row['count']}" for row in observed["notices"][:r["top"]])
        for row in r["opportunities"]["repeated_activity"]:
            lines.append(f"  Repeated {row['tool']} ({row['activity_key'][:12]}): {row['count']} times")
        for row in r["opportunities"]["loop_observations"]:
            lines.append(f"  {row['summary']}")
        overhead = observed["hook_overhead"]
        lines.append(f"Hook overhead: {overhead['ms'] if overhead['ms'] is not None else UNKNOWN} ms over {overhead['samples']} samples.")
        if observed["run_decisions"]:
            lines.append("Run decisions: " + ", ".join(f"{k} {v}" for k, v in sorted(observed["run_decisions"].items())))
        potential = r["potential_savings"]
        held = potential["earlier_held_check_ms"]
        reused = potential["earlier_reused_check_ms"]
        reuse_text = ", ".join(f"{owner} {ms if ms is not None else UNKNOWN} ms" for owner, ms in sorted(reused.items()))
        lines.append(f"Earlier durations (potential): held {held if held is not None else UNKNOWN} ms, "
                     f"reused {reuse_text or UNKNOWN}.")
        lines.append(f"Proven: {r['proven_savings']['automatic_notices_suppressed']} automatic notices suppressed. "
                     "Net time and token savings unknown.")
        return lines

    lines = section(rep)
    if "comparison" in rep:
        lines.extend(["", *section(rep["comparison"])])
    return "\n".join([*lines, "", *rep["limits"]])

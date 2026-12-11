"""Evidence carried by hook payloads, CLI receipts and Windows process identities."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time

from ._record import frozen_record
from .paths import cwd_key, project_id

UNKNOWN = "unknown"
_CODEX_ORIGINS = {"codex_exec": "codex-cli", "codex_cli_rs": "codex-cli", "Codex Desktop": "codex-desktop"}


@frozen_record
class Actor:
    client: str
    session: str | None
    agent: str | None = None
    role: str | None = None
    surface: str | None = None
    task: str | None = None
    turn: str | None = None
    call: str | None = None


def client_surface(client: str, session: str | None) -> str | None:
    if client == "claude":
        return "claude-code"
    if client == "codex" and session:
        # Origin is a client declaration. Ignore ambient origin if it belongs to a different thread.
        ambient = {os.environ.get(k) for k in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_CONVERSATION_ID")}
        if ambient - {None, ""} == {session}:
            return _CODEX_ORIGINS.get(os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE"))
    return None


def hook_actor(ev) -> Actor:
    return Actor(ev.client, ev.session or None, ev.agent or None, ev.agent_role,
                 client_surface(ev.client, ev.session), ev.task_id, ev.turn_id, ev.tool_use_id or None)


def digest(*fields) -> str:
    """Use a stable opaque key, without retaining the command or payload."""
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def call_key(actor: Actor, folder: str | None, phase: str, invocation=None) -> str:
    return digest(actor.client, actor.session, actor.agent, actor.role, actor.surface, actor.task,
                  actor.turn, actor.call, cwd_key(folder) if folder else None, phase, invocation)


def scoped(root: str, kind: str) -> tuple[str | None, str | None]:
    from .roots import ROOT_MARKERS

    if kind == "git":
        return project_id(root), cwd_key(root)
    if kind == "walk" and any(os.path.exists(os.path.join(root, marker)) for marker in ROOT_MARKERS):
        return project_id(root), None
    return None, None


def scope_for(cwd: str) -> tuple[str | None, str | None]:
    from .fingerprint import resolve_root

    return scoped(*resolve_root(cwd)) if cwd and os.path.isabs(cwd) else (None, None)


def cli_actor() -> Actor:
    from .checkrun import identity
    from .events import identifier

    who = identity()
    session = identifier(who["session"])
    if who["client"] == "codex":
        declared = {os.environ[k] for k in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_CONVERSATION_ID")
                    if os.environ.get(k)}
        if len(declared) > 1:
            session = None
    return Actor(who["client"], session, surface=client_surface(who["client"], session))


HANDOFF_S = 120  # a pre-hook call names the `aieff run` it started for this long


def caller(con, actor: Actor, project: str, folder: str, argv: tuple[str, ...] | None) -> Actor:
    """Consume an unambiguous pre-hook handoff in a single SQLite statement.

    No client passes the tool call ID to the command it runs, so without AIEFF_TOOL_USE_ID the handoff is the only
    pending call of the same session, client, project, folder and argv from the last HANDOFF_S seconds. Two such
    calls (parallel agents running the same check) leave the caller unknown. A command of Claude or Codex without its
    session variable (in one measured fortnight, 1 022 of 1 804 Codex receipts) takes the session of the only such call of
    any session of its client."""
    from .events import identifier

    call = identifier(os.environ.get("AIEFF_TOOL_USE_ID"))
    if not (argv and (actor.session or actor.client in ("claude", "codex"))):
        return actor
    now = time.time()
    try:
        if actor.session:
            con.execute("UPDATE signals SET status='expired' WHERE project=? AND client=? AND session=? "
                        "AND type='aieff_run_call' AND status='pending' AND t<?",
                        (project, actor.client, actor.session, now - HANDOFF_S))
        row = con.execute(
            "UPDATE signals SET status='used' WHERE id=(SELECT MIN(id) FROM signals WHERE type='aieff_run_call' "
            "AND status='pending' AND (? IS NULL OR session=?) AND client=? AND project=? AND (? IS NULL OR tool_use_id=?) "
            "AND cwd_key=? AND key=? AND t BETWEEN ? AND ? HAVING COUNT(*)=1) "
            "AND (surface IS NULL OR ? IS NULL OR surface=?) "
            "RETURNING session,agent,agent_role,surface,task_id,turn_id,tool_use_id",
            (actor.session, actor.session, actor.client, project, call, call, cwd_key(folder), digest(argv),
             now - HANDOFF_S, now, actor.surface, actor.surface),
        ).fetchone()
    except sqlite3.Error:
        return actor
    if row is None:
        return actor
    role = row["agent_role"] or ("subagent" if row["agent"] else None)
    return Actor(actor.client, actor.session or row["session"], row["agent"] or None, role,
                 row["surface"] or actor.surface, row["task_id"], row["turn_id"], call or row["tool_use_id"])


def process_receipt(con, pid: int, created_ticks: int | None) -> dict:
    """Read-only exact process-to-receipt lookup for consumers such as the process watchdog."""
    if type(pid) is not int or not 0 < pid < 2**32 or type(created_ticks) is not int or not 0 < created_ticks < 2**63:
        return {"status": UNKNOWN}
    rows = con.execute(
        "SELECT id,project,root,kind,client,session,agent,agent_role,surface,task_id,turn_id,tool_use_id,bg, "
        "pid=? AND runner_created_ticks=? AS runner, child_pid=? AND child_created_ticks=? AS child FROM runs "
        "WHERE (pid=? AND runner_created_ticks=?) OR (child_pid=? AND child_created_ticks=?) LIMIT 2",
        (pid, created_ticks) * 4,
    ).fetchall()
    if len(rows) != 1:
        return {"status": UNKNOWN}
    row = rows[0]
    if bool(row["runner"]) == bool(row["child"]):
        return {"status": UNKNOWN}
    return {"status": "matched", "receipt_id": row["id"], "process_role": "runner" if row["runner"] else "child",
            **{key: row[key] or UNKNOWN for key in ("project", "client", "session", "agent", "agent_role",
                                                   "surface", "task_id", "turn_id", "tool_use_id")},
            "detached": bool(row["bg"]) if row["bg"] is not None else UNKNOWN,
            "worktree": cwd_key(row["root"]) if row["kind"] == "git" else UNKNOWN}


def record_cli(con, actor: Actor, event: str, action: str, project: str | None, worktree: str | None,
               elapsed_ms: float | None = None, ids: tuple[int, ...] = (), activity_key: str | None = None) -> None:
    from . import store

    try:
        store.log_perf(con, actor.client, event, "run" if event == "run_decision" else "wait", None, action,
                       project, actor.session, ids[0] if len(ids) == 1 else None, actor=actor, worktree=worktree,
                       elapsed_ms=elapsed_ms, duration_source="monotonic" if elapsed_ms is not None else None,
                       receipt_ids=json.dumps(ids) if len(ids) != 1 and ids else None, activity_key=activity_key)
    except sqlite3.Error:
        pass  # Optional accounting must not change the result of the command.

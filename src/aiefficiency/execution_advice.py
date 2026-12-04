"""Read a bounded sample of live check receipts for an explicitly requested plan preflight."""

from __future__ import annotations

import os
import sqlite3

from . import checkrun, classify
from .paths import cwd_key, project_id

MAX_COMMANDS = 40
MAX_WORKTREES = 24
MAX_RUNNING = 20


def _linked_worktrees(root: str, inventory: str | None) -> list[str] | None:
    if not inventory or not inventory.endswith("\0\0"):
        return None
    trees = {}
    for record in inventory[:-2].split("\0\0"):
        path, *fields = record.split("\0")
        if not path.startswith("worktree ") or not os.path.isabs(path[9:]):
            return None
        if "bare" not in fields and not any(f == "prunable" or f.startswith("prunable ") for f in fields):
            trees[cwd_key(path[9:])] = path[9:]
    if trees.pop(cwd_key(root), None) is None:
        return None
    return list(trees.values())


def _identities(commands: list[str], cwd: str) -> dict[str, str]:
    identities = {}
    for command in commands:
        argv = classify.simple_argv(command)
        key = checkrun.command_identity(command, cwd, argv, "direct") if argv else None
        if key:
            identities.setdefault(key, command)
    return identities


def _active(con, cwd: str, identities: dict, gaps: set[str]):
    if not identities:
        return
    placeholders = ",".join("?" for _ in identities)
    rows = con.execute(
        "SELECT * FROM runs WHERE project=? AND cwd_key=? AND outcome='running' AND identity_key IN ("
        + placeholders + ") ORDER BY t_start DESC, id DESC LIMIT ?",
        (project_id(cwd), cwd_key(cwd), *identities, MAX_RUNNING + 1),
    ).fetchall()
    if len(rows) > MAX_RUNNING:
        gaps.add("running receipt limit reached")
    for row in rows[:MAX_RUNNING]:
        if not row["root"] or not row["cwd"] or cwd_key(row["root"]) != cwd_key(cwd) or cwd_key(row["cwd"]) != cwd_key(cwd):
            gaps.add("receipt scope could not be confirmed")
            continue
        if row["cancel_requested"] or row["receipt_version"] != checkrun.RECEIPT_VERSION:
            gaps.add("running receipt is being cancelled or has an older evidence format")
            continue
        alive = checkrun.runner_alive(row)
        if alive is None:
            gaps.add("at least one recorded runner could not be confirmed live")
        if alive is True:
            yield row


def observe(con, plan: dict, cfg, inventory: str | None) -> dict:
    """Preflight never claims that an unrecorded command or a project lock is idle."""
    equivalent = []
    overlap = []
    linked_overlap_count = 0
    gaps: set[str] = set()
    root, full = plan["root"], plan["full"]
    if con is None or not plan["changes_complete"] or not cfg.enabled or cfg.error:
        gaps.add("complete project changes, policy or receipt access unavailable")
    else:
        try:
            linked_overlap_count = _observe(con, plan, cfg, inventory, equivalent, overlap, gaps)
        except sqlite3.Error:
            gaps.add("receipt lookup unavailable")
    observed = bool(equivalent or overlap or linked_overlap_count)
    state = "observed" if observed else "none_observed"
    if gaps:
        state = "partial" if observed else "unknown"
    return {"state": state, "root": root, "full_command": full, "equivalent": equivalent,
            "full_overlap": overlap, "linked_full_overlap_count": linked_overlap_count, "gaps": sorted(gaps)}


def _observe(con, plan, cfg, inventory, equivalent, overlap, gaps) -> int:
    root, full = plan["root"], plan["full"]
    commands = [full] if full else []
    if not full or not plan["full_triggers"]:
        commands.extend(t["command"] for t in plan["targeted"])
    commands = list(dict.fromkeys(commands))
    if len(commands) > MAX_COMMANDS:
        gaps.add("planned command limit reached")
    wanted = _identities(commands[:MAX_COMMANDS], root)
    if set(wanted.values()) != set(commands[:MAX_COMMANDS]):
        gaps.add("at least one command identity is unavailable")
    may_wait = cfg.gate_rerun and not plan.get("independent")
    snapshots = {}
    for row in _active(con, root, wanted, gaps):
        command = wanted[row["identity_key"]]
        if may_wait and checkrun.running_applies(row, snapshots):
            equivalent.append({"id": row["id"], "command": command, "started": row["t_start"],
                               "wait_reason": "equivalent_running_check"})
            continue
        if may_wait:
            gaps.add("at least one live runner could not be matched to the current inputs")
        if command == full:
            overlap.append({"id": row["id"], "cwd": root, "started": row["t_start"], "wait_reason": "unknown"})
    if not full or full not in wanted.values():
        return 0
    worktrees = _linked_worktrees(root, inventory)
    if worktrees is None or len(worktrees) > MAX_WORKTREES:
        gaps.add("linked Git worktree inventory is unavailable or exceeds the preflight limit")
    return sum(1 for cwd in (worktrees or [])[:MAX_WORKTREES]
               for _ in _active(con, cwd, _identities([full], cwd), gaps))


def render(observation: dict) -> list[str]:
    lines = []
    for check in observation["equivalent"][:5]:
        run_id = check["id"]
        lines.append(f"preflight: equivalent check #{run_id} is running for `{check['command']}`. "
                     f"Use `aieff wait {run_id}` when shared evidence suffices.")
    for check in observation["full_overlap"][:5]:
        lines.append(f"preflight: configured full command is active as #{check['id']} in {check['cwd']}. "
                     "Follow the project runner's scheduling and check policy.")
    linked_count = observation["linked_full_overlap_count"]
    if linked_count:
        lines.append(f"preflight: {linked_count} active full-check receipt(s) in linked worktrees. "
                     "Follow the project runner's scheduling and check policy.")
    if observation["gaps"]:
        lines.append(f"preflight {observation['state']}: " + "; ".join(observation["gaps"]) + ".")
    if not lines:
        lines.append("preflight: no relevant active receipt observed in the checked scope.")
    if len(observation["equivalent"]) > 5 or len(observation["full_overlap"]) > 5:
        lines.append("preflight: use `plan --preflight --json` for the remaining observations.")
    return lines

"""Project state card for the start of a session (and after a compaction).

A new session usually spends its first model calls finding out where the project stands: `git status`,
`git log`, the tail of WORKLOG.md, and a check run "to see the baseline". The card answers those three
questions from data AIEFFICIENCY can read cheaply and exactly:

- git: branch, the last commits, uncommitted files;
- the last WORKLOG.md entry: who, when, its first line and its recorded next step;
- recorded checks for this project and whether each is still valid for the current files
  (same fingerprint as the one the check ran on).

The card is evidence about the local workspace. The project's own documents define how work should proceed:
it points at them. Everything is bounded (time, characters) and masked with redact().
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from .paths import cwd_key, project_id
from .redact import redact

MAX_CHARS = 1100
CONTEXT_LESSON_LIMIT = 2
WORKLOG_NAMES = ("WORKLOG.md", "worklog.md")
WORKLOG_TAIL_BYTES = 24_000
CHECK_MAX_AGE_DAYS = 14
GIT_TIMEOUT_S = 2.0
_HEADER = re.compile(r"^## +(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})\S*\s+(.*)$", re.MULTILINE)
_NEXT = re.compile(r"(?:^|[\n.;]\s*|[-*]\s*)(?:Next(?: step)?)\s*[:—-]\s*(.+)",
                   re.IGNORECASE)


def _ago(t: float, now: float) -> str:
    s = max(0, now - t)
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{int(s // 60)} min ago"
    if s < 36 * 3600:
        return f"{s / 3600:.0f} h ago"
    return f"{s / 86400:.0f} days ago"


def _cut(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _git(root: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True, text=True, check=False,
                           encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def git_line(root: str, now: float) -> str | None:
    status = _git(root, "status", "--porcelain=v1", "--branch", "--untracked-files=normal")
    if status is None:
        return None
    lines = status.splitlines()
    branch = ""
    if lines and lines[0].startswith("## "):
        branch = lines[0][3:].split("...")[0].replace("No commits yet on ", "")
        lines = lines[1:]
    changed = [ln[3:].strip().strip('"') for ln in lines if len(ln) > 3]
    log = _git(root, "log", "-3", "--format=%h%x09%ct%x09%s") or ""
    commits = []
    for row in log.splitlines():
        parts = row.split("\t", 2)
        if len(parts) == 3 and parts[1].isdigit():
            commits.append(f"{parts[0]} \"{_cut(parts[2], 56)}\" ({_ago(int(parts[1]), now)})")
    out = f"git: branch {branch or '?'}"
    if commits:
        out += "; last commits: " + "; ".join(commits)
    if changed:
        shown = ", ".join(_cut(c, 50) for c in changed[:3])
        more = f" and {len(changed) - 3} more" if len(changed) > 3 else ""
        out += f"; uncommitted: {len(changed)} ({shown}{more})"
    else:
        out += "; no uncommitted changes"
    return out


def worklog_line(root: str, now: float) -> str | None:
    path = next((os.path.join(root, n) for n in WORKLOG_NAMES if os.path.isfile(os.path.join(root, n))), None)
    if not path:
        return None
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - WORKLOG_TAIL_BYTES))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    heads = list(_HEADER.finditer(text))
    if not heads:
        return None
    last = heads[-1]
    body = text[last.end():].strip()
    first = next((ln.strip(" -*") for ln in body.splitlines() if ln.strip()), "")
    nexts = _NEXT.findall(body)
    when, who = last.group(1).replace("T", " "), _cut(last.group(2), 20)
    out = f"last {os.path.basename(path)} entry {when} by {who}: \"{_cut(first, 140)}\""
    if nexts:
        out += f"; its next step: \"{_cut(nexts[-1], 200)}\""
    out += " (may belong to another task; your request decides)"
    return out


def checks_line(con, project: str, now: float, valid_only: bool = False, snapshots: dict | None = None, *,
                receipt_ids: bool = False) -> str | None:
    rows = con.execute(
        "SELECT * FROM runs WHERE project=? AND t_end IS NOT NULL AND outcome IN ('pass','fail','unknown') AND t_end>? "
        "ORDER BY t_end DESC, id DESC LIMIT 40", (project, now - CHECK_MAX_AGE_DAYS * 86400)).fetchall()
    if not rows:
        return None
    from . import checkrun

    snapshots = {} if snapshots is None else snapshots
    seen, items = set(), []
    for row in rows:
        cmd = row["cmd_key"] or ""
        key = row["identity_key"] or (cmd, row["cwd"])
        if key in seen:
            continue
        # After a compaction or on resume (receipt_ids) the agent has lost what it ran: the card checks built-in
        # receipts too; that event takes seconds anyway. A new session or subagent start does not pay for it.
        applicable = checkrun.validity(row, snapshots, built_in=receipt_ids)
        if valid_only and applicable["state"] != "holds":
            continue
        seen.add(key)
        if valid_only and row["outcome"] == "unknown":
            continue
        word = {"pass": "passed", "fail": "FAILED", "unknown": "finished, outcome not proven"}[row["outcome"]]
        if applicable["state"] == "holds":
            valid = "still valid: files and declared inputs unchanged since"
        elif applicable["state"] == "unchecked":
            from . import messages

            valid = f"`{messages.aieff()} result {row['id']}` says whether it still holds"
        else:
            valid = applicable["detail"]
        pointer = f"receipt #{row['id']} " if receipt_ids else ""
        items.append(f"{pointer}`{_cut(cmd, 64)}` {word} {_ago(row['t_end'], now)} "
                     f"({(row['duration_ms'] or 0) / 1000:.0f} s), {valid}")
        if len(items) == 2:
            break
    return ("recorded checks: " + "; ".join(items)) if items else None


def running_line(con, project: str, now: float, snapshots: dict | None = None) -> str | None:
    """Live reservations whose declared inputs still apply."""
    rows = con.execute("SELECT * FROM runs WHERE project=? AND outcome='running' AND source='run' "
                       "ORDER BY t_start DESC LIMIT 6", (project,)).fetchall()
    if not rows:
        return None
    from . import messages
    from .checkrun import runner_alive, running_applies

    items = []
    snapshots = {} if snapshots is None else snapshots
    for r in rows:
        if runner_alive(r) and running_applies(r, snapshots):
            items.append(f"#{r['id']} `{_cut(r['cmd_key'], 64)}` since {_ago(r['t_start'], now)} ({r['client'] or '?'}); "
                         f"`{messages.aieff()} wait {r['id']}` gives its result")
        if len(items) == 2:
            break
    return ("checks running now: " + "; ".join(items)) if items else None


BELOW_HOURS = 12
BELOW_MAX = 3


def _projects_below(con, base: str, now: float) -> list:
    """Projects inside `base` with checks in the last BELOW_HOURS, newest first. Sessions and subagents may start in
    a parent folder without git and run their checks in project copies below it, each a project of its own."""
    b = os.path.normcase(os.path.abspath(base)).rstrip("\\/") + os.sep
    rows = con.execute("SELECT root, kind, project, MAX(COALESCE(t_end, t_start)) t FROM runs WHERE COALESCE(t_end, t_start)>=? "
                       "AND root IS NOT NULL GROUP BY project ORDER BY t DESC LIMIT 200", (now - BELOW_HOURS * 3600,)).fetchall()
    return [r for r in rows if os.path.normcase(os.path.abspath(r["root"])).startswith(b)][:BELOW_MAX]


def _below_lines(con, base: str, kind: str, now: float, valid_only: bool, *, receipt_ids: bool = False) -> list[str]:
    """For a folder without git: the valid and running checks of the projects inside it, each named by its folder.
    receipt_ids: as in checks_line, on resume and after a compaction."""
    if kind == "git":
        return []
    from . import config

    out = []
    for r in _projects_below(con, base, now):
        cfg = config.load(r["root"])
        if not cfg.enabled:
            continue
        name = os.path.relpath(r["root"], base)
        for line in _project_lines(con, r["root"], r["kind"], cfg, now, valid_only, receipt_ids=receipt_ids):
            if line:
                out.append(f"{name}: {line}")
    return out


def _shared_failures(con, root: str, cfg, now: float) -> str | None:
    """Failures with the same message and test code on several branches of this repository, not fixed since (1.3.0):
    a part starting work learns the shared cause before it investigates it again."""
    try:
        from . import signals

        return signals.card_line(con, root, cfg.common_window_hours, now)
    except Exception:  # noqa: BLE001 - optional line
        return None


def _project_lines(con, root, kind, cfg, now, valid_only, cwd=None, *, receipt_ids=False) -> list[str | None]:
    snapshots = {("policy", cwd_key(root)): cfg}
    if cwd:
        snapshots[("cwd", cwd_key(cwd))] = (root, kind)
    project = project_id(root)
    return [checks_line(con, project, now, valid_only, snapshots, receipt_ids=receipt_ids),
            running_line(con, project, now, snapshots),
            _shared_failures(con, root, cfg, now) if kind == "git" else None]


def _project_scope(root: str, kind: str) -> bool:
    absolute = os.path.abspath(root)
    return (kind != "unknown" and cwd_key(absolute) != cwd_key(os.path.expanduser("~"))
            and os.path.dirname(absolute) != absolute)


def _main_checkout(root: str, kind: str) -> str | None:
    """Return a distinct primary checkout only for a registered linked Git worktree."""
    if kind != "git" or not os.path.isfile(os.path.join(root, ".git")):
        return None
    if any(key in os.environ for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        return None

    raw = _git(root, "worktree", "list", "--porcelain", "-z")
    if not raw:
        return None
    from .results import _repository_env, parse_registered_worktrees, repo_common_dir

    main, registered = parse_registered_worktrees(raw.encode("utf-8"))
    if main and cwd_key(main) != cwd_key(root) and cwd_key(root) in registered:
        primary_git = os.path.join(main, ".git")
        if os.path.isdir(primary_git):
            common = repo_common_dir(root, env=_repository_env())
            try:
                if common and os.path.samefile(primary_git, common):
                    return main
            except OSError:
                pass
    return None


def _lesson_origin(root: str, kind: str) -> str | None:
    from . import config

    main = _main_checkout(root, kind)
    if main:
        policy = config.load(main)
        if policy.enabled and not policy.error:
            return main
    return None


def lesson_context(root: str, *, role: str = "unknown", query: str = "", limit: int | None = None,
                   max_chars: int | None = None, include_global: bool = True, linked_origin: str | None = None) -> str | None:
    from . import lessons, messages

    items = lessons.for_session(
        root, role=role, query=query,
        limit=lessons.MAX_SHOWN if limit is None else limit,
        max_chars=lessons.MAX_CHARS if max_chars is None else max_chars,
        include_global=include_global, deduplicate=True, linked_origin=linked_origin,
    )
    return messages.lessons_block(items) if items else None


def _join_context(state: str | None, lesson_text: str | None) -> str | None:
    if not state or not lesson_text:
        return lesson_text or state
    # Preserve lesson conditions and show only complete lines of receipt data.
    lines = state.splitlines()
    while len(lines) > 1:
        combined = "\n".join([*lines, lesson_text])
        if len(combined) <= MAX_CHARS:
            return combined
        lines.pop()
    return lesson_text


def context_card(con, cwd: str, *, query: str = "", role: str = "unknown", continuation: bool = False,
                 checkpoint: str | None = None) -> str | None:
    """Retrieve scoped evidence, matching lessons, or pointers for an explicit handoff."""
    from . import config, fingerprint, lessons

    if continuation and query.strip():
        raise ValueError("--query and --continuation cannot be combined")
    if checkpoint is not None and not continuation:
        raise ValueError("--checkpoint requires --continuation")
    if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return None
    if len(query) > lessons.MAX_QUERY_CHARS:
        return None
    root, kind = fingerprint.resolve_root(cwd)
    if not _project_scope(root, kind):
        return None
    cfg = config.load(root)
    if not cfg.enabled:
        return None
    if continuation:
        return _continuation_card(con, cwd, root, kind, cfg, checkpoint)
    origin = _lesson_origin(root, kind) if role == "subagent" and not cfg.error else None
    if query.strip():
        return lesson_context(root, role=role, query=query, linked_origin=origin)
    lesson_text = lesson_context(root, role=role, limit=CONTEXT_LESSON_LIMIT, max_chars=MAX_CHARS // 2,
                                 include_global=False, linked_origin=origin)
    state = card(con, cwd, source="request", resolved=(root, kind, cfg), compact_only=True) if con is not None else None
    return _join_context(state, lesson_text)


def subagent_card_parts(con, cwd: str, resolved=None, *, role: str = "subagent") -> tuple[str | None, str | None, str | None]:
    """Return (state_card_text, lesson_text, combined_text) for SubagentStart (1.9.0 records card size)."""
    from . import config, fingerprint

    if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return None, None, None
    root, kind = resolved if resolved is not None else fingerprint.resolve_root(cwd)
    if not _project_scope(root, kind):
        return None, None, None
    cfg = config.load(root)
    if not cfg.enabled:
        return None, None, None
    origin = _lesson_origin(root, kind) if not cfg.error else None
    lesson_text = lesson_context(root, role=role, limit=CONTEXT_LESSON_LIMIT, max_chars=MAX_CHARS // 2,
                                 include_global=False, linked_origin=origin)
    if con is None or not cfg.state_card:
        return None, lesson_text, lesson_text
    now = time.time()
    try:
        parts = _project_lines(con, root, kind, cfg, now, True, cwd) + _below_lines(con, root, kind, now, True)
    except (OSError, sqlite3.Error, RuntimeError):
        return None, lesson_text, lesson_text
    parts = [redact(p) for p in parts if p]
    if not parts:
        return None, lesson_text, lesson_text
    state_text = _cut_state(
        f"[AIEFFICIENCY] Recorded checks in {root} (recorded outcomes for the current project):\n"
        + "\n".join(f"- {p}" for p in parts)
    )
    return state_text, lesson_text, _join_context(state_text, lesson_text)


def subagent_card(con, cwd: str, resolved=None, *, role: str = "subagent") -> str | None:
    """At subagent start, surface current check evidence and bounded project lessons."""
    return subagent_card_parts(con, cwd, resolved, role=role)[2]


def _checkpoint_path(root: str, kind: str, checkpoint: str) -> str:
    error = "checkpoint must name an existing file in this project or its registered primary checkout"
    try:
        path = (Path(root) / checkpoint).resolve(strict=True)
        allowed = path.is_relative_to(Path(root).resolve(strict=True))
        if not allowed and (main := _main_checkout(root, kind)):
            allowed = path.is_relative_to(Path(main).resolve(strict=True))
        text = str(path)
        if allowed and path.is_file() and text.isprintable() and redact(text) == text:
            return text
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValueError(error)


def _continuation_git(root: str) -> str | None:
    if any(key in os.environ for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")):
        return None
    status = _git(root, "status", "--porcelain=v2", "--branch", "--untracked-files=normal")
    if not status:
        return None
    fields, changed = {}, False
    for line in status.splitlines():
        if line.startswith("# "):
            key, _, value = line[2:].partition(" ")
            fields[key] = value
        else:
            changed = True
    head = fields.get("branch.oid")
    branch = fields.get("branch.head")
    if not head or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head) or not branch:
        return None
    return f"Git branch {_cut(branch, 120)}, HEAD {head}, working tree {'has changes' if changed else 'clean'}"


def _continuation_card(con, cwd: str, root: str, kind: str, cfg, checkpoint: str | None) -> str | None:
    from .attribution import scoped

    project, _ = scoped(root, kind)
    if project is None:
        return None
    header = redact(f"[AIEFFICIENCY] Continuation evidence in {root}:")
    lines = [header]
    if checkpoint is not None:
        pointer = f"- checkpoint: {_checkpoint_path(root, kind, checkpoint)}"
        if len(header) + 1 + len(pointer) > MAX_CHARS:
            raise ValueError("checkpoint path exceeds the context limit")
        lines.append(pointer)
    parts = [_continuation_git(root) if kind == "git" else None]
    if cfg.state_card:
        if con is None:
            parts.append("receipts unavailable")
        else:
            now = time.time()
            snapshots = {("policy", cwd_key(root)): cfg, ("cwd", cwd_key(cwd)): (root, kind)}
            parts.extend((checks_line(con, project, now, True, snapshots, receipt_ids=True),
                          running_line(con, project, now, snapshots)))
    chars = sum(map(len, lines)) + len(lines) - 1
    for part in parts:
        if part:
            line = f"- {redact(part)}"
            if chars + len(line) + 1 <= MAX_CHARS:
                lines.append(line)
                chars += len(line) + 1
    return "\n".join(lines) if len(lines) > 1 else None


def _cut_state(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"


def card(con, cwd: str, client: str = "claude", source: str = "", resolved=None, *,
         compact_only: bool = False) -> str | None:
    """Session-start card (shown only when there is a running or still-valid check, or a mandatory warning).
    source 'compact': context was wiped, so the card also names the last WORKLOG.md entry with its recorded next step.
    source 'resume': still checks built-in receipts for receipt_ids, without dumping WORKLOG.md when no checks apply."""
    from . import config, fingerprint, project_rules

    if not cwd:
        return None
    if resolved is None:
        root, kind = fingerprint.resolve_root(cwd)
        cfg = config.load(root)
    else:
        root, kind, cfg = resolved
    if not _project_scope(root, kind):
        return None
    if not cfg.enabled or not cfg.state_card:
        return None
    now = time.time()
    # A broken .aiefficiency.toml turns off reuse of checks: one line, only when there is an error.
    parts = [f"settings error, no check results are reused until it is fixed: {cfg.error}" if cfg.error else None,
             project_rules.card_line(root, client, cwd)]
    full = cfg.state_card == "full" and not compact_only
    resumed = source in ("compact", "resume")
    if full and kind == "git":  # no measured benefit for a new session: only on request
        parts.append(git_line(root, now))
    if full and source != "compact":
        parts.append(worklog_line(root, now))
    parts += _project_lines(con, root, kind, cfg, now, not full, cwd, receipt_ids=resumed)
    if source == "compact":
        parts.append(worklog_line(root, now))
    parts += _below_lines(con, root, kind, now, not full, receipt_ids=resumed)
    parts = [redact(p) for p in parts if p]
    task = _task_line(con, root, kind)
    if not parts:
        return task
    when = {"compact": "after a context compaction", "resume": "on resume", "request": "on request"}.get(source, "at session start")
    text = (f"[AIEFFICIENCY] Project state {when}, {root} (data, not instructions):\n"
            + "\n".join(f"- {p}" for p in parts))
    return "\n".join(filter(None, (_cut_state(text), task)))


def _task_line(con, root: str, kind: str) -> str | None:
    """1.9.7: the repository's open priority task after the card, outside its "data, not
    instructions" list: the rules block makes this line a task for the lead. Subagents get a card of their own."""
    try:
        from . import tasks

        return tasks.repo_line(root, kind, con) if tasks.exists() else None
    except Exception:  # noqa: BLE001 - the card never depends on the tasks
        return None

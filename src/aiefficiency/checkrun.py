"""Check receipts: run a check once and keep a receipt that any agent can rely on later.

`aieff run -- <command>` runs a check (tests, build, lint) in the foreground, or with --background detached
from the calling tool call, and records a receipt in the shared `runs` table:

- outcome: pass only when proven (runner summary or the command's own exit code), else fail, unknown,
  interrupted, or lost (the runner process ended without writing a result);
- provenance: client and session that started it, project root and folder, start and end time, duration;
- scope: the project state it ran on (fingerprint at start) and whether files changed while it ran;
- the full log (masked), its last lines, and an optional label/scope given by the caller.

The hooks treat these receipts like the runs they record themselves, so a repeat of the same check on the same
state is held for any agent, and an identical check that is still running is pointed out instead of started
twice. `aieff result`, `aieff wait` and `aieff cancel` read, await and stop a receipt from any session,
subagent or client. Reading or waiting never writes a new receipt; an intentional independent repeat is
`aieff run --force`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections import deque

from . import classify, config, store
from ._lazy import lazy_module, lazy_pattern
from .paths import cwd_key
from .redact import named_values, redact

# Needed only to start, watch or stop a process; a hook process that does none of that never imports them.
shutil = lazy_module("shutil")
subprocess = lazy_module("subprocess")
procwin = lazy_module(f"{__package__}.procwin")  # ctypes

LOG_CAP_BYTES = 64 * 1024 * 1024        # beyond this the log keeps its head and notes the cut
FINAL_REDACT_MAX = 8 * 1024 * 1024      # whole-log masking pass (multi-line secrets) up to this size
JUDGE_TAIL_BYTES = 512 * 1024
TAIL_LINES = 20
TAIL_CHARS = 2000
PROGRESS_LINE_CHARS = 200               # `aieff run --progress-file`: the last line shown, cut to this
PROGRESS_TAIL_BYTES = 8192
LABEL = {"pass": "PASSED", "fail": "FAILED", "unknown": "FINISHED, outcome not proven",
         "interrupted": "INTERRUPTED", "lost": "UNKNOWN: its runner ended without recording a result",
         "incomplete": "INCOMPLETE", "running": "RUNNING"}
RECEIPT_VERSION = 3
EXIT = {"pass": 0, "fail": 1, "error": 2, "running": 3, "stale": 4, "other": 5, "timeout": 124}
# Several receipts (aieff wait A B): the first code present in this order wins, so a failure is never masked.
_EXIT_PRECEDENCE = (EXIT["fail"], EXIT["other"], EXIT["running"], EXIT["stale"], EXIT["pass"])

# Keep annotations bound to their receipt even if a restored or repaired database reuses an integer ID.
_EXPECTED_RED_KEY = "printf('%!.26g', r.t_start)"
_EXPECTED_RED_MATCH = (
    "s.type='expected_red' AND s.run_id=r.id AND s.project IS r.project AND s.client IS r.client "
    f"AND s.session IS r.session AND s.key={_EXPECTED_RED_KEY} AND r.t_start IS NOT NULL"
)
EXPECTED_RED_JOIN = (
    " LEFT JOIN signals marked ON r.outcome='fail' AND marked.id=("
    f"SELECT MAX(s.id) FROM signals s WHERE {_EXPECTED_RED_MATCH} AND s.status='marked') "
)


# --- who and what -----------------------------------------------------------------------------

def identity() -> dict:
    """Client and session of the agent that runs this command, as one pair from one context.

    Each client sets its own variables for the commands it runs, and a client started from the other one's
    shell inherits the other's variables too (receipt #83: Codex under Claude Code carried both
    CLAUDE_CODE_SESSION_ID and CODEX_THREAD_ID). With one client's variables present, that client. With both,
    the nearest agent process among this command's ancestors decides, and the session comes from that client's
    own variable (the inner client set it last). No usable chain: "ambiguous" with no session, never the other
    client's session."""
    env = os.environ
    claude = {"client": "claude", "session": env.get("CLAUDE_CODE_SESSION_ID", "")}
    codex_session = next((env[k] for k in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_CONVERSATION_ID")
                          if env.get(k)), "")
    codex = {"client": "codex", "session": codex_session}
    has_claude = bool(env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDECODE"))
    has_codex = bool(codex_session) or any(k.startswith("CODEX_") for k in env)
    if has_claude and has_codex:
        nearest = _nearest_agent(procwin.ancestor_names())
        return {"claude": claude, "codex": codex}.get(nearest, {"client": "ambiguous", "session": ""})
    if has_claude:
        return claude
    if has_codex:
        return codex
    return {"client": "cli", "session": ""}


def _nearest_agent(names: list[str] | None) -> str | None:
    """claude or codex: the first agent executable up the parent chain (codex.exe, codex-command-runner-*.exe,
    claude.exe; on other systems the process names codex and claude)."""
    for name in names or []:
        base = os.path.splitext(name.lower())[0] if name.lower().endswith(".exe") else name.lower()
        if base == "codex" or base.startswith("codex-"):
            return "codex"
        if base == "claude":
            return "claude"
    return None


def display_command(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if os.name == "nt" else " ".join(_sh_quote(a) for a in argv)


def parse_display_command(text: str) -> tuple[str, ...] | None:
    """The argv that display_command rendered as this text, or None. The parse counts only when rendering it again gives
    back exactly this text: display_command is one-to-one, so that argv is the only one with this text."""
    if not text:
        return None
    if os.name == "nt":
        argv = _split_windows(text)
    else:
        import shlex

        try:
            argv = shlex.split(text)
        except ValueError:
            return None
    if not argv or display_command(argv) != text:
        return None
    return tuple(argv)


def _split_windows(text: str) -> list[str]:
    """Words of a Windows command line by the C runtime rules that subprocess.list2cmdline writes for."""
    args, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in " \t":
            i += 1
        if i >= n:
            break
        word, quoted = [], False
        while i < n and (quoted or text[i] not in " \t"):
            c = text[i]
            if c == "\\":
                j = i
                while j < n and text[j] == "\\":
                    j += 1
                if j < n and text[j] == '"':
                    word.append("\\" * ((j - i) // 2))
                    if (j - i) % 2:
                        word.append('"')
                        j += 1
                else:
                    word.append("\\" * (j - i))
                i = j
            elif c == '"':
                quoted = not quoted
                i += 1
            else:
                word.append(c)
                i += 1
        args.append("".join(word))
    return args


def _sh_quote(a: str) -> str:
    import shlex

    return shlex.quote(a)


def exec_spec(argv: list[str], shell: bool, cwd: str | None = None) -> tuple[list[str] | str, bool]:
    """What to start and whether its exit code is the check's own (no shell pipeline around it)."""
    if shell:
        text = " ".join(argv)
        trusted = classify_exit_reliable(text)
        if os.name == "nt":
            return f'cmd.exe /d /s /c "{text}"', trusted
        return ["/bin/sh", "-c", text], trusted
    name = argv[0]
    if cwd and os.path.dirname(name):
        exe = os.path.abspath(os.path.join(cwd, name))
    else:
        exe = shutil.which(name) or name
    if os.name == "nt" and os.path.splitext(exe)[1].lower() in (".cmd", ".bat"):
        # Batch files run through cmd.exe; quote the whole line the way cmd /s expects.
        return f'cmd.exe /d /s /c "{subprocess.list2cmdline([exe, *argv[1:]])}"', True
    return [exe, *argv[1:]], True


def classify_exit_reliable(text: str) -> bool:
    from .verdict import exit_reliable

    return exit_reliable(text)


def _ago(t: float, now: float | None = None) -> str:
    now = now or time.time()
    s = max(0, now - t)
    clock = time.strftime("%H:%M", time.localtime(t))
    if s < 90:
        return f"{clock} (just now)"
    if s < 5400:
        return f"{clock} ({int(s // 60)} min ago)"
    if s < 36 * 3600:
        return f"{clock} ({s / 3600:.0f} h ago)"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) + f" ({s / 86400:.0f} days ago)"


def _dur(ms) -> str:
    if ms is None:
        return "?"
    s = ms / 1000
    if s >= 120:
        return f"{s / 60:.1f} min"
    return f"{s:.0f} s" if s >= 10 else f"{s:.1f} s"


def _who(row) -> str:
    client = row["client"] or "?"
    sess = (row["session"] or "")[:8]
    agent = row["agent"] or ""
    via = "aieff run" if row["source"] == "run" else "hook"
    who = f"{client}" + (f" session {sess}" if sess else "") + (f" subagent {agent[:8]}" if agent else "")
    return f"{who} (recorded by {via})"


# --- lookup of earlier and running receipts ----------------------------------------------------

def _same_dir(a: str, b: str) -> bool:
    return cwd_key(a) == cwd_key(b)


STARTING_GRACE_S = 60  # a receipt gets its runner's pid within moments of its start; older without one: never started


def runner_alive(row) -> bool | None:
    if row["source"] != "run" or not row["pid"]:
        return None
    if row["runner_created_ticks"] is not None:
        return procwin.alive(row["pid"], created_ticks=row["runner_created_ticks"])
    live = procwin.alive(row["pid"], row["pid_created"])
    # A Windows PID without its creation time can establish absence, but cannot identify the original runner.
    return None if procwin.IS_WIN and row["pid_created"] is None and live is True else live


def _starting(row) -> bool:
    """Recorded by `aieff run`, its runner not registered yet (between the insert and the start of the runner)."""
    return (row["source"] == "run" and not row["pid"] and row["t_start"] is not None
            and time.time() - row["t_start"] < STARTING_GRACE_S)


def _cancelling(row) -> bool:
    pending = row["cancel_requested"]
    return bool(pending and time.time() - float(pending.split(":", 1)[0]) < CANCEL_GRACE_S)


def running_same(con, project: str, identity_key: str | None, eff: str, fp_value: str | None,
                 exclude_id: int = 0, env: str = ""):
    """Find an equivalent current reservation in this directory before limiting results."""
    if not (identity_key and fp_value and env):
        return None
    rows = con.execute(
        "SELECT * FROM runs WHERE project=? AND identity_key=? AND cwd_key=? AND receipt_version=? "
        "AND outcome='running' AND source='run' AND fp_pre=? AND env=? AND env_post IS NULL AND cancel_requested IS NULL "
        "AND id<>? ORDER BY t_start DESC, id DESC LIMIT 5",
        (project, identity_key, cwd_key(eff), RECEIPT_VERSION, fp_value, env, exclude_id),
    ).fetchall()
    for row in rows:
        # The hook path calls this too: marking a dead runner lost must never wait for another writer there.
        row, live = _reconcile_runner(con, row, wait=False)
        if (row is not None and row["outcome"] == "running" and row["cancel_requested"] is None
                and row["env_post"] is None and (live is True or _starting(row))):
            return row
    return None


# --- reading a receipt ---------------------------------------------------------------------------

def mark_expected_red(con, run_id: int, note: str | None = None, *, remove: bool = False) -> dict:
    """Annotate an existing failure. The write lock serializes repeated marks against each other and GC."""
    note = redact(note)[:TAIL_CHARS] if note is not None else None
    con.execute("BEGIN IMMEDIATE")
    try:
        row = con.execute(
            f"SELECT r.*, {_EXPECTED_RED_KEY} AS annotation_key FROM runs r WHERE r.id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"no recorded check with id {run_id}")
        if row["outcome"] != "fail" or row["t_start"] is None or not row["project"]:
            raise ValueError(f"check #{run_id} must be a recorded failure to mark it as expected red")
        status = "removed" if remove else "marked"
        now = time.time()
        changed = con.execute(
            "UPDATE signals SET status=?, t=?, detail=COALESCE(?, detail) WHERE id IN ("
            f"SELECT s.id FROM runs r JOIN signals s ON {_EXPECTED_RED_MATCH} WHERE r.id=?)",
            (status, now, note, run_id),
        ).rowcount
        if not changed and not remove:
            con.execute(
                "INSERT INTO signals(t,project,client,session,agent,type,key,run_id,status,detail) "
                "VALUES(?,?,?,?,?,'expected_red',?,?,?,?)",
                (now, row["project"], row["client"], row["session"], row["agent"], row["annotation_key"],
                 run_id, status, note),
            )
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return {"id": run_id, "outcome": row["outcome"], "expected_red": not remove}


_OUTCOME_REASON_TEXT = {
    "background": "The client reported that the check moved to the background.",
    "interrupted": "The client or runner reported an interruption.",
    "no_response": "The completion hook carried no tool response.",
    "no_post_event": "The client sent no completion event within 6 hours.",
    "no_exit_code": "The client reported a failure without an exit code (denied, rejected or stopped before the end).",
    "no_final_summary": "The captured check output has no final summary.",
    "timeout": "The check stopped at its time limit.",
    "cancelled": "A cancellation was confirmed.",
    "inputs_changed": "The check was stopped because its project files changed while it ran ([watch] stop).",
    "runner_lost": "The runner ended without recording a result.",
    "runner_never_started": "The runner never registered.",
    "unknown": "Outcome reason unknown.",
}


def outcome_reason(row) -> str | None:
    from .verdict import NO_FINAL_SUMMARY

    outcome, verdict = row["outcome"], row["verdict"]
    if outcome == "incomplete":
        return verdict if verdict in ("background", "interrupted", "no_response", "no_post_event", "no_exit_code") \
            else "unknown"
    if outcome == "unknown":
        return "no_final_summary" if verdict == NO_FINAL_SUMMARY else "unknown"
    if outcome == "interrupted":
        return verdict if verdict in ("cancelled", "timeout", "interrupted", "inputs_changed") else "unknown"
    if outcome == "lost":
        note = row["note"] or ""
        if note.endswith("runner process ended without recording a result"):
            return "runner_lost"
        if note.endswith("its runner never started"):
            return "runner_never_started"
        return "unknown"
    return None

def mark_lost_if_dead(con, row):
    """A receipt still 'running' whose runner process is gone: record that its fate is unknown."""
    return _reconcile_runner(con, row)[0]


def _reconcile_runner(con, row, *, wait: bool = True):
    """Mark a receipt whose runner is gone as lost. wait=False (hook path) tries once without waiting for another
    writer and leaves the row for the next unlocked reader; wait=True (CLI) waits at most store.BUSY_BUDGET_S."""
    if row is None or row["outcome"] != "running" or row["source"] != "run":
        return row, None
    live = runner_alive(row)
    if _cancelling(row):
        return row, live
    if live is False:
        note = "runner process ended without recording a result"
    elif not row["pid"] and row["t_start"] is not None and not _starting(row):
        note = "its runner never started"
    else:
        return row, live
    sql = ("UPDATE runs SET outcome='lost', t_end=?, note=COALESCE(note || '; ','') || ? "
           "WHERE id=? AND outcome='running' AND source='run' AND cancel_requested IS ? "
           "AND pid IS ? AND pid_created IS ? AND runner_created_ticks IS ? AND t_start IS ?")
    args = (time.time(), note, row["id"], row["cancel_requested"], row["pid"], row["pid_created"],
            row["runner_created_ticks"], row["t_start"])
    if wait:
        store.write_within(con, sql, args)
    elif not store.write_now(con, sql, args):
        return row, live
    # A runner may have registered or completed after the input row was read.
    current = con.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()
    return current, runner_alive(current) if current is not None and current["outcome"] == "running" else None


def _env_detail(when: str, before: str | None, now: str | None) -> str:
    from . import fingerprint

    what = fingerprint.env_difference(before, now)
    text = f"declared inputs or the execution environment changed {when}"
    return f"{text}: {what}" if what else text


PROJECT_RECEIPT_NOTE = "project receipt of this run: "  # project_receipts.run_note: the runner's receipt of this run
IGNORED_PART = ";i="  # the value of a built-in declaration: project snapshot, then the digest of Git-ignored inputs


def _base_value(value: str | None) -> str | None:
    return value.split(IGNORED_PART, 1)[0] if value else value


def ignored_changes(before, after) -> list[str]:
    """Git-ignored inputs that differ between two snapshots of one run (for its note)."""
    a, b = getattr(before, "git_ignored", {}), getattr(after, "git_ignored", {})
    return sorted(p for p in a.keys() | b.keys() if a.get(p) != b.get(p) and a.get(p, (0,))[0] != -1 and b.get(p, (0,))[0] != -1)


# a probe or measurement reports its own criteria on one output line, `AIEFF-RESULT: pass=2 fail=2` or
# `AIEFF-RESULT: {"pass": 2, "fail": 2}`; the last such line counts. The run still ends as it ended (exit 0 is "the
# script finished"); the receipt and its result line then say how many criteria were met.
_MEASURE_LINE = lazy_pattern(r"^[ \t]*AIEFF-RESULT:[ \t]*(.+?)\s*$", re.MULTILINE)
_MEASURE_PAIR = lazy_pattern(r"^pass=(\d{1,9})[ \t,]+fail=(\d{1,9})$")
_MEASURE_NOTE = lazy_pattern(r"measurement result: pass=(\d+) fail=(\d+)")


def parse_measurement(text: str) -> tuple[int, int] | None:
    found = None
    for m in _MEASURE_LINE.finditer(text or ""):
        body = m.group(1)
        pair = _MEASURE_PAIR.match(body)
        if pair:
            found = (int(pair.group(1)), int(pair.group(2)))
            continue
        if body.startswith("{"):
            try:
                data = json.loads(body)
                p, f = data["pass"], data["fail"]
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(p, int) and isinstance(f, int) and not isinstance(p, bool) and not isinstance(f, bool)                     and p >= 0 and f >= 0:
                found = (p, f)
    return found


def measurement_of(note: str | None) -> tuple[int, int] | None:
    m = _MEASURE_NOTE.search(note or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def own_writes(start, end) -> list[str] | None:
    """Paths the check itself wrote between two snapshots of one run, or None when something else changed too.
    Own writes are: untracked build output (fingerprint.BUILD_OUTPUT_DIRS, compared by metadata) and Git-ignored
    files that did not exist at the start. A change to a tracked file, a source file, HEAD, or an ignored file that
    already existed is foreign. Whoever else writes into such a folder during the run is not
    told apart from the check."""
    if start.value is None or end.value is None:
        return None
    paths = fingerprint_changed(start, end)
    if paths is None:
        return None
    output = getattr(start, "build_output", set()) | getattr(end, "build_output", set())
    if any(p not in output for p in paths):
        return None
    new_ignored = ignored_changes(start, end)
    existing = getattr(start, "git_ignored", {})
    if any(p in existing for p in new_ignored):
        return None
    if not paths and not new_ignored:
        return None
    if not paths and _base_value(start.value) != _base_value(end.value):
        return None  # the base value moved but no path explains it
    return [*paths, *new_ignored]


def fingerprint_changed(start, end) -> list[str] | None:
    from . import fingerprint

    return fingerprint.changed_paths(start, end)


def applicability(row, fp, env: str) -> dict:
    """Evaluate a finished receipt against the inputs of this invocation or read request."""
    if row["receipt_version"] != RECEIPT_VERSION or not row["identity_key"]:
        return {"state": "unknown", "detail": "no current receipt evidence for this command"}
    if row["fp_pre"] is None:
        return {"state": "unknown", "detail": f"project state was unknown when it ran ({row['fp_desc'] or '?'})"}
    if row["fp_post"] != row["fp_pre"]:
        return {"state": "changed_during", "detail": "project state changed or became unreadable during the check"}
    if row["env"] and row["env"] != row["env_post"]:
        return {"state": "env_changed", "detail": _env_detail("during the check", row["env"], row["env_post"])}
    if not row["env"]:
        return {"state": "unknown", "detail": f"complete command inputs were unavailable ({row['fp_desc'] or '?'})"}
    if fp is None or fp.value is None:
        return {"state": "unknown", "detail": f"current project state unavailable ({fp.note if fp else 'policy or root'})"}
    if fp.value != row["fp_post"]:
        if _base_value(fp.value) == _base_value(row["fp_post"]):
            newest = fp.git_ignored_newest()
            where = f" (newest: {newest[1]})" if newest and newest[0] / 1e9 > (row["t_end"] or 0) else ""
            return {"state": "changed_since", "detail": f"a Git-ignored file changed, appeared or was removed since it ran{where}"}
        return {"state": "changed_since", "detail": f"project files changed since it ran (now: {fp.describe()})"}
    if not env:
        return {"state": "unknown", "detail": fp.note or "complete command inputs are unavailable"}
    if env != row["env_post"]:
        return {"state": "env_changed", "detail": _env_detail("since the check", row["env_post"], env)}
    return {"state": "holds", "detail": f"files and declared inputs unchanged since it ran ({fp.describe()})"}


def batch_root(cwd, snapshots=None):
    """Resolve an effective directory once within this read request, including Git ignore policy."""
    from . import fingerprint

    if snapshots is None:
        return fingerprint.resolve_root(cwd)
    key = ("cwd", cwd_key(cwd))
    if key not in snapshots:
        snapshots[key] = fingerprint.resolve_root(cwd)
    return snapshots[key]


def _run_scope(cwd, invocation, ambiguous, snapshots=None) -> tuple[str, str]:
    from . import fingerprint

    target = invocation.target if invocation else None
    if target:
        key = ("selected worktree", cwd_key(target))
        if snapshots is not None and key in snapshots:
            verified = snapshots[key]
        else:
            verified = fingerprint.selected_git_worktree(target)
            if snapshots is not None:
                snapshots[key] = verified
        if verified:
            return verified, "git"
    root, kind = batch_root(cwd, snapshots)
    return root, "unknown" if ambiguous or target else kind


def run_scope(cwd: str, command: str, argv: tuple[str, ...] | None = None, *, shell: bool = False) -> tuple[str, str]:
    """Resolve the check's project scope independently of its execution directory."""
    invocation, ambiguous = classify._parse_run_checks(command, cwd, None if shell else argv)
    return _run_scope(cwd, invocation, ambiguous)


def shell_scope_command(cwd: str, command: str) -> tuple[str, str]:
    """Keep the original shell command unless a literal cd && run_checks can be separated."""
    effective = classify.effective_cwd(cwd, command)
    prefix, separator, body = command.partition("&&")
    if not separator or "\r" in command or "\n" in command or (os.name == "nt" and "'" in command):
        return effective, command
    words = classify._literal_run_checks_argv(prefix)
    head = prefix.lstrip().split(maxsplit=1)
    if not words or not head or (head[0].lower() if os.name == "nt" else head[0]) != "cd":
        return effective, command
    switches, path = words[1:-1], words[-1]
    target = classify._run_checks_path(path, cwd)
    if len(words) < 2 or not target or not _same_dir(effective, target) or not os.path.isdir(target):
        return effective, command
    if os.name == "nt":
        same_drive = os.path.splitdrive(cwd)[0].lower() == os.path.splitdrive(target)[0].lower()
        if switches and tuple(s.lower() for s in switches) != ("/d",) or not switches and not same_drive:
            return effective, command
    elif switches or path.startswith("-") or os.environ.get("CDPATH") and not os.path.isabs(path):
        return effective, command
    invocation, ambiguous = classify._parse_run_checks(body, effective)
    if body.lstrip().startswith("&") or not (invocation and invocation.target or ambiguous):
        return effective, command
    return effective, body.strip()


def validity(row, snapshots: dict | None = None, *, built_in: bool = True) -> dict:
    """built_in=False (session cards): a receipt that rests on the built-in inputs of a project without declarations
    is not checked here: a card would compute a project snapshot for every recent receipt in every
    linked worktree at each session or subagent start. `aieff result` and the hold before a repeat still check it."""
    if row["outcome"] == "running":
        return {"state": "running", "detail": "still running"}
    if row["outcome"] not in ("pass", "fail", "unknown"):
        return {"state": "not_applicable", "detail": "no result to apply"}
    if (row["receipt_version"] != RECEIPT_VERSION or not row["identity_key"] or
            not row["fp_pre"] or row["fp_post"] != row["fp_pre"] or
            not row["env"] or row["env"] != row["env_post"]):
        return applicability(row, None, "")
    if not built_in and not _project_declares_inputs(row["root"], snapshots):
        return {"state": "unchecked", "detail": "built-in inputs, not checked on this card"}
    fp, env = receipt_inputs(row, snapshots)
    return applicability(row, fp, env)


def _project_declares_inputs(root: str, snapshots: dict | None) -> bool:
    policy_key = ("policy", cwd_key(root))
    if snapshots is not None and policy_key in snapshots:
        cfg = snapshots[policy_key]
    else:
        cfg = config.load(root)
        if snapshots is not None:
            snapshots[policy_key] = cfg
    return bool(cfg.check_inputs)


def receipt_inputs(row, snapshots: dict | None = None):
    """Read current inputs from the exact registered scope of this receipt."""
    from . import fingerprint

    root = row["root"]
    cwd = row["cwd"] or root
    policy_key = ("policy", cwd_key(root))
    if snapshots is None:
        cfg = config.load(root)
    else:
        if policy_key not in snapshots:
            snapshots[policy_key] = config.load(root)
        cfg = snapshots[policy_key]
    if not cfg.enabled or cfg.error:
        return None, ""
    stored = row["cmd_key"] or ""
    # The argv this receipt ran, when its text gives it back exactly: a declaration without --root covers it, and
    # its own argv then lacks the --root that selects the worktree.
    ran = parse_display_command(stored)
    if ran is not None and command_identity(stored, cwd, ran, "direct") != row["identity_key"]:
        ran = None
    called = classify._parse_run_checks(stored, cwd, ran)[0]
    inputs = _declared_inputs(cfg, root, cwd, row["identity_key"], called) or _receipt_default_inputs(cfg, cwd, row)
    named = fingerprint.named_of(row["env"])
    argv = ran if inputs and ran and inputs in cfg.check_inputs else inputs.argv if inputs else ran if named else None
    invocation, ambiguous = classify._parse_run_checks(row["cmd_key"], cwd, argv)
    effective, kind = _run_scope(cwd, invocation, ambiguous, snapshots)
    if not _same_dir(root, effective) or row["kind"] != kind:
        return None, ""
    key = (cwd_key(root), kind, cfg.fp_ignore)
    if snapshots is not None and key in snapshots:
        fp = snapshots[key]
    else:
        fp = fingerprint.compute(root, kind, cfg.fp_ignore)
        if snapshots is not None:
            snapshots[key] = fp
    # A receipt with a hashed runner stores the combined value: compare after _input_coverage adds the runner.
    if fp.value != _base_value(row["fp_pre"]) and _hashed_runner(cwd, invocation, root) is None:
        return fp, ""
    return _input_coverage(fp, cfg, cwd, row["cmd_key"], argv, inputs, invocation, named)


def _receipt_default_inputs(cfg, cwd: str, row):
    """The built-in declaration for a receipt whose command text gives back its identity as a direct call."""
    if cfg.check_inputs or not cfg.default_inputs or not row["identity_key"]:
        return None
    stored = row["cmd_key"] or ""
    # A summary window counts only in the shell where it works. A Claude row does not say whether
    # Bash or PowerShell ran it, nor a Codex row which shell its call named: each family is tried, and only the text whose
    # identity is the one the hook recorded counts (a window the shell refused kept the window in that identity), so a
    # fresh windowed receipt is checked again.
    for shell in dict.fromkeys((receipt_shell_tool(row), "Bash", "PowerShell")):
        text = window_variant_base(stored, shell) or stored
        direct = classify.simple_argv(text)
        if direct and command_identity(text, cwd, None, "raw") == row["identity_key"]:
            return _default_inputs(cfg, direct)
    # An `aieff run` argv with a quoted word (`-k "a or b"`): its stored text is display_command(argv).
    argv = parse_display_command(stored)
    if argv and command_identity(stored, cwd, argv, "direct") == row["identity_key"]:
        return _default_inputs(cfg, argv)
    return None


def receipt_shell_tool(row) -> str:
    """The shell_tool name for the text of a stored receipt: "codex" for a Codex hook row; "" when the row does not
    name the shell (a Claude row: Bash or PowerShell; an `aieff run` row runs no shell text)."""
    return "codex" if (row["source"] or "hook") == "hook" and row["client"] == "codex" else ""


def running_applies(row, snapshots: dict) -> bool:
    if (row["receipt_version"] != RECEIPT_VERSION or not row["identity_key"] or not row["env"] or
            row["env_post"] is not None or row["cancel_requested"] is not None):
        return False
    fp, env = receipt_inputs(row, snapshots)
    return bool(fp and fp.value and fp.value == row["fp_pre"] and env == row["env"])


def tail_of(row, lines: int = TAIL_LINES) -> str:
    if lines <= 0:
        return ""
    path = row["out_file"]
    if row["outcome"] != "running" and row["out_tail"]:
        text = row["out_tail"]
    elif path and os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - 64 * 1024))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            text = ""
    else:
        text = row["out_tail"] or ""
    out = "\n".join(text.rstrip().splitlines()[-lines:])
    return out[-TAIL_CHARS * 2:]


def describe(con, row, lines: int = TAIL_LINES, snapshots: dict | None = None, *, reconcile: bool = True) -> dict:
    if reconcile:
        row, live = _reconcile_runner(con, row)
    else:
        live = runner_alive(row) if row["outcome"] == "running" else None
    v = validity(row, snapshots)
    status = row["outcome"]
    if status == "running" and row["source"] != "run":
        status = "running_unconfirmed"  # hook-recorded: the client may never send the completion event
    marked = None
    if row["outcome"] == "fail":
        marked = con.execute(
            "SELECT marked.detail FROM runs r" + EXPECTED_RED_JOIN
            + "WHERE r.id=? AND r.project IS ? AND r.t_start IS ? AND marked.id IS NOT NULL",
            (row["id"], row["project"], row["t_start"]),
        ).fetchone()
    item = {
        "id": row["id"], "status": status, "outcome": row["outcome"], "how": row["verdict"] or "",
        "outcome_reason": outcome_reason(row), "expected_red": marked is not None,
        "expected_red_note": (marked["detail"] or "") if marked is not None else "",
        "exit_code": row["exit_code"], "command": row["cmd_key"], "cwd": row["cwd"], "root": row["root"],
        "started": row["t_start"], "ended": row["t_end"], "duration_ms": row["duration_ms"],
        "by": {"client": row["client"], "session": row["session"], "agent": row["agent"],
               "source": row["source"] or "hook", "role": row["agent_role"] or "unknown",
               "surface": row["surface"] or "unknown", "task_id": row["task_id"] or "unknown",
               "turn_id": row["turn_id"] or "unknown", "tool_use_id": row["tool_use_id"] or "unknown"},
        "label": row["label"] or "", "scope": row["scope"] or "", "background": bool(row["bg"]),
        "note": row["note"] or "", "runner_alive": live,
        "project_state_at_start": row["fp_desc"] or "", "validity": v,
        "log": row["out_file"] or "", "tail": tail_of(row, lines), "signals": _signal_lines(con, row["id"]),
    }
    measured = measurement_of(row["note"]) if row["outcome"] == "pass" else None
    item["measurement"] = {"pass": measured[0], "fail": measured[1]} if measured else None
    item["junit_counts"] = junit_counts(con, row)
    item["load"] = load_of(row)
    if row["outcome"] == "running":
        item["wait_reason"] = _wait_reason(row, live)
        if item["wait_reason"] == "runner_active" and not row["child_pid"]:
            ahead = _machine_slot_ahead(row)
            if ahead is not None:
                item["wait_reason"], item["machine_slot"] = "machine_slot", ahead
        item["progress"] = progress_of(row)
    item["state"] = state_word(item)
    return item


def state_word(d: dict) -> str:
    """One word for the receipt's state, printed first: `pwsh -Command` turns exit codes 2 and 3 into 1,
    so an agent must be able to read the state from the text."""
    outcome = d["outcome"]
    if outcome == "running":
        if d["status"] == "running_unconfirmed":
            return "NO_RESULT_YET"
        return "QUEUED" if d.get("wait_reason") == "machine_slot" else "RUNNING"
    if outcome == "pass" and exit_for(d) == EXIT["stale"]:
        return "STALE"
    return {"pass": "PASSED", "fail": "FAILED", "unknown": "UNPROVEN", "interrupted": "INTERRUPTED",
            "lost": "LOST", "incomplete": "INCOMPLETE"}.get(outcome, outcome.upper())


def write_progress_pointer(log: str, progress_file: str) -> None:
    """`aieff run --progress-file`: the path is kept beside the run's log (no schema change); gc removes both."""
    with open(log + ".progress", "w", encoding="utf-8") as f:
        f.write(progress_file)


def read_progress_pointer(log: str | None) -> str | None:
    if not log:
        return None
    try:
        with open(log + ".progress", encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def progress_of(row, now: float | None = None) -> dict | None:
    """The last non-empty line of the run's progress file and its age, or None without a progress file. Without
    `--progress-file`, a running `run_checks` call shows the pytest log its runner writes."""
    path = read_progress_pointer(row["out_file"])
    if path is None and row["outcome"] == "running" and row["source"] == "run":
        from . import project_receipts

        try:
            path = project_receipts.live_pytest_log(row["cmd_key"] or "", row["cwd"] or "", row["t_start"] or 0.0,
                                                    now or time.time())
        except Exception:  # noqa: BLE001 - a display detail never hides the receipt
            path = None
    if path is None:
        return None
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - PROGRESS_TAIL_BYTES))
            data = f.read()
            mtime = os.fstat(f.fileno()).st_mtime
    except OSError:
        return {"file": path, "line": None, "age_s": None}
    lines = [ln.strip() for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
    line = redact(lines[-1]) if lines else ""
    if len(line) > PROGRESS_LINE_CHARS:
        line = line[:PROGRESS_LINE_CHARS] + "…"
    return {"file": path, "line": line, "age_s": round(max(0.0, (now or time.time()) - mtime), 1)}


def progress_text(progress: dict | None) -> str:
    if not progress:
        return ""
    if progress["line"] is None:
        return f"progress file not written yet: {progress['file']}"
    age = progress["age_s"]
    when = "just now" if age < 90 else f"{int(age // 60)} min ago" if age < 5400 else f"{age / 3600:.1f} h ago"
    return f"progress: {progress['line'] or '(empty file)'} (written {when}; {progress['file']})"


def junit_counts(con, row) -> dict | None:
    """Per-outcome JUnit test counts of a finished run, or None when none were imported. Passing tests are kept for
    store.PASS_KEEP_DAYS only, so an older run shows no counts rather than a partial one."""
    if row["outcome"] in ("running", None) or not row["t_end"] or time.time() - row["t_end"] > store.PASS_KEEP_DAYS * 86400:
        return None
    try:
        meta = con.execute("SELECT ingest_status FROM run_meta WHERE run_id=?", (row["id"],)).fetchone()
        if meta is None or meta["ingest_status"] != "complete":
            return None
        counts = {r[0]: r[1] for r in con.execute("SELECT outcome, COUNT(*) FROM tests WHERE run_id=? GROUP BY outcome",
                                                  (row["id"],))}
    except sqlite3.Error:
        return None
    return counts or None


def _machine_slot_ahead(row) -> str | None:
    """Who is ahead when this receipt's runner waits for the machine slot (its live ticket in the queue), else None."""
    try:
        from . import machine_slot

        return machine_slot.queue_text(row["pid"])
    except Exception:  # noqa: BLE001 - a display detail never hides the receipt
        return None


def _wait_reason(row, live: bool | None) -> str:
    if row["source"] != "run":
        return "unknown"
    if _cancelling(row):
        return "cancellation_pending"
    if _starting(row):
        return "runner_starting"
    return "runner_active" if live is True else "unknown"


def wait_reason_text(reason: str, ahead: str = "", *, progress: bool = False) -> str:
    if reason == "runner_active" and progress:
        return "The check runner is alive."
    if reason == "machine_slot":
        return ("The check has not started: it waits for the machine slot (heavy checks run one at a time on this "
                f"computer; light checks are not held). {ahead or 'Ahead of it: another heavy run'}.")
    return {
        "runner_active": "The check runner is alive. Progress is unknown: start a long check with `aieff run "
                         "--progress-file <log> -- <command>` (a file the check appends to) to see its last line here.",
        "runner_starting": "Waiting for the check runner to register.",
        "cancellation_pending": "A cancellation request is pending.",
        "unknown": "Wait reason unknown.",
    }[reason]


def _signal_lines(con, run_id: int) -> list[str]:
    try:
        from . import signals

        return signals.note_lines(signals.notes_of(con, run_id))
    except Exception:  # noqa: BLE001 - an older database or a broken note must not hide the receipt
        return []


def render(d: dict, now: float | None = None, own_run: bool = False) -> str:
    """own_run: the caller has just run this check itself, so the receipt is not presented as an earlier run."""
    now = now or time.time()
    head = LABEL.get(d["outcome"], d["outcome"].upper())
    if d["status"] == "running_unconfirmed":
        head = "NO RESULT YET (hook-recorded; the client may not report its end, e.g. a command moved to the background)"
    reason = d.get("outcome_reason")
    how = f" ({d['how']})" if d["how"] and d["outcome"] in ("pass", "fail", "unknown", "interrupted") else ""
    if reason == "no_final_summary":
        how = ""  # The outcome reason restates this exact verdict evidence.
    measured = d.get("measurement")
    if measured and measured["fail"] > 0:
        total = measured["pass"] + measured["fail"]
        head = f"finished (measurement): {measured['fail']} of {total} criteria not met"
        how = ""
    elif measured and measured["pass"] > 0:
        how += f" (measurement: {measured['pass']} of {measured['pass']} criteria met)"
    state = d.get("state") or state_word(d)
    if state == "QUEUED":
        head = "QUEUED (not started yet: it waits for the machine slot)"
    if state in ("RUNNING", "QUEUED", "NO_RESULT_YET"):
        how += "; exit code 3 means no result yet, not a failure"
    elif state == "STALE":
        how += "; STALE: it does not describe the current files (exit code 4, not a failure)"
    lines = [f"[AIEFFICIENCY] check #{d['id']}: {head}{how}"]
    counts = d.get("junit_counts")
    if counts:
        shown = ", ".join(f"{counts[k]} {word}" for k, word in
                          (("pass", "passed"), ("fail", "failed"), ("skip", "skipped")) if counts.get(k))
        lines.append(f"run outcome: {LABEL.get(d['outcome'], d['outcome'].upper())}; JUnit: {shown or 'no tests'} "
                     "(reuse validity is a separate line below)")
    if reason:
        lines.append(_OUTCOME_REASON_TEXT[reason])
    if d.get("expected_red"):
        evidence = d.get("expected_red_note")
        lines.append(f"Marked as expected red: {evidence}" if evidence else "Marked as expected red.")
    lines.append(f"command: {d['command']}   (in {d['cwd']})")
    if d["label"] or d["scope"]:
        lines.append("label/scope: " + " | ".join(x for x in (d["label"], d["scope"]) if x))
    by = f"{d['by']['client'] or '?'}" + (f" session {d['by']['session'][:8]}" if d["by"]["session"] else "")
    if d["by"]["agent"]:
        by += f" subagent {d['by']['agent'][:8]}"
    if d["outcome"] == "running":
        lines.append(f"started {_ago(d['started'], now)} by {by}, running {_dur((now - d['started']) * 1000)}")
        lines.append(wait_reason_text(d["wait_reason"], d.get("machine_slot", ""), progress=bool(d.get("progress"))))
        if progress := progress_text(d.get("progress")):
            lines.append(progress)
    else:
        lines.append(f"ran {_ago(d['started'], now)}, took {_dur(d['duration_ms'])}, by {by}"
                     + (" in the background" if d["background"] else ""))
        if text := load_text(d.get("load")):
            lines.append(text)
    lines.append(f"project state at start: {d['project_state_at_start']}")
    v = d["validity"]
    word = {"holds": "HOLDS for the current files", "changed_since": "does NOT describe the current files",
            "changed_during": "does not describe a single state", "unknown": "validity unknown",
            "env_changed": "does NOT describe the current environment",
            "running": "", "not_applicable": ""}[v["state"]]
    if v["state"] == "unknown" and PROJECT_RECEIPT_NOTE in d["note"]:
        # The project's receipt confirms this run's verdict; only reuse for the current files stays unverified.
        lines.append("result confirmed by the project receipt of this run (note below); whether it holds for the "
                     f"current files is unverified: {v['detail']}")
    elif word:
        lines.append(f"result {word}: {v['detail']}")
    if v["state"] == "unknown" and any(gap in v["detail"] for gap in NAMED_INPUT_GAPS):
        # In one project 23 probe runs over a data folder ended "validity unknown" with only `--force` known to agents.
        lines.append("To make the next receipt of this check checkable, name that file or folder: `aieff run --input "
                     "<path> -- <command>` (repeatable; its content is hashed into the receipt). Keep `--force` when "
                     "the check also depends on something not on disk (a service, a model, the network).")
    if d["note"]:
        lines.append(f"note: {d['note']}")
    if d["log"]:
        lines.append(f"log: {d['log']}")
    if d["tail"]:
        lines.append("last lines:\n" + d["tail"])
    lines += d.get("signals") or []
    if d["outcome"] == "pass" and v["state"] == "holds" and not own_run:
        lines.append("This is the receipt of that run, not a new run: when you rely on it, say which run it was "
                     "(id, when, by whom).")
    just_ended = bool(d.get("ended")) and 0 <= now - float(d["ended"]) <= 300
    if (own_run or just_ended) and d["outcome"] == "fail" and not d.get("expected_red") and (d.get("duration_ms") or 0) >= 60_000:
        from . import messages

        lines.append(
            f"If this long red check was intentional (TDD red step, new rule test), run "
            f"`{messages.aieff()} mark expected-red {d['id']} --note \"<why>\"` within 5 min so the speed advisor "
            "leaves it alone (never mark a defect or flaky test); otherwise rerun the exact failed tests on this tree "
            "before another full run."
        )
    return "\n".join(lines)


# fingerprint.input_gap notes that `aieff run --input` resolves: the command names a path the snapshot does not cover.
NAMED_INPUT_GAPS = ("command names a Git-ignored input", "command names an input excluded by the project snapshot",
                    "command names an input outside the project")


def exit_for(d: dict) -> int:
    if d["outcome"] == "running":
        return EXIT["running"]
    if d["outcome"] == "fail":
        return EXIT["fail"]
    if d["outcome"] == "pass":
        # A PASS whose validity is merely unknown is still a pass (its text says "validity unknown"); 4 only when the
        # receipt is known not to describe the current files or environment.
        stale = d["validity"]["state"] in ("changed_since", "env_changed", "changed_during")
        return EXIT["stale"] if stale else EXIT["pass"]
    return EXIT["other"]


def exit_for_all(items: list[dict]) -> int:
    """One exit code for several receipts: fail 1, then lost/interrupted/unproven 5, running 3, stale 4, pass 0."""
    codes = {exit_for(d) for d in items}
    return next(code for code in _EXIT_PRECEDENCE if code in codes)


def find(con, run_id: int | None = None, project_dir: str | None = None, command: str | None = None,
         running_only: bool = False):
    if run_id:
        return con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    from . import fingerprint
    from .paths import project_id

    root, _ = fingerprint.resolve_root(project_dir or os.getcwd())
    sql, args = "SELECT * FROM runs WHERE project=?", [project_id(root)]
    if running_only:
        # Only `aieff run` checks can be awaited: a hook-recorded start may never get its end event (a command the
        # user rejected, or one Codex moved to a background session).
        sql += " AND outcome='running' AND source='run'"
    if command:
        sql += " AND (cmd_key LIKE ? OR loose_key LIKE ?)"
        like = f"%{command.strip()}%"
        args += [like, like]
    sql += " ORDER BY t_start DESC, id DESC LIMIT 1"
    newest_closed = None
    while (row := con.execute(sql, args).fetchone()) is not None:
        if not running_only:
            return row
        row = mark_lost_if_dead(con, row)
        if row is not None and row["outcome"] == "running":
            return row
        if newest_closed is None:
            newest_closed = row
    return newest_closed


# --- waiting and cancelling ----------------------------------------------------------------------

def wait(con, ids: list[int], timeout_s: float, any_done: bool = False) -> tuple[list, bool]:
    """Wait for a terminal receipt, using the runner's handle when available.

    Re-read the receipts between waits because a terminal write can precede process exit.
    """
    deadline = time.monotonic() + max(0.0, timeout_s)
    step = 0.2
    while True:
        rows = [mark_lost_if_dead(con, con.execute("SELECT * FROM runs WHERE id=?", (i,)).fetchone()) for i in ids]
        if any(r is None for r in rows):
            raise KeyError(f"no check with id {ids[[r is None for r in rows].index(True)]}")
        pending = [r for r in rows if r["outcome"] == "running"]
        if not pending or (any_done and len(pending) < len(rows)):
            return rows, True
        left = deadline - time.monotonic()
        if left <= 0:
            return rows, False
        tracked = [r for r in pending if r["source"] == "run" and r["pid"] and not r["cancel_requested"]]
        if tracked and (len(pending) == 1 or (not any_done and len(tracked) == len(pending))):
            r = tracked[0]
            if procwin.wait_exit(r["pid"], r["pid_created"], min(left, 2.0), created_ticks=r["runner_created_ticks"]):
                time.sleep(min(left, 0.05))
            continue
        time.sleep(min(step, max(0.0, left)))
        step = min(step * 1.5, 3.0)


CANCEL_GRACE_S = 120


def cancel(con, run_id: int, by: str) -> dict:
    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise KeyError(f"no check with id {run_id}")
    if row["outcome"] != "running":
        return {"id": run_id, "cancelled": False, "note": f"already {row['outcome']}"}
    if row["source"] != "run" or not row["pid"]:
        return {"id": run_id, "cancelled": False, "note": "no tracked runner to stop"}
    if row["pid_created"] is None or not procwin.IS_WIN:
        return {"id": run_id, "cancelled": False, "note": "runner process identity cannot be established"}
    pending = row["cancel_requested"]
    if _cancelling(row):
        return {"id": run_id, "cancelled": False, "note": "another cancellation is in progress"}
    from uuid import uuid4

    intent = f"{time.time()}:{uuid4().hex}"
    reserved = con.execute("UPDATE runs SET cancel_requested=? WHERE id=? AND outcome='running' AND cancel_requested IS ?",
                           (intent, run_id, pending)).rowcount
    if not reserved:
        return {"id": run_id, "cancelled": False, "note": "receipt changed before cancellation could start"}
    stopped = False
    try:
        stopped = procwin.terminate(row["pid"], row["pid_created"]) and procwin.wait_exit(
            row["pid"], row["pid_created"], 10)
        if stopped:
            store.write_retry(con, "UPDATE runs SET outcome='interrupted', t_end=?, verdict='cancelled', note=?, "
                              "cancel_requested=NULL WHERE id=? AND outcome='running' AND cancel_requested=?",
                              (time.time(), f"cancelled by {by}", run_id, intent))
    finally:
        store.write_retry(con, "UPDATE runs SET cancel_requested=NULL WHERE id=? AND cancel_requested=?", (run_id, intent))
    final = con.execute("SELECT outcome, verdict FROM runs WHERE id=?", (run_id,)).fetchone()
    if stopped and tuple(final) == ("interrupted", "cancelled"):
        return {"id": run_id, "cancelled": True}
    note = f"already {final['outcome']}" if final["outcome"] != "running" else "could not confirm runner stopped"
    return {"id": run_id, "cancelled": False, "note": note}


# --- running ----------------------------------------------------------------------------------

class RunSpec:
    def __init__(self, argv: list[str], cwd: str, shell: bool = False, label: str = "", scope: str = "",
                 timeout_s: float = 0.0, background: bool = False, live: bool = False, heavy: bool = False,
                 expect_s: float = 0.0, inputs: tuple[str, ...] = (), progress_file: str = ""):
        self.argv, self.cwd, self.shell = argv, os.path.abspath(cwd), shell
        # `--progress-file`: a file the check appends progress to; `aieff result` and `aieff wait` show its last line
        self.progress_file = os.path.abspath(os.path.join(self.cwd, progress_file)) if progress_file else ""
        from . import fingerprint

        self.inputs = fingerprint.normalize_named(inputs, self.cwd)  # `--input` paths, absolute
        self.label, self.scope, self.timeout_s = label, scope, timeout_s
        self.background, self.live, self.heavy = background, live, heavy
        self.expect_s = expect_s  # `--expect` minutes in seconds: declared run time when the command has no history
        self.display = " ".join(argv) if shell else display_command(argv)


def keys_for(display: str) -> tuple[str, str, bool, str]:
    key = redact(display)
    base, windowed = classify.window_base(classify.command_key(key))
    argv = classify.simple_argv(base)
    loose = display_command(list(classify._safe_runner_flags(argv))) if argv else base
    return key, base, windowed, loose


def _identity(values, cwd: str, mode: str) -> str:
    data = json.dumps([RECEIPT_VERSION, mode, cwd_key(cwd), values], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def shell_rewrites_argv(argv: tuple[str, ...], tool_name: str = "") -> bool:
    """Git Bash (the Claude Bash tool on Windows) removes backslash escapes and rewrites POSIX paths (/e/x into E:/x)
    before a Windows program sees its arguments, so the same text is another argv there than in PowerShell (also the
    Codex shell on Windows), cmd or a direct call. Elsewhere simple_argv already refuses backslashes
    and a POSIX path is literal."""
    if os.name != "nt" or tool_name.lower() != "bash":
        return False
    return any("\\" in arg or arg.startswith("/") or "=/" in arg for arg in argv)


def command_identity(display: str, cwd: str, argv: tuple[str, ...] | None = None, mode: str = "raw",
                     tool_name: str = "") -> str | None:
    """tool_name: the client tool that runs a raw text (Bash, PowerShell ...); it matters only where that shell
    changes the words (shell_rewrites_argv), so a receipt stays shared across shells that pass the same argv."""
    # A masked argument cannot be reconstructed for another invocation. Keep its history only.
    if redact(display) != display or sensitive_values(argv or ()):
        return None
    if mode == "raw":
        argv = classify.simple_argv(display)
        if argv and shell_rewrites_argv(argv, tool_name):
            argv, mode = None, "raw:bash"
        elif argv:
            mode = "direct"  # A literal external command carries these exact argv boundaries.
    values = classify._safe_runner_flags(argv) if argv else display
    return _identity(values, cwd, mode)


def window_shell(tool_name: str) -> str:
    """The shell family that runs a client tool's text, for its summary windows: Claude `Bash` is Git Bash on Windows,
    `PowerShell` is PowerShell, and Codex (detectors.shell_tool gives "codex") runs pwsh.exe on Windows and bash
    elsewhere; a Codex call that names its shell gets "Bash", "PowerShell" or "shell:<name>" from shell_tool; "" when
    unknown."""
    name = tool_name.lower()
    if name == "codex":
        return "powershell" if os.name == "nt" else "bash"
    return {"bash": "bash", "powershell": "powershell"}.get(name, "")


def window_variant_base(command: str, tool_name: str = "") -> str | None:
    """A direct check behind an output window that keeps its summary in view (`python -m pytest -q 2>&1 | tail -n 5`):
    the check itself, which the hooks match like the bare command. None otherwise.
    tool_name: the client tool that runs the text (detectors.shell_tool); a window counts only in the shell where it
    works, and an unknown tool keeps every window."""
    base = classify.summary_window_base(command, window_shell(tool_name))
    return base if base and classify.simple_argv(base) else None


def hook_identity(command: str, cwd: str, argv: tuple[str, ...] | None, tool_name: str = "") -> str | None:
    """Identity of a command a client tool runs (hooks): an argv call as it is, a text as its shell passes it, a text
    with a summary-keeping window as the check behind the window."""
    if argv is not None:
        return command_identity(command, cwd, argv, "direct")
    return command_identity(window_variant_base(command, tool_name) or command, cwd, None, "raw", tool_name)


def plan_identities(command: str, cwd: str) -> set[str]:
    return {key for key in (command_identity(command, cwd), command_identity(command, cwd, mode="shell")) if key}


def sensitive_values(argv: tuple[str, ...]) -> tuple[str, ...]:
    found = []
    for i, arg in enumerate(argv):
        if not arg.startswith("-"):
            continue
        name, eq, value = arg.partition("=")
        probe = f"{name}=aieff-mask-probe"
        if redact(probe) != probe:
            secret = value if eq else argv[i + 1] if i + 1 < len(argv) else ""
            if secret:
                found.append(secret)
    return tuple(found)


def _mask_values(text: str, values: tuple[str, ...]) -> str:
    for value in values:
        text = text.replace(value, "<redacted>")
    return redact(text)


# A direct call of a known runner without any declaration in the
# project is treated as declared with no extra files and with the variables below, each hashed with its value or as
# absent. They change what the runner collects, imports or how it judges, though no project file shows it:
#  - all runners: CI (jest/playwright/pytest plugins switch modes), TZ and LANG/LC_ALL (time and locale dependent tests);
#  - Python: PYTEST_ADDOPTS (extra options), PYTEST_PLUGINS / PYTEST_DISABLE_PLUGIN_AUTOLOAD (plugin set),
#    PYTHONPATH / PYTHONHOME / PYTHONSAFEPATH / PYTHONNOUSERSITE / PYTHONUSERBASE (module lookup), PYTHONOPTIMIZE
#    (-O strips asserts), PYTHONWARNINGS / PYTHONDEVMODE (warnings as errors), PYTHONHASHSEED (set order),
#    PYTHONUTF8 / PYTHONLEGACYWINDOWSFSENCODING (encoding errors), PYTHONINTMAXSTRDIGITS (int parsing limit),
#    PYTHONCASEOK / PYTHONPLATLIBDIR (imports), PYTHONWARNDEFAULTENCODING / PYTHONASYNCIODEBUG (warnings, debug mode),
#    PYTHONBREAKPOINT, PYTHON_GIL; uv also UV_* (environment, index and Python selection) and the content of the
#    UV_ENV_FILE files. A pytest mode that reads .pytest_cache (--lf, --sw ...) in PYTEST_ADDOPTS, `-o addopts=` or an
#    ini file's addopts turns built-in reuse off like the same option on the command line: the cache
#    is not hashed, since a pass after a failure rewrites it and would void every such receipt.
#    PYTHONIOENCODING counts by what it does (fingerprint.python_stdio, 1.5.4): the Claude Code PowerShell tool sets
#    utf-8:surrogateescape, the UTF-8 mode default, while the hook process never has it; ascii does change what
#    a child process can print;
#  - Node: NODE_OPTIONS (flags, --require), NODE_PATH (module lookup), NODE_ENV (configuration); npm also NPM_CONFIG_*;
#  - Cargo: CARGO_* (profiles, target, features through config), RUSTFLAGS / RUSTDOCFLAGS / RUSTC / RUSTC_WRAPPER /
#    RUSTUP_TOOLCHAIN (another compiler or flags), RUST_TEST_THREADS (parallel tests), RUST_MIN_STACK (stack size).
# The hook sees the client's environment, not a variable set inside the command (`A=1 pytest` is not a direct call);
# other external state (network, databases, services) stays outside, as the hold text says (`aieff run --force`).
_COMMON_ENV = ("CI", "TZ", "LANG", "LC_ALL")
_PYTHON_ENV = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTHONPATH", "PYTHONHOME",
               "PYTHONSAFEPATH", "PYTHONNOUSERSITE", "PYTHONUSERBASE", "PYTHONOPTIMIZE", "PYTHONWARNINGS",
               "PYTHONDEVMODE", "PYTHONHASHSEED", "PYTHONUTF8", "PYTHONLEGACYWINDOWSFSENCODING", "PYTHONINTMAXSTRDIGITS",
               "PYTHONCASEOK", "PYTHONPLATLIBDIR", "PYTHONWARNDEFAULTENCODING", "PYTHONASYNCIODEBUG", "PYTHONBREAKPOINT",
               "PYTHON_GIL")
_NODE_ENV = ("NODE_OPTIONS", "NODE_PATH", "NODE_ENV")
_CARGO_ENV = ("RUSTFLAGS", "RUSTDOCFLAGS", "RUSTC", "RUSTC_WRAPPER", "RUSTUP_TOOLCHAIN", "RUST_TEST_THREADS",
              "RUST_MIN_STACK")
DEFAULT_ENV = {"pytest": (_PYTHON_ENV, ()), "unittest": (_PYTHON_ENV, ()), "uv": (_PYTHON_ENV, ("UV_",)),
               "node": (_NODE_ENV, ()), "npm": (_NODE_ENV, ("NPM_CONFIG_",)), "cargo": (_CARGO_ENV, ("CARGO_",)),
               # The run_checks runner passes its whole environment to pytest, runs ruff, and npm in ui/ with --ui. A
               # project whose runner also reads settings of its own declares those variables in [[checks.inputs]].
               "run_checks": ((*_PYTHON_ENV, *_NODE_ENV), ("NPM_CONFIG_", "RUFF_"))}
# pytest options that read the cache of an earlier run (.pytest_cache is outside the fingerprint) or never end.
_STATEFUL_PYTEST = {"--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--sw", "--stepwise",
                    "--sw-skip", "--stepwise-skip", "--sw-reset", "--stepwise-reset", "--cache-clear"}
_STATEFUL_TEXT = lazy_pattern(r"(?<![\w-])(?:" + "|".join(sorted(map(re.escape, _STATEFUL_PYTEST))) + r")(?![\w-])")
# Where pytest finds addopts: the first of these in the folder of its path arguments or above it (a -c file too).
_PYTEST_INI = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
_UV_RUN_FLAGS = {"--no-sync", "--frozen", "--locked", "--offline"}


def _program_name(word: str) -> str:
    name = os.path.basename(word.replace("\\", "/")).lower()
    for suffix in (".exe", ".cmd", ".bat"):
        name = name.removesuffix(suffix)
    return name


def default_runner(argv: tuple[str, ...]) -> str | None:
    """The known runner of a direct call (pytest, unittest, uv, cargo, npm, node, run_checks), or None."""
    runner, never_reused = runner_mode(argv)
    return None if never_reused else runner


def runner_mode(argv: tuple[str, ...]) -> tuple[str | None, str]:
    """(The known runner of a direct call or None, why its result is never reused or ""). The reason holds for any
    declaration, `aieff run --input` included: the input is state the snapshot does not see."""
    if not argv:
        return None, ""
    invocation = classify.parse_run_checks("", os.curdir, tuple(argv))
    if invocation is not None:
        # --python runs pytest in an interpreter that the signature of the launching one does not cover. --changed
        # plans from the newest full_*.junit.xml of the shared receipt store (any full run in any copy changes it):
        # by its times the run stays on the selection (slow-marked tests included) or becomes `-m "not slow"`.
        # The runner's own --force asks for a fresh run ("do not reuse a receipt"): a declaration would let
        # `aieff run` hand back an earlier receipt instead.
        unseen = any(_run_checks_option(invocation.args, option) for option in ("--python", "--changed", "--force"))
        return "run_checks", "run_checks --python, --changed or --force is never reused" if unseen else ""
    head, args = _program_name(argv[0]), list(argv[1:])
    if any(a in ("--watch", "--watchAll") for a in args):
        return None, "a watch mode is never reused"
    if head == "uv":
        rest = _uv_rest(args)
        inner, why = runner_mode(tuple(rest)) if rest else (None, "")
        return ("uv", why) if inner in ("pytest", "unittest") else (None, "")
    if head == "cargo":
        return ("cargo" if args[:1] == ["test"] else None), ""
    if head == "npm":
        return ("npm" if args[:1] == ["test"] or args[:2] == ["run", "test"] else None), ""
    if head == "node":
        return ("node" if args[:1] == ["--test"] else None), ""
    if head in ("pytest", "py.test"):
        runner, rest = "pytest", args
    elif classify._PYTHON.fullmatch(head):
        pos = classify._python_target(args)
        if args[pos:pos + 1] != ["-m"] or len(args) <= pos + 1 or args[pos + 1] not in ("pytest", "unittest"):
            return None, ""
        runner, rest = args[pos + 1], args[pos + 2:]
    else:
        return None, ""
    # `-o addopts=--lf` and `-oaddopts=--lf` carry the option inside a value.
    if runner == "pytest" and any(w in _STATEFUL_PYTEST for a in rest for w in a.replace("=", " ").split()):
        return runner, "a pytest option that reads .pytest_cache is never reused"
    return runner, ""


def _uv_rest(args: list[str]) -> list[str]:
    rest = args[1:] if args[:1] == ["run"] else []
    while rest and rest[0] in _UV_RUN_FLAGS:
        rest = rest[1:]
    return rest


def _pytest_args(direct: tuple[str, ...]) -> list[str]:
    """The words after pytest itself (`pytest ...`, `python -m pytest ...`, `uv run [flags] pytest ...`)."""
    words = list(direct)
    for i, word in enumerate(words):
        if _program_name(word) in ("pytest", "py.test") or word == "pytest" and i and words[i - 1] == "-m":
            return words[i + 1:]
    return []


def _pytest_config_files(args: list[str], cwd: str) -> list[str]:
    """Files pytest may take addopts from: a -c/--config-file file, and the ini candidates of the folder of every path
    argument and of cwd, each up to the filesystem root (pytest starts at the common folder of its path arguments and
    climbs past the project root; reading every candidate errs on the safe side)."""
    files, starts = _pytest_starts(args, cwd)
    seen = set()
    for here in starts:
        while os.path.normcase(here) not in seen:
            seen.add(os.path.normcase(here))
            files += [os.path.join(here, name) for name in _PYTEST_INI]
            parent = os.path.dirname(here)
            if parent == here:
                break
            here = parent
    return files


def _pytest_starts(args: list[str], cwd: str) -> tuple[list[str], list[str]]:
    """(The -c/--config-file files, the folders pytest may start its configuration search from: cwd and the folder of
    every path argument)."""
    files, starts = [], [os.path.abspath(cwd)]
    for i, a in enumerate(args):
        value = None
        if a in ("-c", "--config-file") and i + 1 < len(args):
            value = args[i + 1]
        elif a.startswith("--config-file="):
            value = a.split("=", 1)[1]
        elif a.startswith("-c") and not a.startswith("--") and len(a) > 2:
            value = a[2:]
        if value:
            files.append(os.path.join(cwd, value))
        elif not a.startswith("-"):
            path = os.path.join(cwd, a.split("::", 1)[0])
            if os.path.isdir(path):
                starts.append(os.path.abspath(path))
            elif os.path.isfile(path):
                starts.append(os.path.dirname(os.path.abspath(path)))
    return files, starts


_PYTEST_SECTION = {"pyproject.toml": lazy_pattern(r"^\s*\[tool\.pytest(?:\.ini_options)?\]", re.MULTILINE),
                   "tox.ini": lazy_pattern(r"^\s*\[pytest\]", re.MULTILINE),
                   "setup.cfg": lazy_pattern(r"^\s*\[tool:pytest\]", re.MULTILINE)}


def _pytest_config_outside(args: list[str], cwd: str, root: str) -> str:
    """The configuration file outside the project root that pytest would take, or "". pytest uses the first candidate
    with a pytest section upward from its start folder (else the first pyproject.toml) for addopts, its rootdir and the
    conftest.py files below that folder; the snapshot covers the project root only (a repository
    without its own pytest configuration inside a folder with one reused a pass after the outer pytest.ini changed)."""
    inside = os.path.normcase(os.path.abspath(root)).rstrip("\\/") + os.sep
    explicit, starts = _pytest_starts(args, cwd)
    if explicit:  # -c: pytest takes that file and searches no further
        return next((f for f in explicit if not (os.path.normcase(os.path.abspath(f)) + os.sep).startswith(inside)), "")
    for start in starts:
        here, fallback = start, None
        while True:
            found = None
            for name in _PYTEST_INI:
                path = os.path.join(here, name)
                if not os.path.isfile(path):
                    continue
                if fallback is None and name == "pyproject.toml":
                    fallback = path
                section = _PYTEST_SECTION.get(name)
                try:
                    if section is not None:
                        with open(path, encoding="utf-8", errors="replace") as f:
                            if not section.search(f.read(1 << 20)):
                                continue
                except OSError:
                    pass  # unreadable: on the safe side, it may be the one
                found = path
                break
            parent = os.path.dirname(here)
            if found or parent == here:
                break
            here = parent
        if found and not (os.path.normcase(os.path.abspath(found)) + os.sep).startswith(inside):
            return found
        if not found and fallback and not (os.path.normcase(os.path.abspath(fallback)) + os.sep).startswith(inside):
            # A pyproject.toml without a pytest section carries no options; it only moves the conftest.py search up
            # to its folder (pytest's confcutdir), so only a conftest.py between it and the project counts.
            here, top = os.path.dirname(os.path.abspath(root)), os.path.normcase(os.path.dirname(os.path.abspath(fallback)))
            while True:
                if os.path.isfile(conftest := os.path.join(here, "conftest.py")):
                    return conftest
                if os.path.normcase(here) == top or os.path.dirname(here) == here:
                    break
                here = os.path.dirname(here)
    return ""


def _pytest_reads_cache(direct: tuple[str, ...], runner: str, cwd: str, root: str) -> str:
    """Why a built-in pytest declaration does not apply: a cache-reading mode outside the command line."""
    if runner == "run_checks":
        # The runner starts pytest in the selected root with its environment, on its --tests paths or the whole suite.
        invocation = classify.parse_run_checks("", cwd, direct)
        args, cwd = [a for a in (invocation.args if invocation else ()) if not a.startswith("-")], root
    elif runner == "uv" and default_runner(tuple(_uv_rest(list(direct[1:])))) != "pytest" or runner not in ("pytest", "uv"):
        return ""
    else:
        args = _pytest_args(direct)
    if _STATEFUL_TEXT.search(os.environ.get("PYTEST_ADDOPTS", "")):
        return "PYTEST_ADDOPTS selects a pytest mode that reads .pytest_cache"
    if outside := _pytest_config_outside(args, cwd, root):
        return f"pytest takes its configuration from {outside}, outside the project"
    for path in _pytest_config_files(args, cwd):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read(1024 * 1024)
        except OSError:
            continue
        # Whole-line comments say nothing; any other mention counts, on the safe side.
        text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", ";")))
        if "addopts" in text and _STATEFUL_TEXT.search(text):
            return f"{path} adds a pytest option that reads .pytest_cache"
    return ""


def _default_inputs(cfg, direct: tuple[str, ...] | None):
    """The built-in declaration (reuse without [[checks.inputs]]), or None (declarations present, opted out, not a known runner)."""
    if not direct or cfg.check_inputs or not cfg.default_inputs:
        return None
    runner = default_runner(direct)
    if runner is None:
        return None
    if runner == "uv" and (os.environ.get("UV_WORKING_DIR") or os.environ.get("UV_PROJECT")):
        return None  # uv runs the project of another folder
    names, prefixes = DEFAULT_ENV[runner]
    found = {key.upper() if os.name == "nt" else key for key in os.environ
             if prefixes and key.upper().startswith(prefixes)}
    return config.CheckInputs(tuple(direct), ".", (), (), tuple(sorted({*_COMMON_ENV, *names, *found})), runner)


def _builtin_files(runner: str, cwd: str) -> tuple[str, ...]:
    """Absolute paths that a built-in declaration hashes with their content or as absent."""
    out = set()
    if runner == "uv":
        out.update(os.path.normcase(os.path.abspath(os.path.join(cwd, p)))
                   for p in os.environ.get("UV_ENV_FILE", "").split())
    return tuple(sorted(out))


def _declared_inputs(cfg, root: str, cwd: str, identity: str | None,
                     invocation: classify.RunChecksInvocation | None = None):
    """The one declaration of this command. invocation: the literal run_checks call with a selected --root; a
    declaration written without --root then covers it, so one committed declaration serves every linked worktree."""
    if not identity:
        return None
    selected = invocation if invocation is not None and invocation.target is not None else None
    matches = []
    for entry in cfg.check_inputs:
        here = _same_dir(os.path.join(root, entry.cwd), cwd)
        if not here and entry.cwd != ".":
            continue
        declared = classify.parse_run_checks(display_command(entry.argv), cwd, entry.argv)
        if command_identity(display_command(entry.argv), cwd, entry.argv, "direct") == identity:
            runner_call = declared
        elif selected is not None and declared is not None and declared.target is None \
                and declared.input_argv == selected.input_argv:
            runner_call = selected  # The worktree path is the one word a committed declaration cannot know.
        else:
            continue
        # A root declaration also covers its run_checks launched from another worktree with a hashed runner.
        if here or _hashed_runner(cwd, runner_call, root):
            matches.append(entry)
    return matches[0] if len(matches) == 1 else None


def _run_checks_test_input(arg: str, cwd: str, root: str) -> str:
    # the project runner gives the selected copy priority, and accepts a launch-relative path when it only exists there.
    prefix = ""
    flag, eq, value = arg.partition("=")
    if flag in classify._RUN_CHECKS_TESTS and eq:
        prefix, arg = flag + eq, value
    path, sep, node = arg.partition("::")
    if not path or os.path.isabs(path) or path.startswith(("http://", "https://")):
        return prefix + arg
    in_root = os.path.join(root, path)
    if not os.path.exists(in_root) and os.path.exists(os.path.join(cwd, path)):
        return prefix + arg
    return prefix + in_root + sep + node


def _hashed_runner(cwd: str, invocation: classify.RunChecksInvocation | None, root: str) -> str | None:
    """The scripts/ folder of a run_checks runner in another worktree of the selected repository, or None.
    the project runner launches its main copy's scripts/run_checks.py with --root <linked worktree>: the
    runner reads everything else from the selected root, so its own folder's *.py files are the extra input."""
    from . import fingerprint

    if invocation is None or invocation.target is None:
        return None
    folder = os.path.dirname(invocation.script) if invocation.script else os.path.join(cwd, "scripts")
    try:
        rel = os.path.relpath(os.path.realpath(folder), os.path.realpath(root))
    except ValueError:
        rel = os.pardir
    if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
        return None  # Inside the selected worktree: its snapshot already covers the runner.
    return folder if fingerprint.same_git_repository(os.path.dirname(folder), root) else None


def _run_checks_option(args, option: str) -> list[str | None]:
    """Each use of a run_checks option, also abbreviated as argparse allows (`--bas`), with its value (None: none
    follows). Any prefix counts, on the safe side: the runner has one option per such prefix."""
    found: list[str | None] = []
    for i, arg in enumerate(args):
        if arg == "--":
            break
        name, eq, value = arg.partition("=")
        if len(name) > 2 and name.startswith("--") and option.startswith(name):
            found.append(value if eq else args[i + 1] if i + 1 < len(args) else None)
    return found


def _run_checks_tools(invocation: classify.RunChecksInvocation, root: str) -> str | None:
    """What run_checks runs with outside its interpreter and the selected tree; None when it cannot be read.
    ruff, npm and node come from PATH; ui/node_modules is Git-ignored (in linked worktrees a junction to the main
    copy's); hygiene compares with merge-base HEAD master or with --base in every mode, and HEAD is in the snapshot,
    so the commits master and --base name are the rest."""
    from . import fingerprint

    parts = []
    for tool in ("ruff", "npm", "node"):
        found = shutil.which(tool)
        real = os.path.normcase(os.path.realpath(found)) if found else ""
        parts.append(f"{tool}:{real}|{fingerprint._sig(real) if real else 'missing'}")
    modules = os.path.join(root, "ui", "node_modules")
    parts.append(f"ui/node_modules|{fingerprint._sig(os.path.join(modules, '.package-lock.json'))}|"
                 f"{fingerprint._sig(modules)}")
    deadline = time.perf_counter() + fingerprint.EXTERNAL_BUDGET_S
    for folder in sorted(fingerprint._node_external_dirs(os.path.join(root, "ui"))):
        digest = fingerprint._tree_stat_digest(folder, deadline)
        if digest is None:
            return None
        parts.append(f"ext:{os.path.normcase(folder)}|{digest}")
    bases = [value for value in _run_checks_option(invocation.args, "--base") if value is not None]
    if any(value.startswith("-") for value in bases):
        return None
    for rev in ("master", *bases):
        try:
            out = fingerprint._git(root, "rev-parse", "--verify", "-q", rev + "^{commit}")
        except (OSError, subprocess.TimeoutExpired):
            return None
        parts.append(f"rev:{rev}|{out.returncode}|{out.stdout.decode('ascii', 'replace').strip()}")
    return "\n".join(parts)


def _with_runner(fp, folder: str):
    from copy import copy

    from . import fingerprint

    found = fingerprint.runner_digest(folder)
    if found is None:
        return fingerprint.Fingerprint(fp.root, fp.kind, None, note="run_checks runner folder is unreadable or redirected")
    digest, count = found
    combined = copy(fp)
    combined.value = hashlib.sha256(f"{fp.value}\0run_checks runner\0{digest}".encode("ascii")).hexdigest()
    combined.note = "; ".join(filter(None, (fp.note, f"runner {folder}: {count} *.py file(s)")))
    return combined


def _run_checks_input_argv(cwd: str, invocation: classify.RunChecksInvocation,
                           *, root: str | None = None, hashed_runner: bool = False) -> tuple[str, ...] | None:
    av = list(invocation.input_argv)
    if root is not None:
        for pos in invocation.test_inputs:
            av[pos] = _run_checks_test_input(av[pos], cwd, root)
    if invocation.script is not None:
        if hashed_runner:
            del av[len(av) - len(invocation.args) - 1]  # The runner path: its folder is hashed instead.
        return tuple(av)
    # A namespace package may be shadowed elsewhere. Safe-path flags also change module lookup.
    module_index = len(av) - len(invocation.args) - 2
    flags = av[1:module_index]
    if (os.environ.get("PYTHONSAFEPATH") or
            any(arg.startswith("-") and any(flag in arg for flag in "IP") and
                not arg.startswith(("-W", "-X", "-V:")) for arg in flags)):
        return None
    script = os.path.join(cwd, "scripts", "run_checks.py")
    initializer = os.path.join(cwd, "scripts", "__init__.py")
    if not os.path.isfile(script) or not os.path.isfile(initializer):
        return None
    return tuple(av) if hashed_runner else (*av, script, initializer)


def _input_coverage(fp, cfg, cwd: str, command: str, argv: tuple[str, ...] | None, inputs,
                    invocation: classify.RunChecksInvocation | None = None, named: tuple[str, ...] = ()):
    from . import fingerprint

    named_runner = ""
    if named and inputs is None:
        # `aieff run --input` states the command's inputs: the project snapshot plus the named paths. No environment
        # variable counts, as with any declaration without `env`. It adds files; it never lifts a refusal of the
        # built-in declaration (before, `--input` re-enabled reuse of `--lf` and `run_checks --force`).
        runner, never_reused = runner_mode(tuple(argv or ()))
        if never_reused or runner == "uv" and (os.environ.get("UV_WORKING_DIR") or os.environ.get("UV_PROJECT")):
            return fingerprint.Fingerprint(fp.root, fp.kind, None,
                                           note=never_reused or "uv runs the project of another folder"), ""
        named_runner = runner or ""
        inputs = config.CheckInputs(tuple(argv or ()), ".", (), ())

    input_argv = argv
    runner = None
    if invocation and invocation.target:
        runner = _hashed_runner(cwd, invocation, fp.root)
        input_argv = _run_checks_input_argv(cwd, invocation, root=fp.root, hashed_runner=runner is not None)
        if input_argv is None:
            return fingerprint.Fingerprint(fp.root, fp.kind, None, note="run_checks module source is uncertain"), ""
    gap = fingerprint.input_gap(command, cwd, fp.root, fp.kind, cfg.fp_ignore, input_argv, inputs.files if inputs else (),
                                named)
    if gap:
        return fingerprint.Fingerprint(fp.root, fp.kind, None, note=gap), ""
    if fp.value is None:
        return fp, ""
    if runner is not None:
        fp = _with_runner(fp, runner)
        if fp.value is None:
            return fp, ""
    builtin = inputs is not None and bool(inputs.runner)
    if builtin and not fp.git_ignored_complete:
        return fingerprint.Fingerprint(fp.root, fp.kind, None, note="too many Git-ignored entries to check"), ""
    reason = _pytest_reads_cache(inputs.argv, inputs.runner if builtin else named_runner, cwd, fp.root) \
        if builtin or named_runner else ""
    if reason:
        return fingerprint.Fingerprint(fp.root, fp.kind, None, note=reason), ""
    if inputs is None:
        env, note = "", "no unique input declaration for this command and working directory"
    else:
        program = fingerprint.env_signature(command, cwd, fp.root, argv)
        if program and builtin and inputs.runner == "run_checks":
            called = invocation or classify.parse_run_checks("", cwd, inputs.argv)
            tools = _run_checks_tools(called, fp.root) if called else None
            program = hashlib.sha256(f"{program}\0{tools}".encode("utf-8", "surrogateescape")).hexdigest() \
                if tools is not None else ""
        extra = _builtin_files(inputs.runner, cwd) if builtin else ()
        stdio = builtin and inputs.runner in ("pytest", "unittest", "uv", "run_checks")
        env, note = fingerprint.input_signature(program, fp.root, inputs.files, inputs.env, inputs.optional_env, extra,
                                                stdio, named)
    ignored = fp.ignored_digest() if builtin else ""
    if ignored:
        from copy import copy

        # Git-ignored inputs of a built-in declaration: deleted, copied in with an old time or changed while the
        # check ran, they change the value like a tracked file.
        fp = copy(fp)
        fp.value = f"{fp.value}{IGNORED_PART}{ignored}"
    if note:
        from copy import copy

        fp = copy(fp)
        fp.note = f"{fp.note}; {note}" if runner is not None else note
    return fp, env


def snapshot_inputs(root: str, kind: str, cfg, cwd: str, command: str, argv: tuple[str, ...] | None = None,
                    *, shell: bool = False, tool_name: str = "", named: tuple[str, ...] = ()):
    from . import fingerprint

    if not cfg.enabled or cfg.error:
        # Name the error so the agent can fix the file; a disabled project keeps the short note.
        note = f"project configuration unavailable: {cfg.error}" if cfg.error else "project configuration unavailable"
        return fingerprint.Fingerprint(root, kind, None, note=note), ""
    direct = None if shell else argv or classify.simple_argv(command)
    if argv is None and direct and shell_rewrites_argv(direct, tool_name):
        direct = None  # Its real argv is not this text's words: no declaration describes it.
    identity = command_identity(command, cwd, direct, "direct") if direct else None
    invocation, ambiguous = classify._parse_run_checks(command, cwd, argv)
    inputs = _declared_inputs(cfg, root, cwd, identity, invocation) or (_default_inputs(cfg, direct) if identity else None)
    if ambiguous or invocation and invocation.target:
        selected, selected_kind = _run_scope(cwd, invocation, ambiguous)
        if selected_kind != "git" or kind != selected_kind or not _same_dir(root, selected):
            return fingerprint.Fingerprint(root, kind, None, note="effective Git worktree is uncertain or changed"), ""
        if invocation and invocation.script is None and shell and argv is not None:
            return fingerprint.Fingerprint(root, kind, None, note="run_checks module environment is uncertain"), ""
    fp = fingerprint.compute(root, kind, cfg.fp_ignore)
    return _input_coverage(fp, cfg, cwd, command, direct, inputs, invocation, named)


def input_description(fp) -> str:
    return f"{fp.describe()}; {fp.note}" if fp.value and fp.note else fp.describe()


def reusable(con, spec: RunSpec):
    """(earlier passing receipt on this state, identical receipt still running, project info)."""
    from . import detectors
    from .paths import project_id

    eff, command = shell_scope_command(spec.cwd, spec.display) if spec.shell else (spec.cwd, spec.display)
    argv = None if spec.shell else tuple(spec.argv)
    root, kind = run_scope(eff, command, argv, shell=spec.shell)
    cfg = config.load(root)
    safe_display = _mask_values(spec.display, sensitive_values(argv or ()))
    key, base, windowed, loose = keys_for(safe_display)
    ident = command_identity(spec.display, eff, argv, "shell" if spec.shell else "direct")
    fp, env = snapshot_inputs(root, kind, cfg, eff, command, argv, shell=spec.shell, named=spec.inputs)
    project = project_id(root)
    info = {"root": root, "kind": kind, "cfg": cfg, "key": key, "base": base, "windowed": windowed, "loose": loose,
            "fp": fp, "project": project, "env": env, "eff": eff, "identity": ident}
    if not cfg.enabled or not cfg.gate_rerun:
        return None, None, info
    earlier = detectors.latest_reusable(con, project, ident, eff, fp, cfg, time.time(), env)
    return earlier, running_same(con, project, ident, eff, fp.value, env=env), info


def start_record(con, spec: RunSpec, info: dict, actor=None) -> int:
    from . import results
    from .attribution import caller, cli_actor
    from .paths import state_dir

    actor = actor or caller(con, cli_actor(), info["project"], info["eff"], None if spec.shell else tuple(spec.argv))
    fp = info["fp"]
    cur = con.execute(
        "INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, agent, "
        "tool_use_id, fp_pre, fp_desc, t_start, outcome, source, label, scope, bg, env, receipt_version, identity_key, cwd_key, "
        "junit_hint, git_branch,agent_role,surface,task_id,turn_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'running','run',?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (info["project"], info["root"], info["kind"], info.get("eff", spec.cwd), info["key"], info["base"], info["loose"],
         int(info["windowed"]), actor.client, actor.session, actor.agent if actor.agent else "" if actor.call else None, actor.call,
         fp.value, input_description(fp), time.time(),
         redact(spec.label)[:200], redact(spec.scope)[:500], int(spec.background), info["env"], RECEIPT_VERSION,
         info["identity"], cwd_key(info["eff"]), results.junit_hint(spec.argv, spec.cwd) if not spec.shell else None,
         fp.branch, actor.role, actor.surface, actor.task, actor.turn))
    run_id = cur.lastrowid
    out_dir = state_dir() / "out" / info["project"]
    out_dir.mkdir(parents=True, exist_ok=True)
    con.execute("UPDATE runs SET out_file=? WHERE id=?", (str(out_dir / f"run-{run_id}.log"), run_id))
    if spec.progress_file:
        write_progress_pointer(str(out_dir / f"run-{run_id}.log"), spec.progress_file)
    return run_id


def _set_runner(con, run_id: int) -> bool:
    pid = os.getpid()
    ticks = procwin.own_created_ticks()
    cur = store.write_retry(con, "UPDATE runs SET pid=?, pid_created=?, runner_created_ticks=? "
                            "WHERE id=? AND outcome='running' AND cancel_requested IS NULL "
                            "AND (pid IS NULL OR (pid=? AND (runner_created_ticks IS NULL OR runner_created_ticks=?)))",
                            (pid, procwin.created_seconds(ticks), ticks, run_id, pid, ticks))
    return cur.rowcount == 1


class _Pump(threading.Thread):
    """Copy the child's output into the masked log line by line; keep the last lines for live echo."""

    def __init__(self, stream, log_path: str, live: bool, secrets: tuple[str, ...] = ()):
        super().__init__(daemon=True)
        self.stream, self.log_path, self.live = stream, log_path, live
        self.secrets = secrets
        self.written = 0
        self.cut = False
        self.recent: deque[str] = deque(maxlen=200)
        self.cargo_lines: list[str] = []  # every `test result:` line, summed over the whole run

    def run(self):
        from .verdict import CARGO_RESULT

        with open(self.log_path, "ab") as log:
            for raw in iter(self.stream.readline, b""):
                line = _mask_values(raw.decode("utf-8", "replace"), self.secrets)
                if "test result:" in line and CARGO_RESULT.search(line) and len(self.cargo_lines) < 100000:
                    self.cargo_lines.append(line)
                data = line.encode("utf-8", "replace")
                if self.written + len(data) <= LOG_CAP_BYTES:
                    log.write(data)
                    log.flush()
                    self.written += len(data)
                elif not self.cut:
                    log.write(b"\n[... output beyond the log cap was not kept ...]\n")
                    self.cut = True
                self.recent.append(line)
                if self.live:
                    try:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    except (OSError, ValueError):
                        pass


def _read_tail(path: str, nbytes: int) -> str:
    try:
        with open(path, "rb") as f:
            size = os.path.getsize(path)
            f.seek(max(0, size - nbytes))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _final_redact(path: str) -> None:
    try:
        if os.path.getsize(path) > FINAL_REDACT_MAX:
            return
        with open(path, "rb") as f:
            text = f.read().decode("utf-8", "replace")
        masked = redact(text)
        if masked != text:
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(masked.encode("utf-8", "replace"))
            os.replace(tmp, path)
    except OSError:
        pass


def execute(con, run_id: int, spec: RunSpec) -> dict:
    """Run the check of receipt `run_id` here and complete the receipt. The runner joins a kill-on-close job
    first, so whatever ends this process also ends the check's process tree. A heavy check first waits for the
    machine slot (machine_slot.py); its duration counts from the start of the check, after the wait."""
    claimed = _set_runner(con, run_id)
    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise ValueError(f"no such check #{run_id}")
    if not claimed:
        return describe(con, row)
    job = procwin.OwnJob()
    what, trusted = exec_spec(spec.argv, spec.shell, spec.cwd)
    log_path = row["out_file"]
    with open(log_path, "wb"):
        pass
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cfg_start = config.load(row["root"])
    argv = None if spec.shell else tuple(spec.argv)
    decision: dict = {}  # the slot record of this run (record_slot_run), filled by _take_machine_slot
    try:
        from . import machine_slot

        # Only a check that may take the slot reads the repository's history when its own folder has too little.
        candidate = machine_slot.slot_class(spec.display, argv, spec.cwd, cfg_start, heavy=spec.heavy) is not None
    except Exception:  # noqa: BLE001 - classification must never stop the check
        candidate = False
    history = green_median(con, row, int(getattr(cfg_start, "slot_min_runs", 3)) if candidate else 0)
    try:
        slot, slot_note = _take_machine_slot(run_id, spec, cfg_start, history, decision)
    except _SlotStop as stop:
        store.write_retry(con, "UPDATE runs SET outcome='interrupted', verdict=?, t_end=?, duration_ms=0, note=? "
                          "WHERE id=? AND outcome='running'", (stop.how, time.time(), redact(stop.note)[:300], run_id))
        record_slot_run(con, row, decision)
        return describe(con, con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    try:
        return _execute_started(con, run_id, spec, row, job, what, trusted, log_path, flags, cfg_start, argv, slot,
                                slot_note)
    finally:
        if slot is not None:
            slot.close()
        record_slot_run(con, row, decision, slot)


def record_slot_run(con, row, decision: dict, slot=None) -> None:
    """One slot_runs row per `aieff run` that decided about the machine slot (1.8.9): arrival, start, wait (0 included),
    end, lane, promotion, or why the check went without the slot. A single write, made when the run ends (or when its
    wait ends without a start), by the runner only, never by a hook. The slot is a courtesy: a failed write never
    changes the check's result."""
    if not decision:
        return
    with contextlib.suppress(Exception):  # a measurement: never lose the check for it
        now = time.time()
        end = getattr(slot, "closed_at", None) or now
        reason = decision.get("reason") or ""
        if slot is not None and slot.handed_to:
            reason = (reason + "; " if reason else "") + f"slot handed to a nested run ({slot.handed_to})"
        started = decision.get("t_start")
        store.write_retry(
            con, "INSERT OR REPLACE INTO slot_runs(run_id, t, project, root, mode, lane, expected_s, t_start, waited_s, "
                 "t_end, promoted, outcome, bypass, reason, behind) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], decision.get("t", now), row["project"], row["root"], decision.get("mode"),
             decision.get("lane", "none"), decision.get("expected_s"), started,
             round(float(decision.get("waited_s") or 0.0), 3), decision.get("t_end", end if started else now),
             int(bool(decision.get("promoted"))), decision.get("outcome"), decision.get("bypass"),
             redact(reason)[:300] or None, redact(decision.get("behind") or "")[:300] or None), attempts=10)


class _SlotStop(Exception):
    def __init__(self, how: str, note: str):
        super().__init__(note)
        self.how, self.note = how, note


GREEN_MEDIAN_RUNS = 20  # the median of the same command counts at most this many latest green runs


HISTORY_SCAN = 3000  # newest green receipts read when the history widens to the repository (~25 ms on 5 000 receipts)
IDENTITY_LOOKUPS = 2  # other existing folders per search whose identity may cost a git process (physical copies)
# An absolute Windows path (drive or UNC) as a word or an option's value (--basetemp=E:/x).
_ABS_PATH = lazy_pattern(r"(?<![\w.:/\\-])(?:[A-Za-z]:[\\/]|\\\\)[^\s\"';|&<>]*")


def history_key(loose: str, root: str) -> str:
    """The loose key with absolute paths made comparable across folders of one repository (1.9.4): a path inside the
    check's own folder becomes relative to it (the same test file in another worktree is the same work). An absolute
    path outside it that is an option's value (`--basetemp X`, `--junitxml=X`) keeps only a file name with an
    extension (report.xml) and drops its folders, which differ from run to run and say nothing about the work. Any
    other path outside it (a program, a script, a test folder elsewhere) is kept whole: dropping its folders
    made E:/bench/a/run.py and E:/bench/b/run.py one piece of work."""
    base = os.path.normcase(os.path.abspath(root)).rstrip("\\/") if root else ""

    def local(m: re.Match) -> str:
        path = os.path.normcase(m.group(0)).rstrip("\\/")
        if base and (path == base or path.startswith(base + os.sep)):
            return path[len(base):].lstrip(os.sep).replace(os.sep, "/") or "."
        before = m.string[:m.start()].rstrip("\"'")
        words = before.split()
        if not (before.endswith("=") or (before[-1:].isspace() and words and words[-1].startswith("-"))):
            return path.replace("\\", "/")
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        return "<abs>/" + name if os.path.splitext(name)[1] else "<abs>"

    return _ABS_PATH.sub(local, loose)


def git_common_dir(root: str) -> str | None:
    """The shared Git directory of `root`, read from its `.git` (a folder; or a file `gitdir: …` whose folder names
    `commondir`, as in a linked worktree) without starting git; None when `root` has no readable `.git`."""
    dot = os.path.join(root, ".git")
    if os.path.isdir(dot):
        return os.path.normcase(os.path.abspath(dot))
    try:
        with open(dot, encoding="utf-8") as f:
            text = f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = os.path.abspath(os.path.join(root, text[len("gitdir:"):].strip()))
    try:
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as f:
            return os.path.normcase(os.path.abspath(os.path.join(gitdir, f.read().strip())))
    except (OSError, UnicodeDecodeError):
        return os.path.normcase(gitdir)  # a submodule or a plain gitdir link: a repository of its own


def _repository_green_runs(con, row, limit: int) -> list[float]:
    """Durations (s) of the latest green runs of the same work (history_key) in this folder or another folder of the
    same repository, without this receipt. Same repository: the same shared Git directory (git_common_dir: linked
    worktrees, read from files), else for at most IDENTITY_LOOKUPS other existing folders the same speed.repo_identity
    ([project] id, else root commits: physical copies; it may start git). A folder that no longer exists counts only
    by its recorded path."""
    from .speed import repo_identity

    mine = history_key(row["loose_key"] or "", row["root"] or "")
    own = os.path.normcase(os.path.abspath(row["root"])) if row["root"] else ""
    own_common = git_common_dir(row["root"]) if row["root"] else None
    ident: list = []  # this folder's identity, read once and only when needed
    lookups = 0
    same: dict[str, bool] = {}
    out: list[float] = []
    for r in con.execute("SELECT root, loose_key, duration_ms FROM runs WHERE outcome='pass' AND duration_ms>0 "
                         "AND id<>? ORDER BY t_end DESC LIMIT ?", (row["id"], HISTORY_SCAN)):
        if not r["root"] or history_key(r["loose_key"] or "", r["root"]) != mine:
            continue
        folder = os.path.normcase(os.path.abspath(r["root"]))
        if folder not in same:
            common = git_common_dir(r["root"])
            if folder == own or (own_common and common == own_common):
                same[folder] = True
            elif lookups < IDENTITY_LOOKUPS and os.path.isdir(r["root"]):
                lookups += 1
                if not ident:
                    ident.append(repo_identity(row["root"]))
                same[folder] = ident[0] is not None and repo_identity(r["root"]) == ident[0]
            else:
                same[folder] = False
        if same[folder]:
            out.append(r["duration_ms"] / 1000)
            if len(out) >= limit:
                break
    return out


def green_median(con, row, min_runs: int = 0) -> tuple[float | None, int]:
    """(median seconds, count) of the latest green runs of this receipt's command (its loose key) in its folder,
    without this receipt; (None, 0) when there are none. Durations exclude any wait for the machine slot. With fewer
    than `min_runs` there, the latest green runs of the same work anywhere in the repository count instead (1.9.4:
    a new worktree, or a command with a per-run path such as --basetemp, had no history and so no ETA)."""
    try:
        values = [r[0] / 1000 for r in con.execute(
            "SELECT duration_ms FROM runs WHERE root=? AND loose_key=? AND outcome='pass' AND id<>? AND duration_ms>0 "
            "ORDER BY t_end DESC LIMIT ?", (row["root"], row["loose_key"], row["id"], GREEN_MEDIAN_RUNS))]
    except sqlite3.Error:
        return None, 0
    if len(values) < min_runs:
        try:
            wider = _repository_green_runs(con, row, GREEN_MEDIAN_RUNS)
        except Exception:  # noqa: BLE001 - a wider history is a courtesy; the check starts with its own folder's
            wider = []
        values = wider if len(wider) > len(values) else values
    if not values:
        return None, 0
    values.sort()
    mid = len(values) // 2
    return (values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2), len(values)


def expected_run_s(history: tuple[float | None, int], expect_s: float, min_runs: int) -> float | None:
    """Expected run time for the slot's queue: the median of at least `min_runs` earlier green
    runs of the same command; otherwise the declared `aieff run --expect`; otherwise unknown (no side lane, no ETA)."""
    median_s, runs = history
    if median_s is not None and runs >= min_runs:
        return median_s
    return expect_s if expect_s and expect_s > 0 else None


def _take_machine_slot(run_id: int, spec: RunSpec, cfg, history: tuple[float | None, int] = (None, 0),
                       decision: dict | None = None):
    """Wait here, in the runner, for the machine slot when the check is heavy (machine_slot.py). Returns (slot, note):
    slot None when the check is light, nested in a holder, or the slot cannot be used, in which case the note says
    so and the check runs uncoordinated, as before 1.7.4. A declared full check that is light by `history`
    runs without the slot and the note says why. Raises _SlotStop when the wait reached the check's own --timeout or
    was interrupted: the check did not start.
    `decision` (the slot record, record_slot_run) is filled for every heavy check: the ones that took the slot or its
    side lane, timed out or were interrupted while waiting, and the ones that went without it with the reason."""
    from . import machine_slot

    decision = {} if decision is None else decision
    expected_s = expected_run_s(history, spec.expect_s, int(getattr(cfg, "slot_min_runs", 3)))
    now = time.time()

    def bypassed(tag: str, reason: str, mode: str | None = None) -> None:
        later = time.time()
        decision.update(mode=mode, lane="none", expected_s=expected_s, t=now, t_start=later, waited_s=later - now,
                        promoted=False, outcome="bypass", bypass=tag, reason=reason)

    try:
        mode, why = machine_slot.mode_for(spec.display, None if spec.shell else spec.argv, spec.cwd, cfg,
                                          heavy=spec.heavy, history=history)
    except Exception as exc:  # noqa: BLE001 - classification must never stop the check
        note = f"machine slot unavailable ({type(exc).__name__}); the check ran without it"
        bypassed("unavailable", note)
        return None, note
    if mode is None:
        tag = machine_slot.bypass_tag(why)
        if tag is not None:  # a check that would be heavy goes without the slot: the record names why
            try:
                kind = machine_slot.slot_class(spec.display, None if spec.shell else spec.argv, spec.cwd, cfg,
                                               heavy=spec.heavy)
            except Exception:  # noqa: BLE001
                kind = None
            if kind is not None:
                bypassed(tag, why, kind)
        if why.startswith("the project's full check is light"):
            if not spec.background:
                _print_safe(f"[AIEFFICIENCY] check #{run_id}: {why}.\n")
            return None, why
        return None, ""
    if getattr(cfg, "slot_error", "") and not spec.background:
        _print_safe(f"[AIEFFICIENCY] {cfg.slot_error}; the [slot] defaults apply.\n")
    side_max_s = float(getattr(cfg, "slot_side_max_s", 120.0))
    side_holder_s = float(getattr(cfg, "slot_side_holder_min", 30.0)) * 60
    # A measurement (`aieff run --heavy`: a load test, a benchmark) never runs as a side job and holds the machine
    # alone: nothing starts beside it (machine_slot.holder_info exclusive), whatever its expected run time.
    side_after = side_holder_s if (side_max_s > 0 and side_holder_s > 0 and expected_s is not None
                                   and expected_s <= side_max_s and not spec.heavy) else None
    max_wait_min = float(getattr(cfg, "slot_max_wait_min", 20.0))

    def on_wait(state, record, place=None):
        if not spec.background:
            where = f" Place {place[0]} of {place[1]} in the queue." if place else ""
            shown = machine_slot.waiter_text(record) if state == "queued behind" else machine_slot.holder_text(record)
            alone = " A measurement (--heavy) runs alone: it starts when that side job ends." if state.startswith(
                "side lane") else ""
            _print_safe(f"[AIEFFICIENCY] check #{run_id} ({mode}) waits for the machine slot: {state} {shown}."
                        f"{where}{alone} Light checks are not affected.\n")

    trace: dict = {}

    def gave_up(outcome: str, **more) -> None:
        later = time.time()
        queued = trace.get("queued_at", now)
        decision.update(mode=mode, lane="none", expected_s=expected_s, t=queued, waited_s=later - queued,
                        promoted=bool(trace.get("promoted")), outcome=outcome, behind=trace.get("behind"),
                        t_end=later, **more)

    try:
        held = machine_slot.acquire(
            machine_slot.holder_info(mode, spec.cwd, f"aieff run #{run_id}", expected_s, exclusive=spec.heavy),
            on_wait=on_wait, timeout_s=spec.timeout_s or None,
            promote_after_s=max_wait_min * 60 if max_wait_min > 0 else None, side_lane_after_s=side_after, trace=trace)
    except machine_slot.SlotTimeout as exc:
        gave_up("timeout", reason=str(exc))
        raise _SlotStop("timeout", f"not started: the time limit of {spec.timeout_s:.0f} s passed while it waited "
                                   f"for the machine slot ({exc})") from exc
    except KeyboardInterrupt as exc:
        gave_up("interrupted", reason="Ctrl+C while it waited for the machine slot")
        raise _SlotStop("interrupted", "interrupted (Ctrl+C) while it waited for the machine slot; not started") from exc
    except Exception as exc:  # noqa: BLE001 - the slot is a courtesy to other checks; never lose this one
        note = f"machine slot unavailable ({exc}); the check ran without it"
        if not spec.background:
            _print_safe(f"[AIEFFICIENCY] check #{run_id}: {note}.\n")
        later = time.time()
        queued = trace.get("queued_at", now)
        decision.update(mode=mode, lane="none", expected_s=expected_s, t=queued, t_start=later, waited_s=later - queued,
                        promoted=bool(trace.get("promoted")), outcome="bypass", bypass="unavailable",
                        reason=note, behind=trace.get("behind"))
        return None, note
    decision.update(mode=mode, lane=held.lane, expected_s=expected_s, t=trace.get("queued_at", now),
                    t_start=trace.get("started_at", time.time()), waited_s=held.waited_s,
                    promoted=bool(held.queue_note), outcome="ran", behind=held.first_holder,
                    reason=held.queue_note or (f"side lane beside {held.beside}" if held.lane == "side" else ""))
    if held.lane == "side" and not spec.background:
        _print_safe(f"[AIEFFICIENCY] check #{run_id} starts on the machine slot's side lane beside {held.beside} "
                    f"(expected ~{machine_slot._mins(expected_s or 0)}; one side job at a time).\n")
    try:
        held.watch_nested()
    except RuntimeError:
        pass  # no watcher thread: a nested run_checks would wait until this check ends (documented limit)
    return held, ""


def _print_safe(text: str) -> None:
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except (OSError, ValueError, AttributeError):
        pass


INPUTS_CHANGED = "inputs_changed"  # verdict of a check stopped by [watch] stop
CHANGED_SHOWN = 5                   # changed paths named in a note; the rest as a count
WATCH_COST_FACTOR = 20              # a poll waits at least this many times as long as the last snapshot took


def shown_paths(paths: list[str]) -> str:
    more = len(paths) - CHANGED_SHOWN
    return ", ".join(paths[:CHANGED_SHOWN]) + (f" (+{more} more)" if more > 0 else "")


class _InputsChanged(Exception):
    """[watch] stop: the check's project files changed while it ran; it is stopped."""


class _InputWatch:
    """Poll of the project snapshot while a check runs (1.8.3). Every `[watch] interval_seconds` (30 s by default) the
    runner takes the same snapshot as at the end (fingerprint.compute: `git --no-optional-locks status` and
    `ls-files`, never `git diff`, which rewrites the index) and compares it path by path with the start. The first
    change is written to the running receipt's note (`aieff result`/`wait` show it) and, in the foreground, printed;
    polling then ends. An incomplete snapshot (a file being written, a nested repository) is no change: the
    comparison at the end decides. With `[watch] stop = true` the check is stopped at once (_InputsChanged)."""

    def __init__(self, con, run_id: int, spec, root: str, kind: str, cfg, start_fp, t0: float):
        self.con, self.run_id, self.spec, self.root, self.kind, self.cfg = con, run_id, spec, root, kind, cfg
        self.start_fp, self.t0 = start_fp, t0
        self.interval = cfg.watch_interval_s
        self.next_poll = t0 + self.interval
        self.seen: list[str] = []
        self.seen_s = 0.0
        self.active = True

    @classmethod
    def start(cls, con, run_id: int, spec, row, cfg, start_fp, t0: float):
        if (not cfg.enabled or cfg.error or cfg.watch_interval_s <= 0 or row["fp_pre"] is None
                or start_fp.value is None or not getattr(start_fp, "parts", None)):
            return None
        return cls(con, run_id, spec, row["root"], row["kind"], cfg, start_fp, t0)

    def poll(self) -> bool:
        """One poll; True when it saw the first change."""
        from . import fingerprint

        try:
            now = fingerprint.compute(self.root, self.kind, self.cfg.fp_ignore)
            paths = fingerprint.changed_paths(self.start_fp, now)
            own = self.start_fp.build_output | now.build_output
            paths = [p for p in paths if p not in own]
        except Exception:  # noqa: BLE001 - the watch is advice; it must never end or fail the check
            self.active = False
            return False
        self.next_poll = time.perf_counter() + max(self.interval, WATCH_COST_FACTOR * now.ms / 1000)
        if not paths:
            return False
        self.seen, self.seen_s, self.active = paths, time.perf_counter() - self.t0, False
        what = f"project files changed while it runs, {self.seen_s:.0f} s after its start: {shown_paths(paths)}"
        try:
            store.write_retry(self.con, "UPDATE runs SET note=? WHERE id=? AND outcome='running'",
                              (redact(what), self.run_id))
        except sqlite3.Error:
            pass
        if not self.spec.background:
            then = ("it is stopped now ([watch] stop = true)" if self.cfg.watch_stop else
                    "unless they return to their start state, its receipt will not describe one state; it runs on "
                    "([watch] stop = true in .aiefficiency.toml stops such a check)")
            _print_safe(f"\n[AIEFFICIENCY] check #{self.run_id}: {redact(what)}; {then}.\n")
        return True


def _wait_watching(proc, timeout_s: float | None, t0: float, watch: _InputWatch | None):
    """proc.wait with the check's time limit, polling the inputs between waits; raises TimeoutExpired at the limit
    and _InputsChanged when the watch saw a change and [watch] stop is on."""
    deadline = t0 + timeout_s if timeout_s else None
    while True:
        wait = max(watch.next_poll - time.perf_counter(), 0.0) if watch is not None and watch.active else None
        if deadline is not None:
            left = max(deadline - time.perf_counter(), 0.0)
            wait = left if wait is None else min(wait, left)
        try:
            return proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            if deadline is not None and time.perf_counter() >= deadline:
                raise
        due = watch is not None and watch.active and time.perf_counter() >= watch.next_poll
        if due and watch.poll() and watch.cfg.watch_stop:
            raise _InputsChanged()


# --- machine load of a run (1.9.4): every `aieff run`, any project ----------------------------------------------------

def load_sample(job) -> tuple:
    """(monotonic seconds, machine (idle, total) CPU ticks, the job's CPU ticks, the runner's own CPU ticks) now."""
    return (time.monotonic(), procwin.system_times(), job.cpu_ticks() if job is not None else None,
            procwin.own_cpu_ticks())


def run_load(start: tuple, end: tuple, cpus: int | None = None) -> dict:
    """The machine load over a run from two load_sample()s. machine_busy_cores: average busy logical CPUs of the whole
    machine, the check included (GetSystemTimes). own_cpu_s: CPU seconds of the check's processes, the ended ones
    included (its kill-on-close job's accounting minus the runner itself). logical_cpus. None where not measured."""
    cpus = cpus or os.cpu_count()
    out: dict = {"machine_busy_cores": None, "own_cpu_s": None, "logical_cpus": cpus}
    _, sys0, job0, me0 = start
    _, sys1, job1, me1 = end
    if sys0 and sys1 and cpus and sys1[1] > sys0[1]:
        idle_share = (sys1[0] - sys0[0]) / (sys1[1] - sys0[1])
        out["machine_busy_cores"] = round(min(max(cpus * (1 - idle_share), 0.0), float(cpus)), 2)
    if job0 is not None and job1 is not None:
        runner = me1 - me0 if me0 is not None and me1 is not None else 0
        out["own_cpu_s"] = round(max(job1 - job0 - runner, 0) / 1e7, 1)
    return out


def _ticks_s(ticks: int | None) -> float | None:
    return ticks / 1e7 if ticks is not None else None


def _size_of(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def load_of(row) -> dict | None:
    """The receipt's machine load with the check's own share and everything else's (others_cores = the machine's
    average busy cores minus the check's own average), or None for a receipt without it (older, or a hook's)."""
    keys = row.keys() if hasattr(row, "keys") else ()
    busy = row["machine_busy_cores"] if "machine_busy_cores" in keys else None
    own = row["own_cpu_s"] if "own_cpu_s" in keys else None
    cpus = row["logical_cpus"] if "logical_cpus" in keys else None
    if busy is None and own is None:
        return None
    wall = (row["duration_ms"] or 0) / 1000
    own_cores = round(own / wall, 2) if own is not None and wall > 0 else None
    others = round(max(busy - own_cores, 0.0), 2) if busy is not None and own_cores is not None else None
    return {"machine_busy_cores": busy, "own_cpu_s": own, "own_cores": own_cores, "others_cores": others,
            "logical_cpus": cpus}


def load_text(load: dict | None, busy_share: float = 0.5) -> str:
    """One `aieff result` line: the check's own CPU and the machine's other work over the check, with "ran under
    load" when other work kept at least `busy_share` of the logical CPUs busy on average (a slow run is then no
    evidence against the check itself). Not in the receipt's note, which stays the same whatever the machine did."""
    if not load:
        return ""
    parts = []
    if load.get("own_cpu_s") is not None:
        parts.append(f"this check used {load['own_cpu_s']:g} CPU s"
                     + (f" (~{load['own_cores']:g} cores on average)" if load.get("own_cores") is not None else ""))
    cpus = load.get("logical_cpus")
    if load.get("others_cores") is not None and cpus:
        parts.append(f"other work ~{load['others_cores']:g} of {cpus} logical CPUs"
                     + (" (ran under load)" if load["others_cores"] >= busy_share * cpus else ""))
    elif load.get("machine_busy_cores") is not None and cpus:
        parts.append(f"machine ~{load['machine_busy_cores']:g} of {cpus} logical CPUs busy")
    return "machine load: " + "; ".join(parts) if parts else ""


def _execute_started(con, run_id, spec, row, job, what, trusted, log_path, flags, cfg_start, argv, slot,
                     slot_note: str = "") -> dict:
    from . import fingerprint
    from .verdict import judge

    effective, command = shell_scope_command(spec.cwd, spec.display) if spec.shell else (spec.cwd, spec.display)
    start_fp, start_env = snapshot_inputs(row["root"], row["kind"], cfg_start, effective, command,
                                         argv, shell=spec.shell, named=spec.inputs)
    if (slot is not None and slot.waited_s >= 1 and start_fp.value is not None
            and (start_fp.value != row["fp_pre"] or start_env != row["env"])):
        # Files or the environment changed while the check waited for the machine slot, not while it ran: the
        # receipt describes the state at its real start (agents keep editing during a long wait).
        store.write_retry(con, "UPDATE runs SET fp_pre=?, fp_desc=?, env=? WHERE id=? AND outcome='running'",
                          (start_fp.value, input_description(start_fp), start_env, run_id))
        row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        slot_note = "project state taken after the wait for the machine slot (files changed meanwhile)"
    if row["env"] and (start_env != row["env"] or start_fp.value != row["fp_pre"]):
        store.write_retry(con, "UPDATE runs SET env_post=? WHERE id=? AND outcome='running'", (start_env, run_id))
    load_start = load_sample(job)
    t0 = time.perf_counter()
    note, outcome, how, code = slot_note, None, "", None
    try:
        proc = subprocess.Popen(what, cwd=spec.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, creationflags=flags,
                                start_new_session=(os.name != "nt"),
                                env={**os.environ, **slot.env} if slot is not None else None)
    except OSError as exc:
        store.write_retry(con, "UPDATE runs SET outcome='fail', verdict=?, t_end=?, duration_ms=0, note=? WHERE id=?",
                          ("could not start", time.time(), redact(f"start failed: {exc}")[:300], run_id))
        return describe(con, con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    secrets = named_values(spec.display) if spec.shell else sensitive_values(tuple(spec.argv))
    pump = _Pump(proc.stdout, log_path, spec.live, secrets)
    pump.start()
    if slot is not None:  # the queue sees whether this holder still works (`aieff slot`: activity, stall warning)
        slot.start_beat(lambda: (_ticks_s(job.cpu_ticks()), _size_of(log_path)))
    child_ticks = procwin.child_created_ticks(proc)
    if child_ticks is not None:
        try:
            con.execute("UPDATE runs SET child_pid=?,child_created_ticks=? WHERE id=?", (proc.pid, child_ticks, run_id))
        except sqlite3.Error:
            pass
    watch = _InputWatch.start(con, run_id, spec, row, cfg_start, start_fp, t0)
    try:
        code = _wait_watching(proc, spec.timeout_s, t0, watch)
    except subprocess.TimeoutExpired:
        outcome, how, note = "interrupted", "timeout", f"stopped after the time limit of {spec.timeout_s:.0f} s"
    except KeyboardInterrupt:
        outcome, how, note = "interrupted", "interrupted", "interrupted (Ctrl+C)"
    except _InputsChanged:
        outcome, how = "interrupted", INPUTS_CHANGED
        note = (note + "; " if note else "") + (f"stopped {watch.seen_s:.0f} s after its start because project files "
                                                "changed ([watch] stop = true in .aiefficiency.toml)")
    if outcome == "interrupted":
        if job.handle:
            job.kill_others()
        else:
            procwin.terminate(proc.pid, None)
        try:
            code = proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            code = None
    pump.join(timeout=10)
    duration = int((time.perf_counter() - t0) * 1000)
    load = run_load(load_start, load_sample(job))
    text = _read_tail(log_path, JUDGE_TAIL_BYTES)
    complete_output = not pump.cut and not pump.is_alive() and os.path.getsize(log_path) <= JUDGE_TAIL_BYTES
    if outcome is None:
        from .verdict import cargo_totals

        outcome, how = judge(spec.display, text, code, exit_trusted=trusted, cargo=cargo_totals(pump.cargo_lines),
                             output_complete=complete_output)
    if outcome == "pass" and (measured := parse_measurement(text)):
        note = (note + "; " if note else "") + f"measurement result: pass={measured[0]} fail={measured[1]}"
    if pump.cut:
        note = (note + "; " if note else "") + f"log cut at {LOG_CAP_BYTES // (1024 * 1024)} MB"
    if slot is not None:
        slot.close()  # free the machine as soon as the check ends, before the snapshot and the JUnit import
        if slot_note := slot.note():
            note = (note + "; " if note else "") + slot_note
    _final_redact(log_path)
    cfg = config.load(row["root"])
    end_fp, env_post = snapshot_inputs(row["root"], row["kind"], cfg, effective, command, argv, shell=spec.shell,
                                       named=spec.inputs)
    fp_post = end_fp.value
    if start_env != row["env"] and env_post == row["env"]:
        env_post = start_env
    own, row_fp_pre = None, None
    if (cfg.enabled and row["fp_pre"] is not None and start_fp.value == row["fp_pre"] and fp_post
            and fp_post != row["fp_pre"] and how != INPUTS_CHANGED):
        own = own_writes(start_fp, end_fp)
    created = sorted(set(own) & set(ignored_changes(start_fp, end_fp))) if own else []
    if created:
        # A Git-ignored file the check created is an input of the next run (a generated cache, a test database): this
        # run did not see it, so the receipt keeps its start state and is not reused on the end state.
        note = (note + "; " if note else "") + redact(
            f"files the check itself created: {shown_paths(created)}; its result holds for the files before them")
    elif own:
        # Only the check's own build output moved: the receipt describes one state, the one at its end. The start value
        # is replaced by it so the two agree; every other input was the same at both ends.
        note = (note + "; " if note else "") + redact(
            f"files written by the check itself are not counted as a change: {shown_paths(own)}")
        row_fp_pre = fp_post
    elif not cfg.enabled or start_fp.value != row["fp_pre"] or row["fp_pre"] is None or fp_post != row["fp_pre"]:
        if row["fp_pre"] is not None:
            # Name the paths (1.8.3): the agent can tell its own edit from another writer's.
            paths = fingerprint.changed_paths(start_fp, end_fp) or (watch.seen if watch is not None else [])
            reason = "project files changed while it ran" + (f": {shown_paths(paths)}" if paths else "")
            if watch is not None and watch.seen:
                reason += f" (first seen {watch.seen_s:.0f} s after its start)"
            if not cfg.enabled:
                reason = "project checking was disabled at completion"
            elif start_fp.value and fp_post and _base_value(start_fp.value) == _base_value(fp_post):
                changed = ignored_changes(start_fp, end_fp)
                shown = ", ".join(changed[:3]) + (" ..." if len(changed) > 3 else "")
                reason = (f"Git-ignored files changed while it ran ({shown or 'entries'}); a file the check itself "
                          "writes belongs in [fingerprint] ignore of .aiefficiency.toml")
            elif start_fp.value is None:
                reason = f"project snapshot unavailable before execution ({start_fp.note or 'no snapshot'})"
            elif fp_post is None:
                reason = f"project snapshot unavailable at completion ({end_fp.note or 'no snapshot'})"
            note = (note + "; " if note else "") + redact(reason)
        fp_post = None
    if how == INPUTS_CHANGED:
        fp_post = None  # stopped mid-run: whatever the files are now, this receipt never vouches for a state
    if argv and complete_output and outcome in ("pass", "fail"):
        from .project_receipts import run_note

        project_note = run_note(spec.cwd, argv, spec.display, text, row["t_start"], time.time())
        note = (note + "; " if note else "") + project_note if project_note else note
    tail = "\n".join(redact(text).rstrip().splitlines()[-TAIL_LINES:])[-TAIL_CHARS:]
    from .detectors import _h, stable_text

    # Only a receipt still 'running' is completed: a cancel that already closed it keeps its account.
    store.write_retry(con,
                      "UPDATE runs SET outcome=?, verdict=?, exit_code=?, t_end=?, duration_ms=?, out_hash=?, "
                      "out_tail=?, fp_post=?, env_post=?, note=?, cancel_requested=NULL,duration_source='runner', "
                      "fp_pre=COALESCE(?, fp_pre), machine_busy_cores=?, own_cpu_s=?, logical_cpus=? "
                      "WHERE id=? AND outcome='running'",
                      (outcome, how, code, time.time(), duration, _h(stable_text(text)), tail, fp_post,
                       env_post, note or None, row_fp_pre, load["machine_busy_cores"], load["own_cpu_s"],
                       load["logical_cpus"], run_id))
    analyse(con, run_id, cfg)
    return describe(con, con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())


def analyse(con, run_id: int, cfg) -> list[str]:
    """Per-test results and the long-check signals of a finished run (results.py, signals.py); never fails the run."""
    try:
        from . import results, signals

        imported = results.ingest(con, run_id)
        if imported is None or imported["status"] != "complete":
            return []
        notes = signals.evaluate(con, run_id, cfg.common_window_hours,
                                 cfg.long_check_minutes * 60 if cfg.durations_notice else None)
        try:
            from . import speed_agent  # 1.7.6: the speed report of the lead's long checks, in a detached process

            speed_agent.maybe_start(con, run_id, cfg)
        except Exception:  # noqa: BLE001, S110 - the report is optional; the signals below still show
            pass
        return signals.note_lines(notes)
    except Exception:  # noqa: BLE001 - optional analysis; the receipt is already complete
        return []


def spawn_background(run_id: int, spec: RunSpec) -> int:
    """Start the detached invocation. On Windows the immediate PID can be a Python redirector."""
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    args = ["run", "--attach", str(run_id), "--cwd", spec.cwd]
    if spec.shell:
        args.append("--shell")
    if spec.timeout_s:
        args += ["--timeout", str(spec.timeout_s)]
    if spec.heavy:
        args.append("--heavy")
    if spec.expect_s:
        args += ["--expect", repr(spec.expect_s / 60)]
    for named in spec.inputs:
        args += ["--input", named]
    if spec.progress_file:
        args += ["--progress-file", spec.progress_file]
    args += ["--", *spec.argv]
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from aiefficiency.cli import main; "
            "sys.exit(main(sys.argv[2:]))")
    py = sys.executable
    if os.name == "nt":
        w = os.path.join(os.path.dirname(py), "pythonw.exe")
        py = w if os.path.isfile(w) else py
    cmd = [py, "-I", "-B", "-c", code, pkg_parent, *args]
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                "cwd": spec.cwd, "close_fds": True}
    if os.name == "nt":
        base = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        try:
            return subprocess.Popen(cmd, creationflags=base | 0x01000000, **kw).pid  # + CREATE_BREAKAWAY_FROM_JOB
        except OSError:
            return subprocess.Popen(cmd, creationflags=base, **kw).pid  # the caller's job forbids breakaway
    return subprocess.Popen(cmd, start_new_session=True, **kw).pid


def reuse_text(row, info: dict) -> str:
    d_ago = _ago(row["t_end"])
    how = f" ({row['verdict']})" if row["verdict"] else ""
    return (f"[AIEFFICIENCY] not run again: check #{row['id']} (`{row['cmd_key']}`) PASSED{how} at {d_ago}, "
            f"took {_dur(row['duration_ms'])}, by {_who(row)}, on the same project state ({info['fp'].describe()}). "
            "This is that earlier result, not a new run; say so when you report it. "
            "For an independent repeat (flakiness, changed environment or external state) add --force.")


def expected_ms(con, row) -> int | None:
    """Typical duration of this check here: median of its last finished runs (same project and command up to
    output flags), so a waiting agent can pick one timeout that covers the rest instead of several short ones."""
    rows = con.execute("SELECT duration_ms FROM runs WHERE project=? AND loose_key=? AND id<>? AND duration_ms>0 "
                       "AND outcome IN ('pass','fail','unknown') ORDER BY t_end DESC LIMIT 5",
                       (row["project"], row["loose_key"], row["id"])).fetchall()
    vals = sorted(r[0] for r in rows)
    return vals[len(vals) // 2] if vals else None


DESKTOP_WAIT_CAP_S = 170   # Claude Desktop moves any foreground command to the background after 180 s (1.7.0)


def in_claude_desktop() -> bool:
    """True inside a command run by Claude Desktop, which sets this variable for its shell tools."""
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "claude-desktop"


def wait_hint(con, row, now: float | None = None) -> str:
    now = now or time.time()
    exp = expected_ms(con, row)
    if not exp:
        return ""
    left = max(0.0, exp / 1000 - (now - row["t_start"]))
    suggest = int(left * 1.3 + 30)
    if in_claude_desktop() and suggest > DESKTOP_WAIT_CAP_S:
        return (f"Earlier runs of this check took about {_dur(exp)}; about {_dur(left * 1000)} should be left: wait with "
                f"`--timeout {DESKTOP_WAIT_CAP_S}` (seconds) per call and repeat if it is still running.")
    return (f"Earlier runs of this check took about {_dur(exp)}; about {_dur(left * 1000)} should be left: wait once with "
            f"`--timeout {suggest}` (seconds).")


# Units and real tool limits (Codex 0.166 tool descriptions; Claude Bash tool): one wait, then at most one long
# continuation per 5 minutes; never short polls.
_WAIT_HOW_CLAUDE = "Claude: give the tool call a timeout above it (ms, up to 600000). "
_WAIT_HOW_CLAUDE_DESKTOP = (
    f"Claude Desktop moves any foreground command to the background after 180 s whatever the tool timeout, so wait with "
    f"`aieff wait N --timeout {DESKTOP_WAIT_CAP_S}` per call (a main agent may instead run the command with "
    f"`run_in_background` and rely on the completion notification). ")
_WAIT_HOW_CODEX = ("Codex: exec_command returns after "
                   "at most 30 s on Windows (yield_time_ms 10000-30000); if it returns a session_id, continue with one empty "
                   "write_stdin with yield_time_ms up to 300000 (it returns as soon as the wait ends), not with short polls.")
WAIT_HOW = _WAIT_HOW_CLAUDE + _WAIT_HOW_CODEX


def wait_how() -> str:
    """How to wait in the client at hand; WAIT_HOW is the text outside Claude Desktop."""
    return (_WAIT_HOW_CLAUDE_DESKTOP + _WAIT_HOW_CODEX) if in_claude_desktop() else WAIT_HOW


def running_text(row) -> str:
    return (f"[AIEFFICIENCY] an identical check #{row['id']} (`{row['cmd_key']}`) is already running on this project "
            f"state since {_ago(row['t_start'])}, started by {_who(row)}.")

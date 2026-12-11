"""Decide, per hook event, whether to hold a repeat, add advice, or stay silent."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time

from . import classify, config
from ._lazy import lazy_pattern
from .events import CODEX_SHELL_ENV, Event, codex_shell_env  # noqa: F401 - re-exported for callers/tests
from .roots import find_root, nested_policy_roots

OVERRIDE_WINDOW_S = 1800      # an identical call within this window after a hold runs normally
TAIL_LINES = 15
TAIL_CHARS = 1500
MAX_OUT_BYTES = 512 * 1024
MAX_ADVICE_PER_CONTEXT = 12
WINDOWS = os.name == "nt"     # stdin_python_call: the null device reads as a console only there
BIG_OUTPUT = 4000             # chars; bigger identical outputs are flagged on the 2nd repeat

_VOLATILE = lazy_pattern(
    r"^(?:Chunk ID|Wall time|Original token count|Process running with session ID|Total output lines)\b[^\n]*\n?",
    re.MULTILINE,
)


class Decision:
    def __init__(self, deny_reason: str | None = None, context: str | None = None, action: str = "none",
                 updated_input: dict | None = None, scope: tuple[str, str] | None = None, run_id: int | None = None,
                 system_message: str | None = None):
        self.deny_reason, self.context, self.action = deny_reason, context, action
        self.updated_input = updated_input
        self.scope = scope
        self.run_id = run_id
        self.system_message = system_message


class PrePlan:
    """Result of the cheap pre-check for a shell command that is a verification run."""

    def __init__(self, eff: str, root: str, kind: str, cfg, key: str, base: str, windowed: bool, loose: str,
                 identity: str | None, explicit_root: bool = False):
        self.eff, self.root, self.kind, self.cfg = eff, root, kind, cfg
        self.key, self.base, self.windowed, self.loose = key, base, windowed, loose
        self.identity = identity
        self.explicit_root = explicit_root


def plan_pre_shell(ev: Event) -> PrePlan | None:
    """Resolve policy before making a decision for a possible verification or nested project."""
    cmd = ev.command
    if not ev.cwd or not cmd.strip():
        return None
    eff = (ev.cwd if ev.argv else classify.effective_cwd(ev.cwd, cmd)) or ev.cwd or "."
    check = _shell_check_command(ev)
    invocation = classify.parse_run_checks(check, eff, ev.argv) if "run_checks" in check.lower() else None
    explicit_root = invocation is not None and invocation.target is not None
    if explicit_root:
        from .checkrun import run_scope

        root, kind = run_scope(eff, check, ev.argv)
    else:
        root, kind = find_root(eff)
    cfg = config.load(root)
    classified = classify.is_verification(cmd, cfg.extra, cfg.ignore, argv=ev.argv)
    if not explicit_root and kind == "git" and not _same_dir(root, eff):
        if not classified and not _possible_nested_check(ev, eff, root, cfg):
            return None
        from . import fingerprint

        resolved, kind = fingerprint.resolve_root(eff, git_root=root)
        if resolved != root:
            root, cfg = resolved, config.load(resolved)
            classified = classify.is_verification(cmd, cfg.extra, cfg.ignore, argv=ev.argv)
    if not cfg.enabled or not classified:
        return None
    from .checkrun import hook_identity, keys_for

    key, base, windowed, loose = keys_for(cmd)
    identity = hook_identity(cmd, eff, ev.argv, shell_tool(ev))
    return PrePlan(eff, root, kind, cfg, key, base, windowed, loose, identity, explicit_root)


def shell_tool(ev: Event) -> str:
    """The shell that runs a text command, for checkrun.shell_rewrites_argv, checkrun.window_shell and the command
    identity. Codex names its shell tool `Bash` but on Windows runs the text with PowerShell: "codex". Its
    exec_command also takes a `shell` argument (the binary to launch); when the payload names one, the text is that
    shell's: bash or sh is "Bash" as Claude's
    Git Bash, powershell or pwsh "PowerShell", any other "shell:<name>" (no window of a known family, no Git Bash
    rewrite)."""
    if ev.client == "claude":
        return ev.tool_name
    shell = ev.tool_input.get("shell")
    if not isinstance(shell, str) or not shell.strip():
        return "codex"
    name = re.split(r"[\\/]", shell.strip())[-1].casefold()
    name = name.removesuffix(".exe")
    if name in ("bash", "sh"):
        return "Bash"
    if name in ("powershell", "pwsh"):
        return "PowerShell"
    return f"shell:{name}"


def _possible_nested_check(ev: Event, eff: str, root: str, parent_cfg) -> bool:
    if parent_cfg.ignore and classify.is_verification(ev.command, argv=ev.argv):
        return True
    for folder in nested_policy_roots(eff, root, config.PROJECT_CONFIG):
        cfg = config.load(folder)
        if cfg.enabled and classify.is_verification(ev.command, cfg.extra, cfg.ignore, argv=ev.argv):
            return True
    return False


def _event_key(ev: Event, phase: str, cwd: str) -> str:
    from .attribution import call_key, hook_actor

    argument = wait_target_key(ev, cwd) if ev.tool == "wait" else ev.argv or ev.command
    return call_key(hook_actor(ev), cwd, phase, (ev.tool_name, argument))


def _first_event(con, ev: Event, phase: str, effective: str | None = None) -> bool:
    if not ev.session or not ev.tool_use_id:
        return True
    from . import store

    first = store.first_time(con, _event_key(ev, phase, effective or ev.cwd), phase)
    if first is not None:
        return first
    # The guard could not be written (another writer holds the database). Continue with the event unless this
    # call's own records show it was handled; the pre insert and the post update below are conditional as well.
    from .attribution import hook_actor
    from .paths import cwd_key

    actor = hook_actor(ev)
    # The scope of the guard's own key (attribution.call_key): the same call id of another agent is another call.
    scope = ("tool_use_id=? AND client=? AND session=? AND agent=? AND turn_id IS ? AND task_id IS ? "
             "AND agent_role IS ? AND surface IS ? AND cwd_key=?")
    args = (ev.tool_use_id, ev.client, ev.session, ev.agent, actor.turn, actor.task, actor.role, actor.surface,
            cwd_key(effective or ev.cwd))
    if phase == "pre":
        sql = (f"SELECT 1 FROM runs WHERE {scope} AND source='hook' UNION ALL "
               f"SELECT 1 FROM signals WHERE {scope} AND type='aieff_run_call'")
        args = args * 2
    elif phase == "post":
        sql = f"SELECT 1 FROM runs WHERE {scope} AND source='hook' AND outcome<>'running'"
    else:
        return True
    return con.execute(sql + " LIMIT 1", args).fetchone() is None


def _h(text: str) -> str:
    import hashlib

    return hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest()[:20]


def stable_text(text: str) -> str:
    """Output without per-call noise (timings, chunk ids) so identical results hash alike."""
    return _VOLATILE.sub("", text).strip()


def _tail(text: str) -> str:
    from .redact import redact

    lines = redact(text[-(TAIL_CHARS * 4):]).rstrip().splitlines()[-TAIL_LINES:]
    out = "\n".join(lines)
    return out[-TAIL_CHARS:]


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a or "")) == os.path.normcase(os.path.normpath(b or ""))


def _advice_budget_left(con, ev: Event) -> bool:
    n = con.execute(
        "SELECT COUNT(*) FROM signals WHERE session=? AND agent=? AND type IN ('repeat_output','same_failure','window_tip')",
        (ev.session, ev.agent),
    ).fetchone()[0]
    return n < MAX_ADVICE_PER_CONTEXT


def _signal(con, ev, project, typ, key, fp, run_id=None, status="shown", saved_ms=None, detail="", cwd=None,
            *, once_per_session=False, no_wait=False) -> bool:
    """no_wait: an optional signal that never waits for another writer (store.write_now); False when it was skipped."""
    from .attribution import hook_actor
    from .paths import cwd_key

    actor = hook_actor(ev)
    sql = (
        "INSERT INTO signals(t, project, client, session, agent, type, key, fp, run_id, status, saved_ms, detail, "
        "tool_use_id,agent_role,surface,task_id,turn_id,cwd_key) "
    )
    args = (time.time(), project, ev.client, ev.session, ev.agent, typ, key, fp, run_id, status, saved_ms, detail[:300],
            actor.call, actor.role, actor.surface, actor.task, actor.turn, cwd_key(cwd) if cwd else None)
    if once_per_session and ev.session:
        sql += ("SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS "
                "(SELECT 1 FROM signals WHERE type=? AND project=? AND client=? AND session=? AND agent=? AND status=?)")
        args += (typ, project, ev.client, ev.session, ev.agent, status)
    else:
        sql += "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    if no_wait:
        from . import store

        # write_now says only that the statement ran: the NOT EXISTS guard may have inserted nothing
        before = con.total_changes
        return store.write_now(con, sql, args) and con.total_changes > before
    return con.execute(sql, args).rowcount == 1


# --- shell: verification runs -------------------------------------------------------------

def latest_reusable(con, project: str, identity_key: str | None, eff: str, fp, cfg, now: float, env: str = ""):
    """Newest applicable finished run in this cwd decides whether an earlier pass still applies."""
    from . import checkrun

    if not (identity_key and fp.value and env and cfg.enabled):
        return None
    row = con.execute(
        "SELECT * FROM runs WHERE project=? AND identity_key=? AND cwd_key=? AND receipt_version=? "
        "AND outcome IN ('pass','fail','unknown') AND t_end>=? AND fp_pre=? AND fp_post=? AND env=? AND env_post=? "
        "ORDER BY t_end DESC, id DESC LIMIT 1",
        (project, identity_key, checkrun.cwd_key(eff), checkrun.RECEIPT_VERSION, now - cfg.max_age_minutes * 60,
         fp.value, fp.value, env, env),
    ).fetchone()
    if (row and row["outcome"] == "pass" and (row["duration_ms"] or 0) >= cfg.min_seconds * 1000
            and checkrun.applicability(row, fp, env)["state"] == "holds"):
        return row
    return None


def _hook_inputs(ev, root, kind, cfg, cwd):
    from . import checkrun

    # Client-supplied overrides can make the launched process see a different environment.
    overridden = any(name in ev.tool_input for name in ("env", "environment"))
    cmd = ev.command
    if "run_checks" in cmd.lower():
        check = _shell_check_command(ev)
        invocation = classify.parse_run_checks(check, cwd, ev.argv)
        if invocation is not None and invocation.target is not None:
            cmd = check
    elif ev.argv is None:
        cmd = checkrun.window_variant_base(cmd, shell_tool(ev)) or cmd  # the same inputs as the bare check (hook_identity)
    return checkrun.snapshot_inputs(root, kind, cfg, cwd, cmd, ev.argv, shell=overridden, tool_name=shell_tool(ev))


def on_pre_shell(con, ev: Event, plan: PrePlan) -> Decision:
    from . import checkrun, messages
    from .attribution import digest, hook_actor
    from .paths import project_id

    eff, cfg = plan.eff, plan.cfg
    root, kind = plan.root, plan.kind
    key, base, windowed = plan.key, plan.base, plan.windowed
    if not _first_event(con, ev, "pre", eff):
        return Decision(action="duplicate")
    project = project_id(root)
    fp, env = _hook_inputs(ev, root, kind, cfg, eff)
    if fp.note == "command names an input outside the project" and not plan.explicit_root:
        return Decision(action="foreign-path")
    now = time.time()
    decision = Decision(action="allow")

    if fp.value is not None:
        row = latest_reusable(con, project, plan.identity, eff, fp, cfg, now, env)
        running = None if row else checkrun.running_same(con, project, plan.identity, eff, fp.value, env=env)
        candidate = row or running
        if candidate is not None and cfg.gate_rerun and cfg.gate_hold and ev.session:
            held = con.execute(
                "SELECT id, status FROM signals WHERE project=? AND client=? AND session=? AND agent=? "
                "AND type='rerun_hold' AND key=? AND fp=? "
                "AND status IN ('shown','overridden') AND t>=? ORDER BY t DESC LIMIT 1",
                (project, ev.client, ev.session, ev.agent, plan.identity, fp.value, now - OVERRIDE_WINDOW_S),
            ).fetchone()
            if held is not None and held["status"] == "shown":
                con.execute("UPDATE signals SET status='overridden', saved_ms=0 WHERE id=?", (held["id"],))
                decision = Decision(action="override")
            elif held is not None:
                decision = Decision(action="after-override")
            elif running:
                _signal(con, ev, project, "rerun_hold", plan.identity, fp.value, running["id"], "shown", 0, "running:" + key)
                return Decision(deny_reason=messages.running_hold(dict(running), ev.session, ev.agent),
                                action="hold-running", run_id=running["id"])
            else:
                _signal(con, ev, project, "rerun_hold", plan.identity, fp.value, row["id"], "shown", row["duration_ms"], key)
                return Decision(deny_reason=_reuse_reason(row, key, fp, ev, messages), action="hold", run_id=row["id"])
        elif row is not None:
            _signal(con, ev, project, "rerun_advice", plan.identity, fp.value, row["id"], "shown", 0, key)
            decision = Decision(context=messages.rerun_advice(dict(row), ev.session, ev.agent, fp.describe()),
                                action="advise")
        elif windowed and _advice_budget_left(con, ev):
            prev = con.execute(
                "SELECT id FROM runs WHERE project=? AND base_key=? AND windowed=1 AND outcome IN ('pass','fail','unknown') "
                "AND (fp_post=? OR fp_pre=?) LIMIT 1", (project, base, fp.value, fp.value)).fetchone()
            seen = con.execute("SELECT 1 FROM signals WHERE session=? AND agent=? AND type='window_tip' AND key=?",
                               (ev.session, ev.agent, base)).fetchone()
            if prev is not None and seen is None:
                _signal(con, ev, project, "window_tip", base, fp.value, prev["id"])
                decision = Decision(context=messages.window_tip(_copyable_check(ev)), action="window-tip")

    trace = []
    stale = _stale_context(con, root, project, plan.loose, fp, cfg, command=_shell_check_command(ev),
                           cwd=eff, argv=ev.argv, trace=trace, session=ev.session) if kind != "unknown" else None
    if stale:
        decision = Decision(context="\n".join(x for x in (decision.context, stale) if x), action=decision.action + "+stale")
    actor = hook_actor(ev)
    # One hook receipt per tool call, also when the seen guard could not be written: a second one would leave the
    # post event two 'running' rows and no receipt.
    cur = con.execute(
        "INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, agent, "
        "tool_use_id, fp_pre, fp_desc, t_start, outcome, source, env, receipt_version, identity_key, cwd_key, git_branch,"
        "agent_role,surface,task_id,turn_id,invocation_key,independent) "
        "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'running','hook',?,?,?,?,?,?,?,?,?,?,? "
        "WHERE ? IS NULL OR ?='' OR NOT EXISTS (SELECT 1 FROM runs WHERE tool_use_id=? AND client=? AND session=? "
        "AND agent=? AND turn_id IS ? AND task_id IS ? AND agent_role IS ? AND surface IS ? AND cwd_key=? "
        "AND source='hook')",
        (project, root, kind, eff, key, base, plan.loose, int(windowed), ev.client, ev.session, ev.agent, ev.tool_use_id,
         fp.value, checkrun.input_description(fp), now, env, checkrun.RECEIPT_VERSION, plan.identity,
         checkrun.cwd_key(eff), fp.branch, actor.role, actor.surface, actor.task, actor.turn,
         digest(ev.argv or ev.command), int(decision.action.split("+")[0] in ("override", "after-override")),
         ev.tool_use_id, ev.tool_use_id, ev.tool_use_id, ev.client, ev.session, ev.agent, actor.turn, actor.task,
         actor.role, actor.surface, checkrun.cwd_key(eff)),
    )
    if cur.rowcount != 1:
        return Decision(action="duplicate")
    decision.run_id = cur.lastrowid
    if stale and trace:
        _record_start_advice(con, ev, project, trace, decision.run_id, fp.value)
    return decision


def _copyable_check(ev: Event) -> str:
    """The check behind any window, when it can be copied as it is; else "" (the text then names a placeholder)."""
    from . import checkrun
    from .redact import redact

    cmd = (checkrun.window_variant_base(ev.command, shell_tool(ev))
           or classify.window_base(classify.command_key(ev.command))[0])
    return cmd if cmd and redact(cmd) == cmd and len(cmd) <= 300 and cmd.isprintable() else ""


def _reuse_reason(row, key, fp, ev, messages) -> str:
    earlier = row["cmd_key"] if row["cmd_key"] != key else ""
    journals = [p for p in fp.ignored_changed_after(row["t_end"]) if fp.is_journal(p)]
    return messages.rerun_hold(dict(row), ev.session, ev.agent, fp.describe(), row["out_tail"] or "", earlier, journals,
                               _copyable_check(ev))


def _record_start_advice(con, ev: Event, project: str, trace: list, run_id: int | None, fp: str | None) -> None:
    """A trace of each pre-start advice shown; accounting never changes the decision."""
    try:
        from .attribution import hook_actor
        from .signals import record_start_advice

        record_start_advice(con, hook_actor(ev), project, trace, run_id, fp)
    except Exception:  # noqa: BLE001, S110 - accounting only
        pass


def _stale_context(con, root: str, project: str, loose: str, fp, cfg, **invocation) -> str | None:
    """Advice (signal 3) before a check that usually takes long and may be outdated before it ends; never a hold."""
    try:
        from . import signals

        return signals.start_advice(con, root, project, loose, fp, cfg, **invocation)
    except Exception:  # noqa: BLE001 - advice only
        return None


_AIEFF_RUN = lazy_pattern(r"aieff(?:\.py|\.cmd|\.exe)?[\"']?\s+run\b(.*?)\s--\s+(.+)$", re.IGNORECASE | re.DOTALL)
_MOVE = lazy_pattern(r"^\s*\(?\s*(?:cd|chdir|set-location|sl|pushd|push-location|popd|pop-location)(?:\s|$)",
                   re.IGNORECASE)


def _call_part(ev: Event, parts: list[str]) -> tuple[str, str] | None:
    """(The one `aieff run` part of a text command, its folder) or None. Other steps change none of its argv: steps
    after it run after it ends, and of the steps before it only a `cd` matters.
    None for a second call, for another check in the command (it keeps its own unrecorded-check handling) and for a
    move before the call the hook cannot follow (`cd -`, `popd`, `cd $VAR`)."""
    calls = [i for i, p in enumerate(parts) if _AIEFF_RUN.search(p)]
    if len(calls) != 1:
        return None
    at = calls[0]
    if any(classify.contains_check(p) for i, p in enumerate(parts) if i != at):
        return None
    eff = classify.effective_cwd(ev.cwd, ev.command) or ev.cwd
    for p in parts[:at]:
        if not _MOVE.match(p):
            continue
        target, rest = classify.split_cd(p + " ;")
        if target is None or rest.strip():
            return None
        target = classify.to_native_path(os.path.expandvars(os.path.expanduser(target)))
        if target == "-" or "$" in target or "%" in target or "~" in target:
            return None
        eff = os.path.normpath(os.path.join(eff, target))
    return parts[at], eff


def plan_aieff_run(ev: Event) -> tuple[str, str, bool, tuple[str, ...] | None] | None:
    """Locate the explicit check scope used by both hooks around `aieff run`."""
    if not ev.cwd or not _AIEFF_RUN.search(ev.command):
        return None
    if ev.argv is not None:
        if not ev.argv:
            return None
        prog, *args = ev.argv
    else:
        _, rest = classify.split_cd(classify.join_lines(classify._shell_source(ev.command)))
        parts = [p for p in classify._parts(rest) if not classify._is_setup(classify.normalize(p))]
        if (found := _call_part(ev, parts)) is None:
            return None
        part, base = found
        prog, args = classify.program_and_args(part)
    run = classify.aieff_args(prog, args) if prog else None
    if not run or run[0] != "run":
        return None
    from . import checkrun

    if ev.argv is not None:
        if "--" not in run:
            return None
        at = run.index("--")
        flags, inner_argv = run[1:at], tuple(run[at + 1:])
        if not inner_argv:
            return None
        shell = "--shell" in flags
        eff = ev.cwd
        for i, flag in enumerate(flags):
            name, eq, value = flag.partition("=")
            if name == "--cwd":
                target = value if eq else flags[i + 1] if i + 1 < len(flags) else ""
                if target:
                    eff = os.path.abspath(os.path.join(ev.cwd, target))
        inner = " ".join(inner_argv) if shell else checkrun.display_command(list(inner_argv))
    else:
        if not (m := _AIEFF_RUN.search(part)):
            return None
        opts, inner = m.group(1), m.group(2).strip()
        cwd_m = re.search(r"""(?:^|\s)--cwd(?:=|\s+)(?:"([^"]+)"|'([^']+)'|([^\s"']+))(?=\s|$)""", opts)
        eff = base
        if cwd_m:
            target = cwd_m.group(1) or cwd_m.group(2) or cwd_m.group(3)
            eff = os.path.abspath(os.path.join(eff, target))
        shell = "--shell" in opts.split()
        # The argv `aieff run` itself receives: without it run_scope read `--root <worktree> 2>&1 | tail -25` as text,
        # missed the worktree and the caller handoff named the main folder's project.
        inner_argv = None if shell else classify.simple_argv(inner) or classify.literal_argv(
            inner, checkrun.window_shell(shell_tool(ev)))
    if shell:
        eff, inner = checkrun.shell_scope_command(eff, inner)
    return eff, inner, shell, None if shell else inner_argv


def on_pre_aieff_run(con, ev: Event, eff: str, inner: str, shell: bool, argv: tuple[str, ...] | None) -> Decision:
    from . import checkrun, fingerprint
    from .attribution import digest
    from .paths import project_id

    scope = root, kind = checkrun.run_scope(eff, inner, argv, shell=shell)
    if kind == "unknown":
        return Decision(action="scope-unknown", scope=scope)
    cfg = config.load(root)
    if not cfg.enabled:
        return Decision(action="aieff-run", scope=scope)
    if not _first_event(con, ev, "pre", eff):
        return Decision(action="duplicate", scope=scope)
    loose = checkrun.keys_for(inner)[3]
    # The handoff argv must be what `aieff run` receives: without the outer `2>&1 | tail -N` and quotes.
    argv = None if shell else argv or classify.simple_argv(inner) or classify.literal_argv(
        inner, checkrun.window_shell(shell_tool(ev)))
    if ev.session and ev.tool_use_id and argv:
        _signal(con, ev, project_id(root), "aieff_run_call", digest(argv), None, status="pending", cwd=eff)
    from .signals import long_check

    # The only advice here is the stale one, for long checks; its snapshot cost 0.5 s of this hook in one project,
    # and `aieff run` takes its own right after (15 advices in 2 059 calls there).
    if not long_check(con, project_id(root), loose, cfg)[1]:
        return Decision(action="aieff-run", scope=scope)
    fp = fingerprint.compute(root, kind, cfg.fp_ignore)
    trace = []
    text = _stale_context(con, root, project_id(root), loose, fp, cfg, trace=trace)
    if text and trace:
        _record_start_advice(con, ev, project_id(root), trace, None, fp.value)
    return Decision(context=text, action="aieff-run-stale" if text else "aieff-run", scope=scope)


def _analyse_hook_run(con, run_id: int, root: str) -> str | None:
    from .checkrun import analyse
    from .signals import automatic_lines

    lines = analyse(con, run_id, config.load(root))
    if lines:
        try:
            lines = automatic_lines(con, run_id)
        except sqlite3.Error:
            pass
    return "\n".join(lines) if lines else None


def _save_output(project: str, run_id: int, text: str) -> str | None:
    from .paths import state_dir
    from .redact import redact

    try:
        d = state_dir() / "out" / project
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"run-{run_id}.log"
        cut = len(text) > MAX_OUT_BYTES
        data = redact(text[-MAX_OUT_BYTES:]).encode("utf-8", "replace")
        if cut:
            data = b"[... earlier output cut ...]\n" + data
        path.write_bytes(data)
        return str(path)
    except OSError:
        return None


def on_post_shell(con, ev: Event, wrapped_run=None) -> Decision:
    from . import checkrun, messages
    from .attribution import digest, hook_actor

    ended = time.time()
    eff = wrapped_run[0] if wrapped_run else _shell_cwd(ev)
    if not _first_event(con, ev, "post", eff):
        return Decision(action="duplicate")
    if ev.client == "codex" and ev.session and ev.response_present and not ev.interrupted:
        _record_wait_activity(con, ev)
    row = None
    if ev.session and ev.tool_use_id and eff:
        actor = hook_actor(ev)
        rows = con.execute("SELECT * FROM runs WHERE tool_use_id=? AND client=? AND session=? AND agent=? "
                           "AND cwd_key=? AND turn_id IS ? AND task_id IS ? AND agent_role IS ? AND surface IS ? "
                           "AND invocation_key=? "
                           "AND source='hook' AND outcome='running' LIMIT 2",
                           (ev.tool_use_id, ev.client, ev.session, ev.agent, checkrun.cwd_key(eff), actor.turn,
                            actor.task, actor.role, actor.surface, digest(ev.argv or ev.command))).fetchall()
        row = rows[0] if len(rows) == 1 else None
    if row is None:
        if not eff:
            return Decision(action="scope-unknown")
        if wrapped_run:
            _, inner, shell, argv = wrapped_run
            scope = checkrun.run_scope(eff, inner, argv, shell=shell)
        else:
            scope = checkrun.run_scope(eff, _shell_check_command(ev), ev.argv)
        root, kind = scope
        if kind == "unknown":
            return Decision(action="scope-unknown", scope=scope)
        cfg = config.load(root)
        tip = _unrecorded_check_tip(con, ev, root, cfg, eff, ended)
        if tip is not None:
            return Decision(context=tip, action="unrecorded-check", scope=scope)
        return Decision(action="aieff-run-post" if wrapped_run else "shell-post", scope=scope)

    root = row["root"]
    kind = row["kind"] or find_root(root)[1]
    scope = (root, kind)
    now = time.time()
    # A failure without "Exit code N" never finished as a run: its partial text may still show a runner
    # failure line, so the verdict must not judge it.
    no_exit = ev.kind == "postfail" and ev.exit_code is None
    if ev.background or not ev.response_present or ev.interrupted or no_exit:
        if ev.interrupted:
            reason = "interrupted"
        elif ev.background_reported:
            reason = "background"
        elif not ev.response_present:
            reason = "no_response"
        elif no_exit:
            reason = "no_exit_code"
        else:
            reason = None
        con.execute("UPDATE runs SET outcome='incomplete', verdict=?, t_end=? WHERE id=?",
                    (reason, now, row["id"]))
        if ev.background and not ev.interrupted:
            # The client keeps the output in its own task file and records nothing for other agents: say once
            # per agent how to keep the result instead.
            seen = con.execute("SELECT 1 FROM signals WHERE session=? AND agent=? AND type='background_tip'",
                               (ev.session, ev.agent)).fetchone()
            if seen is None:
                _signal(con, ev, row["project"], "background_tip", row["cmd_key"], row["fp_pre"], row["id"])
                return Decision(context=messages.background_tip(), action="incomplete-tip", scope=scope, run_id=row["id"])
        return Decision(action="incomplete", scope=scope, run_id=row["id"])
    from .verdict import judge

    code = ev.exit_code
    text = ev.response_text
    complete_output = ev.output_complete and len(text) <= MAX_OUT_BYTES
    outcome, how = judge(ev.command, text, code, exit_trusted=True if ev.argv else None, output_complete=complete_output)
    if outcome == "unknown" and complete_output and "run_checks" in ev.command.lower():
        outcome, how = _project_receipt_outcome(ev, row, text, now) or (outcome, how)
    reported = ev.duration_source == "client_duration"
    duration = ev.duration_ms if reported else max(0, int((now - row["t_start"]) * 1000))
    from .redact import named_values

    masked_text = checkrun._mask_values(text, named_values(ev.command))
    comparable_output = stable_text(masked_text) if complete_output else ""
    out_hash = _h(comparable_output) if comparable_output else None
    out_file = _save_output(row["project"], row["id"], masked_text)
    cfg = config.load(root)
    matches_call = checkrun.hook_identity(ev.command, row["cwd"], ev.argv, shell_tool(ev)) == row["identity_key"]
    end_fp, env_post = _hook_inputs(ev, root, kind, cfg, row["cwd"])
    fp_post = end_fp.value if matches_call else None
    if fp_post != row["fp_pre"]:
        fp_post = None
    # Only a receipt still 'running' is completed (a second post of the same call may get past an unwritten guard).
    if con.execute(
        "UPDATE runs SET outcome=?, verdict=?, exit_code=?, t_end=?, duration_ms=?, out_hash=?, out_tail=?, out_file=?, "
        "fp_post=?, env_post=?, duration_source=? WHERE id=? AND outcome='running'",
        (outcome, how, code, now, duration, out_hash, _tail(masked_text), out_file, fp_post, env_post,
         "client_duration" if reported else "hook_interval", row["id"]),
    ).rowcount != 1:
        return Decision(action="duplicate", scope=scope, run_id=row["id"])
    extra = _analyse_hook_run(con, row["id"], row["root"]) if outcome in ("pass", "fail") else None
    decision = _post_shell_failure(con, ev, row, outcome, out_hash, fp_post, env_post)
    if extra:
        return Decision(context="\n".join(x for x in (decision.context, extra) if x), action=decision.action + "+signals",
                        scope=scope, run_id=row["id"])
    decision.scope = scope
    decision.run_id = row["id"]
    return decision


def _post_shell_failure(con, ev: Event, row, outcome: str, out_hash: str | None, fp_post: str | None, env_post: str) -> Decision:
    from . import checkrun, messages

    if outcome != "fail" or not (out_hash and fp_post and env_post) or env_post != row["env"]:
        return Decision(action=f"recorded-{outcome}")
    prev = con.execute(
        "SELECT * FROM runs WHERE project=? AND identity_key=? AND outcome='fail' AND out_hash=? AND id<>? "
        "AND receipt_version=? AND fp_pre=? AND fp_post=? AND env=? AND env_post=? ORDER BY t_end DESC LIMIT 1",
        (row["project"], row["identity_key"], out_hash, row["id"], checkrun.RECEIPT_VERSION, fp_post, fp_post,
         env_post, env_post),
    ).fetchone()
    if prev is None or not _advice_budget_left(con, ev):
        return Decision(action="recorded-fail")
    seen = con.execute(
        "SELECT 1 FROM signals WHERE session=? AND agent=? AND type='same_failure' AND key=? AND fp=?",
        (ev.session, ev.agent, row["cmd_key"], row["fp_pre"])).fetchone()
    if seen is not None:
        return Decision(action="recorded-fail")
    _signal(con, ev, row["project"], "same_failure", row["cmd_key"], row["fp_pre"], prev["id"])
    return Decision(context=messages.same_failure(dict(prev)), action="same-failure")


def _shell_cwd(ev: Event) -> str:
    return ev.cwd if ev.argv or not ev.cwd else classify.effective_cwd(ev.cwd, ev.command)


def _shell_check_command(ev: Event) -> str:
    if ev.argv is not None or "run_checks" not in ev.command.lower():
        return ev.command
    return classify.split_cd(classify.join_lines(ev.command))[1]


def _project_check_part(parts) -> str | None:
    if not parts or len(parts[0]) != 1:
        return None
    check = parts[0][0]
    return check if "run_checks" in check.lower() else None


def unrecorded_project_check_cwd(ev: Event) -> str:
    """Keep the pre-tool time of a compound invocation that may produce its own receipt."""
    if ev.argv is not None or not (ev.cwd and ev.session and ev.tool_use_id) or ev.background:
        return ""
    if "run_checks" not in ev.command.lower():
        return ""
    parts = classify._check_parts(ev.command, [], [], None)
    check = _project_check_part(parts)
    if not check:
        return ""
    cwd = _shell_cwd(ev)
    invocation = classify.parse_run_checks(check, cwd)
    if invocation is None:
        return ""
    script = invocation.script or os.path.join(cwd, "scripts", "run_checks.py")
    if not os.path.isfile(script):
        return ""
    _, rest = classify.split_cd(classify.join_lines(classify._shell_source(ev.command)))
    for part in classify._parts(rest):
        if classify.head_word(part) in {"cd", "chdir", "set-location", "sl", "pushd", "push-location", "popd", "pop-location"}:
            return ""
        if invocation.script is None and classify._is_setup(classify.normalize(part)):
            return ""  # An in-command setup may change where Python finds the module.
    return cwd


def on_pre_unrecorded_project_check(con, ev: Event, cwd: str) -> Decision:
    _first_event(con, ev, "pre", cwd)
    return Decision(action="project-check-pre")


# --- shell: the time of a WORKLOG.md entry ------------------------------
# Only commands that mention "worklog" get here (hook.run). A header "## YYYY-MM-DD HH:MM" in text appended to WORKLOG.md
# is compared with the local clock by whole minutes; times inside the entry body are never read.
WORKLOG_CLOCK_SLACK_MIN = 2
# Quoted text, PowerShell here-strings and heredoc bodies are data: a verb or a `>>` inside them appends nothing
# So is a comment: `#` at the start of
# a word up to the line end, and a PowerShell `<# ... #>` block.
_HERE_STRING = lazy_pattern(r"@(['\"])[ \t]*\r?\n.*?\r?\n\1@", re.DOTALL)
_HEREDOC = lazy_pattern(r"(<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\2[^\n]*\n)(?:.*?\n)?[ \t]*\3[ \t]*(?=\r?\n|$)", re.DOTALL)
_BODY = lazy_pattern(r"\x02(\d+)\x02")
_LINE_COMMENT = lazy_pattern(r"(?<![^\s;|&])#[^\n]*")
_STATEMENT_BREAK = lazy_pattern(r"\|\||&&|[;\n]|(?<![>&])&(?![>&])")
_APPEND_REDIRECT = lazy_pattern(r">>[ \t]*((?:\\.|[^\s|;&<>()])+)")  # `/e/My\ Docs/WORKLOG.md`: an escaped space
# Each target group is one greedy run that a fixed character ends (stripped in the code): no backtracking between runs.
_APPEND_CALL = lazy_pattern(r"\[(?:system\.)?io\.file\]::append(?:alltext|alllines|text)\(([^,()]*|\s*\((?:[^()]|\([^()]*\))*\))[,)]",
                          re.IGNORECASE)
_PY_OPEN = lazy_pattern(r"\bopen\(([^,()]*),\s*(?:mode\s*=\s*)?\\?[\"'][rwxbt+]*a", re.IGNORECASE)
_PY_PATH_OPEN = lazy_pattern(r"\.open\(\s*(?:mode\s*=\s*)?\\?[\"'][rwxbt+]*a", re.IGNORECASE)
_PY_LITERAL = lazy_pattern(r"[rRbBuUfF]{0,2}\\?([\"'])[^\"']*\\?\1")
_WORKLOG_NAME = lazy_pattern(r"(?<![\w.-])worklog\.md(?![\w.-])", re.IGNORECASE)
_REDIRECT_WORD = lazy_pattern(r"(?:\d|&)?(?:<{1,3}|>{1,2}\|?)(.*)", re.DOTALL)
_APPEND_VERBS = {"add-content": "add-content", "ac": "add-content", "out-file": "out-file", "tee": "tee",
                 "tee-object": "tee-object"}
_PATH_PARAMS = {"-path", "-literalpath", "-lp", "-pspath", "-filepath"}
_SWITCH_PARAMS = {"-append", "-force", "-nonewline", "-noclobber", "-passthru", "-whatif", "-confirm", "-asbytestream",
                  "-usetransaction"}
_APPEND_FLAGS = {"-a", "-append", "--append"}
_TEE_VALUE_PARAMS = {"-variable", "-encoding", "-inputobject"}  # `tee` is Tee-Object in PowerShell
# Commands that only read or search: a header in a statement made of them is not appended text (e.g.
# `Add-Content WORKLOG.md '## <now>'; Select-String -Path WORKLOG.md -Pattern '## <old>'` got the advice).
_READERS = {"select-string", "sls", "grep", "egrep", "fgrep", "rg", "findstr", "get-content", "gc", "cat", "type", "head",
            "tail", "wc", "git", "test-path", "where-object", "select-object", "measure-object"}
_PREFIX_WORDS = {"&", ".", "command", "builtin", "exec", "sudo"}
_WORKLOG_HEADER = lazy_pattern(r"(?:^|[\"'])[ \t]*##[ \t]+(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?(?![\d:])",
                             re.MULTILINE)


def _appends_to_worklog(command: str) -> bool:
    return _worklog_append_text(command) is not None


def _worklog_append_text(command: str) -> str | None:
    """The text whose entry headers count when the command appends to a file named WORKLOG.md; None when it does not.
    Appends: `>>`, `tee -a` / `tee --append` / `Tee-Object -Append`, `Add-Content` or `ac` (positional, -Path or -LiteralPath),
    `Out-File -Append`, `[IO.File]::AppendAllText|AppendAllLines|AppendText(path, ...)` and a Python `open(path, 'a')`, anywhere in a
    part (`if (...) { Add-Content ... }`, `command tee -a`). A target the text cannot resolve (`$log`, `(Join-Path ...)`)
    counts, since the command names WORKLOG.md: a missed append loses the advice, while the advice also needs a header
    off the clock. The text is every statement except those that only read or search."""
    bodies: list[str] = []

    def hold(m, keep=""):
        bodies.append(m.group(0)[len(keep):])
        return f"{keep}\x02{len(bodies) - 1}\x02"

    text = _HEREDOC.sub(lambda m: hold(m, m.group(1)), _HERE_STRING.sub(hold, command))
    masked, holders = classify._mask_quotes(text)
    masked = _strip_comments(classify._CONTINUATION.sub(" ", masked))

    def plain(s: str) -> str:
        s = classify._unmask(s, holders)
        for _ in range(3):  # bounded: a here-string inside a heredoc body
            s, n = _BODY.subn(lambda m: bodies[int(m.group(1))], s)
            if not n:
                break
        return s

    if not _WORKLOG_NAME.search(plain(masked)):
        return None  # named only in a comment, or as another file (WORKLOG.md.bak)
    appends, kept = False, []
    for statement in _STATEMENT_BREAK.split(masked):
        writes = _statement_appends(statement, holders, plain(statement))
        appends = appends or writes
        if writes or ">" in statement or not _reads_only(statement):
            kept.append(plain(statement))
    return "\n".join(kept) if appends else None


def _strip_comments(masked: str) -> str:
    """A masked text without PowerShell `<# ... #>` blocks (by str.find: linear) and `#` line comments."""
    out, i = [], 0
    while (start := masked.find("<#", i)) >= 0:
        end = masked.find("#>", start + 2)
        if end < 0:
            break  # unterminated: PowerShell refuses the text; keep it
        out.append(masked[i:start])
        i = end + 2
    out.append(masked[i:])
    return _LINE_COMMENT.sub("", "".join(out))


def _target(word: str, holders: list[str]) -> str:
    """"worklog", "other", or "unknown" for a target the text does not resolve (a variable, an expression)."""
    found = "other"
    for w in [word] if word.startswith(("(", "$(", "@(")) else word.split(","):
        raw = classify._unmask(w, holders).strip()
        last = re.split(r"[\\/]", raw.replace('"', "").replace("'", "").strip())[-1]
        if last.casefold() == "worklog.md":
            return "worklog"
        if not last or raw.startswith(("(", "$", "@(")) or any(c in last for c in "$(%"):
            found = "unknown"
    return found


def _statement_appends(statement: str, holders: list[str], text: str) -> bool:
    """Whether one masked statement (text: the same, unmasked) appends to WORKLOG.md or to an unresolved target."""
    def counts(word: str) -> bool:
        return _target(word, holders) != "other"

    if any(counts(m.group(1)) for m in _APPEND_REDIRECT.finditer(statement)):
        return True
    if any(counts(m.group(1).strip()) for m in _APPEND_CALL.finditer(statement)):
        return True
    for m in _PY_OPEN.finditer(text):
        target = m.group(1).strip()
        if _WORKLOG_NAME.search(target) or not _PY_LITERAL.fullmatch(target):
            return True
    if _PY_PATH_OPEN.search(text):
        return True
    for part in statement.split("|"):
        words = _words(part)
        for i, word in enumerate(words):
            verb = _APPEND_VERBS.get(word.casefold())
            if verb:
                targets, append = _append_targets(verb, words[i + 1:])
                if (append or verb == "add-content") and any(counts(t) for t in targets):
                    return True
    return False


def _words(part: str) -> list[str]:
    """The words of one masked command part: a parenthesized group (`(Join-Path ...)`, `$(...)`) is one word, braces
    separate words."""
    words, i, n = [], 0, len(part)
    while i < n:
        if part[i].isspace() or part[i] in "{}":
            i += 1
            continue
        start, depth = i, 0
        while i < n and (depth or not (part[i].isspace() or part[i] in "{}")):
            if part[i] == "(":
                depth += 1
            elif part[i] == ")" and depth:
                depth -= 1
            i += 1
        words.append(part[start:i])
    return words


def _reads_only(statement: str) -> bool:
    found = False
    for part in statement.split("|"):
        words = [w for w in part.replace("{", " ").replace("(", " ").split() if w not in _PREFIX_WORDS]
        if not words:
            continue
        if words[0].casefold() not in _READERS:
            return False
        found = True
    return found


def _append_targets(verb: str, words: list[str]) -> tuple[list[str], bool]:
    """(target words, whether an append flag is set) of one Add-Content, Out-File, tee or Tee-Object call. Add-Content
    and Out-File take their path at the first position; every operand of tee is a file (GNU tee; PowerShell's tee is
    Tee-Object, whose first position is its path). An unfamiliar named parameter takes the next word as its value.
    A redirection operand is no target: `< WORKLOG.md` is input, `> x` overwrites."""
    targets, positional, append, i = [], [], False, 0
    while i < len(words):
        word = words[i]
        redirect = _REDIRECT_WORD.fullmatch(word)
        if redirect:
            i += 1 if redirect.group(1) else 2
            continue
        name, colon, value = word.partition(":")
        name = name.casefold()
        if name.startswith("-") and len(name) > 1:
            if name in _PATH_PARAMS:
                targets += [value] if colon else words[i + 1:i + 2]
                i += 0 if colon else 1
            elif name in _APPEND_FLAGS or verb == "tee" and re.fullmatch(r"-[a-z]{1,3}", name) and "a" in name:
                append = True  # GNU tee groups its short options: -ai
            elif not (colon or name in _SWITCH_PARAMS or verb == "tee" and name not in _TEE_VALUE_PARAMS):
                i += 1  # a named parameter with its value (-Value, -Encoding, -Variable ...); no GNU tee option has one
        else:
            positional.append(word)
        i += 1
    return targets + (positional if verb.startswith("tee") else positional[:1]), append


def worklog_clock_note(command: str, now: float | None = None) -> tuple[str, str, int] | None:
    """(advice, header, minutes apart) when the command appends to WORKLOG.md an entry header more than
    WORKLOG_CLOCK_SLACK_MIN minutes off the local clock; None otherwise. Text only: no files, no database."""
    from datetime import datetime

    if "worklog.md" not in command.casefold():
        return None
    appended = _worklog_append_text(command)
    if appended is None:
        return None
    text = re.sub(r"\\[nr]|`[nr]", "\n", appended)
    clock = int((now if now is not None else time.time()) // 60) * 60
    for day, hm in _WORKLOG_HEADER.findall(text):
        try:
            stamp = datetime.strptime(f"{day} {hm}", "%Y-%m-%d %H:%M").timestamp()  # naive: the local clock
        except (ValueError, OverflowError, OSError):
            continue
        minutes = round(abs(stamp - clock) / 60)
        if minutes > WORKLOG_CLOCK_SLACK_MIN:
            from . import messages

            header = f"{day} {hm}"
            return messages.worklog_clock(header, time.strftime("%Y-%m-%d %H:%M", time.localtime(clock)), minutes), \
                header, minutes
    return None


def record_worklog_clock(con, ev: Event, note: tuple[str, str, int]) -> None:
    """One worklog_clock signal per advice shown: what was advised, so its effect can be measured later."""
    try:
        from .paths import project_id

        root, _ = find_root(_shell_cwd(ev)) if ev.cwd else ("", "unknown")
        # Optional: written without waiting, skipped while another writer holds the database.
        _signal(con, ev, project_id(root) if root else "", "worklog_clock", note[1], None, detail=f"{note[2]} min",
                no_wait=True)
    except Exception:  # noqa: BLE001, S110 - accounting never fails the hook
        pass


def stdin_python_call(ev: Event) -> str | None:
    """The Python call of a Claude shell command on Windows that would wait on an empty standard input
    (stdin_python.py), or None. Text only; the substring test keeps the cost off every other command."""
    if ev.client != "claude" or not WINDOWS or ev.kind != "pre" or "python" not in ev.command.casefold():
        return None
    from . import stdin_python

    return stdin_python.hang(ev.command, shell_tool(ev))


def on_pre_stdin_python(con, ev: Event, call: str) -> Decision:
    """Hold the call once (the tool would sit until its timeout); an identical repeat in this context within
    OVERRIDE_WINDOW_S runs, as a held check does. Without a session or a database the text is advice only."""
    from . import messages

    key = _h(ev.command)
    if con is None or not ev.session:
        return Decision(context=messages.stdin_python_note(call), action="stdin-python-note")
    try:
        from .paths import project_id

        root, _ = find_root(_shell_cwd(ev)) if ev.cwd else ("", "unknown")
        project = project_id(root) if root else ""
        earlier = con.execute(
            "SELECT 1 FROM signals WHERE type='stdin_python' AND status='shown' AND client=? AND session=? "
            "AND agent IS ? AND key=? AND t>=? LIMIT 1",
            (ev.client, ev.session, ev.agent, key, time.time() - OVERRIDE_WINDOW_S),
        ).fetchone()
        if earlier is not None:
            _signal(con, ev, project, "stdin_python", key, None, status="overridden", detail=call, no_wait=True)
            return Decision(action="stdin-python-repeat")
        if not _signal(con, ev, project, "stdin_python", key, None, detail=call, no_wait=True):
            return Decision(context=messages.stdin_python_note(call), action="stdin-python-note")
    except Exception:  # noqa: BLE001 - without a record a repeat could never run: advise only
        return Decision(context=messages.stdin_python_note(call), action="stdin-python-note")
    return Decision(deny_reason=messages.stdin_python(call), action="stdin-python")


class LessonPick:
    """Lessons picked for a shell command: the text, and what to record (signal lesson_shown) once it is shown."""

    def __init__(self, text: str, root: str, ids: list[str]):
        self.text, self.root, self.ids = text, root, ids


def pre_shell_lesson(ev: Event, scope: tuple[str, str] | None = None, *, record: bool = True) -> LessonPick | None:
    """record=False: the caller may still drop the lesson (a held or duplicate command) and calls record_lessons_shown
    only when the lesson is in its answer, so a lesson never counts as shown without being shown."""
    from . import lessons, messages

    if not ev.cwd or not 0 < len(ev.command) <= MAX_OUT_BYTES:
        return None
    root, kind = scope or find_root(_shell_cwd(ev))
    if kind == "unknown" or not config.load(root).enabled:
        return None
    items = lessons.for_session(root, role=ev.agent_role or "unknown", command=ev.command, limit=lessons.MAX_SHOWN,
                                deduplicate=True)
    if items and ev.session:
        items = _unshown_lessons(ev, root, items, record)
    items = items[:2]
    return LessonPick(messages.lessons_block(items), root, [it["id"] for it in items]) if items else None


def record_lessons_shown(con, ev: Event, pick: LessonPick) -> None:
    """The lesson picked with record=False is in the hook's answer now: one lesson_shown row per lesson."""
    if not ev.session:
        return
    from .paths import project_id

    try:
        for lesson_id in pick.ids:
            _signal(con, ev, project_id(pick.root), "lesson_shown", lesson_id, None)
    except Exception:  # noqa: BLE001, S110 - accounting never fails the hook
        pass


def _unshown_lessons(ev: Event, root: str, items: list[dict], record: bool = True) -> list[dict]:
    """A lesson at its command is shown once per session, client, agent and lesson id (signal lesson_shown): the same
    lesson on every matching command was noise. The database is opened only when a lesson matched."""
    from . import store
    from .paths import project_id

    try:
        con = store.connect()
    except Exception:  # noqa: BLE001 - a lesson never fails the hook
        return items
    try:
        fresh = [it for it in items if con.execute(
            "SELECT 1 FROM signals WHERE session=? AND agent=? AND type='lesson_shown' AND key=? AND client=? LIMIT 1",
            (ev.session, ev.agent, it["id"], ev.client)).fetchone() is None][:2]
        if record:
            for it in fresh:
                _signal(con, ev, project_id(root), "lesson_shown", it["id"], None)
        return fresh
    except Exception:  # noqa: BLE001 - a busy database shows the lessons unrecorded, as before
        return items
    finally:
        con.close()


def _has_project_receipt(con, ev: Event, part: str, cwd: str, ended: float) -> bool:
    if not (ev.session and ev.tool_use_id and ev.response_present and ev.output_complete and ev.response_text):
        return False
    if ev.background or ev.interrupted or len(ev.response_text) > MAX_OUT_BYTES:
        return False
    pre = con.execute("SELECT t FROM seen WHERE tool_use_id=? AND kind='pre'", (_event_key(ev, "pre", cwd),)).fetchone()
    if pre is None:
        return False
    from .project_receipts import has_recorded_check

    return has_recorded_check(cwd, part, ev.response_text, pre["t"], ended)


_RUN_WRAPPER = lazy_pattern(
    r"(?:timeout(?:[ \t]+(?:-[ks][ \t]+\S+|--\S+|-v))*[ \t]+\d+(?:\.\d+)?[smhd]?|time(?:[ \t]+-p)?)[ \t]+")


def _project_receipt_outcome(ev: Event, row, text: str, ended: float) -> tuple[str, str] | None:
    """The outcome of a literal run_checks behind an output window, from the project receipt it is proven to have
    written in this run. A partial or
    incomplete project verdict decides nothing."""
    check = _project_check_part(classify._check_parts(ev.command, [], [], ev.argv))
    if not check:
        return None
    if ev.argv is None:  # the live form starts with `timeout 900`: a wrapper changes neither the run nor its receipt
        while m := _RUN_WRAPPER.match(check):
            check = check[m.end():]
    from .project_receipts import recorded_check

    record = recorded_check(row["cwd"], check, text, row["t_start"], ended, argv=ev.argv)
    if record is None or record["partial"]:
        return None
    label = f"project receipt {record['file']}: {record['verdict'].upper()}"
    return {"green": ("pass", label), "red": ("fail", label)}.get(record["verdict"])


def _unrecorded_check_tip(con, ev: Event, root: str, cfg, cwd: str, ended: float) -> str | None:
    """A command that ran a check mixed with other steps (searches, other tools, a redirect into a file and a read
    of it): the hooks cannot record it. Say so once per repository, client, agent and session, so the agent can
    run a check others rely on as its own command. All
    worktrees of one repository count as one: per worktree, one session got 45 such tips."""
    from . import messages
    from .paths import project_id
    if not cfg.enabled:
        return None
    parts = classify._check_parts(ev.command, cfg.extra, cfg.ignore, ev.argv)
    if not parts or not parts[0] or classify.is_verification(ev.command, cfg.extra, cfg.ignore, argv=ev.argv):
        return None
    project_check = _project_check_part(parts)
    if project_check and _has_project_receipt(con, ev, project_check, cwd, ended):
        return None
    from .redact import redact

    original = parts[0][0]
    part = redact(original)
    project = project_id(root)
    if ev.session:
        from .attribution import digest
        from .fingerprint import _git_common_dir

        common = _git_common_dir(root)  # plain reads of .git, gitdir: and commondir; None outside Git
        repository = "repo:" + digest(common)[:16] if common else "project:" + project
        if con.execute("SELECT 1 FROM signals WHERE session=? AND agent=? AND type='unrecorded_check' AND client=? "
                       "AND status='shown' AND (fp=? OR (fp IS NULL AND project=?)) LIMIT 1",
                       (ev.session, ev.agent, ev.client, repository, project)).fetchone():
            return None
    else:
        repository = None
    # A check whose program the shell could not start never ran: the tip must not offer the same command again.
    program = classify.launch_failure(original, ev.response_text)
    shown = redact(program) if program else None
    if shown is not None and (len(shown) > 200 or not shown.isprintable()):
        shown = ""
    _signal(con, ev, project, "unrecorded_check", part[:200], repository, detail="not_started" if program else "")
    launch = _tip_launch(part)
    env, check = launch or ("", part)
    return messages.unrecorded_check(check, safe_to_copy=launch is not None and part == original and len(part) <= 4000
                                     and part.isprintable(), not_started=shown, env=env)


_TIP_TIME = lazy_pattern(r"time(?:[ \t]+-p)?[ \t]+")
_TIP_SETTINGS = lazy_pattern(r"""(?:[A-Za-z_]\w*=(?:"[^"`$]*"|'[^']*'|[^\s"'`;|&<>()]*)[ \t]+)+""")
_TIP_SHELL_SYNTAX = lazy_pattern(r"[({!]|\[\[|(?:if|for|while|until|case|function|exec|time|then|do|else|elif)(?:\s|$)")


def _tip_launch(part: str) -> tuple[str, str] | None:
    """(Variable settings to put before `aieff`, the command after `aieff run --`) for a check part, or None when the
    part cannot start as `aieff run -- <part>`: `aieff run` starts argv[0] without a shell (tips offered
    `aieff run -- time …`, `aieff run -- NAME=value …` and `aieff run -- (…`). A leading `time` is dropped
    (the receipt keeps the duration); leading `NAME=value` settings go before `aieff`, which passes them on."""
    text = part.removeprefix("& ").lstrip()
    if m := _TIP_TIME.match(text):
        text = text[m.end():]
    env = m.group(0) if (m := _TIP_SETTINGS.match(text)) else ""
    text = text[len(env):]
    if m := _TIP_TIME.match(text):
        text = text[m.end():]
    if not text or _TIP_SHELL_SYNTAX.match(text) or text.count("(") != text.count(")"):
        return None
    return env, text


# --- any tool: identical output repeated -------------------------------------------------

def on_post_repeat(con, ev: Event, label: str, input_key: str, cfg=None, scope=None, *, cwd: str | None = None) -> Decision:
    from . import fingerprint, messages, store
    from .paths import project_id

    if not ev.session or not ev.response_present:
        return Decision(action="no-session", scope=scope)
    if cfg is None:
        scope = root, kind = fingerprint.resolve_root(ev.cwd or ".")
        if kind == "unknown":
            return Decision(action="scope-unknown", scope=scope)
        cfg = config.load(root)
    if not cfg.enabled:  # enabled = false: no advice at all
        return Decision(action="disabled", scope=scope)
    text = stable_text(ev.response_text)
    if not text:
        return Decision(action="empty-output", scope=scope)
    epoch, edits = store.get_ctx(con, ev.session, ev.agent)
    project = project_id(scope[0])
    ih, oh = _h(f"{project}|{ev.client}|{ev.tool}|{input_key}"), _h(text)
    row = con.execute(
        "SELECT * FROM streaks WHERE session=? AND agent=? AND epoch=? AND tool=? AND input_hash=?",
        (ev.session, ev.agent, epoch, ev.tool, ih)).fetchone()
    if row is not None and row["out_hash"] == oh and row["edits"] == edits:
        count, advised = row["count"] + 1, row["advised"]
    else:
        count, advised = 1, 0
    threshold = 2 if len(text) >= BIG_OUTPUT else 3
    fire = count >= threshold and not advised and _advice_budget_left(con, ev)
    con.execute(
        "INSERT INTO streaks(session, agent, epoch, tool, input_hash, out_hash, count, edits, advised, t) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session, agent, epoch, tool, input_hash) DO UPDATE SET "
        "out_hash=excluded.out_hash, count=excluded.count, edits=excluded.edits, advised=excluded.advised, t=excluded.t",
        (ev.session, ev.agent, epoch, ev.tool, ih, oh, count, edits, int(advised or fire), time.time()),
    )
    if not fire:
        return Decision(action=f"streak-{count}", scope=scope)
    _signal(con, ev, project, "repeat_output", ih, oh, None, "shown", None, f"{ev.tool_name} x{count}", cwd=cwd)
    return Decision(context=messages.repeat_output(label, count, len(text)), action="repeat-output", scope=scope)


def on_post_read(con, ev: Event) -> Decision:
    ti = ev.tool_input
    key = "|".join(str(ti.get(k, "")) for k in ("file_path", "offset", "limit", "pages"))
    name = os.path.basename(str(ti.get("file_path", "file")))
    return on_post_repeat(con, ev, f"Reading {name} (same range)", key)


# --- context lifecycle ----------------------------------------------------------------------

def _record_context_injected(con, ev: Event, scope, action: str, context: str | None,
                             state_chars: int, lessons_chars: int) -> None:
    """Record injected context size once per session/subagent start (never per command)."""
    if con is None:
        return
    try:
        from .attribution import scoped

        project = scoped(*scope)[0] if scope and len(scope) == 2 and scope[1] != "unknown" else None
        payload = json.dumps({
            "chars": len(context or ""),
            "state_chars": max(0, int(state_chars)),
            "lessons_chars": max(0, int(lessons_chars)),
            "action": (action or "")[:40],
            "source": (ev.source or "")[:40],
        }, ensure_ascii=True, separators=(",", ":"))
        _signal(con, ev, project or "", "context_injected", ev.kind, "", None, "recorded", None, payload,
                cwd=ev.cwd or None, no_wait=True)
    except Exception:  # noqa: BLE001, S110 - optional telemetry never breaks session start
        pass


def on_session_start(con, ev: Event) -> Decision:
    import sqlite3

    from . import fingerprint, lessons, messages, startup, store

    if ev.source in ("compact", "clear"):
        store.bump_ctx(con, ev.session, ev.agent, epoch=1)
    try:
        cleaned = store.gc(con)
    except sqlite3.Error:
        cleaned = {"skipped": True}
    if not cleaned.get("skipped"):  # once a day: a detached `aieff backup --if-due` (backup.py, 1.7.3)
        from . import backup

        try:
            if backup.wanted():
                backup.spawn()
        except OSError:
            pass
    update_sys = update_ctx = None
    try:
        from . import update_manager

        update_sys, update_ctx = update_manager.session_start_hook(ev.source)
    except Exception:  # noqa: BLE001 - update check/notice is optional and never breaks session start
        update_sys = update_ctx = None
    scope = root, kind = fingerprint.resolve_root(ev.cwd or ".")
    if kind == "unknown":
        if update_sys or update_ctx:
            _record_context_injected(con, ev, scope, "update", update_ctx, 0, 0)
            return Decision(context=update_ctx, action="update", scope=scope, system_message=update_sys)
        _record_context_injected(con, ev, scope, "scope-unknown", None, 0, 0)
        return Decision(action="scope-unknown", scope=scope)
    cfg = config.load(root)
    # enabled = false switches the project off completely, lessons included
    lesson_block = None
    if cfg.enabled:
        if ev.source in ("resume", "compact"):
            from .attribution import scoped

            if ev.cwd and scoped(*scope)[0]:
                try:
                    lesson_block = startup.lesson_context(root, role=ev.agent_role or "unknown", limit=2, include_global=True)
                except Exception:  # noqa: BLE001 - the state card can still arrive
                    lesson_block = None
        else:
            items = lessons.for_session(root)
            if items:
                lesson_block = messages.lessons_block(items)
    blocks, actions = [], []
    try:
        state = startup.card(con, ev.cwd, ev.client, ev.source, resolved=(root, kind, cfg))
    except Exception:  # noqa: BLE001 - the card is optional; lessons must still arrive
        state = None
    if state:
        blocks.append(state)
        actions.append("state")
    if lesson_block:
        blocks.append(lesson_block)
        actions.append("lessons")
    if update_ctx:
        blocks.append(update_ctx)
        actions.append("update")
    if not blocks and not update_sys:
        _record_context_injected(con, ev, scope, "no-lessons", None, 0, 0)
        return Decision(action="no-lessons", scope=scope)
    text = "\n".join(blocks) if blocks else None
    action = "+".join(actions) if actions else "update"
    _record_context_injected(con, ev, scope, action, text, len(state or ""), len(lesson_block or ""))
    return Decision(context=text, action=action, scope=scope, system_message=update_sys)


# --- Codex wait_agent: one long wait instead of a chain of short ones ---------------------------

WAIT_FLOOR_MS = 300_000     # wait_agent returns as soon as any agent has an update, so a long timeout costs nothing
WAIT_CHAIN_GAP_S = 30       # a new wait this soon after a timed-out one, with nothing else in between, is a chain
WAIT_CHAIN_LEN = 2          # timed-out waits in a row before the next one is lengthened (two short waits stay short)
WAIT_CHAIN_SPAN_S = 900
_WAIT_HISTORY = (
    "SELECT t, detail FROM signals WHERE session=? AND agent=? AND client=? AND key='wait_agent' "
    "AND type IN ('wait_result','wait_activity') ORDER BY t DESC, id DESC LIMIT ?"
)


def on_pre_wait(con, ev: Event) -> Decision:
    """Lengthen a wait_agent call only inside a chain: the same agent's last two wait_agent calls timed out, the
    newer one moments ago. The first and second short wait, a short wait after other work, every other argument,
    the early return when an agent finishes and the client's own cancel stay as they are. Off in a project with
    [wait] extend_agent_waits = false, and everywhere with AIEFF_MODE=advise."""
    ti = ev.tool_input
    timeout = ti.get("timeout_ms")
    if not ev.session or (isinstance(timeout, (int, float)) and timeout >= WAIT_FLOOR_MS):
        return Decision(action="wait-as-is")
    from . import fingerprint

    scope = root, kind = fingerprint.resolve_root(ev.cwd or ".")
    if kind == "unknown":
        return Decision(action="wait-as-is", scope=scope)
    cfg = config.load(root)
    if not cfg.enabled or not cfg.wait_extend or os.environ.get("AIEFF_MODE", "").lower() == "advise":
        return Decision(action="wait-as-is", scope=scope)
    last = con.execute(_WAIT_HISTORY, (ev.session, ev.agent, ev.client, WAIT_CHAIN_LEN)).fetchall()
    now = time.time()
    if (len(last) < WAIT_CHAIN_LEN or any(r["detail"] != "timeout" for r in last)
            or now - last[0]["t"] > WAIT_CHAIN_GAP_S or now - last[-1]["t"] > WAIT_CHAIN_SPAN_S):
        return Decision(action="wait-as-is", scope=scope)
    new_input = dict(ti)
    new_input["timeout_ms"] = WAIT_FLOOR_MS
    _signal(con, ev, "", "wait_extended", "wait_agent", "", None, "shown", None, f"{timeout}->{WAIT_FLOOR_MS}")
    return Decision(updated_input=new_input, action="wait-extended", scope=scope)


def wait_target_key(ev: Event, cwd: str) -> str | None:
    """An opaque key for an explicitly named target set and tool."""
    from .attribution import digest
    from .events import identifier
    from .paths import cwd_key

    targets = ev.tool_input.get("targets")
    if (not cwd or not isinstance(targets, list) or not 1 <= len(targets) <= 64
            or any(not identifier(target) for target in targets)):
        return None
    return digest(cwd_key(cwd), ev.tool_name, sorted(set(targets)))


def _wait_result(ev: Event) -> str:
    if ev.kind != "post" or ev.interrupted or not ev.response_present or not ev.output_complete:
        return "unknown"
    text = ev.response_text.strip()
    response = getattr(ev, "wait_response", None)
    if response is None and text.startswith("{") and len(text) <= 8192:
        try:
            response = json.loads(text)
        except ValueError:
            return "unknown"
    if isinstance(response, dict):
        status = response.get("status")
        if response.get("heartbeat") is True or status in ("heartbeat", "idle"):
            return "heartbeat"
        message = response.get("message")
        if response.get("timed_out") is True:
            # A structured timeout with a status update or an unfamiliar field is ambiguous.
            if (not response.keys() - {"timed_out", "status", "message"}
                    and status in (None, {})
                    and (message is None or _plain_wait_timeout(message))):
                return "timeout"
            return "unknown"
        return "update" if response.get("timed_out") is False or status else "unknown"
    if text.lower() in ("heartbeat", "idle heartbeat"):
        return "heartbeat"
    if _plain_wait_timeout(text):
        return "timeout"
    return "update" if text else "unknown"


def _plain_wait_timeout(text) -> bool:
    return isinstance(text, str) and text.strip().lower() in ("wait timed out.", "wait timed out")


def on_post_wait(con, ev: Event) -> Decision:
    if not _first_event(con, ev, "wait-post"):
        return Decision(action="duplicate")
    result = _wait_result(ev)
    _signal(con, ev, "", "wait_result", "wait_agent", "", status="seen", detail=result)
    if ev.client == "codex" and ev.session:
        from . import screen

        try:
            screen.mark_wait_chain(ev.client, ev.session, ev.agent, open_=(result == "timeout"))
        except OSError:
            pass
    return Decision(action=f"wait-{result}")


def _record_wait_activity(con, ev: Event) -> None:
    """A delivered shell result ends this agent's current timeout chain, if it has one."""
    from . import screen

    last = con.execute(_WAIT_HISTORY, (ev.session, ev.agent, ev.client, 1)).fetchone()
    if last is not None and last["detail"] == "timeout" and time.time() - last["t"] <= WAIT_CHAIN_SPAN_S:
        _signal(con, ev, "", "wait_activity", "wait_agent", "", status="seen", detail="shell-result")
        try:
            screen.mark_wait_chain(ev.client, ev.session, ev.agent, open_=False)
        except OSError:
            pass
    elif last is not None:
        # Remove only if the marker predates the non-timeout/expired event, so a concurrent wait_agent is never lost.
        try:
            marker = screen.wait_chain_marker(ev.client, ev.session, ev.agent)
            if os.stat(marker).st_mtime <= last["t"]:
                screen.mark_wait_chain(ev.client, ev.session, ev.agent, open_=False)
        except OSError:
            pass


def on_subagent_start(con, ev: Event) -> Decision:
    if ev.client != "claude":
        return Decision(action="ignored")
    scope = None
    state_text = lesson_text = text = None
    try:
        from . import fingerprint, startup

        if ev.cwd:
            scope = fingerprint.resolve_root(ev.cwd)
        state_text, lesson_text, text = startup.subagent_card_parts(con, ev.cwd, scope)
    except Exception:  # noqa: BLE001 - optional context; never block a subagent
        state_text = lesson_text = text = None
    action = "subagent-card" if text else "subagent-nothing"
    lessons_len = len(lesson_text or "") if text else 0
    if text and state_text:
        state_len = max(0, len(text) - lessons_len - (1 if lessons_len and len(text) > lessons_len else 0))
    else:
        state_len = 0
    _record_context_injected(con, ev, scope, action, text, state_len, lessons_len)
    return Decision(context=text, action=action, scope=scope)


def dispatch(con, ev: Event, plan: PrePlan | None = None, *, wrapped_run=None) -> Decision:
    from . import store

    if ev.kind == "subagentstart":
        return on_subagent_start(con, ev)
    if ev.kind == "pre":
        if ev.tool == "shell" and plan is not None:
            return on_pre_shell(con, ev, plan)
        if ev.tool == "wait":
            return on_pre_wait(con, ev)
        return Decision(action="ignored")
    if ev.kind in ("post", "postfail") and ev.tool == "wait":
        return on_post_wait(con, ev)
    if ev.kind in ("post", "postfail"):
        if ev.tool == "edit":
            store.bump_ctx(con, ev.session, ev.agent, edits=1)
            return Decision(action="edit")
        if ev.tool == "shell":
            return on_post_shell(con, ev, wrapped_run)
        if ev.tool == "read" and ev.kind == "post":
            return on_post_read(con, ev)
        return Decision(action="ignored")
    if ev.kind == "compact":
        store.bump_ctx(con, ev.session, ev.agent, epoch=1)
        return Decision(action="epoch")
    if ev.kind == "sessionstart":
        return on_session_start(con, ev)
    return Decision(action="ignored")

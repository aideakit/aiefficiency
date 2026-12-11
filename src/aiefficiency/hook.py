"""Hook entry point for Claude Code and Codex. Fails open: on any error it prints nothing and exits 0."""

from __future__ import annotations

import _thread
import os
import sys
import time

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def state_dir_str() -> str:  # same rule as paths.state_dir(), without importing pathlib
    return os.environ.get("AIEFF_STATE_DIR") or os.path.join(os.environ.get("AIEFF_HOME") or _REPO, "state")


def disabled_flag_str() -> str:
    return os.path.join(os.environ.get("AIEFF_RUNTIME_CONTROL_DIR") or state_dir_str(), "DISABLED")

# The owner's hard limit (1.4.6): no hook call may outlive this, whatever it is doing. AIEFF_HOOK_DEADLINE_S overrides
# it for tests only; a value that is not a number in (0, 600] keeps the default.
HARD_DEADLINE_S = 6.0
# What the watchdog names, whether the answer is being written, and (1.7.4) the hook's start, when stdin was read and
# the main thread, so a deadline or an error says where the time went without logging every call.
_ACTIVE: dict = {"event": "", "writing": False, "t0": None, "stdin_s": None, "main": None}


def _elapsed() -> str:
    t0 = _ACTIVE.get("t0")
    return f"{time.monotonic() - t0:.1f} s" if t0 is not None else "?"


def _where(thread_id) -> str:
    """Innermost frames of the main thread: the innermost one, then AIEFFICIENCY's own, at most six, innermost first.
    Only on the deadline path: sys._current_frames costs nothing on the common one."""
    try:
        frame = sys._current_frames().get(thread_id)
    except Exception:  # noqa: BLE001 - a diagnostic never affects the exit
        return "?"
    out = []
    while frame is not None and len(out) < 6:
        code = frame.f_code
        name = os.path.basename(code.co_filename)
        if not out or "aiefficiency" in code.co_filename.replace("\\", "/"):
            out.append(f"{name}:{frame.f_lineno} {code.co_name}")
        frame = frame.f_back
    return " <- ".join(out) or "?"


def _deadline_s() -> float:
    try:
        value = float(os.environ.get("AIEFF_HOOK_DEADLINE_S") or HARD_DEADLINE_S)
    except ValueError:
        return HARD_DEADLINE_S
    return value if 0 < value <= 600 else HARD_DEADLINE_S  # also rejects nan and inf


def _watchdog(done, seconds: float, client: str, cli_event: str) -> None:
    """Ends the process with exit 0 and no output once the deadline passes (fail open: the client proceeds).
    os._exit skips buffered output and cleanup on purpose. SQLite stays consistent: the store runs in autocommit
    and WAL mode, so a statement killed mid-write leaves no commit frame and is simply not there for the next reader."""
    if done.acquire(timeout=seconds) or (_ACTIVE["writing"] and done.acquire(timeout=1.0)):
        return  # finished in time, or was already writing its answer when the deadline came
    try:
        d = state_dir_str()
        os.makedirs(d, exist_ok=True)
        stdin_s = _ACTIVE.get("stdin_s")
        stdin = f"stdin read after {stdin_s:.1f} s" if stdin_s is not None else "stdin not read yet"
        with open(os.path.join(d, "errors.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} HookDeadline at hook.py: {client} "
                    f"{_ACTIVE['event'] or cli_event or '?'} still running after {seconds:g} s; "
                    f"ended with exit 0 and no output; {stdin}; pid {os.getpid()}; "
                    f"at {_where(_ACTIVE.get('main'))}\n")
    except Exception:  # noqa: BLE001, S110 - the exit below must happen whatever the log does
        pass
    finally:
        os._exit(0)


_HOOK_EVENT = {"pre": "PreToolUse", "post": "PostToolUse", "postfail": "PostToolUseFailure",
               "sessionstart": "SessionStart", "subagentstart": "SubagentStart"}


def _log_error(exc: BaseException) -> None:
    try:
        import traceback

        d = state_dir_str()
        os.makedirs(d, exist_ok=True)
        tb = traceback.extract_tb(exc.__traceback__)
        where = f"{os.path.basename(tb[-1].filename)}:{tb[-1].lineno}" if tb else "?"
        with open(os.path.join(d, "errors.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {type(exc).__name__} at {where}: {str(exc)[:200]}"
                    f" (hook {_ACTIVE.get('event') or '?'}, {_elapsed()} after start)\n")
    except Exception:  # noqa: BLE001, S110 - logging must never raise out of a fail-open hook (str(exc) can raise)
        pass


def render(decision, ev) -> dict | None:
    name = _HOOK_EVENT.get(ev.kind)
    if decision.updated_input is not None and ev.kind == "pre":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                       "updatedInput": decision.updated_input}}
    if decision.deny_reason and ev.kind == "pre":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": decision.deny_reason}}
    sys_msg = getattr(decision, "system_message", None)
    if sys_msg and name:
        out: dict = {"systemMessage": sys_msg}
        if decision.context:
            out["hookSpecificOutput"] = {"hookEventName": name, "additionalContext": decision.context}
        return out
    if decision.context and name:
        return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": decision.context}}
    return None


def _plain_git_inspection(ev) -> bool:
    """Common read-only Git calls need no runner imports unless a project treats one as a check."""
    if "\n" in ev.command or "\r" in ev.command:
        return False
    args = ev.command.split()
    if len(args) < 2 or args[0] != "git" or args[1] not in {"status", "diff", "log", "show", "rev-parse"}:
        return False
    if any(not all(ch.isalnum() or ch in "-_./" for ch in arg) for arg in args[2:]):
        return False
    from . import config

    command = " ".join(args).casefold()
    folder = os.path.abspath(ev.cwd or ".")
    while True:
        if os.path.isfile(os.path.join(folder, config.PROJECT_CONFIG)):
            cfg = config.load(folder)
            if cfg.error or any(str(value).casefold() in command for value in cfg.extra):
                return False
        parent = os.path.dirname(folder)
        if parent == folder or os.path.exists(os.path.join(folder, ".git")):
            return True
        folder = parent


def _shape(value, depth: int = 0):
    """Keys and types of a hook payload, never its values; a string that holds JSON shows that JSON's shape."""
    if depth > 6:
        return "..."
    if isinstance(value, dict):
        return {str(k)[:64]: _shape(v, depth + 1) for k, v in list(value.items())[:64]}
    if isinstance(value, list):
        return [_shape(value[0], depth + 1)] if value else []
    if isinstance(value, str):
        if value.lstrip()[:1] in ("{", "["):
            try:
                import json

                return {"json": _shape(json.loads(value), depth + 1)}
            except ValueError:
                pass
        return f"str[{len(value)}]"
    return type(value).__name__


def _record_shape(payload: dict, client: str, cli_event: str) -> None:
    """AIEFF_DEBUG_PAYLOAD=1: append the payload's shape to <state>/payload-shapes.jsonl, at most 1 MB."""
    try:
        import json

        path = os.path.join(state_dir_str(), "payload-shapes.jsonl")
        if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        line = json.dumps({"t": round(time.time(), 3), "client": client, "event": cli_event, "shape": _shape(payload)})
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001, S110 - a diagnostic never affects the hook
        pass


def run(client: str, cli_event: str, raw: str) -> tuple[dict | None, str]:
    if client != "codex":
        return _run(client, cli_event, raw)
    from .events import codex_shell_env

    with codex_shell_env():
        return _run(client, cli_event, raw)


def _refresh_lesson_words() -> None:
    try:
        from . import lessons

        lessons.write_screen_words()
    except PermissionError:
        pass  # another concurrent hook won the atomic replace of lesson-words.json
    except Exception as exc:  # noqa: BLE001 - self-healing cache never affects the hook
        _log_error(exc)


def _record_early_exit(ev, t0: float, what: str) -> None:
    """Measure early exits with AIEFF_MEASURE_EARLY=1, or 1-in-N random sampling without a shared counter."""
    elapsed_ms = (time.perf_counter() - t0) * 1000
    try:
        measure_all = os.environ.get("AIEFF_MEASURE_EARLY") == "1"
        if measure_all:
            action = what
        else:
            from . import screen

            every = screen.sample_every()
            if not screen.sampled(every):
                return
            action = screen.sample_action(every, what)
        from . import store

        con = store.connect()
        try:
            _timing(con, ev, t0, action, ms=elapsed_ms)
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - optional sampling never fails the fast path
        _log_error(exc)


def _run(client: str, cli_event: str, raw: str) -> tuple[dict | None, str]:
    t0 = time.perf_counter()
    from . import _fastjson, events

    payload = _fastjson.loads(raw) if raw.strip() else {}  # 1.9.9: json imports re, about 12 ms a hook process
    if not isinstance(payload, dict):
        return None, "bad-payload"
    if os.environ.get("AIEFF_DEBUG_PAYLOAD") == "1":
        _record_shape(payload, client, cli_event)
    ev = events.from_payload(payload, client, cli_event)
    _ACTIVE["event"] = ev.raw_event or ev.kind
    if ev.kind == "pre" and ev.client == "claude" and ev.tool_name in ("Agent", "Task"):
        from . import delegation_advice  # 1.4.8: the brief of a subagent, before it starts

        return delegation_advice.on_pre_agent(ev, t0)
    if ev.kind not in ("pre", "post", "postfail", "sessionstart", "compact", "subagentstart"):
        return None, "ignored"
    if ev.kind == "subagentstart" and ev.client != "claude":
        return None, "ignored"
    if ev.kind in ("pre", "post", "postfail") and (ev.tool == "other" or (ev.kind == "pre" and ev.tool not in ("shell", "wait"))):
        return None, "ignored"
    if ev.tool == "shell" and ev.kind in ("pre", "post", "postfail"):
        from . import screen

        screen_reason = screen.full_path_reason(ev)
        if screen_reason is None:
            what = "not-verification" if ev.kind == "pre" else "ordinary-post"
            _record_early_exit(ev, t0, what)
            return None, what
        if screen_reason == "lesson-stale":
            _refresh_lesson_words()
    plan = aieff_run = None
    lesson = None
    project_check_cwd = ""
    worklog = sleep = None
    if ev.kind == "pre" and ev.tool == "shell" and "python" in ev.command.casefold():
        from . import detectors  # 1.6.6: Python waiting on an empty standard input until the tool timeout

        if call := detectors.stdin_python_call(ev):
            from . import store

            try:
                con = store.connect()
            except Exception:  # noqa: BLE001 - the advice still shows without the database
                con = None
            try:
                decision = detectors.on_pre_stdin_python(con, ev, call)
                if con is not None:
                    _timing(con, ev, t0, decision.action)
            finally:
                if con is not None:
                    con.close()
            return render(decision, ev), decision.action
    if ev.kind == "pre" and ev.tool == "shell":
        if "worklog" in ev.command.casefold():  # the only cost of this advice for any other command
            from . import detectors
            worklog = detectors.worklog_clock_note(ev.command)
        lowered = ev.command.casefold()
        if "sleep" in lowered or "timeout" in lowered or "ping" in lowered:  # the one level-2 hint that is on
            from . import sleep_hint
            sleep = sleep_hint.note(ev, state_dir_str())
        if not _plain_git_inspection(ev):
            from . import detectors
            plan = detectors.plan_pre_shell(ev)
            if plan is None:
                aieff_run = detectors.plan_aieff_run(ev)
                if aieff_run is None:
                    project_check_cwd = detectors.unrecorded_project_check_cwd(ev)
            # A lesson on the early path below is always shown, so it is recorded at once; on the full path the
            # decision may hold or drop the command, so it is recorded only when it joins the answer.
            early = plan is None and aieff_run is None and not project_check_cwd
            lesson = detectors.pre_shell_lesson(ev, (plan.root, plan.kind) if plan else None, record=early)
        if plan is None and aieff_run is None and not project_check_cwd:
            action = ("worklog-clock" if worklog else "sleep-wait" if sleep else "lesson" if lesson
                      else "not-verification")
            if worklog or os.environ.get("AIEFF_MEASURE_EARLY") == "1":
                elapsed_ms = (time.perf_counter() - t0) * 1000
                from . import store
                con = store.connect()
                try:
                    if worklog:
                        detectors.record_worklog_clock(con, ev, worklog)
                    if os.environ.get("AIEFF_MEASURE_EARLY") == "1":
                        _timing(con, ev, t0, action, ms=elapsed_ms)
                finally:
                    con.close()
            elif action == "not-verification":
                _record_early_exit(ev, t0, action)
            if worklog or sleep or lesson:
                text = "\n".join(filter(None, (worklog[0] if worklog else None, sleep,
                                                lesson.text if lesson else None)))
                return render(detectors.Decision(context=text, action=action), ev), action
            return None, "not-verification"
    from sqlite3 import Error as SQLiteError

    from . import detectors, store

    post_run = detectors.plan_aieff_run(ev) if ev.tool == "shell" and ev.kind in ("post", "postfail") else None
    try:
        con = store.connect()
    except (SQLiteError, OSError, RuntimeError):
        if ev.kind != "subagentstart" or ev.client != "claude":
            raise
        decision = detectors.on_subagent_start(None, ev)
        return render(decision, ev), decision.action
    try:
        if aieff_run:
            decision = detectors.on_pre_aieff_run(con, ev, *aieff_run)
        elif project_check_cwd:
            decision = detectors.on_pre_unrecorded_project_check(con, ev, project_check_cwd)
        else:
            decision = detectors.dispatch(con, ev, plan, wrapped_run=post_run)
        if lesson and decision.action != "duplicate" and not decision.deny_reason:
            decision.context = "\n".join(filter(None, (decision.context, lesson.text)))
            detectors.record_lessons_shown(con, ev, lesson)
        if worklog and decision.action != "duplicate" and not decision.deny_reason:
            decision.context = "\n".join(filter(None, (decision.context, worklog[0])))
            detectors.record_worklog_clock(con, ev, worklog)
        if sleep and decision.action != "duplicate" and not decision.deny_reason:
            decision.context = "\n".join(filter(None, (decision.context, sleep)))
        if (ev.kind in ("post", "postfail") and decision.action != "duplicate"
                and (note := _speed_hook(ev.session, ev.agent))):  # 1.7.6: the lead's speed report is ready
            decision.context = "\n".join(filter(None, (decision.context, note)))
        if (ev.kind == "pre" and not ev.agent and decision.action != "duplicate" and not decision.deny_reason
                and (note := _task_hook(con, plan, decision))):  # 1.9.7: before a check command
            decision.context = "\n".join(filter(None, (decision.context, note)))
        wrapped_run = aieff_run or post_run
        cwd = plan.eff if plan else wrapped_run[0] if wrapped_run else project_check_cwd
        _timing(con, ev, t0, decision.action, (plan.root, plan.kind) if plan else decision.scope, cwd, decision.run_id)
    finally:
        con.close()
    return render(decision, ev), decision.action


def _task_hook(con, plan, decision) -> str | None:
    """1.9.7: the repository's open priority task before a check command of the main agent;
    one file check when no repository has a task (ordinary commands never get here: the screen ends them first)."""
    try:
        if not os.path.isfile(os.path.join(state_dir_str(), "speed", "tasks.json")):
            return None
        root, kind = (plan.root, plan.kind) if plan else (decision.scope or (None, None))
        if not root:
            return None
        from .tasks import repo_line

        return repo_line(root, kind, con)
    except Exception as exc:  # noqa: BLE001 - a reminder never breaks the hook
        _log_error(exc)
        return None


def _speed_hook(session: str, agent: str) -> str | None:
    """1.7.6: start the speed jobs `aieff run` runners left (any agent), and return a ready speed report notice of
    this session to its main agent (speed_agent); two folder checks on the usual path."""
    try:
        base = os.path.join(state_dir_str(), "speed")
        if os.path.isdir(os.path.join(base, "pending")):
            from .speed_agent import start_pending

            start_pending()
        if not session or agent or not os.path.isdir(os.path.join(base, "notices")):
            return None
        from .speed_agent import take_notice

        return take_notice(session)
    except Exception as exc:  # noqa: BLE001 - a notice never breaks the hook
        _log_error(exc)
        return None


def _timing(con, ev, started, action, scope=None, cwd=None, run_id=None, ms=None):
    from . import attribution, classify, store
    from .events import identifier
    from .paths import cwd_key

    try:
        effective = cwd or (classify.effective_cwd(ev.cwd, ev.command) if ev.cwd and ev.command and not ev.argv else ev.cwd)
        project, worktree = attribution.scoped(*scope) if scope and effective else attribution.scope_for(effective)
        actor = attribution.hook_actor(ev)
        wait_key = None
        if ev.tool == "wait" and project:
            from . import detectors

            wait_key = detectors.wait_target_key(ev, effective)
        activity_key = None
        if ev.kind in ("post", "postfail") and project:
            if ev.tool == "shell" and ev.command:
                activity_key = attribution.digest(cwd_key(effective), ev.argv or ev.command)
            elif ev.tool == "read" and isinstance(ev.tool_input.get("file_path"), str):
                activity_key = attribution.digest(cwd_key(effective),
                                                  *(ev.tool_input.get(k) for k in ("file_path", "offset", "limit", "pages")))
            elif ev.tool == "wait":
                activity_key = wait_key
        event_key = None
        elapsed, duration_source = ev.duration_ms, ev.duration_source
        if actor.session and actor.call and project:
            phase = "post" if ev.kind == "postfail" else ev.kind
            invocation = (ev.tool_name, wait_key if ev.tool == "wait" else ev.argv or ev.command)
            event_key = attribution.call_key(actor, effective, phase, invocation)
            if phase == "post" and elapsed is None and ev.tool == "wait":
                pre = con.execute("SELECT t FROM measurements WHERE event_key=?",
                                  (attribution.call_key(actor, effective, "pre", invocation),)).fetchone()
                if pre and 0 <= (seconds := time.time() - pre["t"]) <= 86400:
                    elapsed, duration_source = seconds * 1000, "hook_interval"
        hook_ms = ms if ms is not None else (time.perf_counter() - started) * 1000
        store.log_perf(con, ev.client, ev.kind, identifier(ev.tool_name), hook_ms,
                       action, project, actor.session, run_id, actor=actor, worktree=worktree,
                       activity_key=activity_key, elapsed_ms=elapsed, duration_source=duration_source,
                       event_key=event_key)
    except Exception as exc:  # noqa: BLE001 - optional measurements
        _log_error(exc)


def main(argv: list[str]) -> int:
    client, cli_event = "claude", ""
    it = iter(argv)
    for a in it:
        if a == "--client":
            client = next(it, client)
        elif a == "--event":
            cli_event = next(it, "")
    # Armed before stdin is read: a client that never closes stdin is covered too. A builtin _thread lock and thread,
    # so the common path pays no threading import.
    _ACTIVE.update(event="", writing=False, t0=time.monotonic(), stdin_s=None, main=_thread.get_ident())
    done = _thread.allocate_lock()
    done.acquire()
    try:
        _thread.start_new_thread(_watchdog, (done, _deadline_s(), client, cli_event))
    except Exception:  # noqa: BLE001, S110 - no thread available: run without the deadline rather than not at all
        pass
    try:
        return _main(client, cli_event)
    finally:
        done.release()


def _main(client: str, cli_event: str) -> int:
    try:
        if os.environ.get("AIEFF_DISABLE") or os.path.exists(disabled_flag_str()):
            return 0
        stream = sys.stdin.buffer if sys.stdin is not None else None
        raw = stream.read().decode("utf-8", "replace") if stream else ""
        if _ACTIVE.get("t0") is not None:
            _ACTIVE["stdin_s"] = time.monotonic() - _ACTIVE["t0"]
        out, _ = run(client, cli_event, raw)
        if out is not None:
            import json

            data = json.dumps(out, ensure_ascii=True)
            _ACTIVE["writing"] = True
            if sys.stdout is not None:
                sys.stdout.write(data)
                sys.stdout.flush()
    except BaseException as exc:  # noqa: BLE001 - fail open by design
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            return 0
        _log_error(exc)
    return 0

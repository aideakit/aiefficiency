"""Short, self-contained texts for agents. Each says what repeated, why it looks wasteful, what to do."""

from __future__ import annotations

import os
import re
import time

from . import paths

TAG = "[AIEFFICIENCY]"


def aieff() -> str:
    """The CLI as a command that runs without PATH.

    The absolute aieff.cmd path in forward slashes runs unchanged in Git Bash, PowerShell and cmd;
    a path that would need shell-specific quoting falls back to the bare name, which PATH resolves.
    """
    if os.name != "nt":
        return "aieff"
    launcher = paths.CLI_LAUNCHER.with_suffix(".cmd")
    if not launcher.is_file():  # not deployed (a run from the sources): name no file that is not there
        return "aieff"
    path = launcher.as_posix()
    return path if re.fullmatch(r"[A-Za-z]:/[\w./-]+", path) else "aieff"


def _ago(t: float) -> str:
    mins = max(0, int((time.time() - t) // 60))
    clock = time.strftime("%H:%M", time.localtime(t))
    return f"{clock} ({mins} min ago)" if mins else f"{clock} (just now)"


def _dur(ms: int | None) -> str:
    if not ms:
        return "unknown time"
    s = ms / 1000
    return f"{s:.0f} s" if s >= 10 else f"{s:.1f} s"


def _who(run_session: str, run_agent: str, session: str, agent: str) -> str:
    if run_session == session and run_agent == agent:
        return "by you"
    if run_session == session:
        return "by another agent of this session" if run_agent else "by the main agent of this session"
    return "by another session"


def rerun_hold(run: dict, session: str, agent: str, fp_desc: str, tail: str, earlier_cmd: str = "",
               ignored_changed: list[str] | None = None, command: str = "") -> str:
    how = run.get("verdict") or ""
    if run["outcome"] == "pass":
        outcome = f"PASSED ({how})" if how else "PASSED"
    else:
        outcome = f"finished, outcome not proven ({how or 'exit status unknown'})"
    what = "this command" if not earlier_cmd else "an equivalent command"
    check = f" (check #{run['id']})" if run.get("id") else ""
    lines = [
        (f"{TAG} Held a repeat run: {what} already ran{check} at {_ago(run['t_end'])} "
         f"{_who(run['session'], run['agent'], session, agent)}, "
         f"took {_dur(run['duration_ms'])}, and {outcome} on the same project state ({fp_desc}). "
         "Re-running unchanged code gives no new information."),
    ]
    if ignored_changed:
        shown = ", ".join(ignored_changed[:5]) + (f" and {len(ignored_changed) - 5} more" if len(ignored_changed) > 5 else "")
        lines.append(f"Changed after that run but not compared (docs/logs): {shown}. If this check reads them, run it again.")
    if earlier_cmd:
        lines.append(f"Earlier command (differs only in output window or verbosity): {earlier_cmd[:300]}")
    if tail:
        lines.append("Last lines of that run:\n" + tail)
    if run["outcome"] == "pass":
        lines.append("This is the result of that earlier run, not a new run: rely on it for these unchanged files, "
                     "and when you report it, say it comes from that run (when and by whom).")
        if run.get("out_file"):
            lines.append(f"(Open {run['out_file']} only if you need individual test output.)")
    elif run.get("out_file"):
        lines.append(f"Full saved output: {run['out_file']}")
    lines.append("If you do need a new run (flakiness check, changed environment, database or network state), "
                 f"run `{aieff()} run --force -- {command or '<command>'}` (its receipt replaces this one for everyone), "
                 "or issue the same command again: the next identical call runs normally.")
    return "\n".join(lines)


def rerun_advice(run: dict, session: str, agent: str, fp_desc: str) -> str:
    """Advise mode (AIEFF_MODE=advise, `[gate] hold` off (the default), `[gate] rerun` off, or no session):
    the command runs now, so the text must not present the earlier run as this call's result."""
    how = run.get("verdict") or ""
    if run["outcome"] == "pass":
        outcome = f"PASSED ({how})" if how else "PASSED"
    else:
        outcome = f"finished, outcome not proven ({how or 'exit status unknown'})"
    return (f"{TAG} Repeat run: the same check already ran at {_ago(run['t_end'])} "
            f"{_who(run['session'], run['agent'], session, agent)}, took {_dur(run['duration_ms'])}, and {outcome} on "
            f"the same project state ({fp_desc}). This run goes ahead (advice only); while these files stay unchanged, "
            "that earlier run is enough.")


def running_hold(run: dict, session: str, agent: str) -> str:
    if run.get("session") and run["session"] == session:
        who = "in this session"
    elif run.get("client") and run["client"] not in ("cli", "ambiguous"):
        who = f"by another {run['client']} session"
    else:
        who = "by another process"
    return (f"{TAG} Held a second start: an identical check #{run['id']} is running right now on the same project state "
            f"(started at {_ago(run['t_start'])} {who} through `aieff run`). Its result will be recorded. "
            f"Get it with `{aieff()} wait {run['id']}` (returns as soon as it ends; give a timeout that fits your tool limit) "
            f"or later with `{aieff()} result {run['id']}`, and do independent work meanwhile. "
            "If you need a run of your own anyway, issue the same command again: the next identical call runs.")


def background_tip() -> str:
    return (f"{TAG} This check went to the background, so its result is kept only in this client's task output: "
            "other agents and later sessions cannot reuse it, and a held repeat cannot point to it. For long checks "
            f"use `{aieff()} run -- <command>` (in the background of the client, or with `--background`): it records the "
            "outcome, who ran it and on which files; `aieff wait <id>` returns as soon as it ends, `aieff result <id>` "
            "shows it to anyone.")


def same_failure(prev: dict) -> str:
    return (f"{TAG} Same failure as the run at {_ago(prev['t_end'])} on unchanged files (identical output). "
            "Another identical run is unlikely to add information: change the code, the hypothesis or the tool first; "
            "repeat only to measure flakiness, and then record it rather than chasing it run by run.")


def repeat_output(tool_label: str, count: int, out_len: int) -> str:
    size = f" (~{out_len // 4} tokens each time)" if out_len >= 2000 else ""
    # No claim about edits: the installed hooks do not see Edit/Write/apply_patch.
    return (f"{TAG} {tool_label} returned the same output {count} times in a row in this context{size}. "
            "Use the result you already have; when waiting for something, rely on a completion notification or a longer interval.")


def unrecorded_check(part: str, *, safe_to_copy: bool, not_started: str | None = None, env: str = "") -> str:
    if not_started is not None:
        # The shell said the check's program could not start: repeating the command would repeat the failure.
        name = f" `{not_started}`" if not_started else ""
        return (f"{TAG} The check did not run: the shell could not start its program{name} (missing or not "
                "executable), and the other steps of the command went on without it. Correct the program name or path "
                "first, then run the check as a standalone command from the same working directory and with the same "
                f"environment:\n  {aieff()} run -- <the check with a program that starts>")
    prompt = (f"{TAG} The check was not recorded. For the next planned run, use a standalone command "
              "from the same working directory and with the same environment:")
    if not safe_to_copy:
        return prompt + f"\n  {aieff()} run -- <check with its original arguments>"
    return prompt + f"\n  {env}{aieff()} run -- {part.removeprefix('& ').lstrip()}"


def window_tip(command: str = "") -> str:
    # A file written by `cmd > out.log` is neither recorded nor held (since 1.2.9): the launcher keeps the
    # full log with the receipt instead.
    return (f"{TAG} You are re-running the same check only to see a different part of its output. "
            f"Next time run it once as `{aieff()} run -- {command or '<check>'}`: its receipt keeps the full log, and "
            f"`{aieff()} result <id> --lines <N>` shows any part of it again without a new run.")


def worklog_clock(header: str, clock: str, minutes: int) -> str:
    return (f"{TAG} The WORKLOG.md entry header says {header}, but the local clock says {clock} ({minutes} min apart). "
            "Take entry times from the clock (advice only; the entry is written as is).")


def stdin_python(call: str) -> str:
    return (f"{TAG} Not run: `{call[:160]}` takes its Python program from standard input, and here that input is "
            "empty (no pipe, an empty here-document or the null device). On Windows Python takes the empty input for "
            "a console, opens its interactive prompt and waits until the tool timeout (seen: 120 s per "
            "call); a full venv path behaves the same. Pass the code with -c, a here-document that contains it, a pipe "
            "or a script file. To run this exact command anyway, repeat it unchanged.")


def stdin_python_note(call: str) -> str:
    return (f"{TAG} `{call[:160]}` takes its Python program from an empty standard input; on Windows that opens "
            "Python's interactive prompt, which waits until the tool timeout. Pass the code with -c, a here-document "
            "that contains it, a pipe or a script file.")


def lessons_block(items: list[dict]) -> str:
    lines = [f"{TAG} Confirmed lessons for this work (apply when the conditions match; re-check if unsure):"]
    for it in items:
        scope = "all projects" if it.get("scope") == "global" else "this project"
        lines.append(f"- {it['text']} [when: {it.get('applies') or 'always'}; {scope}; id {it['id']}]")
    return "\n".join(lines)

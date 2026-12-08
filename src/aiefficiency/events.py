"""Normalize Claude Code and Codex hook payloads into one Event shape."""

from __future__ import annotations

import json
import math
import os
import re

SHELL_TOOLS = {"bash", "powershell", "shell", "exec_command", "local_shell", "shell_command"}
READ_TOOLS = {"read"}
EDIT_TOOLS = {"edit", "write", "multiedit", "notebookedit", "apply_patch", "applypatch"}

_EVENT_KIND = {
    "pretooluse": "pre",
    "posttooluse": "post",
    "posttoolusefailure": "postfail",
    "sessionstart": "sessionstart",
    "precompact": "compact",
    "postcompact": "compact",
    "subagentstart": "subagentstart",
}

_CODEX_HEADER = re.compile(
    r"\AChunk ID: [^\r\n]+\r?\nWall time: ([^\r\n]+)\r?\n"
    r"Process exited with code (-?\d+)\r?\n"
    r"(?:Original token count: \d+\r?\n)?(?:Final output|Output):(?:\r?\n|\Z)"
)
_CODEX_PENDING = re.compile(
    r"\AChunk ID: [^\r\n]+\r?\nWall time: [^\r\n]+\r?\nProcess running with session ID \d+(?:\r?\n|\Z)"
)
_FAILURE_HEADER = re.compile(r"\AExit code:?\s*(-?\d+)(?:\r?\n|\Z)")
_ID = re.compile(r"[\w.:-]{1,192}", re.ASCII)
# Leading blanks of one line only: `^\s*` also crossed line breaks, so whitespace-only output took quadratic time.
_TRUNCATED = re.compile(r"(?im)^[^\S\n]*+(?:\[\.\.\. .*cut|.*output (?:was )?truncated|…\d+ tokens truncated…)")

# Codex runs every shell command with this table over its own environment (codex-cli 0.172, unified exec), while the
# hook process it starts has none of it. Kept in events.py (1.8.9) so Codex fast-path exits never import detectors.
CODEX_SHELL_ENV = {"NO_COLOR": "1", "TERM": "dumb", "LANG": "C.UTF-8", "LC_CTYPE": "C.UTF-8", "LC_ALL": "C.UTF-8",
                   "COLORTERM": "", "PAGER": "cat", "GIT_PAGER": "cat", "GH_PAGER": "cat", "CODEX_CI": "1"}


class codex_shell_env:
    """hook.run for a Codex event: every input, receipt check and card sees the Codex shell's environment; the hook
    process's own values come back after."""

    def __init__(self) -> None:
        self._saved: dict[str, str | None] = {}

    def __enter__(self) -> None:
        self._saved = {name: os.environ.get(name) for name in CODEX_SHELL_ENV}
        os.environ.update(CODEX_SHELL_ENV)

    def __exit__(self, *_exc) -> None:
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def identifier(value) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) and value != "unknown" else None

class Event:
    """One hook event; tool is shell | read | edit | other."""

    def __init__(self, client: str, kind: str, session: str = "", agent: str = "", tool: str = "other",
                 tool_name: str = "", tool_input: dict | None = None, tool_use_id: str = "", cwd: str = "",
                 source: str = "", raw_event: str = ""):
        self.client, self.kind, self.session, self.agent = client, kind, session, agent
        self.tool, self.tool_name, self.tool_input = tool, tool_name, tool_input or {}
        self.tool_use_id, self.cwd, self.source, self.raw_event = tool_use_id, cwd, source, raw_event
        self.command = ""
        self.argv: tuple[str, ...] | None = None
        self.response_text = ""
        self.wait_response: dict | None = None
        self.response_present = False
        self.output_complete = True
        self.exit_code: int | None = None
        self.duration_ms: int | None = None
        self.duration_source: str | None = None
        self.agent_role: str | None = None
        self.task_id: str | None = None
        self.turn_id: str | None = None
        self.background = False
        self.background_reported = False
        self.interrupted = False


# Codex gives hooks namespace+name glued together (flat_tool_name): the installed 0.172 build sends
# `collaborationwait_agent`, the multi-agent v1 tool is `multi_agent_v1wait_agent`, v2 is plain `wait_agent`.
WAIT_TOOLS = {"wait_agent", "collaborationwait_agent", "multi_agent_v1wait_agent"}


def _tool_kind(name: str) -> str:
    low = name.lower()
    if low in SHELL_TOOLS:
        return "shell"
    if low in WAIT_TOOLS:
        return "wait"
    if low in READ_TOOLS:
        return "read"
    if low in EDIT_TOOLS:
        return "edit"
    return "other"


def parse_exit_code(text: str) -> int | None:
    header = _CODEX_HEADER.match(text) or _FAILURE_HEADER.match(text)
    return int(header.group(2 if header.re is _CODEX_HEADER else 1)) if header else None


def _response_text(resp) -> str:
    """Model-visible text of a tool response (stdout/stderr for shells, file content for Read)."""
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        if isinstance(resp.get("file"), dict):  # Claude Read
            return str(resp["file"].get("content", ""))
        parts = []
        for key in ("stdout", "stderr", "output", "content", "text"):
            val = resp.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
        if parts:
            return "\n".join(parts)
    try:
        return json.dumps(resp, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(resp)


def from_payload(payload: dict, client: str, cli_event: str = "") -> Event:
    hook_name = str(payload.get("hook_event_name") or cli_event or "")
    kind = _EVENT_KIND.get(hook_name.lower().replace("_", ""), cli_event or "other")
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    ev = Event(
        client=client,
        kind=kind,
        session=identifier(payload.get("session_id")) or "",
        agent=identifier(payload.get("agent_id")) or "",
        tool=_tool_kind(tool_name),
        tool_name=tool_name,
        tool_input=tool_input,
        tool_use_id=identifier(payload.get("tool_use_id")) or "",
        cwd=payload["cwd"] if isinstance(payload.get("cwd"), str) and os.path.isabs(payload["cwd"]) else "",
        source=str(payload.get("source") or payload.get("trigger") or ""),
        raw_event=hook_name,
    )
    if ev.agent:
        ev.agent_role = "subagent"
    elif client == "claude" and ev.session and not {"agent_id", "agent_type"}.intersection(payload) and kind != "subagentstart":
        ev.agent_role = "main"
    ev.task_id = identifier(payload.get("task_id"))
    ev.turn_id = identifier(payload.get("turn_id"))
    cmd = tool_input.get("command")
    if isinstance(cmd, list) and all(isinstance(arg, str) for arg in cmd):
        import shlex
        import subprocess

        ev.argv = tuple(cmd)
        cmd = subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)
    workdir = tool_input.get("workdir") or tool_input.get("cwd")
    if ev.tool == "shell" and isinstance(workdir, str) and workdir and (ev.cwd or os.path.isabs(workdir)):
        ev.cwd = os.path.abspath(os.path.join(ev.cwd, workdir))
    ev.command = str(cmd or tool_input.get("cmd") or "")
    ev.background = bool(tool_input.get("run_in_background"))
    duration = payload.get("duration_ms")
    if type(duration) in (int, float) and 0 <= duration < 10**12 and math.isfinite(duration):
        ev.duration_ms, ev.duration_source = int(duration), "client_duration"

    if kind == "post":
        resp = payload.get("tool_response")
        if isinstance(resp, str) and resp.lstrip().startswith("{"):
            try:
                parsed = json.loads(resp)
                if isinstance(parsed, dict):
                    resp = parsed
            except ValueError:
                pass
        ev.response_present = resp is not None
        ev.response_text = _response_text(resp)
        if isinstance(resp, dict):
            if ev.tool == "wait":
                ev.wait_response = resp
            ev.interrupted = resp.get("interrupted") is True
            if resp.get("backgroundTaskId") or resp.get("backgroundedByUser"):
                ev.background = True
                task = resp.get("backgroundTaskId")
                ev.background_reported = isinstance(task, str) and bool(task.strip()) or resp.get("backgroundedByUser") is True
            for key in ("exit_code", "exitCode", "returncode"):
                if type(resp.get(key)) is int:
                    ev.exit_code = resp[key]
                    break
            meta = resp.get("metadata")
            if ev.exit_code is None and isinstance(meta, dict) and type(meta.get("exit_code")) is int:
                ev.exit_code = meta["exit_code"]
            ev.output_complete = not (resp.get("truncated") or resp.get("output_truncated") or
                                      isinstance(meta, dict) and meta.get("truncated"))
            if ev.tool == "shell" and (resp.get("timed_out") is True or
                                       isinstance(meta, dict) and meta.get("timed_out") is True):
                ev.output_complete = False
        if ev.tool == "shell" and ev.exit_code is None:
            if client == "claude" and isinstance(resp, dict) and "stdout" in resp and "stderr" in resp and not ev.interrupted:
                ev.exit_code = 0  # Claude reports nonzero exits as PostToolUseFailure.
            elif client == "codex" and isinstance(resp, str):
                header = _CODEX_HEADER.match(resp)
                if header:
                    ev.exit_code = int(header.group(2))
                    seconds = re.fullmatch(r"(\d{1,8}(?:\.\d{1,9})?) seconds?", header.group(1))
                    if ev.duration_ms is None and seconds:
                        ev.duration_ms, ev.duration_source = round(float(seconds[1]) * 1000), "client_wall"
                    ev.response_text = resp[header.end():]
                elif _CODEX_PENDING.match(resp):
                    ev.output_complete = False
    elif kind == "postfail":
        err = str(payload.get("error") or "")
        ev.response_present = True
        ev.response_text = err
        ev.interrupted = payload.get("is_interrupt") is True
        code = parse_exit_code(err[:400])
        ev.exit_code = code
        if code is None:
            # No "Exit code N" header: the call was denied, rejected, interrupted or cut off by the tool's own
            # timeout, so no exit code was observed. An invented exit 1 recorded a FAIL.
            ev.output_complete = False
    if kind in ("post", "postfail") and _TRUNCATED.search(ev.response_text):
        ev.output_complete = False
    return ev

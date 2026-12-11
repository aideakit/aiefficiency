"""Loss finder, level 1: where a family of agents lost wall time in one project and window (read-only, passive).

`aieff report --losses` reads what already exists and writes nothing:
  - Claude Code transcripts of the project: `<config>/projects/<folder>/<session>.jsonl` and their subagents
    `<session>/subagents/agent-*.jsonl` (`CLAUDE_CONFIG_DIR`, default `~/.claude`);
  - Codex rollouts (`CODEX_HOME`, default `~/.codex`): analysed by the same rules since 1.6.8 (`codex exec --ephemeral`
    runs write no rollout and stay invisible);
  - the AIEFFICIENCY database and the project's run_checks receipts, through the 1.6.6 period summary.

Proven losses are measured intervals where time went to nothing: a check waiting in the project's lock queue, a
project run stopped without a result, a Python call that waits on an empty standard input until the tool timeout, a
failing check repeated on unchanged files. Measured time where a loss is only possible (a foreground wait, a silent
timeout, long serial commands, compactions) and counts (re-reads) are reported apart; no saving is estimated.
Minutes seen from several agents overlap: agent-minutes (per agent, merged) and wall minutes (merged over the family)
are given separately and are never summed across classes. The critical path is not computed.

Privacy: the report keeps ids, timestamps, tool names, file names and masked first lines of commands, never the text
of prompts, replies or tool output. No model calls; hooks do not import this module.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

SHELL_TOOLS = ("Bash", "PowerShell")
MIN_FOREGROUND_WAIT_S = 30.0
SERIAL_MIN_RUNS = 3
SERIAL_MIN_TOTAL_S = 300.0
SERIAL_MIN_CALL_S = 20.0
REREAD_MIN_COUNT = 5
REREAD_MIN_BYTES = 20_000
UNPARSED_BAR = 0.01          # more unparsed transcript lines than this share makes the report incomplete
EXAMPLES = 5

_TIMEOUT = re.compile(r"Command did not complete within its (\d+)s timeout and was moved to the background")
_AUTO_BACKGROUND = re.compile(r"Command was moved to the background \(ID: [\w-]+\) after running for (\d+)s")
_WAIT = re.compile(
    r"(?:^|[\s;&|(/\\])(?:sleep\s+\d|Start-Sleep\b|Wait-Process\b|Wait-Job\b|wait_for\.py\b|timeout(?:\.exe)?\s+/t\b"
    r"|until\s|ping\s+-n\s+\d+\s+127\.0\.0\.1|aieff(?:\.cmd|\.py)?\s+wait\b)", re.IGNORECASE)
_LOOP_SLEEP = re.compile(r"\b(?:for|while|until)\b.*?(?:\bsleep\s+\d|Start-Sleep\b|ping\s+-n\s+\d+\s+127\.0\.0\.1)",
                         re.IGNORECASE | re.DOTALL)
_CHECK = re.compile(r"pytest|run_checks|node\s+--test|npm\s+(?:run\s+)?test|ruff|tsc\b|mutation|vitest|jest",
                    re.IGNORECASE)
_NOTICE_ID = re.compile(r"<tool-use-id>([^<]{1,200})</tool-use-id>")
_NOTICE_STATUS = re.compile(r"<status>([^<]{1,40})</status>")
_SCRIPT = re.compile(r"[^\s\"'`]+\.(?:py|cjs|mjs|js|ts|ps1|sh|cmd|bat)\b", re.IGNORECASE)
_READERS = {"cat", "head", "tail", "sed", "get-content", "gc", "type", "less", "more", "bat"}
_FILTERS = {"tail", "head", "grep", "rg", "select-object", "select-string", "sort", "uniq", "wc", "tee", "out-string",
            "findstr", "cut", "awk", "jq", "true", "false", "exit"}
_INTERPRETERS = {"python", "python3", "py", "node", "uv", "npx", "pwsh", "powershell", "bash", "sh", "cmd", "aieff",
                 "deno", "bun"}
_SKIP_WORDS = {"cd", "set-location", "pushd", "export", "set", "echo", "write-host", "write-output", "time", "env",
               "timeout", "nohup", "command", "&", "."}
# Record types seen in Claude Code transcripts that carry no tool or wait information for this report.
_KNOWN_TYPES = {"assistant", "user", "system", "attachment", "queue-operation", "derived-from", "custom-title",
                "last-prompt", "agent-name", "summary", "file-history-snapshot", "file-history-delta",
                "data-flow-records", "api-request", "api-request-blob", "api-request-shape", "atis-latch",
                "bridge-session", "tools-used", "progress", "pr-link", "worktree-state", "tag", "relocated", "mode",
                "cost-state", "fork-context-ref"}
_CODEX_TYPES = {"session_meta", "event_msg", "response_item", "token_usage_record", "world_state", "turn_context",
                "inter_agent_communication_metadata", "compacted"}
_JS_CMD = re.compile(r'exec_command\(\{\s*cmd\s*:\s*("(?:[^"\\]|\\.)*")')
_JS_STDIN = re.compile(r'write_stdin\(\{[^}]*?chars\s*:\s*("(?:[^"\\]|\\.)*")')
_LAUNCH_FOLDER = re.compile(r"(?:^|\s)(?:-Worktree|-C|--cd)(?:\s+|=)(\"[^\"]+\"|'[^']+'|[^\s;|&]+)")
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_DOCUMENTS = {".md", ".txt", ".log", ".json", ".jsonl", ".yaml", ".yml", ".csv", ".tsv", ".html"}
_WAIT_FAMILIES = ("sleep", "start-sleep", "wait-process", "wait-job", "until", "while", "for", "ping", "timeout",
                  "aieff wait")


def _iso(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def _epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _union(intervals) -> float:
    total, end = 0.0, -math.inf
    for start, stop in sorted(intervals):
        if stop <= end:
            continue
        total += stop - max(start, end)
        end = stop
    return round(total, 3)


def _clip(start: float, end: float, since: float, until: float) -> tuple[float, float] | None:
    start, end = max(start, since), min(end, until)
    return (start, end) if end > start else None


def mask_command(command: str, width: int = 90) -> str:
    """The first line of a command, without a leading `cd …&&`, masked and cut: never heredoc bodies or output."""
    from .redact import redact

    line = (command or "").strip().splitlines()[0] if (command or "").strip() else ""
    line = re.sub(r"^(?:cd|Set-Location|pushd)\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s*(?:&&|;)\s*", "", line,
                  flags=re.IGNORECASE)
    line = redact(line[:400])
    return line if len(line) <= width else line[:width - 1] + "…"


def _segments(command: str) -> list[list[str]]:
    out = []
    for part in re.split(r"&&|\|\||[;|\n]", command or ""):
        words = [w.strip("\"'`()") for w in part.split()]
        words = [w for w in words if w]
        while words and (words[0].lower() in _SKIP_WORDS or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0])):
            takes_argument = words[0].lower() in ("cd", "set-location", "pushd") or (
                words[0].lower() == "timeout" and len(words) > 1 and re.fullmatch(r"\d+[smhd]?", words[1]))
            if takes_argument:
                words = words[2:]
            elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\$\(.*", words[0]):
                words = []          # `T=$(git …)`: the substitution is not the step's program
            else:
                words = words[1:]
        if words:
            out.append(words)
    return out


def _program(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].lower()
    return re.sub(r"\.(?:exe|cmd|bat|ps1|py)$", "", name) if name not in ("run_checks.py",) else name


def _basename(path: str) -> str:
    return re.split(r"[\\/]", path)[-1]


def _segment_family(words: list[str]) -> tuple[str, bool]:
    program = _program(words[0])
    if program in _INTERPRETERS or program.startswith("$"):
        script = next((m.group(0) for w in words[1:] for m in [_SCRIPT.fullmatch(w)] if m), None)
        if script:
            return f"{program} {_basename(script)}", True
        rest = [w for w in words[1:] if not w.startswith("-")]
        return (f"{program} {rest[0]}" if rest and program in ("uv", "npx", "aieff") else program), False
    return program, False


def command_family(command: str) -> str:
    """A short name for repeated runs of one tool. In `prepare && run | tail` the work is the last step that runs a
    script (`python make_mutants.py && node mutation-proof.cjs` → `node mutation-proof.cjs`); output filters are
    skipped. Without a script step, the first step's program."""
    steps = [_segment_family(words) for words in _segments(command) if _program(words[0]) not in _FILTERS]
    scripted = [family for family, script in steps if script]
    return scripted[-1] if scripted else steps[0][0] if steps else ""


def is_codex_launch(command: str) -> bool:
    """The command starts a Codex run: `codex exec …`, or runs a script named for Codex (`pwsh -File
    run_codex_review.ps1`, `& .\\run_codex_review.ps1`). Reading such a script (`sed`, `cat`, `grep`) is not a launch."""
    if "codex" not in command.lower():
        return False
    for words in _segments(command):
        if _program(words[0]) == "codex" and len(words) > 1 and words[1] in ("exec", "e"):
            return True
        family, scripted = _segment_family(words)
        script = family.split(" ", 1)[1] if scripted else words[0] if _SCRIPT.fullmatch(words[0]) else ""
        name = _basename(script).lower()
        if "codex" in name and not name.startswith("test_"):    # a test file about Codex is not a Codex run
            return True
    return False


def is_wait(command: str) -> bool:
    """A foreground command whose job is to wait: sleep, a poll loop that sleeps, wait_for.py, aieff wait. A command
    that also runs a check counts as a wait only when the wait leads (`wait_for.py --receipt …`) or loops, not
    `pytest …; sleep 2`."""
    if not _WAIT.search(command):
        return False
    if _LOOP_SLEEP.search(command):
        return True
    family = command_family(command)
    return family.startswith(_WAIT_FAMILIES) or family.endswith("wait_for.py") or not _CHECK.search(command)


def _read_paths(command: str) -> list[str]:
    paths = []
    for words in _segments(command):
        if _program(words[0]) not in _READERS:
            continue
        for word in words[1:]:
            if not word.startswith("-") and re.search(r"\.[A-Za-z0-9]{1,6}$", word) and not re.fullmatch(r"\d+,\d+p", word):
                paths.append(word)
    return paths


def _norm_path(path: str, cwd: str | None) -> str:
    path = path.strip().strip("\"'")
    drive = re.match(r"^/([A-Za-z])/(.*)$", path)
    if drive:
        path = f"{drive.group(1)}:/{drive.group(2)}"
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    return os.path.normcase(os.path.normpath(path))


def _uri_path(uri: str) -> str:
    from urllib.parse import unquote

    if uri.lower().startswith("file:"):
        uri = unquote(re.sub(r"^file:/*", "", uri, flags=re.IGNORECASE))
    return uri


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block.get("text", "") for block in content if isinstance(block, dict))
    return ""


def _folder_name(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path).lower()


def _inside(path: str | None, root: str) -> bool:
    if not path:
        return False
    a = os.path.normcase(os.path.normpath(path))
    b = os.path.normcase(os.path.normpath(root))
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


class _Agent:
    def __init__(self, key: str, session: str, agent: str | None, role: str, kind: str = ""):
        self.key, self.session, self.agent, self.role, self.kind = key, session, agent, role, kind
        self.client = "claude"
        self.first: float | None = None
        self.last: float | None = None
        self.cwd: str | None = None
        self.parent: str | None = None
        self.records = 0
        self.shell_s = 0.0
        self.compactions = []          # (start, end, trigger)
        self.owner_s = 0.0
        self.waiting_s = 0.0           # turn ended, woken by a background or helper notification or a peer
        self.items = defaultdict(list)  # class -> evidence dicts with an interval
        self.reads = []                # (path_key, "Read" tool or "shell" reader)
        self.edited_paths: set[str] = set()
        self.diagnostics: list[tuple[float, int, int]] = []   # (time, bytes, files this agent did not edit)
        self.serial = defaultdict(list)


def _scan(path: Path, agent: _Agent, since: float, until: float, cov: Counter, unknown: Counter, links: dict):
    """One transcript file into the agent's intervals; links collects background launches, stops and notices."""
    from . import stdin_python

    pending = {}
    last_end = None
    seen = links.setdefault("seen", set())
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        cov["claude_files_unreadable"] += 1
        return
    with handle:
        for line in handle:
            cov["claude_lines"] += 1
            try:
                record = json.loads(line)
            except ValueError:
                cov["claude_unparsed_lines"] += 1
                continue
            if not isinstance(record, dict):
                cov["claude_unparsed_lines"] += 1
                continue
            # A forked or cleared session (`derived-from` via fork/clear) carries copies of its parent's records and
            # subagent transcripts under the same uuid: count each record once.
            uid = record.get("uuid")
            if isinstance(uid, str) and uid:
                if uid in seen:
                    cov["claude_duplicate_records"] += 1
                    continue
                seen.add(uid)
            kind = record.get("type")
            if kind not in _KNOWN_TYPES:
                unknown[str(kind)[:40]] += 1
            if kind == "derived-from":
                for item in record.get("sessions") or []:
                    if isinstance(item, dict) and item.get("via") == "launch" and item.get("id") != agent.session:
                        agent.parent = str(item.get("id"))
                continue
            t = _epoch(record.get("timestamp"))
            if t is None or not since <= t < until:
                continue
            cov["claude_records"] += 1
            agent.records += 1
            agent.first = t if agent.first is None else min(agent.first, t)
            agent.last = t if agent.last is None else max(agent.last, t)
            if agent.cwd is None and isinstance(record.get("cwd"), str):
                agent.cwd = record["cwd"]
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            attachment = record.get("attachment") if isinstance(record.get("attachment"), dict) else None
            if kind == "attachment" and attachment and attachment.get("type") == "diagnostics":
                # Language-server findings Claude Code inserts into the agent's context after file edits (a multi-agent
                # session: Pyright findings on executors' worktree edits reached the lead, ~40 KB in 35 min).
                files = [f for f in attachment.get("files") or [] if isinstance(f, dict)]
                paths = {_norm_path(_uri_path(str(f.get("uri") or f.get("path") or "")), agent.cwd) for f in files}
                agent.diagnostics.append((t, len(json.dumps(attachment, ensure_ascii=False).encode("utf-8")),
                                          len(paths - agent.edited_paths)))
                continue
            if kind == "system" and record.get("subtype") == "compact_boundary":
                meta = record.get("compactMetadata") if isinstance(record.get("compactMetadata"), dict) else {}
                ms = meta.get("durationMs")
                spent = ms / 1000 if isinstance(ms, (int, float)) and 0 <= ms < 3_600_000 else 0.0
                agent.compactions.append((t - spent, t, str(meta.get("trigger") or "")))
                continue
            if kind == "assistant":
                for block in message.get("content") or []:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    name, data = block.get("name"), block.get("input") if isinstance(block.get("input"), dict) else {}
                    pending[block.get("id")] = (t, name, data)
                    if name in ("TaskStop", "KillShell", "KillBash"):
                        task = data.get("task_id") or data.get("shell_id") or data.get("bash_id")
                        if task:
                            links["stops"].setdefault(str(task), t)
                    elif name == "Read" and isinstance(data.get("file_path"), str):
                        agent.reads.append((_norm_path(data["file_path"], agent.cwd), "Read"))
                    elif name in _EDIT_TOOLS and isinstance(data.get("file_path") or data.get("notebook_path"), str):
                        edited = _norm_path(data.get("file_path") or data["notebook_path"], agent.cwd)
                        agent.edited_paths.add(edited)
                last_end = t if message.get("stop_reason") == "end_turn" else None
                continue
            if kind != "user":
                continue
            content = message.get("content")
            origin = record.get("turnOrigin")
            if isinstance(content, str) or origin in ("human", "task_notification", "peer"):
                text = _text(content)
                if "<task-notification>" in text[:200]:
                    notice, status = _NOTICE_ID.search(text), _NOTICE_STATUS.search(text)
                    if notice:
                        links["notices"].setdefault(notice.group(1), (t, status.group(1) if status else ""))
                if last_end is not None and agent.role == "main":
                    if origin == "human":
                        agent.owner_s += t - last_end
                    elif origin in ("task_notification", "peer") or "<task-notification>" in text[:200]:
                        agent.waiting_s += t - last_end
                last_end = None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                use = pending.pop(block.get("tool_use_id"), None)
                if use is None:
                    continue
                start, name, data = use
                if name not in SHELL_TOOLS:
                    continue
                command = data.get("command") if isinstance(data.get("command"), str) else ""
                result = record.get("toolUseResult") if isinstance(record.get("toolUseResult"), dict) else {}
                task = result.get("backgroundTaskId")
                if task or data.get("run_in_background"):
                    links["launches"].append({"session": agent.session, "agent": agent.agent, "tool_use_id": block.get("tool_use_id"),
                                              "t": start, "task": str(task) if task else None, "command": command})
                if is_codex_launch(command):
                    links["codex_launches"].append({"agent": agent.key, "t": start, "command": command, "cwd": agent.cwd})
                if data.get("run_in_background"):
                    continue
                _classify_shell(agent, start, t, command, name, _text(block.get("content")), stdin_python)
    cov["claude_pending_tool_uses"] += len(pending)


def _classify_shell(agent: _Agent, start: float, end: float, command: str, tool: str, text: str, stdin_python) -> None:
    """One finished foreground shell call of either client into the agent's classes."""
    seconds = end - start
    agent.shell_s += seconds
    timeout = _TIMEOUT.search(text)
    evidence = {"agent": agent.key, "at": _iso(start), "seconds": round(seconds, 1), "tool": tool,
                "command": mask_command(command), "interval": (start, end)}
    # Earlier parts of the command may have printed; the Python call still waited for nothing.
    if (timeout or _AUTO_BACKGROUND.search(text)) and stdin_python.hang(command, tool):
        agent.items["stdin_python_hang"].append(evidence)
        return
    if is_wait(command):
        if seconds >= MIN_FOREGROUND_WAIT_S:
            agent.items["foreground_wait"].append(evidence)
        return
    if timeout and not text[:timeout.start()].strip():
        agent.items["silent_timeout"].append(evidence)
        return
    for raw in _read_paths(command):
        agent.reads.append((_norm_path(raw, agent.cwd), "shell"))
    if seconds >= SERIAL_MIN_CALL_S or _AUTO_BACKGROUND.search(text):
        family = command_family(command)
        # A bare interpreter (`python -c "…"`) names different programs each time: not one family.
        if re.fullmatch(r"[a-z][\w.+-]*(?: \S+)?", family) and family not in _INTERPRETERS:
            agent.serial[family].append(evidence)


# --- Codex rollouts (`<CODEX_HOME>/sessions/YYYY/MM/DD/rollout-*.jsonl`) ---------------------------------------------
# Code-mode shell calls: a custom tool call `exec` whose input runs `tools.exec_command({cmd: "…"})` (several may run
# in one cell) or polls a running command with `tools.write_stdin({session_id, chars: ""})`; older rollouts use a
# function call `shell`/`exec_command` with JSON arguments. The model waits for each call's output, so call to output is
# the agent's foreground time. `codex exec --ephemeral` (the project runner reviews) writes no rollout.

def _js_string(literal: str) -> str:
    try:
        value = json.loads(literal)
    except ValueError:
        return literal[1:-1]
    return value if isinstance(value, str) else ""


def _codex_commands(name: str, raw: str) -> tuple[list[str], int]:
    """(shell commands, empty write_stdin polls) of one Codex tool call."""
    if name == "exec":
        return ([_js_string(m.group(1)) for m in _JS_CMD.finditer(raw)],
                sum(1 for m in _JS_STDIN.finditer(raw) if _js_string(m.group(1)) == ""))
    if name in ("shell", "exec_command", "shell_command", "local_shell"):
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            return [], 0
        command = data.get("cmd") or data.get("command") if isinstance(data, dict) else None
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        return ([command] if isinstance(command, str) and command else []), 0
    return [], 0


def _scan_codex(path: Path, agent: _Agent, since: float, until: float, cov: Counter, unknown: Counter) -> None:
    from . import stdin_python

    pending = {}
    idle_from, woken_by_agent = None, False
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        cov["codex_files_unreadable"] += 1
        return
    with handle:
        for line in handle:
            cov["codex_lines"] += 1
            try:
                record = json.loads(line)
            except ValueError:
                cov["codex_unparsed_lines"] += 1
                continue
            if not isinstance(record, dict):
                cov["codex_unparsed_lines"] += 1
                continue
            kind = record.get("type")
            if kind not in _CODEX_TYPES:
                unknown[f"codex:{str(kind)[:30]}"] += 1
            t = _epoch(record.get("timestamp"))
            if kind == "session_meta" or t is None or not since <= t < until:
                continue
            cov["codex_records"] += 1
            agent.records += 1
            agent.first = t if agent.first is None else min(agent.first, t)
            agent.last = t if agent.last is None else max(agent.last, t)
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            ptype = payload.get("type")
            if kind == "turn_context" and agent.cwd is None and isinstance(payload.get("cwd"), str):
                agent.cwd = payload["cwd"]
            elif kind == "inter_agent_communication_metadata":
                woken_by_agent = True
            elif kind == "event_msg":
                if ptype == "task_complete":
                    idle_from, woken_by_agent = t, False
                elif ptype == "task_started":
                    if idle_from is not None and agent.role == "main":
                        if woken_by_agent:
                            agent.waiting_s += t - idle_from
                        else:
                            agent.owner_s += t - idle_from
                    idle_from, woken_by_agent = None, False
                elif isinstance(ptype, str) and "compact" in ptype:
                    agent.compactions.append((t, t, "codex"))
            elif kind == "response_item" and ptype in ("custom_tool_call", "function_call", "local_shell_call"):
                pending[payload.get("call_id")] = (t, payload.get("name"),
                                                   payload.get("input") or payload.get("arguments") or "")
            elif kind == "response_item" and ptype in ("custom_tool_call_output", "function_call_output"):
                use = pending.pop(payload.get("call_id"), None)
                if use is None:
                    continue
                start, name, raw = use
                raw = raw if isinstance(raw, str) else json.dumps(raw)
                seconds = t - start
                commands, polls = _codex_commands(name, raw)
                if commands:
                    _classify_shell(agent, start, t, "\n".join(commands), "PowerShell", "", stdin_python)
                elif (polls or name in ("sleep", "wait")) and seconds >= MIN_FOREGROUND_WAIT_S:
                    what = "write_stdin (poll of a running command)" if polls else name
                    agent.items["foreground_wait"].append({"agent": agent.key, "at": _iso(start), "seconds": round(seconds, 1),
                                                           "tool": name, "command": what, "interval": (start, t)})
                elif name in ("wait_agent", "wait_agents"):
                    agent.waiting_s += seconds
    cov["codex_pending_tool_uses"] += len(pending)


def _codex_meta(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            head = json.loads(handle.readline() or "{}")
    except (OSError, ValueError):
        return {}
    payload = head.get("payload") if isinstance(head, dict) and isinstance(head.get("payload"), dict) else {}
    return payload if head.get("type") == "session_meta" else {}


def _codex_agents(home: Path, project: str, since: float, until: float, cov: Counter, unknown: Counter,
                  extra: set[str] = frozenset()) -> list[_Agent]:
    """Codex sessions whose rollout says they worked in the project (session_meta cwd), plus sessions the database
    saw in this repository. A subagent session names its parent thread (source.subagent.thread_spawn)."""
    root = home / "sessions"
    if not root.is_dir():
        cov["codex_folder_missing"] = 1
        cov["codex_database_sessions_without_transcript"] += len(extra)
        return []
    paths, day = [], datetime.fromtimestamp(since - 86400).date()
    while day <= datetime.fromtimestamp(until + 86400).date():
        folder = root / f"{day.year:04}" / f"{day.month:02}" / f"{day.day:02}"
        paths.extend(sorted(folder.glob("rollout-*.jsonl")) if folder.is_dir() else ())
        day = day.fromordinal(day.toordinal() + 1)
    agents, seen = [], set()

    def load(path: Path, linked: bool) -> None:
        try:
            if path.stat().st_mtime < since:
                return
        except OSError:
            return
        meta = _codex_meta(path)
        session = str(meta.get("id") or meta.get("session_id") or "")
        if not session or session in seen or not (linked or session in extra or _inside(meta.get("cwd"), project)):
            return
        seen.add(session)
        source = meta.get("source") if isinstance(meta.get("source"), dict) else {}
        spawn = (source.get("subagent") or {}).get("thread_spawn") if isinstance(source.get("subagent"), dict) else None
        parent = str(spawn.get("parent_thread_id")) if isinstance(spawn, dict) and spawn.get("parent_thread_id") else None
        agent = _Agent(session, session, None, "subagent" if parent else "main", "codex")
        agent.client, agent.parent, agent.cwd = "codex", parent, meta.get("cwd")
        _scan_codex(path, agent, since, until, cov, unknown)
        if agent.records:
            agents.append(agent)
            if not _inside(meta.get("cwd"), project):
                cov["codex_sessions_linked_by_database"] += 1

    for path in paths:
        load(path, False)
    for session in sorted(extra - seen):
        path = next(iter(root.glob(f"*/*/*/rollout-*{session}.jsonl")), None)
        if path is None:
            cov["codex_database_sessions_without_transcript"] += 1
        else:
            load(path, True)
    return agents


def _claude_agents(home: Path, project: str, since: float, until: float, cov: Counter, unknown: Counter, links: dict,
                   extra: set[str] = frozenset()):
    """Claude sessions whose transcript folder is the project or below it (their records' cwd inside the project),
    plus `extra` sessions the database saw running checks in this repository, wherever their transcript lives."""
    root = home / "projects"
    if not root.is_dir():
        cov["claude_folder_missing"] = 1
        return []
    prefix = _folder_name(project)
    folders = [p for p in root.iterdir() if p.is_dir() and (p.name.lower() == prefix or p.name.lower().startswith(prefix + "-"))]
    cov["claude_folders"] = len(folders)
    agents, seen = [], set()
    # Oldest transcript first, so the session that wrote a record owns it and a later fork reads only its own records.
    for path in sorted((p for folder in folders for p in folder.glob("*.jsonl")), key=_created):
        seen.add(path.stem)
        agents.extend(_load_session(path, project, since, until, cov, unknown, links, by_folder=True))
    # A session started in a parent folder that ran checks here: the database links it, its folder name does not.
    for session in sorted(extra - seen):
        path = next(iter(root.glob(f"*/{session}.jsonl")), None)
        if path is None:
            cov["claude_database_sessions_without_transcript"] += 1
            continue
        cov["claude_sessions_linked_by_database"] += 1
        agents.extend(_load_session(path, project, since, until, cov, unknown, links, by_folder=False))
    return agents


def _created(path: Path) -> tuple:
    """Creation time (`st_birthtime` where the platform has it; on Windows before Python 3.12 `st_ctime`, which 3.12
    deprecates there as creation time), else the earlier of change and modification time; then the name. The stamp
    is coarse (two files written in a row often share it), but a fork is created long after its parent."""
    try:
        st = path.stat()
    except OSError:
        return (math.inf, path.name)
    born = getattr(st, "st_birthtime", None)
    if born is None:
        born = st.st_ctime if os.name == "nt" else min(st.st_ctime, st.st_mtime)
    return (born, path.name)


def _load_session(path: Path, project: str, since: float, until: float, cov: Counter, unknown: Counter, links: dict,
                  *, by_folder: bool) -> list[_Agent]:
    try:
        if path.stat().st_mtime < since:
            return []
    except OSError:
        return []
    session = path.stem
    main = _Agent(session, session, None, "main")
    _scan(path, main, since, until, cov, unknown, links)
    if by_folder and main.records and not _inside(main.cwd, project):
        cov["claude_sessions_outside_project"] += 1
        return []
    out = [main]
    for sub in sorted((path.parent / session / "subagents").glob("agent-*.jsonl")):
        try:
            if sub.stat().st_mtime < since:
                continue
        except OSError:
            continue
        agent_id = sub.stem[len("agent-"):]
        kind = ""
        try:
            meta = json.loads(sub.with_name(sub.stem + ".meta.json").read_text(encoding="utf-8"))
            kind = str(meta.get("agentType") or "")[:40] if isinstance(meta, dict) else ""
        except (OSError, ValueError):
            pass
        agent = _Agent(f"{session}/{agent_id}", session, agent_id, "subagent", kind)
        agent.parent = session
        _scan(sub, agent, since, until, cov, unknown, links)
        if agent.records:
            out.append(agent)
    return out if main.records or len(out) > 1 else []


def _family(agents: list[_Agent], sessions: set[str] | None) -> list[_Agent]:
    if not sessions:
        return agents
    keep = set(sessions)
    # Top-level transcripts: Claude main sessions (parent from `derived-from` launch) and every Codex session (a Codex
    # subagent has its own rollout and names its parent thread).
    parents = {a.session: a.parent for a in agents if a.key == a.session}
    changed = True
    while changed:
        changed = False
        for session, parent in parents.items():
            if session not in keep and parent in keep:
                keep.add(session)
                changed = True
    return [a for a in agents if a.session in keep]


def _start_queue(links: dict, starts: list[tuple], since: float, until: float, cov: Counter,
                 root: str | None = None) -> list[dict]:
    """A Codex run an agent launched (`codex exec`, a Codex wrapper script) waited from the launch to the Codex
    session's first hook (AIEFFICIENCY SessionStart in the database), matched by the launch's folder (-Worktree, -C,
    --cd) and time, one session per launch. Case: a machine-wide review mutex and a wait for other `codex
    exec` processes stood between them, and the review script printed 0 s for it."""
    used, out = set(), []
    for launch in sorted(links["codex_launches"], key=lambda item: item["t"]):
        found = _LAUNCH_FOLDER.search(launch["command"])
        if not found:
            cov["codex_launches_without_folder"] += 1
            continue
        folder = _norm_path(found.group(1), launch["cwd"])
        if root is not None and not _inside(folder, root):
            cov["codex_launches_elsewhere"] += 1          # a Codex run in another folder is not this project's
            continue
        match = min((s for s in starts if s[0] not in used and launch["t"] - 2 <= s[1] < launch["t"] + 3600
                     and os.path.normcase(os.path.normpath(s[2] or "")) == folder), key=lambda s: s[1], default=None)
        if match is None:
            cov["codex_launches_unmatched"] += 1
            continue
        used.add(match[0])
        span = _clip(launch["t"], max(launch["t"], match[1]), since, until)
        out.append({"agent": launch["agent"], "at": _iso(launch["t"]), "seconds": round(span[1] - span[0], 1) if span else 0.0,
                    "codex_session": match[0], "command": mask_command(launch["command"]), "interval": span})
    cov["codex_launches_matched"] += len(out)
    return out


# --- database and project receipts (1.6.6 period summary, historic worktrees included) --------------------------

def _empty_database() -> dict:
    return {"lock_queue": [], "stopped_runs": [], "repeat_fail": [], "queue_modes": [], "stopped_pending": [],
            "claude_sessions": set(), "codex_starts": [], "codex_sessions": set()}


def _database(con, project: str, since: float, until: float, cov: dict) -> dict:
    """Lock-queue waits, stopped project runs (stop times resolved later from transcripts) and repeated failures.
    Also the Claude sessions that ran checks in this repository in the window."""
    from . import period_summary, project_receipts, repository_report, results

    out = _empty_database()
    if con is None:
        cov["database"] = "unavailable"
        return out
    root = results.repository_root(project)
    common, roots = results.repository_worktrees(root)
    _, projection = repository_report._native(
        con, common, roots, since, math.nextafter(until, -math.inf), 1, True,
        correlation_cutoff=since - project_receipts.CLOCK_RESOLUTION_S)
    # Worktrees removed since the run still count: the database recorded their runs under this repository.
    historic = set(roots)
    for row in projection:
        path = repository_report._recorded_path(row["root"])
        if path and row.get("repository") and repository_report._recorded_path(row["repository"]) in (common, path):
            historic.add(path)
    historic = tuple(sorted(historic))
    external = project_receipts.collect(root, since, projection, inventory=(common, historic), until=until, overlap=True)
    attempts, notices = period_summary._attempts(projection, external, historic, since, until)
    rows = {row["id"]: row for row in projection}
    cov["database"] = "available"
    cov["project_receipts"] = len(external["records"])
    cov["project_receipt_diagnostics"] = list(external["diagnostics"])
    cov["historic_worktrees"] = len(historic) - len(roots)

    def owner(run_ids):
        for run_id in run_ids:
            row = rows.get(run_id)
            if row and row.get("session"):
                return f"{row['session']}/{row['agent']}" if row.get("agent") else row["session"]
        return "unattributed"

    for attempt in attempts:
        if attempt.get("queued_s") and attempt.get("started") is not None:
            begin = attempt["started"] - attempt["queued_s"]
            span = _clip(begin, attempt["started"], since, until)
            if span:
                out["lock_queue"].append({"agent": owner(attempt.get("run_ids", ())), "at": _iso(begin),
                                          "seconds": round(span[1] - span[0], 1), "mode": attempt["mode"],
                                          "run_ids": list(attempt.get("run_ids", ())), "interval": span,
                                          "source": attempt.get("wait_source")})
    out["queue_modes"] = period_summary._queue(attempts)

    for item in notices["stopped"]:
        row = rows.get(item["id"])
        if row is None:
            continue
        evidence = {"agent": owner([item["id"]]), "at": _iso(row["t_start"]), "run_id": item["id"],
                    "mode": item["mode"], "state_at_stop": item["state_at_stop"], "end_source": "unknown",
                    "command": mask_command(row.get("cmd_key") or "")}
        out["stopped_pending"].append((evidence, row))

    out["repeat_fail"] = _repeat_fail(con, projection, since, until, owner)
    out["claude_sessions"] = {row["session"] for row in projection
                              if row.get("client") == "claude" and row.get("session") and since <= row["t_start"] < until}
    # Codex sessions of this repository the hooks saw start: the start of a review queue, and the Codex sessions to read
    # even when no rollout of the project names them (an `--ephemeral` run keeps none; coverage counts those).
    starts = con.execute(
        "SELECT session, MIN(t), MIN(COALESCE(worktree, project)) FROM measurements WHERE client='codex' "
        "AND event='sessionstart' AND t>=? AND t<? AND session IS NOT NULL GROUP BY session",
        (since, until + 3600)).fetchall()
    out["codex_starts"] = [(s, t, f) for s, t, f in starts if _inside(f, root) or any(_inside(f, w) for w in historic)]
    out["codex_sessions"] = ({s for s, t, _ in out["codex_starts"] if since <= t < until}
                             | {row["session"] for row in projection if row.get("client") == "codex" and row.get("session")
                                and since <= row["t_start"] < until})
    return out


def _resolve_stops(database: dict, links: dict, since: float, until: float) -> None:
    for evidence, row in database.pop("stopped_pending"):
        end, how = _stop_time(row, links)
        evidence["end_source"] = how
        if end is not None and end > row["t_start"]:
            span = _clip(row["t_start"], end, since, until)
            evidence["seconds"] = round(span[1] - span[0], 1) if span else 0.0
            evidence["interval"] = span
        database["stopped_runs"].append(evidence)


def _stop_time(row, links: dict) -> tuple[float | None, str]:
    launch = None
    if row.get("tool_use_id"):
        launch = next((item for item in links["launches"] if item["tool_use_id"] == row["tool_use_id"]), None)
    if launch is None:
        near = [item for item in links["launches"]
                if item["session"] == row.get("session") and (not row.get("agent") or item["agent"] == row["agent"])
                and "aieff" in item["command"] and re.search(r"\brun\b", item["command"])
                and abs(item["t"] - row["t_start"]) <= 15]
        launch = min(near, key=lambda item: abs(item["t"] - row["t_start"]), default=None)
    if launch is not None:
        stops = [links["stops"][launch["task"]]] if launch["task"] in links["stops"] else []
        notice = links["notices"].get(launch["tool_use_id"])
        if notice:
            stops.append(notice[0])
        stops = [t for t in stops if t > row["t_start"]]
        if stops:
            return min(stops), "transcript stop" if launch["task"] in links["stops"] else "transcript notification"
    if row.get("t_end"):
        return row["t_end"], "database end"
    return None, "unknown"


def _repeat_fail(con, projection, since: float, until: float, owner) -> list[dict]:
    """A failing check repeated with unchanged files (inputs after the failure equal inputs before the repeat)
    that failed again. Expected-red runs are excluded."""
    ids = [row["id"] for row in projection]
    if not ids:
        return []
    prints = {}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        for run_id, before, after in con.execute(
                f"SELECT id, fp_pre, fp_post FROM runs WHERE id IN ({','.join('?' * len(part))})", part):
            prints[run_id] = (before, after)
    groups = defaultdict(list)
    for row in projection:
        if row["cmd_key"] and row["t_end"] is not None and row["outcome"] in ("pass", "fail"):
            groups[(row["root"], row["cmd_key"])].append(row)
    out = []
    for items in groups.values():
        items.sort(key=lambda row: row["t_start"])
        for prev, cur in itertools.pairwise(items):
            if prev["outcome"] != "fail" or cur["outcome"] != "fail" or prev["expected_red"] or cur["expected_red"]:
                continue
            after, before = prints.get(prev["id"], (None, None))[1], prints.get(cur["id"], (None, None))[0]
            if not after or after != before or not since <= cur["t_start"] < until:
                continue
            seconds = (cur["duration_ms"] or 0) / 1000
            out.append({"agent": owner([cur["id"]]), "at": _iso(cur["t_start"]), "seconds": round(seconds, 1),
                        "run_id": cur["id"], "previous_run_id": prev["id"], "command": mask_command(cur["cmd_key"]),
                        "interval": (cur["t_start"], cur["t_start"] + seconds)})
    return out


# --- assembly -------------------------------------------------------------------------------------------------------

LABELS = {
    "lock_queue": ("proven", "check waited in the project's machine-lock queue (lock.waited_s or launch to start)"),
    "stopped_runs": ("proven", "project run stopped without a result (launch to stop; queued or started)"),
    "stdin_python_hang": ("proven", "Python read its program from empty stdin and waited until the tool timeout"),
    "repeat_fail": ("proven", "failing check repeated on unchanged files and failed again"),
    "agent_start_queue": ("proven", "Codex run (e.g. a review) waited from its launch to the Codex session start"),
    "silent_timeout": ("possible", "foreground command hit the tool timeout with no output (moved to the background)"),
    "foreground_wait": ("possible", "foreground wait or poll (sleep, wait_for.py, until, ping) of 30 s or more"),
    "long_serial": ("possible", f"one command family run {SERIAL_MIN_RUNS}+ times in the foreground by one agent, "
                    + f"{SERIAL_MIN_TOTAL_S / 60:.0f}+ min in total"),
    "compaction": ("possible", "context compaction (its summary time; re-reading after it is not counted)"),
}


def _row(name: str, items: list[dict], role_of: dict) -> dict:
    by_agent = defaultdict(list)
    for item in items:
        if item.get("interval"):
            by_agent[item["agent"]].append(item["interval"])
    per_agent = {agent: _union(spans) for agent, spans in by_agent.items()}
    roles = Counter()
    for agent, seconds in per_agent.items():
        roles[role_of.get(agent, "unattributed")] += seconds
    examples = sorted(items, key=lambda item: -(item.get("seconds") or 0))[:EXAMPLES]
    return {
        "class": name, "basis": LABELS[name][0], "meaning": LABELS[name][1], "count": len(items),
        "timed": sum(1 for item in items if item.get("interval")),
        "agent_s": round(math.fsum(per_agent.values()), 1),
        "wall_s": _union(span for spans in by_agent.values() for span in spans),
        "by_role_s": {role: round(seconds, 1) for role, seconds in roles.items()},
        "top_agents": [{"agent": agent, "seconds": round(seconds, 1)}
                       for agent, seconds in sorted(per_agent.items(), key=lambda kv: -kv[1])[:EXAMPLES]],
        "examples": [{k: v for k, v in item.items() if k != "interval"} for item in examples],
    }


def _group(items: list[dict], keys: tuple[str, ...]) -> dict:
    out = defaultdict(list)
    for item in items:
        out[tuple(item.get(key) for key in keys)].append(item)
    return out


def _diagnostics(agents: list[_Agent]) -> dict:
    """Language-server findings inserted into agents' context: count and size only; `foreign` are inserts about files
    the receiving agent did not edit itself (for example a lead receiving findings on its executors' worktrees)."""
    rows = []
    for agent in agents:
        if agent.diagnostics:
            rows.append({"agent": agent.key, "role": agent.role, "inserts": len(agent.diagnostics),
                         "bytes": sum(size for _, size, _ in agent.diagnostics),
                         "foreign_inserts": sum(1 for _, _, foreign in agent.diagnostics if foreign)})
    rows.sort(key=lambda row: -row["bytes"])
    return {"inserts": sum(r["inserts"] for r in rows), "bytes": sum(r["bytes"] for r in rows),
            "foreign_inserts": sum(r["foreign_inserts"] for r in rows), "agents": rows[:EXAMPLES]}


def _main_root(worktree: str, marker: str) -> str:
    """The main repository's folder for a worktree whose `.git` is a file (`gitdir: <main>/.git/worktrees/<name>`):
    through the worktree gitdir's `commondir`, else two levels up from a gitdir under `worktrees`. Anything else (a
    submodule, an unreadable file) is its own repository."""
    try:
        with open(marker, encoding="utf-8", errors="replace") as handle:
            found = re.search(r"^gitdir:\s*(.+?)\s*$", handle.read(2000), re.MULTILINE)
    except OSError:
        return worktree
    if not found:
        return worktree
    gitdir = os.path.normpath(os.path.join(worktree, found.group(1)))
    common = None
    try:
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8", errors="replace") as handle:
            common = os.path.normpath(os.path.join(gitdir, handle.read(500).strip()))
    except OSError:
        if os.path.basename(os.path.dirname(gitdir)).lower() == "worktrees":
            common = os.path.dirname(os.path.dirname(gitdir))
    if common is None:
        return worktree
    main = os.path.dirname(common) if os.path.basename(common).lower() == ".git" else common
    return os.path.normcase(os.path.normpath(main))


def _repository_of(folder: str, cache: dict) -> tuple[str, str] | None:
    """(worktree root, main repository root) for the nearest folder at or above `folder` that holds `.git`, or None
    outside any repository. Plain file-system checks, no `git` process per path; every folder passed on the way is
    cached, so a thousand reads in one tree cost a handful of lookups. A path in a deleted worktree resolves to the
    folder that still holds `.git` above it (1.9.7)."""
    walked, current, found = [], folder, None
    while current:
        if current in cache:
            found = cache[current]
            break
        walked.append(current)
        marker = os.path.join(current, ".git")
        if os.path.isdir(marker):
            found = (current, current)
            break
        if os.path.isfile(marker):
            found = (current, _main_root(current, marker))
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for item in walked:
        cache[item] = found
    return found


def _document(key: str, cache: dict) -> tuple[tuple[str, str], str | None, str]:
    """(identity, main repository root or None, path inside the worktree with forward slashes) of a normalized path.
    Identity is what makes two paths one document: the same file of one repository seen through its worktrees. A path
    outside any repository (or a relative one) is its own document and keeps its whole path."""
    found = _repository_of(os.path.dirname(key), cache) if os.path.isabs(key) else None
    if not found:
        whole = key.replace(os.sep, "/")
        return ("", key), None, whole
    worktree, main = found
    rel = os.path.relpath(key, worktree).replace(os.sep, "/")
    return (main, rel), main, rel


def _rereads(agents: list[_Agent], root: str | None = None) -> list[dict]:
    """Large documents (plans, state files, reports, logs, data) read again and again. Reading source code is the
    work itself and is not counted. A document is one file of one repository: its copies in the repository's worktrees
    count together (grouped by repository and path inside the worktree), a same-named file of another repository or
    outside any repository is another document (1.9.7; before, a name alone grouped them, and one report put
    another project's 1 MB WORKLOG.md next to this project's reads). The size is the largest copy now on disk, which
    may differ from its size at the time. `own_repo` tells whether the document belongs to the analysed project's
    repository (a project outside any repository owns the files under it)."""
    cache: dict = {}
    counts, by_role, paths, top = Counter(), defaultdict(Counter), defaultdict(set), defaultdict(Counter)
    info: dict[tuple[str, str], tuple[str | None, str]] = {}
    edited = set()
    for agent in agents:
        edited |= {_document(key, cache)[0] for key in agent.edited_paths}
        for key, via in agent.reads:
            if os.path.splitext(key)[1].lower() not in _DOCUMENTS:
                continue
            doc, main, rel = _document(key, cache)
            info[doc] = (main, rel)
            counts[doc] += 1
            by_role[doc][agent.role] += 1
            by_role[doc][via] += 1
            paths[doc].add(key)
            top[doc][agent.key] += 1
    root = os.path.normcase(os.path.normpath(root)) if root else None      # keys are normalized the same way
    own = _repository_of(root, cache) if root and os.path.isabs(root) else None
    names: dict[str, str] = {}
    out = []
    for doc, count in counts.most_common():
        if count < REREAD_MIN_COUNT:
            break
        size = max((os.path.getsize(p) for p in paths[doc] if os.path.isfile(p)), default=None)
        agent, most = top[doc].most_common(1)[0]
        if size is None or size < REREAD_MIN_BYTES or most < 2:
            continue
        main, rel = info[doc]
        if main is not None and main not in names:
            names[main] = os.path.basename(os.path.realpath(main)) or os.path.basename(main)
        own_repo = (main == own[1]) if own else (main is None and (root is None or _inside(doc[1], root)))
        out.append({"file": os.path.basename(rel), "repo": names.get(main) if main is not None else None, "path": rel,
                    "own_repo": own_repo, "reads": count, "readers": len(top[doc]), "by_role": dict(by_role[doc]),
                    "most_by_one_agent": {"agent": agent, "reads": most}, "paths": len(paths[doc]), "bytes": size,
                    "edited_in_window": doc in edited})
    return out[:EXAMPLES * 2]


def build(con, project: str, since: float, until: float, sessions: set[str] | None = None,
          claude_home: Path | None = None, codex_home: Path | None = None) -> dict:
    from . import results

    try:
        root = results.repository_root(project)
    except ValueError:  # not a Git worktree: transcripts only, the database part says why it is missing
        root = os.path.abspath(project)
    claude_home = claude_home or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    codex_home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    cov, unknown = Counter(), Counter()
    links = {"launches": [], "stops": {}, "notices": {}, "codex_launches": [], "seen": set()}
    db_cov = {}
    try:
        database = _database(con, root, since, until, db_cov)
    except ValueError as exc:  # not a Git worktree: transcripts only
        database = _empty_database()
        db_cov["database"] = f"not used: {exc}"
    linked = database["claude_sessions"] if not sessions else database["claude_sessions"] & set(sessions)
    codex_linked = database["codex_sessions"]
    agents = _claude_agents(claude_home, root, since, until, cov, unknown, links, linked)
    agents = _family(agents + _codex_agents(codex_home, root, since, until, cov, unknown, codex_linked), sessions)
    _resolve_stops(database, links, since, until)
    database["agent_start_queue"] = _start_queue(links, database["codex_starts"], since, until, cov, root)
    role_of = {a.key: a.role for a in agents}
    keep = {a.key for a in agents} | {a.session for a in agents}
    for name in ("lock_queue", "stopped_runs", "repeat_fail", "agent_start_queue"):
        if sessions:
            database[name] = [item for item in database[name]
                              if item["agent"] in keep or item["agent"].split("/")[0] in keep]
        for item in database[name]:
            role_of.setdefault(item["agent"], "subagent" if "/" in item["agent"] else
                               "main" if item["agent"] != "unattributed" else "unattributed")

    items = defaultdict(list)
    serial_rows = []
    for agent in agents:
        for name, found in agent.items.items():
            items[name].extend(found)
        for start, end, trigger in agent.compactions:
            items["compaction"].append({"agent": agent.key, "at": _iso(end), "seconds": round(end - start, 1),
                                        "trigger": trigger, "interval": (start, end) if end > start else None})
        for family, calls in agent.serial.items():
            total = math.fsum(call["seconds"] for call in calls)
            if len(calls) >= SERIAL_MIN_RUNS and total >= SERIAL_MIN_TOTAL_S:
                items["long_serial"].extend({**call, "family": family} for call in calls)
                serial_rows.append({"agent": agent.key, "family": family, "runs": len(calls),
                                    "seconds": round(total, 1)})
    for name in ("lock_queue", "stopped_runs", "repeat_fail", "agent_start_queue"):
        items[name] = database[name]

    lines = cov["claude_lines"]
    reasons = []
    if cov.get("claude_folder_missing"):
        reasons.append("Claude transcript folder not found")
    if lines and cov["claude_unparsed_lines"] / lines > UNPARSED_BAR:
        reasons.append(f"{cov['claude_unparsed_lines']} of {lines} transcript lines unparsed")
    if db_cov.get("database") != "available":
        reasons.append(f"database {db_cov.get('database')}: lock queue, stopped runs and repeats not measured")
    if not agents:
        reasons.append("no Claude session of this project in the window")
    if cov["claude_database_sessions_without_transcript"]:
        reasons.append(f"{cov['claude_database_sessions_without_transcript']} Claude sessions that ran checks here "
                       "have no transcript")
    if cov["codex_lines"] and cov["codex_unparsed_lines"] / cov["codex_lines"] > UNPARSED_BAR:
        reasons.append(f"{cov['codex_unparsed_lines']} of {cov['codex_lines']} Codex rollout lines unparsed")
    claude_agents = [a for a in agents if a.client == "claude"]
    codex_agents = [a for a in agents if a.client == "codex"]
    coverage = {
        "status": "incomplete" if reasons else "complete", "reasons": reasons,
        "claude": {"folders": cov["claude_folders"], "main_sessions": sum(a.role == "main" for a in claude_agents),
                   "subagents": sum(a.role == "subagent" for a in claude_agents), "lines": lines,
                   "records_in_window": cov["claude_records"], "unparsed_lines": cov["claude_unparsed_lines"],
                   "unrecognized_record_types": dict(unknown.most_common(10)),
                   "sessions_outside_project": cov["claude_sessions_outside_project"],
                   "sessions_linked_by_database": cov["claude_sessions_linked_by_database"],
                   "database_sessions_without_transcript": cov["claude_database_sessions_without_transcript"],
                   "unreadable_files": cov["claude_files_unreadable"],
                   "tool_calls_without_result": cov["claude_pending_tool_uses"],
                   "duplicate_records": cov["claude_duplicate_records"]},
        # An `--ephemeral` Codex run (the project runner reviews) keeps no rollout by design: its start queue is still measured
        # from the database, its own commands are not; it does not make the report incomplete.
        "codex": {"main_sessions": sum(a.role == "main" for a in codex_agents),
                  "subagents": sum(a.role == "subagent" for a in codex_agents), "lines": cov["codex_lines"],
                  "records_in_window": cov["codex_records"], "unparsed_lines": cov["codex_unparsed_lines"],
                  "sessions_linked_by_database": cov["codex_sessions_linked_by_database"],
                  "database_sessions_without_transcript": cov["codex_database_sessions_without_transcript"],
                  "unreadable_files": cov["codex_files_unreadable"],
                  "tool_calls_without_result": cov["codex_pending_tool_uses"],
                  "folder_missing": bool(cov.get("codex_folder_missing")),
                  "launches_matched": cov["codex_launches_matched"],
                  "launches_unmatched": cov["codex_launches_unmatched"],
                  "launches_without_folder": cov["codex_launches_without_folder"],
                  "launches_elsewhere": cov["codex_launches_elsewhere"]},
        **db_cov,
    }
    picture = sorted(({
        "agent": a.key, "client": a.client, "role": a.role, "type": a.kind, "parent": a.parent,
        "span_s": round((a.last - a.first) if a.first is not None else 0.0, 1),
        "foreground_shell_s": round(a.shell_s, 1), "compactions": len(a.compactions),
        "owner_wait_s": round(a.owner_s, 1), "notification_wait_s": round(a.waiting_s, 1),
    } for a in agents), key=lambda item: -item["span_s"])
    proven = [_row(name, items[name], role_of)
              for name in ("lock_queue", "stopped_runs", "stdin_python_hang", "repeat_fail", "agent_start_queue")]
    possible = [_row(name, items[name], role_of) for name in ("silent_timeout", "foreground_wait", "long_serial", "compaction")]
    proven[0]["by_mode"] = database["queue_modes"]
    stopped = items["stopped_runs"]
    proven[1]["by_state"] = {state: {"runs": sum(1 for i in stopped if i["state_at_stop"] == state),
                                     "seconds": round(math.fsum(i.get("seconds") or 0 for i in stopped
                                                                if i["state_at_stop"] == state), 1)}
                             for state in ("queued", "started", "unknown")}
    proven[1]["by_mode"] = {f"{mode}/{state}": {"runs": len(group), "seconds": round(math.fsum(i.get("seconds") or 0 for i in group), 1)}
                            for (mode, state), group in sorted(_group(stopped, ("mode", "state_at_stop")).items())}
    possible[2]["families"] = sorted(serial_rows, key=lambda row: -row["seconds"])[:EXAMPLES * 2]
    possible[3]["by_agent_count"] = dict(Counter(item["agent"] for item in items["compaction"]).most_common(EXAMPLES * 2))
    return {
        "scope": "losses", "project": root, "from": _iso(since), "to": _iso(until),
        "sessions": sorted(sessions) if sessions else None, "coverage": coverage,
        "proven": proven, "possible": possible, "rereads": _rereads(agents, root), "diagnostics": _diagnostics(agents),
        "owner_wait_s": round(math.fsum(a.owner_s for a in agents), 1),
        "notification_wait_s": round(math.fsum(a.waiting_s for a in agents), 1),
        "agents": picture[:EXAMPLES * 3], "agents_total": len(picture),
        "not_visible": [
            "queues inside project scripts that record no wait, other than a Codex run's start (measured)",
            "review rounds, late owner questions and held-back work: they need the meaning of the conversation",
            "the critical path of the family: waits are measured per agent and merged, not chained",
            "commands inside Codex runs that keep no rollout (codex exec --ephemeral)",
        ],
    }


def _minutes(seconds) -> str:
    return "—" if seconds is None else f"{seconds / 60:.1f}"


def _other_repo(row: dict) -> str:
    """` (other-project)` after a re-read document that is not the analysed project's own: its repository, or that it lies
    outside any repository (1.9.7)."""
    return "" if row.get("own_repo", True) else f" ({row['repo'] or 'outside a repository'})"


def render(rep: dict) -> str:
    cov = rep["coverage"]
    claude = cov["claude"]
    lines = [
        "AIEFFICIENCY loss report (level 1: measurement only, no hints)",
        f"Project: {rep['project']}",
        f"Window: {rep['from']} to {rep['to']} (end excluded)" + (f"; sessions {', '.join(rep['sessions'])} and the sessions "
                                                                 "they started" if rep["sessions"] else ""),
        f"Coverage: {cov['status']}" + (f" ({'; '.join(cov['reasons'])})" if cov["reasons"] else "")
        + f". Read: Claude {claude['main_sessions']} sessions"
        + (f" ({claude['sessions_linked_by_database']} found through their checks in the database)"
           if claude["sessions_linked_by_database"] else "")
        + f" + {claude['subagents']} subagents, "
        + (f"{claude['duplicate_records']} records copied into forked sessions counted once, "
           if claude.get("duplicate_records") else "")
        + f"{claude['records_in_window']} records in the window of {claude['lines']} lines, {claude['unparsed_lines']} unparsed"
        + (f", unrecognized record types {claude['unrecognized_record_types']}" if claude["unrecognized_record_types"] else "")
        + f"; Codex {cov['codex']['main_sessions']} sessions + {cov['codex']['subagents']} subagents, "
          f"{cov['codex']['records_in_window']} records"
        + (f", {cov['codex']['database_sessions_without_transcript']} sessions without a rollout (ephemeral runs: start "
           "queue only)" if cov["codex"]["database_sessions_without_transcript"] else "")
        + (f", Codex launches matched to a session {cov['codex']['launches_matched']}"
           f"/{cov['codex']['launches_matched'] + cov['codex']['launches_unmatched'] + cov['codex']['launches_without_folder']}"
           if cov["codex"]["launches_matched"] or cov["codex"]["launches_unmatched"] else "")
        + f"; database {cov.get('database', 'not used')}"
        + (f", {cov.get('project_receipts')} project receipts" if cov.get("database") == "available" else "") + ".",
        "",
        "Proven losses (measured). agent-min = per agent, merged; wall-min = merged over the family; do not add rows.",
        f"  {'class':<20} {'count':>5} {'agent-min':>9} {'wall-min':>8}  meaning",
    ]

    def table(rows):
        for row in rows:
            lines.append(f"  {row['class']:<20} {row['count']:>5} {_minutes(row['agent_s']):>9} {_minutes(row['wall_s']):>8}  "
                         f"{row['meaning']}")
            extra = []
            if row["class"] == "lock_queue":
                extra = [f"{m['mode']} {_minutes(m['queued_s'])} run-min ({m['timed']}/{m['runs']} runs timed)"
                         for m in row.get("by_mode", []) if m["timed"]]
            elif row["class"] == "stopped_runs":
                extra = [f"{key} {v['runs']} ({_minutes(v['seconds'])} min)" for key, v in row["by_mode"].items()]
                untimed = row["count"] - row["timed"]
                if untimed:
                    extra.append(f"{untimed} without a stop time")
            elif row["class"] == "long_serial":
                extra = [f"{f['family']} ×{f['runs']} {_minutes(f['seconds'])} min ({f['agent']})" for f in row["families"][:4]]
            elif row["class"] == "compaction":
                extra = [f"{agent} {n}" for agent, n in row["by_agent_count"].items()]
            if row["by_role_s"] and row["class"] not in ("compaction",):
                extra.append("by role " + ", ".join(f"{k} {_minutes(v)}" for k, v in sorted(row["by_role_s"].items())))
            if extra:
                lines.append("      " + "; ".join(extra))
            for ex in row["examples"][:3]:
                what = ex.get("command") or (f"#{ex['run_id']}" if ex.get("run_id") else ex.get("trigger", ""))
                if ex.get("run_id") and ex.get("command"):
                    what = f"#{ex['run_id']} {ex['command']}"
                lines.append(f"      {ex['at'][:19]} {ex['agent'][:28]} {ex.get('seconds', '?')} s  {what}")

    table(rep["proven"])
    lines += ["", "Measured time where a loss is possible (not proven; no saving estimated):",
              f"  {'class':<20} {'count':>5} {'agent-min':>9} {'wall-min':>8}  meaning"]
    table(rep["possible"])
    lines += ["", f"Re-reads (count only; documents of {REREAD_MIN_BYTES // 1000}+ KB read {REREAD_MIN_COUNT}+ times, "
                  + "source code not counted):"]
    lines += [f"  {r['file']}{_other_repo(r)}: {r['reads']} reads by {r['readers']} agents {r['by_role']}, most {r['most_by_one_agent']['reads']} "
              f"by {r['most_by_one_agent']['agent'][:28]}; {r['bytes'] // 1024} KB now, {r['paths']} path(s)"
              for r in rep["rereads"]] or ["  none"]
    diag = rep["diagnostics"]
    lines.append(f"Language-server findings inserted into context (count only): {diag['inserts']} inserts, "
                 f"{diag['bytes'] // 1024} KB, {diag['foreign_inserts']} about files the receiving agent did not edit"
                 + ("; most: " + ", ".join(f"{r['agent'][:28]} {r['inserts']} ({r['bytes'] // 1024} KB)"
                                           for r in diag["agents"][:3]) if diag["agents"] else "") + ".")
    lines += ["", f"Not losses: waiting for the owner {_minutes(rep['owner_wait_s'])} agent-min; main sessions idle until a "
                  + f"background or helper notification {_minutes(rep['notification_wait_s'])} agent-min.",
              f"Agents: {rep['agents_total']} (top by span in --json). Not visible to level 1: "
              + "; ".join(rep["not_visible"]) + "."]
    return "\n".join(lines)

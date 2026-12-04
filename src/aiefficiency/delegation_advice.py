"""Advice to the lead before a Claude Code subagent starts: the brief names a check that already has a receipt.

SubagentStart does not carry the brief, but PreToolUse of the agent-launch tool (`Agent`; `Task` in older Claude Code
builds) receives tool_input.prompt before the subagent starts (audit 02.12.2026, section 8.1). When the brief names a
check command (classify recognises it in a `...` span, a code block line or a plain line) and a recent receipt of that
command exists in the lead's project or in a folder the brief names, the lead gets one additionalContext: the receipt's
number and outcome, so the helper can read it with `aieff result N` instead of running the check again.

Cost rules: a brief without a check command opens no database and prints nothing; the lookup is one SQL query on the
runs table by command key (no fingerprint, no git); each receipt is shown at most once per session (signal row
brief_receipt); never a denial, never a question; any error fails open in hook.py.
"""

from __future__ import annotations

import os
import re
import time

AGENT_TOOLS = frozenset({"Agent", "Task"})
MAX_PROMPT_CHARS = 64_000
MAX_CANDIDATES = 400
MAX_COMMANDS = 8            # distinct check commands looked up per brief
MAX_SHOWN = 3               # receipts in one advice
MAX_FOLDERS = 8             # absolute folders named in the brief that join the lead's project
FINISHED_MAX_AGE_S = 24 * 3600
RUNNING_MAX_AGE_S = 6 * 3600
LONG_CHECK_MS = 60_000      # docs/usage.md: checks expected to take over a minute go through `aieff run`
SIGNAL = "brief_receipt"

_SPAN = re.compile(r"`([^`\r\n]{3,500})`")
_FENCE = re.compile(r"^\s*```")
_LEAD = re.compile(r"^[\s>*+#-]*(?:\d+[.)]\s+)?(?:\$\s+|PS[^>\r\n]{0,80}>\s*)?")
_LABEL = re.compile(r"^[^`:]{1,40}:\s+(?=\S)")
_PROSE_TAIL = re.compile(r"\s+(?:\(|[—–]\s|-\s)|[.,;:]+\s*$")
_AIEFF_RUN = re.compile(r"(?:^|[\s&'\"/\\])aieff(?:\.cmd|\.py|\.exe)?['\"]?\s+run\b[^\r\n]*?\s--\s+(\S.*)$",
                        re.IGNORECASE)
_PATH = re.compile(r"(?<![\w])[A-Za-z]:[\\/][^\s`'\"<>|*?,;()]*")
_RESULT_ID = re.compile(r"\b(?:result|wait)\s+(\d{1,10})\b")
# A superset of the runner words in classify.VERIFY_PATTERNS: a brief without any of them never imports classify (its
# import compiles every check pattern, ~12 ms). tests/test_delegation_advice.py keeps the two in step on samples.
_RUNNER_WORD = re.compile(
    r"\b(?:py\.?test|unittest|npm|pnpm|yarn|bun|npx|tsc|jest|vitest|mocha|playwright|cargo|go|dotnet|mvnw?|gradlew?|"
    r"ruff|mypy|pyright|eslint|ctest|phpunit|rspec|tox|nox|make|node|run_checks|cmake|msbuild|aieff)\b", re.IGNORECASE)


class Wanted:
    """One check command the brief names, with the keys receipts are stored under."""

    def __init__(self, command: str, wrapped: bool):
        self.command, self.wrapped = command, wrapped
        self.key, self.base, self.loose = keys_for(command)


def keys_for(display: str) -> tuple[str, str, str]:
    """(cmd_key, base_key, loose_key) exactly as checkrun.keys_for stores them, without importing checkrun (~40 ms).
    For a simple argv display_command() equals the plain join: simple_argv admits no blanks or quotes, and on POSIX
    no backslash either. tests/test_delegation_advice.py compares both on sample commands."""
    from . import classify
    from .redact import redact

    key = redact(display)
    base = classify.window_base(classify.command_key(key))[0]
    argv = classify.simple_argv(base)
    loose = " ".join(classify._safe_runner_flags(argv)) if argv else base
    return key, base, loose


def _check_in(text: str) -> tuple[str, bool] | None:
    """(check command, wrapped in `aieff run`) of one candidate text, or None."""
    from . import classify

    text = text.strip()
    wrapped = False
    m = _AIEFF_RUN.search(text)
    if m:
        text, wrapped = m.group(1).strip(), True
    for cand in (text, _PROSE_TAIL.split(text, maxsplit=1)[0]):
        part = classify.contains_check(cand)
        if part:
            part = _PROSE_TAIL.split(part, maxsplit=1)[0].strip()
            return (part, wrapped) if part else None
    return None


def _candidates(prompt: str):
    in_fence = False
    for line in prompt.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            yield _LEAD.sub("", line, count=1)
            continue
        spans = _SPAN.findall(line)
        if spans:
            yield from spans
            continue
        line = _LEAD.sub("", line, count=1)
        yield line
        label = _LABEL.match(line)
        if label:
            yield line[label.end():]


def wanted_checks(prompt: str) -> list[Wanted]:
    prompt = prompt[:MAX_PROMPT_CHARS]
    if not _RUNNER_WORD.search(prompt):
        return []  # the common brief: no runner word at all
    from . import classify

    if not any(p.search(prompt) for p in classify._VERIFY) and "aieff" not in prompt.lower():
        return []
    found: dict[str, Wanted] = {}
    for i, cand in enumerate(_candidates(prompt)):
        if i >= MAX_CANDIDATES or len(found) >= MAX_COMMANDS:
            break
        hit = _check_in(cand)
        if hit is None:
            continue
        command, wrapped = hit
        known = found.get(command)
        if known is None:
            found[command] = Wanted(command, wrapped)
        elif not wrapped:
            known.wrapped = False  # the brief also runs it directly somewhere
    return list(found.values())


def _folders(cwd: str, prompt: str) -> list[str]:
    """The lead's project root first, then the project roots of up to MAX_FOLDERS existing absolute folders named in the
    brief (the helper's working copy is often another worktree). Only os calls: no git."""
    from .roots import find_root

    roots: list[str] = []
    seen: set[str] = set()

    def add(folder: str) -> None:
        root = find_root(folder)[0]
        norm = os.path.normcase(os.path.abspath(root))
        if norm not in seen:
            seen.add(norm)
            roots.append(root)

    if cwd:
        add(cwd)
    named = dict.fromkeys(m.rstrip(".:\\/") for m in _PATH.findall(prompt[:MAX_PROMPT_CHARS]))
    for raw in list(named)[:MAX_FOLDERS]:
        path = os.path.normpath(raw)
        for _ in range(4):  # a named file or a folder still to be created: its nearest existing parent
            if os.path.isdir(path):
                add(path)
                break
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
    return roots


def _shown_ids(con, ev) -> set[int]:
    if not ev.session:
        return set()
    rows = con.execute("SELECT run_id FROM signals WHERE session=? AND client=? AND type=?",
                       (ev.session, ev.client, SIGNAL)).fetchall()
    return {r[0] for r in rows}


def _lookup(con, projects: list[str], wanted: list[Wanted], now: float):
    keys = sorted({w.key for w in wanted} | {w.base for w in wanted})
    looses = sorted({w.loose for w in wanted})
    sql = ("SELECT id, project, root, cmd_key, base_key, loose_key, outcome, source, t_start, t_end, duration_ms, pid, "
           "pid_created, runner_created_ticks FROM runs WHERE project IN ({p}) "
           "AND (cmd_key IN ({k}) OR base_key IN ({k}) OR loose_key IN ({l})) "
           "AND ((outcome IN ('pass','fail') AND t_end>=?) OR (outcome='running' AND source='run' AND t_start>=?)) "
           "ORDER BY COALESCE(t_end, t_start) DESC, id DESC LIMIT 40")
    sql = sql.format(p=",".join("?" * len(projects)), k=",".join("?" * len(keys)), l=",".join("?" * len(looses)))
    args = (*projects, *keys, *keys, *looses, now - FINISHED_MAX_AGE_S, now - RUNNING_MAX_AGE_S)
    return con.execute(sql, args).fetchall()


def _match(row, wanted: list[Wanted]) -> Wanted | None:
    for w in wanted:
        if row["cmd_key"] in (w.key, w.base) or row["base_key"] in (w.key, w.base) or row["loose_key"] == w.loose:
            return w
    return None


def _alive(row) -> bool:
    from .checkrun import runner_alive  # only for a running receipt the brief names: rare

    return runner_alive(row) is True


def _cut(text: str, n: int = 120) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def advise(con, ev, prompt: str, wanted: list[Wanted]) -> tuple[str | None, list]:
    """(advice text or None, the receipts it shows)."""
    from . import config, messages
    from .paths import cwd_key, project_id

    now = time.time()
    roots = [r for r in _folders(ev.cwd, prompt) if config.load(r).enabled]
    if not roots:
        return None, []
    by_project = {project_id(r): r for r in roots}
    rows = _lookup(con, list(by_project), wanted, now)
    if not rows:
        return None, []
    named_ids = {int(x) for x in _RESULT_ID.findall(prompt)}
    shown = _shown_ids(con, ev)
    picked: list[tuple[object, Wanted]] = []
    done: set[str] = set()
    for row in rows:
        w = _match(row, wanted)
        if w is None or w.command in done:
            continue
        if row["outcome"] == "running" and not _alive(row):
            continue
        done.add(w.command)  # the newest receipt per command decides; an older one is not shown instead
        if row["id"] in shown or row["id"] in named_ids:
            continue
        picked.append((row, w))
        if len(picked) >= MAX_SHOWN:
            break
    if not picked:
        return None, []
    lead_root = cwd_key(roots[0])
    cli = messages.aieff()
    lines = []
    for row, w in picked:
        where = "here" if cwd_key(row["root"] or "") == lead_root else f"in {row['root']}"
        rid = row["id"]
        if row["outcome"] == "pass":
            what = (f"check #{rid} PASSED {where} at {messages._ago(row['t_end'])}, took {messages._dur(row['duration_ms'])}; "
                    f"the helper can read it with `{cli} result {rid}` instead of running it again "
                    "(it says whether the result still holds for the current files)")
        elif row["outcome"] == "fail":
            what = (f"check #{rid} FAILED {where} at {messages._ago(row['t_end'])}; the helper can read the failure with "
                    f"`{cli} result {rid}` before running it again")
        else:
            what = (f"check #{rid} is running {where} since {messages._ago(row['t_start'])}; "
                    f"`{cli} wait {rid}` returns its result when it ends")
        lines.append(f"The brief names `{_cut(w.command)}`: {what}.")
    lines[0] = f"{messages.TAG} {lines[0]}"
    long_direct = next((w for row, w in picked if not w.wrapped and (row["duration_ms"] or 0) >= LONG_CHECK_MS), None)
    if long_direct is not None:
        lines.append(f"If the helper must run it again, have it use `{cli} run -- {_cut(long_direct.command)}`: "
                     f"that records a receipt you can read with `{cli} result <id>`.")
    return "\n".join(lines), [row for row, _ in picked]


def _record(con, ev, rows) -> None:
    from . import store

    now = time.time()
    for row in rows:
        store.write_now(con, "INSERT INTO signals(t, project, client, session, agent, type, key, run_id, status, saved_ms, "
                        "tool_use_id, agent_role) VALUES(?,?,?,?,?,?,?,?,'shown',0,?,?)",
                        (now, row["project"], ev.client, ev.session, ev.agent, SIGNAL, (row["cmd_key"] or "")[:300],
                         row["id"], ev.tool_use_id or None, ev.agent_role))


def on_pre_agent(ev, started: float) -> tuple[dict | None, str]:
    """Hook entry for PreToolUse of the agent-launch tool (Claude Code only)."""
    prompt = ev.tool_input.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None, "brief-nothing"
    wanted = wanted_checks(prompt)
    if not wanted:
        return None, "brief-nothing"
    from . import store

    con = store.connect()
    try:
        text, rows = advise(con, ev, prompt, wanted)
        if rows:
            _record(con, ev, rows)
        action = "brief-advice" if text else "brief-no-receipt"
        try:
            store.log_perf(con, ev.client, "pre", ev.tool_name, (time.perf_counter() - started) * 1000, action,
                           rows[0]["project"] if rows else None, ev.session or None, rows[0]["id"] if rows else None)
        except Exception:  # noqa: BLE001, S110 - an optional measurement never hides the advice
            pass
    finally:
        con.close()
    if not text:
        return None, action
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}, action

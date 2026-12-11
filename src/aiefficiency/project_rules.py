"""One source of project rules for Claude Code and Codex: check and explicit connection.

Convention: the project's shared requirements live in AGENTS.md
at the project root. Codex reads AGENTS.md natively. Claude Code (2.1.277+) reads AGENTS.md natively only when
there is no CLAUDE.md in the working directory or above it; otherwise CLAUDE.md must import it with a line
`@AGENTS.md` (Claude-only additions stay below the import). Codex does not read CLAUDE.md.

`check` diagnoses the project-root AGENTS.md under the default client conventions, using direct imports.
`connect` adds the import line to CLAUDE.md on an explicit command, with a backup.
`connect_tasks` (1.9.7) also keeps one managed block about AIEFFICIENCY priority tasks in AGENTS.md, so
every project that wants it names the lead's duty in the file both clients read.
"""

from __future__ import annotations

import os
import re
import shutil
import time

CLAUDE_FILES = ("CLAUDE.md", "CLAUDE.local.md", os.path.join(".claude", "CLAUDE.md"))
AGENTS_FILE = "AGENTS.md"
_FENCE = re.compile(r"^\s*(```|~~~)")
_IMPORT = re.compile(r"(?:^|\s)@((?:\\ |\S)+)")
_MIN_DUP = 40  # characters: shorter identical lines (headings, blank-ish) are not counted as duplicated rules

TASKS_START = "<!-- AIEFFICIENCY tasks: start -->"
TASKS_END = "<!-- AIEFFICIENCY tasks: end -->"
_TASKS_MARK = re.compile(r"^[ \t]*<!-- AIEFFICIENCY tasks: (start|end) -->[ \t]*\r?$", re.MULTILINE)
# 1.9.7: the text agents read in AGENTS.md; LF here, converted to the file's own line endings on write.
TASKS_BLOCK = (
    "## AIEFFICIENCY priority tasks\n\n"
    "An `[AIEFFICIENCY] PRIORITY TASK` line names a task for this repository's lead, not just evidence. "
    "The lead takes it (`aieff tasks take <id>`) or assigns it to an executor, who takes it. "
    "When several agents work on the repository at once, the lead is the agent that merges their work; "
    "otherwise the main agent is the lead. "
    "The main agent of another chat reports the line to the lead and acts on it only with an assignment. "
    "Whoever took the task resolves it before the next full check: "
    "`aieff tasks resolve <id> --applied --evidence <commit|#N,#M>`, `--declined \"<why>\"` "
    "or `--escalated \"<what the owner decides>\"`. `aieff tasks` lists the open tasks.\n"
)


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def imports_agents(text: str, source: str = "", target: str = AGENTS_FILE) -> bool:
    """Find a direct import of target, resolving it relative to the referring file."""
    folder = os.path.dirname(source)
    expected = os.path.normcase(os.path.abspath(target))
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            for match in _IMPORT.finditer(re.sub(r"`[^`]*`", "", line)):
                path = os.path.expanduser(match[1].replace(r"\ ", " "))
                if os.path.normcase(os.path.abspath(os.path.join(folder, path))) == expected:
                    return True
    return False


def _claude_files(root: str) -> list[str]:
    """CLAUDE.md files in the root or any parent folder (Claude's rule: 'working directory or above')."""
    found, cur = [], os.path.abspath(root)
    home_claude = os.path.normcase(os.path.join(os.path.expanduser("~"), ".claude"))
    while True:
        for name in CLAUDE_FILES:
            p = os.path.join(cur, name)
            if os.path.isfile(p) and os.path.normcase(os.path.dirname(p)) != home_claude:
                found.append(p)
        parent = os.path.dirname(cur)
        if parent == cur:
            return found
        cur = parent


def _imports_project_agents(claude: list[str], agents: str) -> bool:
    return any(imports_agents(_read(path), path, agents) for path in claude)


def _claude_start(root: str, cwd: str | None) -> str:
    if cwd:
        start = os.path.abspath(cwd)
        try:
            if os.path.normcase(os.path.commonpath((root, start))) == os.path.normcase(root):
                return start
        except ValueError:  # e.g. different Windows volumes
            pass
    return root


def check(root: str, cwd: str | None = None) -> dict:
    root = os.path.abspath(root)
    agents = os.path.join(root, AGENTS_FILE)
    has_agents = os.path.isfile(agents)
    claude = _claude_files(_claude_start(root, cwd))
    local_claude = [p for p in claude if os.path.dirname(p) in (root, os.path.join(root, ".claude"))]
    imported = has_agents and _imports_project_agents(claude, agents)
    if has_agents and (not claude or imported):
        status = "unified"
    elif has_agents:
        status = "claude_misses_agents"
    elif local_claude:
        status = "codex_misses_claude_md"
    else:
        status = "none"
    dup = 0
    if has_agents and local_claude and not imported:
        a = {" ".join(x.split()) for x in _read(agents).splitlines() if len(x.strip()) >= _MIN_DUP}
        for p in local_claude:
            dup += sum(1 for x in _read(p).splitlines() if len(x.strip()) >= _MIN_DUP and " ".join(x.split()) in a)
    return {
        "root": root, "status": status, "agents_md": agents if has_agents else None,
        "claude_md": claude, "claude_imports_agents": imported, "identical_lines": dup,
        "claude_loads": ("AGENTS.md natively" if has_agents and not claude else
                         "CLAUDE.md + imported AGENTS.md" if imported else
                         "CLAUDE.md only" if claude else "nothing"),
        "codex_loads": ("AGENTS.md" if has_agents else
                        "nothing (Codex does not read CLAUDE.md)" if local_claude else "nothing"),
    }


def card_line(root: str, client: str, cwd: str | None = None) -> str | None:
    """One line for the session-start card, only when the current client misses the project's shared rules."""
    agents = os.path.join(root, AGENTS_FILE)
    has_agents = os.path.isfile(agents)
    if client == "claude" and has_agents:
        claude = _claude_files(_claude_start(root, cwd))
        if claude and not _imports_project_agents(claude, agents):
            return ("project rules: the CLAUDE.md chain has no detected direct import of this project's AGENTS.md. "
                    "AGENTS.md (what Codex reads) may be missing from context. Read it if the task depends on shared rules.")
    if client == "codex" and not has_agents and any(os.path.isfile(os.path.join(root, name)) for name in CLAUDE_FILES):
        return ("project rules: this project has CLAUDE.md but no AGENTS.md, and Codex does not read CLAUDE.md. "
                "Read CLAUDE.md for the project's rules.")
    return None


def _root_claude(r: dict) -> str | None:
    """The CLAUDE file in the project root that gets the import line (a parent folder's file is not ours to edit)."""
    return next((p for p in r["claude_md"] if os.path.dirname(p) == r["root"]), None)


def connect(root: str, backup_dir: str, cwd: str | None = None) -> dict:
    """Make AGENTS.md the shared source for Claude too: add `@AGENTS.md` at the top of the project's CLAUDE.md."""
    r = check(root, cwd)
    if r["status"] == "unified":
        return {**r, "changed": False, "note": "already unified"}
    if not r["agents_md"]:
        return {**r, "changed": False,
                "note": "no AGENTS.md: move the shared rules into AGENTS.md first (an owner decision), then connect"}
    target = _root_claude(r)
    if target is None:
        return {**r, "changed": False,
                "note": "CLAUDE.md is in a parent folder or a subdirectory; add a project-root CLAUDE.md with @AGENTS.md"}
    os.makedirs(backup_dir, exist_ok=True)
    saved = os.path.join(backup_dir, f"{time.strftime('%Y%m%d-%H%M%S')}-{os.path.basename(target)}")
    shutil.copy2(target, saved)
    with open(target, encoding="utf-8", errors="replace", newline="") as f:  # keep the file's own line endings
        text = f.read()
    nl = "\r\n" if "\r\n" in text else "\n"
    tmp = target + ".aieff-tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(f"@AGENTS.md{nl}{nl}" + text)
    os.replace(tmp, target)
    after = check(root, cwd)
    return {**after, "changed": True, "backup": saved}


def _tasks_block_span(text: str) -> tuple[int, int] | str | None:
    """Offsets of the text between the two markers, None without a block, or a one-line problem description."""
    marks = list(_TASKS_MARK.finditer(text))
    starts = [m for m in marks if m[1] == "start"]
    ends = [m for m in marks if m[1] == "end"]
    if not marks:
        return None
    if len(starts) > 1 or len(ends) > 1:
        return "more than one AIEFFICIENCY tasks block"
    if not starts:
        return "AIEFFICIENCY tasks end marker without a start marker"
    if not ends:
        return "AIEFFICIENCY tasks start marker without an end marker"
    if ends[0].start() < starts[0].start():
        return "AIEFFICIENCY tasks end marker before the start marker"
    begin = starts[0].end()
    begin += 2 if text.startswith("\r\n", begin) else 1 if text.startswith("\n", begin) else 0
    return begin, ends[0].start()


def _claude_import_after_tasks(root: str, backup_dir: str, cwd: str | None, dry_run: bool) -> dict:
    """The CLAUDE.md step of connect_tasks: the real connect, or in a dry run what it would do."""
    if not dry_run:
        res = connect(root, backup_dir, cwd)
        status = "import added" if res["changed"] else "unchanged"
        return {"claude_import": status, "claude_backup": res.get("backup"), "claude_note": res.get("note")}
    root = os.path.abspath(root)
    claude = _claude_files(_claude_start(root, cwd))
    agents = os.path.join(root, AGENTS_FILE)
    if not claude or _imports_project_agents(claude, agents):
        return {"claude_import": "unchanged", "claude_backup": None, "claude_note": "already unified"}
    if _root_claude({"root": root, "claude_md": claude}) is None:
        return {"claude_import": "unchanged", "claude_backup": None,
                "claude_note": "CLAUDE.md is in a parent folder or a subdirectory; add a project-root CLAUDE.md with @AGENTS.md"}
    return {"claude_import": "would add import", "claude_backup": None, "claude_note": None}


def connect_tasks(root: str, backup_dir: str, cwd: str | None = None, dry_run: bool = False) -> dict:
    """Keep one managed priority-tasks block in the project's AGENTS.md, then do what `connect` does.

    1.9.7: every project has an AGENTS.md; AIEFFICIENCY may create or supplement it on an explicit command. Only the text between the markers is ours: the rest of the file, its line endings, UTF-8
    and a BOM stay as they are. Broken markers change nothing and come back as `error`. An existing file is backed up
    before it is written. `agents_md` is the outcome (`agents_md_path` is the file); `backup` is the AGENTS.md copy,
    `claude_backup` the CLAUDE.md one.
    """
    root = os.path.abspath(root)
    agents = os.path.join(root, AGENTS_FILE)
    exists = os.path.isfile(agents)
    raw = b""
    if exists:
        with open(agents, "rb") as f:
            raw = f.read()
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    try:
        text = raw[len(bom):].decode("utf-8")
    except UnicodeDecodeError:
        return {"root": root, "error": "AGENTS.md is not valid UTF-8; nothing changed", "changed": False}
    nl = "\r\n" if "\r\n" in text else "\n"
    block = TASKS_BLOCK.replace("\n", nl)
    span = _tasks_block_span(text)
    if isinstance(span, str):
        return {"root": root, "error": span + "; AGENTS.md not changed", "changed": False}
    if not exists:
        new, outcome = f"# AGENTS.md{nl}{nl}{TASKS_START}{nl}{block}{TASKS_END}{nl}", "create"
    elif span is None:
        gap = "" if not text or text.endswith(("\n\n", "\r\n\r\n")) else nl if text.endswith("\n") else nl + nl
        new, outcome = f"{text}{gap}{TASKS_START}{nl}{block}{TASKS_END}{nl}", "append"
    elif text[span[0]:span[1]] == block:
        new, outcome = text, "unchanged"
    else:
        new, outcome = text[:span[0]] + block + text[span[1]:], "replace"
    backup = None
    if outcome == "unchanged":
        status = "unchanged"
    elif dry_run:
        status = f"would {outcome}"
    else:
        if exists:
            os.makedirs(backup_dir, exist_ok=True)
            backup = os.path.join(backup_dir, f"{time.strftime('%Y%m%d-%H%M%S')}-{AGENTS_FILE}")
            shutil.copy2(agents, backup)
        tmp = agents + ".aieff-tmp"
        with open(tmp, "wb") as f:
            f.write(bom + new.encode("utf-8"))
        os.replace(tmp, agents)
        status = {"create": "created", "append": "appended", "replace": "replaced"}[outcome]
    claude = _claude_import_after_tasks(root, backup_dir, cwd, dry_run)
    res = check(root, cwd)
    res["agents_md_path"], res["agents_md"] = res["agents_md"], status
    changed = (outcome != "unchanged" and not dry_run) or claude["claude_import"] == "import added"
    return {**res, "backup": backup, **claude, "changed": changed, "dry_run": dry_run}

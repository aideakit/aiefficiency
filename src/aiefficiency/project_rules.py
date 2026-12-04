"""One source of project rules for Claude Code and Codex: check and explicit connection.

Convention: the project's shared requirements live in AGENTS.md
at the project root. Codex reads AGENTS.md natively. Claude Code (2.1.277+) reads AGENTS.md natively only when
there is no CLAUDE.md in the working directory or above it; otherwise CLAUDE.md must import it with a line
`@AGENTS.md` (Claude-only additions stay below the import). Codex does not read CLAUDE.md.

`check` diagnoses the project-root AGENTS.md under the default client conventions, using direct imports.
`connect` adds the import line to CLAUDE.md on an explicit command, with a backup.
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


def connect(root: str, backup_dir: str, cwd: str | None = None) -> dict:
    """Make AGENTS.md the shared source for Claude too: add `@AGENTS.md` at the top of the project's CLAUDE.md."""
    r = check(root, cwd)
    if r["status"] == "unified":
        return {**r, "changed": False, "note": "already unified"}
    if not r["agents_md"]:
        return {**r, "changed": False,
                "note": "no AGENTS.md: move the shared rules into AGENTS.md first (an owner decision), then connect"}
    target = next((p for p in r["claude_md"] if os.path.dirname(p) == r["root"]), None)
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

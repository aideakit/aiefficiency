"""Install, check and remove the AIEFFICIENCY hooks and rules block for Claude Code and Codex.

Safety rules:
- every changed file is copied to <state>/backups/<timestamp>/ first;
- writes are atomic (temp file + os.replace) and retried if the file changed meanwhile;
- after a write the file is re-parsed and everything that is not ours must be unchanged;
- re-installing replaces our entries instead of adding duplicates;
- Codex: our groups are appended at the END of each event list, so the indices (and the
  owner's trust approvals) of existing hooks do not shift. We never write trust state.
- hooks run a deployed copy of the code (runtime/releases/<name>) through the stable launcher
  runtime/aieff_hook.py; `aieff deploy` and `aieff rollback` publish a release and its state together.
  The hook command text never changes,
  so Codex trust approvals survive updates.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import __version__, runtime_launch
from .paths import CLI_LAUNCHER, HOME, LAUNCHER, REPO, RUNTIME, state_dir


def _default_pythonw() -> str:
    """Interpreter written into the hook commands: pythonw.exe next to the Python running aieff on Windows (no console
    window per hook), else that Python itself. AIEFF_PYTHONW overrides it; run `aieff install` with a stable Python,
    not a project virtual environment that may be deleted later."""
    exe = sys.executable
    if os.name == "nt":
        windowless = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(windowless):
            return windowless
    return exe


PYTHONW = os.environ.get("AIEFF_PYTHONW") or _default_pythonw()
MARK = re.compile(r"aieff(?:_hook)?\.py", re.IGNORECASE)
BEGIN = "<!-- BEGIN AIEFFICIENCY (managed by aieff install; edit rules/agent_rules_block.md) -->"
END = "<!-- END AIEFFICIENCY -->"
RULES_SRC = (REPO if (REPO / "rules").is_dir() else HOME) / "rules" / "agent_rules_block.md"  # release copy: HOME

CLAUDE_EVENTS = {
    # 1.4.8: a second group for the agent-launch tool (`Agent`, `Task` before Claude Code 2.1): its PreToolUse carries
    # the subagent's brief (tool_input.prompt), which SubagentStart does not; the hook only adds context for the lead.
    "PreToolUse": [("Bash|PowerShell", "pre", 15), ("Agent|Task", "pre", 10)],
    # Read/Edit are left out on purpose: in 3 weeks of transcripts identical re-reads were 8 of 8,690
    # and there were no repeat loops in Read/Edit, so the hook would cost ~75 ms per call for nothing.
    "PostToolUse": ("Bash|PowerShell", "post", 15),
    "PostToolUseFailure": ("Bash|PowerShell", "postfail", 15),
    "SessionStart": ("", "sessionstart", 10),
    "PreCompact": ("", "compact", 10),
    # 1.2: a subagent learns at its start which checks hold for the current files and which run now
    # (SubagentStart accepts additionalContext, Claude Code hooks reference).
    "SubagentStart": ("", "subagentstart", 10),
}
# 1.2.0-1.2.9 installed one handler per trigger word and tool, each with an `if` filter such as `Bash(*test*)`.
# Claude runs every matching handler as its own process, and runs ALL of them when it cannot split a Bash command
# (`$(...)`, `for` loops; Claude Code hooks reference, "Bash matching"): one call then started the hook 16 times.
# A live probe and transcript counts (development history) showed 2.3 launches per shell call. Since
# 1.2.10 each tool event has one handler without `if`: exactly one launch per call, like Codex. The word list stays
# only for the evidence scripts that measured the old layout.
CLAUDE_TRIGGERS = ("test", "check", "lint", "build", "tsc", "mypy", "pyright", "jest", "mocha", "clippy", "vet",
                   "tox", "nox", "phpunit", "rspec", "verify")
# Reviewer subagents in "don't ask" mode could not run `aieff result`. These read-only
# commands are allowed in the Claude user settings; `aieff uninstall` removes exactly these strings. `aieff report
# --speed` also writes its report file under the project's Artifacts/AIEFFICIENCY/ (owner approved `report` as is).
CLAUDE_READ_ALLOW = tuple(f"{tool}(aieff {cmd} *)" for tool in ("Bash", "PowerShell")
                          for cmd in ("result", "report", "slot"))
CODEX_EVENTS = {
    "PreToolUse": ("^Bash$", "pre", 15),
    "PostToolUse": ("^Bash$", "post", 15),
    "SessionStart": ("", "sessionstart", 10),
    "PreCompact": ("", "compact", 10),
}
CODEX_SNAKE = {"PreToolUse": "pre_tool_use", "PostToolUse": "post_tool_use",
               "SessionStart": "session_start", "PreCompact": "pre_compact"}


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def targets() -> dict[str, Path]:
    return {
        "claude_settings": claude_home() / "settings.json",
        "claude_rules": claude_home() / "CLAUDE.md",
        "codex_hooks": codex_home() / "hooks.json",
        "codex_rules": codex_home() / "AGENTS.md",
        "codex_config": codex_home() / "config.toml",
    }


# --- helpers ---------------------------------------------------------------------------------

# Every hook command of ours since the first release passes `--client claude|codex` to aieff_hook.py / aieff.py: a
# foreign hook that only names an aieff.py file (one more argument of another program) is not ours (the installer
# could replace or remove it).
OURS_ARGS = re.compile(r"--client\W+(?:claude|codex)\b")


def _is_ours(hook: dict) -> bool:
    blob = json.dumps(hook, ensure_ascii=False).replace("\\\\", "\\")
    return bool(MARK.search(blob)) and bool(OURS_ARGS.search(blob))


def _ours_only(group) -> bool:
    hs = group.get("hooks", []) if isinstance(group, dict) else []
    return bool(hs) and all(isinstance(h, dict) and _is_ours(h) for h in hs)


def _strip_ours(hooks_obj: dict) -> dict:
    """Copy of a hooks mapping without groups that consist only of our hooks."""
    out = {}
    for event, groups in hooks_obj.items():
        if not isinstance(groups, list):
            out[event] = groups
            continue
        kept = []
        for g in groups:
            hs = g.get("hooks", []) if isinstance(g, dict) else []
            if hs and all(isinstance(h, dict) and _is_ours(h) for h in hs):
                continue
            kept.append(g)
        out[event] = kept
    return out


def _count_ours(hooks_obj: dict) -> dict[str, int]:
    res = {}
    for event, groups in (hooks_obj or {}).items():
        if isinstance(groups, list):
            n = sum(1 for g in groups if isinstance(g, dict) and any(_is_ours(h) for h in g.get("hooks", [])))
            if n:
                res[event] = n
    return res


def _backup(path: Path, stamp: str) -> Path | None:
    if not path.exists():
        return None
    active = _runtime_pointer()["active"]
    dest = (Path(active["state"]) if active else state_dir()) / "backups" / stamp / path.parent.name / path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, dest)
    return dest


def _atomic_write(path: Path, before: bytes | None, data: bytes, retries: int = 3) -> None:
    for _ in range(retries):
        current = path.read_bytes() if path.exists() else None
        if current != before:
            raise RuntimeError(f"{path} changed while installing; re-run the command")
        tmp = path.with_name(path.name + f".aieff-tmp-{os.getpid()}")
        tmp.write_bytes(data)
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.3)
        finally:
            if tmp.exists():  # our own temporary copy, left only when the replace failed
                tmp.unlink()
    raise RuntimeError(f"could not replace {path}")


def _dump_json(obj: dict, crlf: bool = False) -> bytes:
    text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    return (text.replace("\n", "\r\n") if crlf else text).encode("utf-8")


def _is_crlf(data: bytes | None) -> bool:
    return bool(data) and b"\r\n" in data


# Codex matches names of only letters, digits, _ and | exactly (each |-alternative), see events.WAIT_TOOLS.
CODEX_WAIT_MATCHER = "wait_agent|collaborationwait_agent|multi_agent_v1wait_agent"
CODEX_WAIT_OLD_MATCHERS = {"^wait_agent$"}  # 1.2.0-1.2.1: missed the namespaced name Codex 0.172 sends
# Opt-in (`aieff install --client codex --codex-wait`): a new hook definition the owner must approve in Codex.
CODEX_WAIT = {"PreToolUse": (CODEX_WAIT_MATCHER, "pre", 10), "PostToolUse": (CODEX_WAIT_MATCHER, "post", 10)}


def codex_events(wait: bool) -> dict:
    ev: dict = {k: v for k, v in CODEX_EVENTS.items()}
    if wait:
        for k, v in CODEX_WAIT.items():
            ev[k] = [ev[k], v]
    return ev


def codex_wait_installed() -> bool:
    p = targets()["codex_hooks"]
    try:
        doc = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return False
    return any(_ours_only(g) and (g.get("matcher") == CODEX_WAIT_MATCHER or g.get("matcher") in CODEX_WAIT_OLD_MATCHERS)
               for groups in (doc.get("hooks") or {}).values() if isinstance(groups, list) for g in groups)


def _hook_cmd_claude(event: str, spec=None) -> dict:
    _, arg, timeout = spec or _specs(CLAUDE_EVENTS)[event][0]
    return {"type": "command", "command": PYTHONW,
            "args": ["-I", "-B", str(LAUNCHER), "--client", "claude", "--event", arg],
            "timeout": timeout}


def _claude_handlers(event: str, spec=None) -> list[dict]:
    return [_hook_cmd_claude(event, spec)]  # one handler, no `if`: see CLAUDE_TRIGGERS


def _hook_cmd_codex(event: str, spec=None) -> dict:
    _, arg, timeout = spec or CODEX_EVENTS[event]
    return {"type": "command",
            "command": f'& "{PYTHONW}" -I -B "{LAUNCHER}" --client codex --event {arg}',
            "timeout": timeout}


def _codex_handlers(event: str, spec=None) -> list[dict]:
    return [_hook_cmd_codex(event, spec)]


# --- JSON hook files -------------------------------------------------------------------------

def _specs(events: dict) -> dict[str, list[tuple]]:
    """event -> list of (matcher, arg, timeout): one entry per group of ours in that event."""
    return {e: (v if isinstance(v, list) else [v]) for e, v in events.items()}


def _with_allow(doc: dict, path: Path, allow: tuple[str, ...]) -> tuple[dict, list[str]]:
    """doc with the missing rules of `allow` appended to permissions.allow, and the rules added."""
    perms = doc.get("permissions", {})
    if not isinstance(perms, dict) or not isinstance(perms.get("allow", []), list):
        raise RuntimeError(f"{path}: permissions or permissions.allow has an unexpected shape")  # noqa: TRY004
    have = perms.get("allow", [])
    added = [rule for rule in allow if rule not in have]
    if not added:
        return doc, []
    new = dict(doc)
    new["permissions"] = {**perms, "allow": [*have, *added]}
    return new, added


def _without_allow(doc: dict, allow: tuple[str, ...]) -> dict:
    """doc without the rules of `allow`; an allow list or permissions object left empty is dropped."""
    perms = doc.get("permissions")
    if not isinstance(perms, dict) or not isinstance(perms.get("allow"), list):
        return doc
    kept = [rule for rule in perms["allow"] if rule not in allow]
    if len(kept) == len(perms["allow"]):
        return doc
    perms = {**perms, "allow": kept}
    if not kept:
        del perms["allow"]
    new = dict(doc)
    if perms:
        new["permissions"] = perms
    else:
        del new["permissions"]
    return new


def _install_json(path: Path, events: dict, make_hook, stamp: str, dry: bool, allow: tuple[str, ...] = ()) -> dict:
    before = path.read_bytes() if path.exists() else None
    doc = json.loads(before.decode("utf-8")) if before else {}
    if not isinstance(doc, dict):
        raise RuntimeError(f"{path}: top level is not an object")  # noqa: TRY004 - the CLI reports RuntimeError as a short error
    hooks = doc.get("hooks") or {}
    clean = _strip_ours(hooks)
    specs = _specs(events)
    # Our groups are told apart by matcher. Replace each where it already sits (positions of groups after it
    # stay the same: Codex keys trust approvals by position); append only when absent. Drop extra copies.
    new_hooks = copy.deepcopy(hooks)
    for event in list(new_hooks):
        if not isinstance(new_hooks[event], list):
            continue
        kept, seen = [], set()
        for g in new_hooks[event]:
            if _ours_only(g):
                m = g.get("matcher", "")
                if m in seen:
                    continue
                seen.add(m)
            kept.append(g)
        new_hooks[event] = kept
    for event, lst_specs in specs.items():
        lst = new_hooks.setdefault(event, [])
        wanted = {s[0] for s in lst_specs}
        for spec in lst_specs:
            group = {"matcher": spec[0], "hooks": make_hook(event, spec)}
            idx = next((i for i, g in enumerate(lst) if _ours_only(g) and g.get("matcher", "") == spec[0]), None)
            if idx is None:  # a group of ours whose matcher changed keeps its place
                idx = next((i for i, g in enumerate(lst) if _ours_only(g) and g.get("matcher", "") not in wanted), None)
            if idx is None:
                lst.append(group)
            else:
                lst[idx] = group
        new_hooks[event] = [g for g in lst if not _ours_only(g) or g.get("matcher", "") in wanted]
    for event in list(new_hooks):  # our group for an event we no longer hook
        if event not in specs and isinstance(new_hooks[event], list):
            new_hooks[event] = [g for g in new_hooks[event] if not _ours_only(g)]
            if not new_hooks[event] and event not in clean:
                del new_hooks[event]
    new_doc = dict(doc)
    new_doc["hooks"] = new_hooks
    new_doc, allow_added = _with_allow(new_doc, path, allow) if allow else (new_doc, [])
    # verify: nothing else changed
    check = dict(new_doc)
    if allow_added:  # undo exactly the appended rules, then everything must equal the original
        perms = {**check["permissions"], "allow": check["permissions"]["allow"][:-len(allow_added)]}
        if "allow" not in doc.get("permissions", {}):
            del perms["allow"]
        check["permissions"] = perms
        if "permissions" not in doc and not perms:
            del check["permissions"]
    check["hooks"] = {k: v for k, v in _strip_ours(new_hooks).items() if v or k in hooks}
    orig = dict(doc)
    orig["hooks"] = {k: v for k, v in clean.items() if v or k in hooks}
    if check != orig:
        raise RuntimeError(f"{path}: refusing to write, foreign settings would change")
    changed = new_doc != doc
    if changed and not dry:
        _backup(path, stamp)
        _atomic_write(path, before, _dump_json(new_doc, _is_crlf(before)))
        reread = json.loads(path.read_text(encoding="utf-8"))
        if reread != new_doc:
            raise RuntimeError(f"{path}: verification after write failed")
    res = {"file": str(path), "changed": changed, "ours": _count_ours(new_hooks)}
    if allow:
        res["allow_added"] = allow_added
    return res


def _uninstall_json(path: Path, stamp: str, dry: bool, allow: tuple[str, ...] = ()) -> dict:
    if not path.exists():
        return {"file": str(path), "changed": False, "note": "missing"}
    before = path.read_bytes()
    doc = json.loads(before.decode("utf-8"))
    hooks = doc.get("hooks") or {}
    clean = _strip_ours(hooks)
    clean = {k: v for k, v in clean.items() if v or not _count_ours({k: hooks.get(k, [])})}
    # Foreign groups that sit after ours move up by one position; Codex will ask to approve them again.
    shifted = []
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        ours_before = 0
        for i, g in enumerate(groups):
            if _ours_only(g):
                ours_before += 1
            elif ours_before:
                shifted.append(f"{event}: group {i} -> {i - ours_before}")
    new_doc = dict(doc)
    new_doc["hooks"] = clean
    if allow:
        new_doc = _without_allow(new_doc, allow)
    changed = new_doc != doc
    if changed and not dry:
        _backup(path, stamp)
        _atomic_write(path, before, _dump_json(new_doc, _is_crlf(before)))
    res = {"file": str(path), "changed": changed,
           "ours_left": _count_ours(json.loads(path.read_text(encoding="utf-8")).get("hooks", {})) if not dry else None}
    if shifted:
        res["positions_shifted"] = shifted
        res["note"] = "these hooks moved up one position; Codex will ask to approve them again (/hooks)"
    return res


# --- rules block -----------------------------------------------------------------------------

_BLOCK_RE = re.compile(re.escape(BEGIN.split(" (")[0]) + r".*?" + re.escape(END) + r"(?:\r?\n)?", re.DOTALL)


def _rules_text() -> str:
    """The managed block; `{AIEFF_HOME}` in the source becomes this installation's folder (real path, real case)."""
    home = Path(os.path.realpath(HOME)).as_posix()
    return f"{BEGIN}\n{RULES_SRC.read_text(encoding='utf-8').strip().replace('{AIEFF_HOME}', home)}\n{END}\n"


def _install_rules(path: Path, stamp: str, dry: bool) -> dict:
    before = path.read_bytes() if path.exists() else b""
    text = before.decode("utf-8")
    nl = "\r\n" if "\r\n" in text else "\n"
    block = _rules_text().replace("\n", nl)
    if _BLOCK_RE.search(text):
        new = _BLOCK_RE.sub(lambda _m: block, text, count=1)
    else:
        new = text.rstrip("\r\n") + (nl * 2 if text.strip() else "") + block
    changed = new != text
    if changed and not dry:
        _backup(path, stamp)
        _atomic_write(path, before if path.exists() else None, new.encode("utf-8"))
    return {"file": str(path), "changed": changed}


def _uninstall_rules(path: Path, stamp: str, dry: bool) -> dict:
    if not path.exists():
        return {"file": str(path), "changed": False}
    before = path.read_bytes()
    text = before.decode("utf-8")
    nl = "\r\n" if "\r\n" in text else "\n"
    m = _BLOCK_RE.search(text)
    if m:
        head, tail = text[: m.start()], text[m.end():]
        if not tail.strip():
            new = head.rstrip("\r\n") + nl if head.strip() else ""
        else:
            new = head + tail
    else:
        new = text
    changed = new != text
    if changed and not dry:
        _backup(path, stamp)
        _atomic_write(path, before, new.encode("utf-8"))
    return {"file": str(path), "changed": changed}


# --- deployed runtime ---------------------------------------------------------------------

_LAUNCHER = '''"""Stable AIEFFICIENCY launcher (managed by `aieff deploy`)."""
import os
import sys

RT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, RT)
try:
    from aieff_runtime import launch
except Exception as exc:
    if not HOOK:
        print(f"error: {exc}", file=sys.stderr)
    sys.exit(0 if HOOK else 2)
sys.exit(launch(RT, hook=HOOK))
'''

LAUNCHER_CODE = _LAUNCHER.replace("HOOK", "True")
CLI_LAUNCHER_CODE = _LAUNCHER.replace("HOOK", "False")


def _replace_file(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    with os.fdopen(fd, "wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # A concurrent Windows reader can briefly deny rename.
            if attempt == 9:
                raise
            time.sleep(0.02)


def _write_launcher(path: Path, code: str) -> None:
    if not path.exists() or path.read_text(encoding="utf-8") != code:
        _replace_file(path, code.encode())


def bash_launcher(python: str) -> str:
    """POSIX-shell launcher for Git Bash: the Windows interpreter path in MSYS form, the CLI next to the script."""
    exe = python.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", exe):
        exe = "/" + exe[0].lower() + exe[2:]
    quoted = exe.replace("'", "'\\''")
    return f"#!/bin/sh\nexec '{quoted}' -I -B -X utf8 \"$(dirname \"$0\")/aieff.py\" \"$@\"\n"


def _install_launchers() -> None:
    _write_launcher(RUNTIME / "aieff_runtime.py", Path(runtime_launch.__file__).read_text(encoding="utf-8"))
    _write_launcher(LAUNCHER, LAUNCHER_CODE)
    _write_launcher(CLI_LAUNCHER, CLI_LAUNCHER_CODE)
    if os.name == "nt":
        exe = sys.executable.replace("%", "%%")
        _write_launcher(CLI_LAUNCHER.with_suffix(".cmd"),
                        '@echo off\n'
                        'setlocal EnableExtensions EnableDelayedExpansion\n'
                        'set "_AIEFF_BATCH_CMDLINE=!CMDCMDLINE!"\n'
                        'setlocal DisableDelayedExpansion\n'
                        f'"{exe}" -I -B -X utf8 "%~dp0aieff.py" %*\n'
                        'exit /b %errorlevel%\n')
        # aieff.exe forwards the raw command line, so cmd.exe never re-parses | & ^ < > %VAR% " or line breaks (the .cmd
        # corrupts them and cannot refuse most of them); PATHEXT puts .exe before .cmd for a bare `aieff`.
        trampoline = REPO / "bin" / "launcher" / "aieff_launcher.exe"
        if trampoline.is_file():
            data = trampoline.read_bytes()
            target = CLI_LAUNCHER.with_suffix(".exe")
            if not target.exists() or target.read_bytes() != data:
                _replace_file(target, data)
            _write_launcher(CLI_LAUNCHER.with_suffix(".launch"), f'"{sys.executable}" -I -B -X utf8 "{CLI_LAUNCHER}"\n')
        # Git Bash (Claude's Bash tool) does not run .cmd files by name: `aieff` there needs an extensionless script.
        _write_launcher(CLI_LAUNCHER.with_suffix(""), bash_launcher(sys.executable))


@contextmanager
def _maintenance_lock():
    """Serialize publishers; the OS releases this lock when a maintenance process dies."""
    RUNTIME.mkdir(parents=True, exist_ok=True)
    file = (RUNTIME / "maintenance.lock").open("a+b")
    try:
        file.seek(0)
        deadline = time.monotonic() + 10
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise RuntimeError("another runtime maintenance command is still in progress") from exc
                time.sleep(0.05)
        yield
    finally:
        file.close()


def _src_dir() -> Path:
    """The repository source: next to this code when run from the repo, under HOME when run from a release copy."""
    own = REPO / "src" / "aiefficiency"
    return own if own.is_dir() else HOME / "src" / "aiefficiency"


def _release_files() -> list[Path]:
    return sorted(_src_dir().glob("*.py"))


def _digest(files: list[Path], base: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    for f in files:
        h.update(f.relative_to(base).as_posix().encode() + b"\0" + f.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()[:16]


def _runtime_pointer() -> dict:
    return runtime_launch.read_pointer(str(RUNTIME), str(state_dir().resolve()))


def runtime_info() -> dict:
    pointer = _runtime_pointer()
    active, previous = pointer["active"] or {}, pointer["previous"] or {}
    cur = active.get("release", "")
    info = {"launcher": str(LAUNCHER), "launcher_ok": LAUNCHER.exists() and LAUNCHER.read_text(encoding="utf-8") == LAUNCHER_CODE,
            "cli_launcher": str(CLI_LAUNCHER),
            "cli_launcher_ok": CLI_LAUNCHER.exists() and CLI_LAUNCHER.read_text(encoding="utf-8") == CLI_LAUNCHER_CODE,
            "current": cur, "previous": previous.get("release", ""),
            "active_state": active.get("state"), "previous_state": previous.get("state"),
            "active_schema": active.get("schema"), "previous_schema": previous.get("schema")}
    if cur:
        rel = RUNTIME / "releases" / cur
        files = sorted((rel / "aiefficiency").glob("*.py"))
        src = _release_files()
        info["current_matches_repo"] = (None if not src else  # no repository source to compare with
                                        bool(files) and _digest(files, rel / "aiefficiency") == _digest(src, _src_dir()))
    return info


def _maintenance_pointer() -> dict:
    pointer = _runtime_pointer()
    requested = str(state_dir().resolve())
    active = pointer["active"]
    if active and not any(runtime_launch.same_path(requested, path) for path in (pointer["base_state"], active["state"])):
        raise RuntimeError("maintenance requested a different state directory than this runtime; use a separate AIEFF_HOME")
    return pointer


def _publish(pointer: dict, active: dict, previous: dict | None) -> None:
    base_state = pointer["base_state"]
    # Keep the existing administrative flag outside the data-generation switches, including a rollback to 1.3.2.
    control = pointer.get("control_state") or (pointer["active"] or {}).get("state", base_state)
    pair = {"format": 1, "base_state": base_state, "active": active, "previous": previous, "control_state": control}
    _replace_file(RUNTIME / "current", _dump_json(pair))


def _precompile(paths: list[Path]) -> bool:
    """Write byte code for release code with the hook interpreter.

    Hooks run with -B, which only forbids writing byte code: without a __pycache__ every hook process compiled the
    modules it imports (20-55 ms per call). The .pyc must come from the interpreter the hooks run; a failure only
    costs that time, so it never blocks a deploy.
    """
    python = Path(PYTHONW)
    python = python.with_name("python.exe") if python.name.lower() == "pythonw.exe" else python
    exe = str(python) if python.is_file() else sys.executable
    try:
        import subprocess

        done = subprocess.run([exe, "-I", "-m", "compileall", "-q", *(str(p) for p in paths)],
                              capture_output=True, timeout=120, check=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _copy_release(files: list[Path], digest: str) -> str:
    base_name = f"{__version__}-{time.strftime('%Y%m%d-%H%M%S')}-{digest[:6]}"
    name, n = base_name, 1
    while (RUNTIME / "releases" / name).exists():
        n += 1
        name = f"{base_name}-{n}"
    dest = RUNTIME / "releases" / name / "aiefficiency"
    dest.mkdir(parents=True, exist_ok=False)
    for f in files:
        shutil.copy2(f, dest / f.name)
    if _digest(sorted(dest.glob("*.py")), dest) != digest:
        raise RuntimeError("repository sources changed during release preparation; retry deploy")
    return name


def _convert_tests(state: Path) -> dict | str:
    """Move the active database to the per-test indexes (store.convert_tests): here and in `aieff gc`, never
    in a hook. A busy database leaves it as it is; hooks keep working on the old indexes until a later run."""
    from . import runtime_state, store

    path = state / runtime_state.DATABASE
    if not path.is_file():
        return "no database"
    try:
        con = store.connect(path)
        try:
            return store.convert_tests(con)
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - the release is published either way; aieff gc can convert later
        return f"not converted ({type(exc).__name__}: {exc}); run aieff gc"


def deploy() -> dict:
    """Prepare code and, on schema transition, isolated state before publishing both."""
    from . import runtime_state, store

    with _maintenance_lock():
        pointer = _maintenance_pointer()
        base = pointer["base_state"]
        old = pointer["active"]
        source = Path(old["state"] if old else base)
        version = runtime_launch.sqlite_version(str(source / runtime_state.DATABASE))
        if version > store.SCHEMA_VERSION or (old and old["schema"] > store.SCHEMA_VERSION):
            raise RuntimeError("deploy blocked: the active database or release schema is newer than this repository")
        if pointer.get("format") and runtime_info().get("current_matches_repo"):
            _install_launchers()
            _precompile([RUNTIME / "releases" / old["release"], RUNTIME / "aieff_runtime.py"])
            return {"deployed": False, "current": old["release"], "active_state": str(source), "note": "already current",
                    "tests_indexes": _convert_tests(source)}
        files = _release_files()
        name = _copy_release(files, _digest(files, _src_dir()))
        if (old and old["schema"] < store.SCHEMA_VERSION) or 0 < version < store.SCHEMA_VERSION:
            generation = Path(base) / "generations" / name
            active = runtime_state.upgrade(source, generation)
        else:
            generation, active = None, source
        _install_launchers()
        precompiled = _precompile([RUNTIME / "releases" / name, RUNTIME / "aieff_runtime.py"])
        _publish(pointer, {"release": name, "state": str(active), "schema": store.SCHEMA_VERSION}, old)
        return {"deployed": True, "current": name, "previous": old["release"] if old else "", "active_state": str(active),
                "backup": str(generation / "backup") if generation else None, "precompiled": precompiled,
                "tests_indexes": _convert_tests(Path(active))}


def rollback(recovered_state: Path | None = None) -> dict:
    with _maintenance_lock():
        pointer = _maintenance_pointer()
        active, previous = pointer["active"], pointer["previous"]
        if not active or not previous:
            raise RuntimeError("no previous release to roll back to")
        schema = runtime_launch.release_schema(str(RUNTIME), previous["release"])
        target = str(recovered_state.resolve()) if recovered_state else previous["state"]
        runtime_launch.check_schema(target, schema, "rollback")
        if active["schema"] != schema and runtime_launch.same_path(active["state"], target):
            raise RuntimeError("rollback blocked: incompatible releases need different state directories")
        if recovered_state:
            from .runtime_state import validate_recovered

            validate_recovered(Path(target), schema)
        _install_launchers()
        _publish(pointer, {"release": previous["release"], "state": target, "schema": schema}, active)
        return {"current": previous["release"], "previous": active["release"], "active_state": target}


def restore_state(backup: Path, destination: Path) -> dict:
    from .runtime_state import restore

    schema = restore(backup, destination)
    return {"state": str(destination.resolve()), "schema": schema}


# --- public ----------------------------------------------------------------------------------

def install(clients: list[str], rules: bool = True, dry: bool = False, codex_wait: bool | None = None,
            rules_only: bool = False) -> list[dict]:
    """codex_wait: True adds the Codex wait_agent groups, False removes them, None keeps what is installed.
    rules_only: update only existing managed rules blocks (never touches settings.json, hooks.json, or runtime)."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    t = targets()
    res = []
    if rules_only:
        for client, key in (("claude", "claude_rules"), ("codex", "codex_rules")):
            if client not in clients:
                continue
            p = t[key]
            if not p.is_file():
                continue
            txt = p.read_bytes().decode("utf-8", errors="replace")
            if _BLOCK_RE.search(txt):
                res.append(_install_rules(p, stamp, dry))
        return res
    if codex_wait is None:
        codex_wait = codex_wait_installed()
    if not dry:
        rt = deploy()
        res.append({"file": str(RUNTIME), "changed": rt["deployed"], "runtime": rt})
    if "claude" in clients:
        res.append(_install_json(t["claude_settings"], CLAUDE_EVENTS, _claude_handlers, stamp, dry, CLAUDE_READ_ALLOW))
        if rules:
            res.append(_install_rules(t["claude_rules"], stamp, dry))
    if "codex" in clients:
        if not codex_home().exists():
            res.append({"file": str(t["codex_hooks"]), "changed": False, "note": "Codex not installed"})
        else:
            res.append(_install_json(t["codex_hooks"], codex_events(codex_wait), _codex_handlers, stamp, dry))
            if rules:
                res.append(_install_rules(t["codex_rules"], stamp, dry))
    return res


def uninstall(clients: list[str], rules: bool = True, dry: bool = False) -> list[dict]:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-uninstall"
    t = targets()
    res = []
    if "claude" in clients:
        res.append(_uninstall_json(t["claude_settings"], stamp, dry, CLAUDE_READ_ALLOW))
        if rules:
            res.append(_uninstall_rules(t["claude_rules"], stamp, dry))
    if "codex" in clients:
        res.append(_uninstall_json(t["codex_hooks"], stamp, dry))
        if rules:
            res.append(_uninstall_rules(t["codex_rules"], stamp, dry))
    return res


def codex_trust() -> list[dict]:
    """Which of our Codex hook groups have a trust entry in config.toml (presence only)."""
    t = targets()
    if not t["codex_hooks"].exists():
        return []
    doc = json.loads(t["codex_hooks"].read_text(encoding="utf-8"))
    cfg = t["codex_config"].read_text(encoding="utf-8") if t["codex_config"].exists() else ""
    out = []
    for event, groups in (doc.get("hooks") or {}).items():
        for gi, g in enumerate(groups):
            for hi, h in enumerate(g.get("hooks", [])):
                if _is_ours(h):
                    key = f"{t['codex_hooks']}:{CODEX_SNAKE.get(event, event)}:{gi}:{hi}"
                    out.append({"event": event, "key": key, "trust_entry": key in cfg})
    return out


def status() -> dict:
    t = targets()
    try:
        runtime = runtime_info()
    except (RuntimeError, OSError, ValueError) as exc:  # a broken publication is what status must show
        runtime = {"error": str(exc)}
    info: dict = {"home": str(HOME), "pythonw": PYTHONW, "pythonw_exists": Path(PYTHONW).exists(), "runtime": runtime}
    for name in ("claude_settings", "codex_hooks"):
        p = t[name]
        try:
            doc = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            info[name] = {"file": str(p), "ours": _count_ours(doc.get("hooks", {}))}
        except (OSError, ValueError) as exc:
            info[name] = {"file": str(p), "error": str(exc)}
    for name in ("claude_rules", "codex_rules"):
        p = t[name]
        txt = p.read_bytes().decode("utf-8").replace("\r\n", "\n") if p.exists() else ""
        info[name] = {"file": str(p), "block": bool(_BLOCK_RE.search(txt)),
                      "current": _rules_text() in txt if RULES_SRC.exists() else None}
    info["codex_trust"] = codex_trust()
    try:
        from . import backup

        info["database_backup"] = backup.latest()  # None: no backup yet (1.7.3)
    except OSError as exc:
        info["database_backup"] = {"error": str(exc)}
    launch_log = HOME / "state" / runtime_launch.LAUNCH_ERRORS
    try:
        info["launcher_errors"] = launch_log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
    except OSError:
        info["launcher_errors"] = []
    return info

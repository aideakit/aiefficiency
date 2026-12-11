"""Two-stage screen of the shell hooks (1.8.9 "quiet path"): which shell events must take the full hook path.

full_path_reason(ev) is None for an ordinary command: the hook exits at once, with no database, no Git and no
detectors/lessons/store/config/checkrun/sqlite3/pathlib imports. Otherwise it is a short reason tag.

The screen is a superset of the significant events: an ordinary command sent to the full path costs only time, a
significant one let through would be lost.
- Stage 1 (fast text barrier, ~54 % of ordinary commands cut with zero extra imports and zero regex compilation):
  checks WORDS / PAIRS (derived from classify.py tables + hook text triggers) as plain casefolded substrings.
- Stage 2 (lazy exact refinement on Stage-1 word hits only): lazily imports classify (text-only, +~1 ms),
  stdin_python (Claude+Windows pre only) or sleep_hint (pre only) to drop ordinary commands that merely mention a word
  (e.g. `aieff result`, `python -c ...`, `git diff tests/test_x.py`, `sleep 1`). Still zero DB, zero Git, zero
  detectors/lessons/store imports; raises ordinary-command cut rate to ~85-92 % with zero misses on the 14-day corpus.

Rules:
1. Stage 1 words/pairs + Stage 2 exact check/trigger refinement.
2. Text that cannot be read as text: -EncodedCommand and its short forms, base64 decoding, long base64 blobs, NUL.
3. `verify` in an .aiefficiency.toml on the root search path (raw text, no TOML parse) of the folder the command runs
   in and of each folder it moves to (cd, pushd, Set-Location, git -C, --cwd); unreadable target -> full path.
4. Pre only: a trigger word of a confirmed lesson with a command trigger (lesson-words.json via lessons.write_screen_words),
   or lesson files that differ from what that file was written from, or a missing words file while lesson files exist.
5. Anything else unknown: unreadable file, letters that casefold and re.IGNORECASE read differently, any screen error.
Posts add two rules: a live Codex wait-chain marker (detectors.on_post_wait writes it), and a pending speed job or a
notice for the session's main agent in <state>/speed (hook._speed_hook delivers them).
"""

from __future__ import annotations

import os
import time

from . import _fastjson

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Rule 1 (Stage 1). Any one of these words. Classifier (classify.VERIFY_PATTERNS, the Python branch of
# _invocation_is_verification, aieff_args) and the hook's text triggers: aieff (plan_aieff_run), python (stdin_python),
# worklog (worklog clock), sleep/timeout/ping (sleep hint), run_checks (project checks). Shorter words cover longer
# runner names: npm covers pnpm, mvn mvnw, gradle gradlew, tsc tsc.cmd.
WORDS = (
    "aieff", "python", "worklog", "sleep", "timeout", "ping", "run_checks",
    "pytest", "py.test", "unittest", "_test.py",
    "npm", "npx", "yarn", "bun", "tsc", "jest", "vitest", "mocha", "playwright",
    "cargo", "dotnet", "mvn", "gradle", "ruff", "mypy", "pyright", "eslint", "ctest", "phpunit", "rspec", "tox", "nox",
    "cmake", "msbuild",
)
# A runner whose check needs a second word: every group must be present (any word of the group).
PAIRS = (
    (("go",), ("test", "build", "vet")),
    (("make",), ("test", "check", "build", "lint")),
    (("node",), ("--test",)),
    (("test_",), (".py",)),  # python|py test_x.py (classify._PYTHON_CHECK_FILE)
)
# re.IGNORECASE matches these to "i" while str.casefold does not: such text takes the full path (rule 5).
_CASE_SPECIAL = ("\u0130", "\u0131")

_ENCODED_NAME = "encodedcommand"
_BASE64_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=_-")
_BASE64_BLOB = 80

PROJECT_CONFIG = ".aiefficiency.toml"  # = config.PROJECT_CONFIG
_CONFIG_LIMIT = 1_000_000
_UNREADABLE_TARGET = set("$%~`(){}*?[]<>\"'")
_HEX_CHARS = frozenset("0123456789abcdef")
_MAX_MOVES = 8
_MOVE_HINTS = ("cd", "chdir", "pushd", "location", "sl", "popd", "-c", "--cwd", "--directory")
_MOVE_RES = None
_AIEFF_RUN_RE = None

LESSON_WORDS = "lesson-words.json"
WAIT_CHAIN_DIR = "wait-chain"
WAIT_CHAIN_SPAN_S = 900  # = detectors.WAIT_CHAIN_SPAN_S: an older marker names no open chain

SAMPLE_EVERY = 50
SAMPLE_PREFIX = "sampled/"   # action of a sampled early-exit row: sampled/<weight>/<what exited>
SAMPLED_SQL = "COALESCE(action,'') LIKE 'sampled/%'"
NOT_SAMPLED_SQL = "COALESCE(action,'') NOT LIKE 'sampled/%'"


def state_dir() -> str:
    """Same rule as paths.state_dir_str() and hook.state_dir_str(), read at call time."""
    return os.environ.get("AIEFF_STATE_DIR") or os.path.join(os.environ.get("AIEFF_HOME") or _REPO, "state")


def default_global_lessons() -> str:
    """lessons.GLOBAL_FILE of a process that did not change it: <home>/knowledge/lessons.jsonl."""
    return os.path.join(os.environ.get("AIEFF_HOME") or _REPO, "knowledge", "lessons.jsonl")


def full_path_reason(ev) -> str | None:
    """None: an ordinary shell command, the hook may exit at once. Else a short reason for the full path. Never
    raises: an error of the screen itself sends the event to the full path. AIEFF_SCREEN=0 switches the screen off
    (a mechanism on every command has a switch): every shell event takes the full path."""
    if os.environ.get("AIEFF_SCREEN") == "0":
        return "screen-off"
    try:
        return _reason(ev)
    except Exception as exc:  # noqa: BLE001 - rule 5: what the screen cannot decide takes the full path
        return f"unknown:{type(exc).__name__}"


def _aieff_run_hit(text: str, folded: str, argv) -> bool:
    """True when the command may be an `aieff run` call (any launcher spelling), False for `aieff result|wait|slot|...`."""
    if argv is not None:
        return "run" in folded
    global _AIEFF_RUN_RE
    if _AIEFF_RUN_RE is None:
        import re

        _AIEFF_RUN_RE = re.compile(r"aieff(?:\.py|\.cmd|\.exe)?[\"']?\s+run\b", re.IGNORECASE)
    return _AIEFF_RUN_RE.search(text) is not None


# Runner-only words (excluding general hook triggers aieff/python/worklog/sleep/timeout/ping/run_checks) for shell
# wrappers such as `bash -lc "python -m pytest -q"`.
_RUNNER_WORDS = WORDS[7:]
_SHELL_WRAPPERS = ("cmd /c", "cmd.exe /c", "pwsh", "powershell", "bash -", "sh -")


def _has_runner_word(folded: str) -> str | None:
    for word in _RUNNER_WORDS:
        if word in folded:
            return word
    for groups in PAIRS:
        if all(any(word in folded for word in group) for group in groups):
            return "+".join(groups[0])
    return None


def _has_shell_wrapper(folded: str) -> bool:
    return any(w in folded for w in _SHELL_WRAPPERS)


def _narrow_word(ev, command: str, text: str, folded: str, word: str) -> str | None:
    """Stage 2 refinement after a Stage-1 word/pair hit: check exact triggers and classify (without detectors, lessons,
    store, config, Git or SQLite). Checks every trigger independently so compound commands like
    `aieff result 1 && pytest -q` are never dropped because `aieff` matched first."""
    if "run_checks" in folded:
        return "word:run_checks"
    if "aieff" in folded and _aieff_run_hit(text, folded, ev.argv):
        return "aieff-run"
    if ev.kind == "pre":
        if "worklog.md" in folded:
            return "worklog"
        if "sleep" in folded or "timeout" in folded or "ping" in folded:
            from . import sleep_hint

            if sleep_hint.sleep_seconds(command) >= sleep_hint.MIN_SLEEP_S:
                return "sleep-hint"
        if "python" in folded and ev.client == "claude" and os.name == "nt":
            from . import stdin_python

            if stdin_python.hang(command, ev.tool_name):
                return "stdin-python"
    from . import classify

    cmd = command or text
    parts = classify._check_parts(cmd, [], [], ev.argv)
    if parts and parts[0]:
        return f"verify:{word}" if not parts[1] else f"check-part:{word}"
    if _has_shell_wrapper(folded) and (runner := _has_runner_word(folded)):
        return f"wrapper:{runner}"
    return None


def _reason(ev) -> str | None:
    command = ev.command if isinstance(ev.command, str) else ""
    text = command + "\n" + "\n".join(ev.argv) if ev.argv else command
    if any(ch in text for ch in _CASE_SPECIAL):
        return "unknown:case"
    folded = text.casefold()
    if (word := text_word(folded)) and (narrow := _narrow_word(ev, command, text, folded, word)):
        return narrow
    if encoded(text, folded):
        return "encoded"
    state = state_dir()
    if ev.kind == "pre" and (reason := _lesson_reason(folded, state)):
        return reason
    if ev.cwd and (reason := _config_reason(ev.cwd, text)):
        return reason
    if ev.kind in ("post", "postfail"):
        if reason := _wait_chain_reason(ev, state):
            return reason
        if reason := _speed_reason(ev, state):
            return reason
    return None


def text_word(folded: str) -> str | None:
    """The rule 1 word (or pair) found in casefolded text, else None."""
    for word in WORDS:
        if word in folded:
            return word
    for groups in PAIRS:
        if all(any(word in folded for word in group) for group in groups):
            return "+".join(groups[0])
    return None


def encoded(text: str, folded: str) -> bool:
    """Rule 2: text whose command cannot be read as text."""
    if "\x00" in text or "frombase64string" in folded or "base64" in folded or "certutil" in folded:
        return True
    shell = "powershell" in folded or "pwsh" in folded
    for raw_token in text.split():
        raw = raw_token.strip("\"'")
        low = raw.casefold()
        if low[:1] in ("-", "/") and len(low) > 1:
            flag = low[1:].split(":", 1)[0]
            if _ENCODED_NAME.startswith(flag) and (len(flag) >= 2 and flag != "ec" or shell):
                return True
            if flag == "ec" and shell:
                return True
        if (len(raw) >= _BASE64_BLOB and raw.isascii() and _BASE64_CHARS.issuperset(raw)
                and not raw.isalpha() and not raw.isdigit()
                and any(c.isupper() for c in raw) and any(c.islower() for c in raw)):
            return True
    return False


# --- rule 3: [verify] of the project config -------------------------------------------------------------------------

def _config_reason(cwd: str, text: str) -> str | None:
    folders = [cwd]
    if moves := _move_targets(text):
        if moves == "unknown":
            return "unknown:move"
        bases = [cwd]
        for target in moves:
            if os.path.isabs(target):
                resolved = [target]
            else:
                resolved = [os.path.join(base, target) for base in bases]
            folders.extend(resolved)
            bases.extend(resolved)
            if len(bases) > 64:
                return "unknown:move"
    seen = set()
    for folder in folders:
        key = os.path.normcase(os.path.abspath(folder))
        if key in seen:
            continue
        seen.add(key)
        if reason := verify_config(folder):
            return reason
    return None


def _has_unicode_escape(body: str) -> bool:
    """True when `body` (casefolded) contains a TOML \\uXXXX unicode escape (not Windows paths like C:\\Users)."""
    start = 0
    while (idx := body.find("\\u", start)) != -1:
        frag = body[idx + 2:idx + 6]
        if len(frag) == 4 and _HEX_CHARS.issuperset(frag):
            return True
        start = idx + 2
    return False


def verify_config(folder: str) -> str | None:
    """`verify` in an .aiefficiency.toml from `folder` up to the Git root (the folder holding .git) or the drive root:
    the folders roots.find_root, roots.nested_policy_roots and config.load read. Raw text: a `\\uXXXX` escape could
    spell the key, so it counts too. An unreadable file is unknown."""
    folder = os.path.abspath(folder)
    while True:
        try:
            with open(os.path.join(folder, PROJECT_CONFIG), "rb") as f:
                data = f.read(_CONFIG_LIMIT + 1)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return "unknown:config"
        else:
            body = data.decode("utf-8", "replace").casefold()
            if "verify" in body or _has_unicode_escape(body) or len(data) > _CONFIG_LIMIT:
                return "verify-config"
        if os.path.exists(os.path.join(folder, ".git")):
            return None
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def _native(path: str) -> str:
    """classify.to_native_path: a Git Bash path /e/foo is E:/foo on Windows."""
    if os.name == "nt" and len(path) >= 2 and path[0] == "/" and path[1].isalpha() and (len(path) == 2 or path[2] == "/"):
        return f"{path[1].upper()}:{path[2:] or '/'}"
    return path


def _readable(target: str) -> str | None:
    target = target.strip()
    if len(target) >= 2 and target[0] == target[-1] and target[0] in "\"'":
        target = target[1:-1]
    if (not target or target in ("-", "\\") or _UNREADABLE_TARGET.intersection(target) or "\\\\?" in target
            or (os.name == "nt" and len(target) >= 2 and target[1] == ":" and not os.path.isabs(target))):
        return None
    return _native(target)


def _move_patterns():
    global _MOVE_RES
    if _MOVE_RES is None:
        import re

        _MOVE_RES = (
            re.compile(r"(?:^|(?<=[\s;&|({]))(?P<verb>cd|chdir|pushd|push-location|set-location|sl|popd|pop-location)"
                       r"(?=$|[\s;&|)}])(?P<rest>(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\r\n;&|)}])*)",
                       re.IGNORECASE | re.MULTILINE),
            re.compile(r"(?:/d|-(?:literalpath|path|lp|pspath))(?::|\s+|$)", re.IGNORECASE),
            re.compile(r"(?<![\w-])(?:-C|--cwd|--directory)(?:[ \t]*=[ \t]*|[ \t]+)(?P<target>\"[^\"\r\n]*\"|'[^'\r\n]*'|"
                       r"[^\s;&|()]+)"),
            re.compile(r"\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s;&|()]+"),
        )
    return _MOVE_RES


_MOVE_VERBS = ("cd", "chdir", "pushd", "push-location", "set-location", "sl", "popd", "pop-location")
_MOVE_OPTIONS = ("-C", "--cwd", "--directory")


def _may_move(text: str, lowered: str) -> bool:
    """False only when neither expression of _move_patterns can match (1.9.9, hook cost: `-c` inside `Get-Content`
    or `sl` inside `also` made the screen import re, about 12 ms). A move verb must stand between the characters the
    first expression asks for; a folder option, in the case the third one asks for, stands after a character that is
    neither of a word nor `-` and before a blank or `=`. Text whose casefolded form has another length is left to the
    expressions."""
    if len(lowered) != len(text):
        return True
    size = len(text)
    for option in _MOVE_OPTIONS:
        at = text.find(option)
        while at != -1:
            end = at + len(option)
            before = text[at - 1] if at else " "
            if not (before.isalnum() or before in "_-") and end < size and text[end] in " \t=":
                return True
            at = text.find(option, at + 1)
    for verb in _MOVE_VERBS:
        at = lowered.find(verb)
        while at != -1:
            end = at + len(verb)
            if ((at == 0 or text[at - 1].isspace() or text[at - 1] in ";&|({")
                    and (end == size or text[end].isspace() or text[end] in ";&|)}")):
                return True
            at = lowered.find(verb, at + 1)
    return False


def _move_targets(text: str) -> list[str] | str:
    """Folders the command moves to, in order; "unknown" when one cannot be read cheaply (`cd` alone, `cd -`, `cd $X`,
    a `popd` without a `pushd` before it, too many moves)."""
    lowered = text.casefold()
    if not any(word in lowered for word in _MOVE_HINTS) or not _may_move(text, lowered):
        return []
    move_re, move_flag_re, dir_opt_re, target_re = _move_patterns()
    targets: list[str] = []
    pushed = False
    for m in move_re.finditer(text):
        verb = m.group("verb").casefold()
        if verb in ("popd", "pop-location"):
            if not pushed:
                return "unknown"
            continue
        pushed = pushed or verb in ("pushd", "push-location")
        rest = m.group("rest")
        while flag := move_flag_re.match(rest.lstrip()):
            rest = rest.lstrip()[flag.end():]
        found = target_re.match(rest.lstrip())
        target = _readable(found.group(0)) if found else None
        if target is None:
            return "unknown"
        targets.append(target)
    for m in dir_opt_re.finditer(text):
        target = _readable(m.group("target"))
        if target is None:
            return "unknown"
        targets.append(target)
    return "unknown" if len(targets) > _MAX_MOVES else targets


# --- rule 4: lessons with command triggers --------------------------------------------------------------------------

def lesson_sources(state: str, global_path: str) -> list[str]:
    """Every lesson file pre_shell_lesson may read: the global file and <state>/projects/*/lessons.jsonl. Existing or
    not; lessons.write_screen_words and the screen build the same strings."""
    out = [global_path]
    try:
        with os.scandir(os.path.join(state, "projects")) as it:
            names = sorted(entry.name for entry in it if entry.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        names = []
    out.extend(os.path.join(state, "projects", name, "lessons.jsonl") for name in names)
    return out


def _stat(path: str):
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [st.st_mtime_ns, st.st_size]


def _lesson_reason(folded: str, state: str) -> str | None:
    try:
        with open(os.path.join(state, LESSON_WORDS), "rb") as f:
            raw = f.read()
    except (FileNotFoundError, NotADirectoryError):
        try:
            sources = lesson_sources(state, default_global_lessons())
            return "lesson-stale" if any(_stat(path) is not None for path in sources) else None
        except OSError:
            return "unknown:lessons"
    except OSError:
        return "unknown:lesson-words"
    try:
        text = raw
        if raw[:1] == b"{" and b"\x00" not in raw:  # what json.loads reads as UTF-8 without a byte order mark
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                pass
        data = _fastjson.loads(text)
        recorded, rules, global_path = data["sources"], data["rules"], data["global"]
        if (not isinstance(recorded, dict) or not isinstance(rules, list) or not isinstance(global_path, str)
                or os.path.normcase(os.path.abspath(global_path)) != os.path.normcase(os.path.abspath(default_global_lessons()))):
            return "lesson-stale"
        current = {}
        for path in lesson_sources(state, global_path):
            if (st := _stat(path)) is not None:
                current[path] = st
        if current != recorded:
            return "lesson-stale"
        for rule in rules:
            if rule and all(any(word in folded for word in group) for group in rule):
                return f"lesson-word:{rule[0][0][:40]}"
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return "lesson-stale"
    return None


# --- posts: Codex wait chain, speed report --------------------------------------------------------------------------

def _fnv(text: str) -> str:
    """64-bit FNV-1a: a short file name without hashlib (its import costs about 7 ms). Collisions only cost time."""
    h = 0xcbf29ce484222325
    for byte in text.encode("utf-8", "surrogatepass"):
        h = ((h ^ byte) * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def wait_chain_marker(client: str, session: str, agent: str, state: str | None = None) -> str:
    """The marker of an agent's open Codex wait chain (the key of detectors._WAIT_HISTORY: client, session, agent)."""
    return os.path.join(state or state_dir(), WAIT_CHAIN_DIR, _fnv(f"{client}\n{session}\n{agent or ''}"))


def mark_wait_chain(client: str, session: str, agent: str, open_: bool) -> None:
    """Open (or renew) the marker after a timed-out wait; remove it when the chain ends."""
    path = wait_chain_marker(client, session, agent)
    try:
        if open_:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb"):
                pass
            os.utime(path)
        else:
            os.remove(path)
    except FileNotFoundError:
        pass


def _wait_chain_reason(ev, state: str) -> str | None:
    """detectors.on_post_shell records wait_activity for exactly these posts, and only inside an open chain."""
    if ev.client != "codex" or not ev.session or not ev.response_present or ev.interrupted:
        return None
    try:
        st = os.stat(wait_chain_marker(ev.client, ev.session, ev.agent, state))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return "unknown:wait-chain"
    return "wait-chain" if time.time() - st.st_mtime <= WAIT_CHAIN_SPAN_S else None


def _json_names(folder: str) -> list[str] | None:
    try:
        with os.scandir(folder) as it:
            return [entry.name for entry in it if entry.name.endswith(".json")]
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        return None


def notice_key(session: str) -> str:
    """speed_agent._key(session) = attribution.digest(session)[:16], without importing hashlib's OpenSSL part."""
    import json

    try:
        from _sha2 import sha256  # built into CPython on Windows; hashlib's import loads OpenSSL (about 7 ms)
    except ImportError:  # pragma: no cover - other builds
        from hashlib import sha256
    return sha256(json.dumps([session], sort_keys=True, ensure_ascii=True).encode()).hexdigest()[:16]


def _speed_reason(ev, state: str) -> str | None:
    """hook._speed_hook: start the jobs `aieff run` runners left (any agent), hand a notice to the session's main agent."""
    base = os.path.join(state, "speed")
    pending = _json_names(os.path.join(base, "pending"))
    if pending is None:
        return "unknown:speed"
    if pending:
        return "speed"
    if not ev.session or ev.agent:
        return None
    notices = _json_names(os.path.join(base, "notices"))
    if notices is None:
        return "unknown:speed"
    if notices:
        prefix = notice_key(ev.session) + "_"
        if any(name.startswith(prefix) for name in notices):
            return "speed"
    return None


# --- sampled measurement of early exits ---------------------------------------------------------------------------

def sample_every() -> int:
    """AIEFF_SAMPLE_EVERY: one early exit in this many writes a measurements row (default 50; 0 = none)."""
    raw = os.environ.get("AIEFF_SAMPLE_EVERY")
    if raw is None:
        return SAMPLE_EVERY
    try:
        value = int(raw)
    except ValueError:
        return SAMPLE_EVERY
    return value if 0 <= value <= 1_000_000 else SAMPLE_EVERY


def sampled(every: int) -> bool:
    """A random draw per call, without a shared counter."""
    return every > 0 and int.from_bytes(os.urandom(4), "little") % every == 0


def sample_action(every: int, what: str) -> str:
    return f"{SAMPLE_PREFIX}{every}/{what}"


def sample_weight(action) -> int | None:
    """The weight of a sampled row (how many calls it stands for), from its action text; None for any other row."""
    if not isinstance(action, str) or not action.startswith(SAMPLE_PREFIX):
        return None
    weight = action[len(SAMPLE_PREFIX):].split("/", 1)[0]
    return int(weight) if weight.isdigit() and int(weight) > 0 else None

"""Which shell commands are verification runs (tests, builds, linters, type checks) and how to key them."""

from __future__ import annotations

import os
import re

from ._lazy import lazy_pattern
from ._record import frozen_record

_P = r"(?<![\w.-])"  # token start
_S = r"(?![\w.-])"   # token end

VERIFY_PATTERNS = [
    _P + r"py\.?test" + _S,
    r"-m\s+(?:pytest|unittest)\b",
    r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|tests|build|lint|typecheck|type-check|check|verify|ci)\b",
    r"\bnpm\s+t\b",
    r"\bnpx\s+(?:tsc|jest|vitest|playwright\s+test|eslint|mocha)\b",
    _P + r"tsc(?:\.cmd)?" + _S,
    _P + r"(?:jest|vitest|mocha)" + _S,
    r"\bplaywright\s+test\b",
    r"\bcargo\s+(?:test|build|check|clippy|nextest)\b",
    r"\bgo\s+(?:test|build|vet)\b",
    r"\bdotnet\s+(?:test|build)\b",
    r"\b(?:mvn|mvnw|gradle|gradlew)\b[^|;&]*\b(?:test|build|verify|check)\b",
    r"\bruff\s+check\b",
    _P + r"(?:mypy|pyright|eslint|ctest|phpunit|rspec|tox|nox)" + _S,
    r"\bmake\s+(?:test|check|build|lint)\b",
    r"\bnode\s+--test\b",
    r"\brun_checks\b",
    r"\bcmake\s+--build\b",
    r"\bmsbuild\b",
]
_VERIFY = [lazy_pattern(p, re.IGNORECASE) for p in VERIFY_PATTERNS]

_EXCLUDE = [
    lazy_pattern(p, re.IGNORECASE)
    for p in [
        r"--watch\b",
        r"--help\b",
        r"--version\b",
        r"\b(?:pip|pip3)\s+install\b",
        r"\buv\s+(?:add|pip|sync|lock|tool)\b",
        r"\b(?:npm|pnpm|yarn|bun)\s+(?:i|install|add|ci|remove|uninstall)\b",
        r"\b(?:cargo|go|dotnet)\s+(?:install|add)\b",
        r"\b(?:publish|deploy|release|upload|push)\b",
    ]
]

# A release build configuration releases nothing: `cargo test --release` and `dotnet build -c Release` are checks in
# another configuration. These option spellings of the build tools are set aside before the exclusions apply; the
# word anywhere else (`cargo publish`, `npm run release`, a `release` target) still marks a side effect.
_BUILD_TOOL = lazy_pattern(r"\b(?:cargo|dotnet|msbuild|cmake|ctest)\b", re.IGNORECASE)
_RELEASE_CONFIG = lazy_pattern(
    r"(?<!\S)(?:--release"
    r"|(?:--profile|--config|--configuration|--build-config|-c)(?:\s+|[=:])[\"']?release(?:-[\w-]+)?[\"']?"
    r"|(?:--?|/)p(?:roperty)?:[\"']?configuration=[\"']?release(?:-[\w-]+)?[\"']?"
    r")(?![\w.-])",
    re.IGNORECASE,
)

# Commands whose first word is one of these only look at text that mentions a runner.
_NON_RUNNER_HEADS = {
    "git", "echo", "printf", "rg", "grep", "cat", "type", "ls", "dir", "find", "fd", "sed", "awk",
    "head", "tail", "less", "more", "wc", "jq", "code", "start", "explorer", "get-content",
    "select-string", "write-output", "write-host", "test-path", "get-childitem", "gci", "es",
    "set-content", "add-content", "out-file", "measure-object", "get-process", "gps", "ps", "tasklist",
    "get-ciminstance", "gcim", "get-wmiobject", "gwmi", "where-object", "select-object", "sort-object",
}

_CD_PREFIX = lazy_pattern(
    r"^\s*\(?\s*(?:cd|chdir|set-location|sl|pushd|push-location)(?:\s+/d)?(?:\s+-(?:literalpath|path|lp))?\s+"
    r"(\"[^\"]+\"|'[^']+'|[^\s;&|()]+)\s*(?:&&|;|\|\|\s*exit\b[^;&|]*(?:;|&&))\s*",
    re.IGNORECASE,
)
# A window's arguments end at the next part of the line (`&&`, `;`, `||`, `&`, newline): `| tail -8 && ruff check src`
# is a window on the tests followed by another check, not a window.
# `(?<!\s)` here and in _ECHO_SUFFIX: a match starts where its whitespace starts, as the leftmost match did anyway;
# trying every position inside a long run of blanks made these searches quadratic.
_WINDOW_PIPE = lazy_pattern(
    r"(?<!\s)(?:\s*2>&1)?(?:\s*\|\s*(?:(?:tail|head)(?:\s+(?:-n\s*|-)?\d+)?"
    r"|(?:select-object|select)\s+-(?:last|first)\s+\d+))\s*$", re.IGNORECASE
)
_QUOTED_TEXT = lazy_pattern(r"\"(?:\\.|[^\"\\])*\"|'[^']*'")


def _mask_quotes(cmd: str) -> tuple[str, list[str]]:
    holders: list[str] = []

    def keep(m):
        holders.append(m.group(0))
        return f"\x00{len(holders) - 1}\x00"

    return _QUOTED_TEXT.sub(keep, cmd), holders


def _unmask(text: str, holders: list[str]) -> str:
    return re.sub(r"\x00(\d+)\x00", lambda m: holders[int(m.group(1))], text)


def normalize(cmd: str) -> str:
    """Whitespace collapsed outside quotes; inside quotes it is part of an argument ("a  b.py" is another file)."""
    masked, holders = _mask_quotes(cmd)
    return _unmask(" ".join(masked.split()).rstrip(";").strip(), holders)


_CONTINUATION = lazy_pattern(r"(?:\\|`)[ \t]*\r?\n")  # bash `\` and PowerShell backtick at the end of a line
_OPEN_END = lazy_pattern(r"(?:&&|\|\||\||\{|\()\s*$")
_OPEN_START = lazy_pattern(r"^(?:&&|\|\||\|)")


def join_lines(cmd: str) -> str:
    """The command on one line: continuations joined, and every other line break outside quotes is a new command
    (` ; `), as in bash and PowerShell. A line ending in `&&`, `|`, `(` or `{` (or the next starting with `|`, `&&`)
    continues the command. Before 1.2.9 a line break became a space, so `pytest | tail -5` + newline + `ruff check .`
    read as one windowed pytest."""
    if "\n" not in cmd:
        return cmd
    masked, holders = _mask_quotes(cmd)
    masked = _CONTINUATION.sub(" ", masked)
    out: list[str] = []
    for line in re.split(r"\r?\n", masked):
        line = line.strip()
        if not line:
            continue
        if out and (_OPEN_END.search(out[-1]) or _OPEN_START.match(line)):
            out[-1] += " " + line
        else:
            out.append(line)
    return _unmask(" ; ".join(out), holders)


def split_cd(cmd: str) -> tuple[str | None, str]:
    """Return (leading `cd` target or None, rest of the command)."""
    m = _CD_PREFIX.match(cmd)
    if not m:
        return None, cmd
    target = m.group(1).strip("\"'")
    return target, cmd[m.end():]


def to_native_path(p: str) -> str:
    """Convert Git Bash paths like /e/foo to E:/foo on Windows."""
    if os.name == "nt":
        m = re.match(r"^/([a-zA-Z])(/.*)?$", p)
        if m:
            return f"{m.group(1).upper()}:{m.group(2) or '/'}"
    return p


def effective_cwd(cwd: str, cmd: str) -> str:
    target, _ = split_cd(join_lines(cmd))  # `cd X` on its own line moves the rest too, as command_key assumes
    if not target:
        return cwd
    target = to_native_path(os.path.expandvars(os.path.expanduser(target)))
    if not os.path.isabs(target):
        target = os.path.join(cwd or ".", target)
    return os.path.normpath(target)


def head_word(cmd: str) -> str:
    _, rest = split_cd(cmd)
    rest = rest.strip().lstrip("&").strip()
    if not rest:
        return ""
    word = rest.split()[0].strip("\"'")
    return os.path.basename(word).lower()


_HEREDOC = lazy_pattern(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n.*?\n\s*\2\b", re.DOTALL)
# No leading \s*: blanks before a separator stay with the part, which _parts strips (a leading \s* made a long run
# of blanks quadratic).
_PARTS = lazy_pattern(r"(?:&&|\|\||;|\n)\s*")
_PIPE = lazy_pattern(r"(?<!\|)\|(?!\|)")


def _parts(cmd: str) -> list[str]:
    """Top-level parts of a compound command (quoted text is not split)."""
    masked, holders = _mask_quotes(cmd)
    out = []
    for part in _PARTS.split(masked):
        part = _unmask(part, holders).strip()
        if part:
            out.append(part)
    return out


# Output written into a file (`> check.log`, `2> err.txt`, `>> out.txt`, `| tee`, `| Tee-Object`, `| Out-File`): the
# command has a side effect a held repeat would skip, so it is not a check.
# `2>&1` and a redirect to the null device write no file.
_WRITES_FILE = lazy_pattern(
    r"(?<![\w&>])(?:\d|\*)?>>?(?!&)\s*(?!(?:\$null|/dev/null|nul)(?![\w.]))[^\s|;&]"
    r"|\|\s*(?:tee|tee-object|out-file|set-content|add-content)\b",
    re.IGNORECASE,
)


_SCRIPT_FILE = lazy_pattern(r"\.(?:sh|bash|zsh|ps1|psm1|cmd|bat|exe|py|pyw|js|mjs|cjs|ts|rb|pl|php)$", re.IGNORECASE)
_SLASH_SWITCH = lazy_pattern(r"/[A-Za-z]+(?::|$)")


def _side_effect_text(head: str, args: list[str]) -> str:
    """The command as the publishing exclusions read it. In a path the words name a step only as the script or
    program it points to (`./deploy.sh`, `scripts/publish.py`); a folder, a data file or a name like
    `release-192-full` is where the check reads or writes (release 1.9.2: a `--basetemp` folder made 28 checks none)."""
    words = [head]
    for arg in args:
        option, sep, value = arg.partition("=") if arg.startswith("-") else ("", "", arg)
        if ("/" in value or "\\" in value) and not _SLASH_SWITCH.match(value):  # /t:Publish is an msbuild switch
            name = re.split(r"[\\/]", value.rstrip("\\/"))[-1]
            value = name if _SCRIPT_FILE.search(name) else ""
        words.append(option + sep + value)
    return " ".join(words)


def _without_release_config(part: str) -> str:
    """`part` without the release configuration options of a build tool. Only the pipe segment that names the tool
    is cleaned: in `cargo test --release | publisher --release` the second flag stays."""
    masked, holders = _mask_quotes(part)
    segments = (_unmask(s, holders) for s in masked.split("|"))
    return "|".join(_RELEASE_CONFIG.sub(" ", s) if _BUILD_TOOL.search(s) else s for s in segments)


_PYTHON = lazy_pattern(r"(?:python[\d.]*|py)")
_PYTHON_FLAG = lazy_pattern(r"-(?:[bBdEiIOPqRsSuvx]+|[23](?:\.\d+)?|V:.+|X.+|W.+)")
_PYTHON_CHECK_FILE = lazy_pattern(r"(?:run_checks|test_[\w.-]*|[\w-]+_test)\.py", re.IGNORECASE)


def _python_target(args: list[str]) -> int:
    i = 0
    while i < len(args):
        if args[i] in {"-W", "-X"}:
            i += 2
        elif _PYTHON_FLAG.fullmatch(args[i]):
            i += 1
        else:
            break
    return i


_RUN_CHECKS_WORD = lazy_pattern(
    r"""(?:(--(?:root|roo|ro)=)?(?:"([^"\r\n;&|<>\x60$%!]+)"|'([^'\r\n;&|<>\x60$%!]+)')"""
    r"""|([^\s'";&|<>\x60$%!#*?\[\]{}~()^]+))""",
)
_RUN_CHECKS_LITERAL = lazy_pattern(rf"(?:{_RUN_CHECKS_WORD.pattern}(?:[ \t]+|$))+")
_RUN_CHECKS_CONTINUATION = lazy_pattern(r"(?<=[ \t])(?:\\|\x60)\r?\n[ \t]*")
_RUN_CHECKS_ROOT = {"--root", "--roo", "--ro"}
_RUN_CHECKS_TESTS = {"--tests", "--tes", "--te"}
# Values of output-only options name where a check writes, not what it reads: a common setup puts
# pytest's --basetemp in a folder outside every project. Only these exact spellings, after pytest or
# run_checks; any other option keeps its value an input, so an unfamiliar or abbreviated one stays on the safe side.
_PYTEST_OUTPUT_OPTIONS = frozenset({"--basetemp", "--junitxml", "--junit-xml", "--html", "--cov-report", "--result-log"})
_PYTEST_OUTPUT_INI = frozenset({"cache_dir"})  # -o / --override-ini name=value
_RUN_CHECKS_OUTPUT_OPTIONS = frozenset({"--receipts-dir"})
_NEGATIVE_NUMBER = lazy_pattern(r"-(?:\d+|\d*\.\d+)")


@frozen_record
class RunChecksInvocation:
    target: str | None
    script: str | None
    input_argv: tuple[str, ...]
    args: tuple[str, ...]
    test_inputs: tuple[int, ...]  # Positions in input_argv governed by the runner's --tests path resolution.


def _literal_run_checks_argv(command: str) -> tuple[str, ...] | None:
    masked, quotes = _mask_quotes(command)
    text = _unmask(_RUN_CHECKS_CONTINUATION.sub(" ", masked), quotes).strip()
    if text.startswith("&"):
        text = text[1:].lstrip()  # PowerShell call operator before a literal executable.
    if not _RUN_CHECKS_LITERAL.fullmatch(text):
        return None
    tokens = []
    for m in _RUN_CHECKS_WORD.finditer(text):
        prefix, double, single, plain = m.groups()
        if double and double.endswith("\\"):
            return None  # The trailing backslash can escape the double quote in native argv parsing.
        tokens.append((prefix or "") + (double or single or plain))
    if os.name != "nt" and any("\\" in token for token in tokens):
        return None  # The same token can denote another path when a POSIX shell removes escapes.
    return tuple(tokens)


def _run_checks_path(value: str, cwd: str) -> str | None:
    # A drive-relative path depends on the child's per-drive current directory.
    drive, _ = os.path.splitdrive(value)
    if "\0" in value or (drive and not os.path.isabs(value)):
        return None
    return os.path.abspath(os.path.join(cwd, value))


def _parse_run_checks(command: str, cwd: str,
                      argv: tuple[str, ...] | None = None) -> tuple[RunChecksInvocation | None, bool]:
    """Return a literal invocation and whether an otherwise recognized root selector is ambiguous."""
    av = _literal_run_checks_argv(command) if argv is None else argv
    if not av:
        return None, False
    head = os.path.basename(av[0].replace("\\", "/")).lower().removesuffix(".exe")
    if not _PYTHON.fullmatch(head):
        return None, False
    offset = 1 + _python_target(list(av[1:]))
    if av[offset:offset + 2] == ("-m", "scripts.run_checks"):
        start, script = offset + 2, None
    else:
        offset += int(av[offset:offset + 1] == ("--",))
        if offset >= len(av) or av[offset].startswith("-"):
            return None, False
        script = _run_checks_path(av[offset], cwd)
        name = os.path.normcase(script or "").replace("\\", "/")
        if not name.endswith("/scripts/run_checks.py"):
            return None, False
        start = offset + 1

    target = None
    input_argv = list(av[:start])
    test_inputs: list[int] = []
    tests = False
    pos = start
    while pos < len(av):
        arg = av[pos]
        if arg == "--":
            input_argv.extend(av[pos:])
            break
        flag, eq, value = arg.partition("=")
        if flag in {"--r", "--t"}:
            return None, True  # A shorter prefix is not an unambiguous selector.
        if flag in _RUN_CHECKS_ROOT:
            if not eq:
                pos += 1
                value = av[pos] if pos < len(av) else ""
            if target is not None or not value or value.startswith("-"):
                return None, True
            target = _run_checks_path(value, cwd)
            if target is None:
                return None, True
            tests = False
        elif flag in _RUN_CHECKS_OUTPUT_OPTIONS:
            pos += 0 if eq else 1  # The receipt store is written, not a check input.
            tests = False
        else:
            if flag.startswith("-") and flag != "-" and not _NEGATIVE_NUMBER.fullmatch(arg):
                tests = flag in _RUN_CHECKS_TESTS
                if tests and eq:
                    test_inputs.append(len(input_argv))
                    tests = False
            elif tests:
                test_inputs.append(len(input_argv))
            input_argv.append(arg)
        pos += 1
    return RunChecksInvocation(target, script, tuple(input_argv), tuple(input_argv[start:]), tuple(test_inputs)), False


def _output_runner(token: str) -> str | None:
    base = os.path.basename(token.replace("\\", "/")).lower().removesuffix(".exe")
    if base in {"pytest", "py.test"}:
        return "pytest"
    return "run_checks" if base in {"run_checks.py", "scripts.run_checks"} else None


def without_output_values(program: str | None, args) -> list[str]:
    """The arguments without output-only options and their values (_PYTEST_OUTPUT_OPTIONS ...). Filtering starts at
    pytest (the program, `-m pytest`, `uv run pytest`) or the run_checks script and stops at `--`."""
    runner = _output_runner(program) if program else None
    out: list[str] = []
    args = list(args)
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if runner is None:
            runner = _output_runner(arg)
            out.append(arg)
            continue
        if arg == "--":
            out.extend(args[i - 1:])
            break
        name, eq, value = arg.partition("=")
        if runner == "run_checks":
            if name in _RUN_CHECKS_OUTPUT_OPTIONS:
                i += 0 if eq else 1
                continue
        elif name in _PYTEST_OUTPUT_OPTIONS:
            i += 0 if eq else 1
            continue
        elif name == "--override-ini" or arg.startswith("-o") and not arg.startswith("--"):
            inline = value if name == "--override-ini" else arg[2:]
            if not inline:  # The name=value pair is the next argument.
                if i < len(args) and args[i].partition("=")[0] in _PYTEST_OUTPUT_INI:
                    i += 1
                    continue
            elif inline.partition("=")[0] in _PYTEST_OUTPUT_INI:
                continue
        out.append(arg)
    return out


def parse_run_checks(command: str, cwd: str, argv: tuple[str, ...] | None = None) -> RunChecksInvocation | None:
    """Recognize one literal Python invocation of scripts/run_checks.py or scripts.run_checks."""
    return _parse_run_checks(command, cwd, argv)[0]


def aieff_args(prog: str, args: list[str]) -> list[str] | None:
    """Arguments to an actual AIEFFICIENCY program, including a Python script launch."""
    head = os.path.basename(prog.replace("\\", "/")).lower()
    if _PYTHON.fullmatch(head.removesuffix(".exe")):
        pos = _python_target(args)
        if pos >= len(args) or args[pos].startswith("-"):
            return None
        head = os.path.basename(args[pos].replace("\\", "/")).lower()
        args = args[pos + 1:]
    if head in {"aieff", "aieff.exe", "aieff.cmd", "aieff.py", "aieff_hook.py"}:
        return args
    return None


def _invocation_is_verification(prog: str | None, args: list[str], norm: str, extra: list[str]) -> bool:
    if not prog or aieff_args(prog, args) is not None:
        return False
    head = os.path.basename(prog.replace("\\", "/")).lower()
    for suffix in (".exe", ".cmd", ".bat"):
        head = head.removesuffix(suffix)
    if not re.fullmatch(r"[\w.+-]+", head):
        return False
    if head in {"uv", "poetry", "pipenv", "hatch", "pdm"} and args and args[0] == "run":
        rest = args[1:]
        while rest and rest[0] in {"--no-sync", "--frozen", "--locked", "--offline"}:
            rest = rest[1:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        return bool(rest and _invocation_is_verification(rest[0], rest[1:], norm, extra))
    candidate = " ".join([head, *args])
    prefixes = (norm.lower(), candidate.lower())
    if head in _NON_RUNNER_HEADS:
        # A project may explicitly select a read as a check (e.g. "git diff --check").
        # A broad runner name in its arguments or pipeline data does not select the read.
        return any(pat and any(s.startswith(pat.lower()) for s in prefixes) for pat in extra)
    if _PYTHON.fullmatch(head):
        pos = _python_target(args)
        if pos >= len(args) or args[pos].startswith("-") and args[pos] not in {"-m", "--"}:
            return False
        module = args[pos] == "-m"
        target = pos + int(module or args[pos] == "--")
        if target >= len(args):
            return False
        invocation = " ".join([head, *args[:target + 1]]).lower()
        if any(pat and (pat.lower() in invocation or any(s.startswith(pat.lower()) for s in prefixes))
               for pat in extra):
            return True
        if any(p.search(_side_effect_text(head, args)) for p in _EXCLUDE):
            return False
        if module:
            return args[target] in {"pytest", "unittest"} or args[target].split(".")[-1] == "run_checks"
        return bool(_PYTHON_CHECK_FILE.fullmatch(os.path.basename(args[target].replace("\\", "/"))))
    if any(pat and any(pat.lower() in s for s in prefixes) for pat in extra):
        return True
    if any(p.search(_without_release_config(_side_effect_text(head, args))) for p in _EXCLUDE):
        return False
    return any(p.match(candidate) for p in _VERIFY)


def writes_file(part: str) -> bool:
    return bool(_WRITES_FILE.search(_QUOTED_TEXT.sub('""', part)))


# Setup before a check that changes no files: environment variables for the check and creating its output folder
# A value may be a literal or refer to a
# variable, but runs no command ($(...), backticks). A `cd` in the middle stays a real step: it moves the check.
# Possessive quantifiers (Python 3.11+) keep the match linear: with plain ones, \w+ and the class after it share
# characters, and a command with 6-7 $VAR references that is not a setup step backtracked for seconds.
# Nothing that follows a value can start with a character of the class, so giving characters back never helped a match.
_VALUE = r"(?:\"(?:[^\"`$\\]|\\.|\$(?!\())*\"|'[^']*'|[^\s\"'`$();|&<>]*+(?:\$\{?\w++\}?[^\s\"'`$();|&<>]*+)*+)"
_SETUP = [lazy_pattern(p, re.IGNORECASE) for p in (
    r"^\$env:[A-Za-z_]\w*\s*=\s*" + _VALUE + r"$",                                  # PowerShell $env:NAME = 'v'
    r"^(?:export\s+)?[A-Za-z_]\w*=" + _VALUE + r"(?:\s+[A-Za-z_]\w*=" + _VALUE + r")*$",  # NAME=v [N2=v2], export
    r"^mkdir\s+-p\s+" + _VALUE + r"$",
)]


def _is_setup(part: str) -> bool:
    return any(p.match(part) for p in _SETUP)


_HERE_STRING = lazy_pattern(r"""@(['"])[ \t]*\r?\n[\s\S]*?^[ \t]*\1@""", re.MULTILINE)
_BLOCK_COMMENT = lazy_pattern(r"<#[\s\S]*?#>")
_LINE_COMMENT = lazy_pattern(r"(?<!\S)#[^\r\n]*")


def _shell_source(cmd: str) -> str:
    # Mask shell literals before scanning for comments; heredoc bodies can contain unmatched quotes.
    stripped = _HEREDOC.sub("<<HEREDOC", _HERE_STRING.sub('"HERE_STRING"', cmd))
    masked, holders = _mask_quotes(stripped)
    return _unmask(_LINE_COMMENT.sub("", _BLOCK_COMMENT.sub(" ", masked)), holders)


def _classify_part(part: str, extra: list[str], argv: tuple[str, ...] | None = None) -> bool:
    prog, args = (argv[0], list(argv[1:])) if argv else program_and_args(part)
    return _invocation_is_verification(prog, args, part, extra)


def _check_parts(cmd: str, extra: list[str], ignore: list[str],
                 argv: tuple[str, ...] | None) -> tuple[list[str], list[str]] | None:
    """(Check parts, other parts) of a command, with setup steps left out."""
    source = join_lines(_shell_source(cmd)) if argv is None else cmd
    norm = normalize(source)
    if not norm or (argv is not None and not argv):
        return None
    for pat in ignore:
        if pat and pat.lower() in norm.lower():
            return None
    if argv is not None:
        return ([norm], []) if _classify_part(norm, extra, argv) else None
    # A recognized output window is a display modifier. Other pipes can run unrelated work
    # or replace the check's output, so the hook records neither their exit code nor their log as a check.
    _, rest = split_cd(source.strip())
    masked, holders = _mask_quotes(rest)
    rest = _unmask(_ECHO_SUFFIX.sub("", masked), holders)
    checks, other = [], []
    for p in _parts(rest):
        n = normalize(p)
        if _is_setup(n):
            continue
        masked, holders = _mask_quotes(n)
        masked = window_base(masked)[0]
        segments = _PIPE.split(masked)
        found = []
        for segment in segments:
            part = _unmask(segment, holders).strip()
            if _classify_part(part, extra):
                found.append(part)
        checks.extend(found)
        if len(segments) > 1 or not found:
            other.append(n)
    return checks, other


def contains_check(cmd: str, extra: list[str] | None = None, ignore: list[str] | None = None,
                   *, argv: tuple[str, ...] | None = None) -> str:
    """The first check part of a command (also of one that is not a check as a whole), or ""."""
    res = _check_parts(cmd, extra or [], ignore or [], argv)
    return res[0][0] if res and res[0] else ""


def is_verification(cmd: str, extra: list[str] | None = None, ignore: list[str] | None = None,
                    *, argv: tuple[str, ...] | None = None) -> bool:
    """True only when every part of the command is a check (a compound command with a deploy, a fetch
    or any other side effect is not a check: holding it would also skip that side effect).
    `aieff run|wait|result|cancel|plan` is not a check for the hooks: `aieff run` keeps its own receipt and
    reuses earlier ones itself, so recording it here too would duplicate it.
    Setup steps (environment variables, `mkdir -p`) neither count as a check nor stop one.
    A check that writes its output into a file (`> check.log`, `| Tee-Object`) is not held or recorded: a held repeat
    would not write the file; contains_check still names it, so the agent hears that it was not recorded."""
    res = _check_parts(cmd, extra or [], ignore or [], argv)
    return bool(res and res[0] and not res[1] and (argv is not None or not any(writes_file(c) for c in res[0])))


# Windows that keep a runner's final summary line in view (its last lines), each in the shell family where it works:
# `tail` is a program of Git Bash and POSIX shells, `Select-Object -Last` a PowerShell cmdlet (in Git Bash
# `| Select-Object -Last 5` exits 127, and the hook held the old PASS). A merge of stderr into stdout works in both,
# and only as a word of its own: `good2>&1` is the argument `good2` in Git Bash and a background job in pwsh 7.
_SUMMARY_WINDOWS = {
    "bash": lazy_pattern(r"(?<!\s)(?:\s+2>&1)?\s*\|\s*tail(?:\s+(?:-n\s*|-)?(?P<count>\d+))?\s*$"),
    "powershell": lazy_pattern(r"(?<!\s)(?:\s+2>&1)?\s*\|\s*(?:select-object|select)\s+-last\s+(?P<count>\d+)\s*$",
                             re.IGNORECASE),
}
_STDERR_MERGE = lazy_pattern(r"(?<!\s)\s+2>&1\s*$")
# The largest window count every shell of the family accepts: `Select-Object -Last` takes an Int32 ("Cannot bind
# parameter 'Last'" above it), and tail implementations reach from Int32 (BusyBox) to uintmax (GNU). A count beyond it
# keeps the window in the text.
_WINDOW_COUNT_MAX = 2**31 - 1


def _window_count_ok(m: re.Match) -> bool:
    count = (m.group("count") or "1").lstrip("0") or "0"
    return len(count) <= 10 and int(count) <= _WINDOW_COUNT_MAX


def summary_window_base(cmd: str, shell: str = "") -> str | None:
    """The command without trailing windows that keep its last lines and without a trailing `2>&1`, or None when there
    is none. shell: the family that runs the text, "bash" (`| tail -n 3`) or "powershell"
    (`| Select-Object -Last 5`); "" (unknown) strips only `2>&1`, so a window of another or an unknown shell stays in
    the text. A head window or any other addition stays in the text too, so the caller's simple_argv refuses it:
    `; echo EXIT=$?`, `cd x && ...`, `| head -5`, `| tail -8 && ruff ...` are not a window on one check."""
    window = _SUMMARY_WINDOWS.get(shell)
    masked, holders = _mask_quotes(normalize(join_lines(cmd)))
    base, stripped = masked, False
    for _ in range(4):  # bounded: each search scans the line, and a real command has one or two windows
        m = window.search(base) if window else None
        if m is not None and not _window_count_ok(m):
            break  # a count the shell refuses: the text is not the check behind a window
        m = m or _STDERR_MERGE.search(base)
        if m is None:
            break
        base, stripped = base[:m.start()], True
    return _unmask(base, holders).strip() if stripped else None


def window_base(cmd_key: str) -> tuple[str, bool]:
    """Strip trailing output-window pipes (| tail -n 20, | Select-Object -Last 5).

    Returns (base command, whether a window pipe was present)."""
    base = cmd_key.strip()
    windowed = False
    for _ in range(4):  # bounded: each search scans the line (a chain of 20 000 windows took 149 s unbounded)
        m = _WINDOW_PIPE.search(base)
        if m is None:
            break
        base = base[:m.start()].strip()
        windowed = True
    base = re.sub(r"\s*2>&1\s*$", "", base).strip()
    return base, windowed


_ECHO_SUFFIX = lazy_pattern(
    # possessive: an echo argument and the whitespace before the next `;` never trade characters (exponential before)
    r"(?<!\s)(?:\s*(?:;|&&)\s*(?:echo|printf|write-output|write-host)\b(?:(?!\$\()[^;|&<>`])*+)+\s*$",
    re.IGNORECASE,
)
_OUTPUT_FLAGS = lazy_pattern(
    # -r: pytest's report characters only (`-rA`, `-rfE`); `go test -race` is another check
    r"(?<!\S)(?:-v{1,3}|-q{1,2}|--verbose|--quiet|--tb[= ]\S+|--color[= ]\S+|-r[fEsxXpPaANw]+|--durations[= ]\d+|"
    r"--no-header|--no-summary|-p\s+no:cacheprovider|--pretty)(?!\S)",
    re.IGNORECASE,
)


def command_key(cmd: str) -> str:
    """The command without a leading `cd X &&` (the directory is compared separately) and without a
    trailing `; echo ...` that only prints the exit code. A line break is a new command (join_lines)."""
    _, rest = split_cd(join_lines(cmd))
    rest = normalize(rest)
    return normalize(_ECHO_SUFFIX.sub("", rest))


_TOKEN = lazy_pattern(r"\"([^\"]+)\"|'([^']+)'|(\S+)")
_ASSIGN = lazy_pattern(r"^[A-Za-z_]\w*=")
_WRAPPERS = {"timeout", "time", "nice", "env", "nohup", "stdbuf", "command"}
_WRAPPER_VALUE_OPTS = {"-k", "-s", "-n", "--signal", "--kill-after", "--adjustment"}
_DURATION = lazy_pattern(r"^\d+(?:\.\d+)?[smhd]?$")


def program_and_args(part: str) -> tuple[str | None, list[str]]:
    """The program of one command part and its arguments. Variable settings (`VAR=value`), a PowerShell `&` and
    wrappers that only run the next command (`timeout [-k 5] 600`, `time`, `env A=1`, `nice -n 5`, `nohup`) come
    before it."""
    toks = [next(g for g in m.groups() if g is not None) for m in _TOKEN.finditer(part)]
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "&" or _ASSIGN.match(t):
            i += 1
            continue
        base = os.path.basename(t).lower().removesuffix(".exe")
        if base in _WRAPPERS:
            i += 1
            while i < len(toks) and (toks[i].startswith("-") or _DURATION.match(toks[i]) or _ASSIGN.match(toks[i])):
                i += 2 if toks[i] in _WRAPPER_VALUE_OPTS else 1
            continue
        return t, toks[i + 1:]
    return None, []


# The shell's own words that a program could not start, quoting the program as the command wrote it: bash and dash
# (`bash: line 1: <p>: No such file or directory`, `sh: 1: <p>: not found`), zsh (`zsh: command not found: <p>`),
# PowerShell and cmd (`The term '<p>' is not recognized as ...`, `'<p>' is not recognized as ...`). A program that
# started prints its own errors without these prefixes. cmd's "The system cannot find the path specified." names no
# program and is not matched. One session: `<missing>/ruff.exe check ...; git commit` got a tip to rerun
# the same missing path, with no sign that the check never ran.
_LAUNCH_FAILURE = (
    r"^(?:[^\n]*[/\\])?(?:ba|da|k)?sh(?:\.exe)?: (?:line \d+: |\d+: )?{p}: "
    r"(?:No such file or directory|command not found|not found|Permission denied|cannot execute\b[^\n]*)[ \t]*\r?$"
    r"|^zsh: (?:command not found|no such file or directory|permission denied): {p}[ \t]*\r?$"
    r"|(?:^|The term )'{p}' is not recognized as "
)


def launch_failure(part: str, text: str) -> str | None:
    """The program of a command part when the shell's output says it could not start (missing, not found, not
    executable), else None."""
    prog = program_and_args(part)[0]
    if not prog or not text:
        return None
    pattern = _LAUNCH_FAILURE.replace("{p}", re.escape(prog))
    return prog if re.search(pattern, text, re.MULTILINE) else None


def _safe_runner_flags(argv: tuple[str, ...]) -> tuple[str, ...]:
    """Approved presentation flags belong to pytest/unittest's option positions only."""
    heads = [os.path.basename(v.replace("\\", "/")).lower().removesuffix(".exe") for v in argv[:5]]
    marker = 0 if heads and heads[0] in {"pytest", "py.test"} else None
    if len(heads) > 2 and heads[0] in {"uv", "poetry", "pipenv"} and heads[1] == "run" and heads[2] == "pytest":
        marker = 2
    for pos in range(1, len(heads) - 1):
        if argv[pos] == "-m" and argv[pos + 1] in {"pytest", "unittest"} \
                and re.fullmatch(r"(?:python[\d.]*|py)", heads[0]):
            marker = pos + 1
            break
    if marker is None:
        return argv
    option_value = False
    result = list(argv[:marker + 1])
    for i, arg in enumerate(argv[marker + 1:], marker + 1):
        if arg == "--" or (arg == "discover" and heads[marker] != "unittest"):
            return (*result, *argv[i:])
        if not option_value and re.fullmatch(r"-v{1,3}|-q{1,2}|--verbose|--quiet", arg):
            continue
        result.append(arg)
        # Keep values of options, including unfamiliar options supplied by pytest plugins.
        option_value = not option_value and arg.startswith("-") and "=" not in arg
    return tuple(result)


_SIMPLE_WORD = lazy_pattern(r"[A-Za-z0-9_./\\:=+-]+")


def simple_argv(text: str) -> tuple[str, ...] | None:
    """Recognize the subset of literal shell calls with unambiguous executable and argument boundaries."""
    if not text or "\n" in text or "\r" in text:
        return None
    argv = tuple(text.split())
    if not argv or not all(_SIMPLE_WORD.fullmatch(arg) for arg in argv):
        return None
    if os.name != "nt" and any("\\" in arg for arg in argv):
        return None
    if "=" in argv[0] or argv[0].startswith(("-", "@")):
        return None
    return argv


# A literal command whose output the outer shell pipes or redirects, as written after `aieff run --`: plain words,
# double-quoted words without expansions or escapes, single-quoted words. In Git Bash and PowerShell they reach the
# program unquoted. The redirect (`2>&1`, `> out.log`) and anything after `|`, `;`, `&&`, `||`, `&` stay with the outer
# shell.
_DQ_WORD = r'"(?:[^"$`\\]|\\(?![\\"$`]))*"'
_ARG_WORD = lazy_pattern(rf"""(?:[A-Za-z0-9_./:=+-]+|{_DQ_WORD}|'[^']*')+""")
_ARG_PIECE = lazy_pattern(rf"""{_DQ_WORD}|'[^']*'|[^"']+""")
_ARG_REDIRECT = lazy_pattern(rf"""\d?(?:>>?|<)(?:&\d(?!\w)|[ \t]*{_ARG_WORD.pattern})""")
_ARG_END = lazy_pattern(r"\|\|?|&&|;|&(?![\d>])")
# PowerShell keeps a backslash in a bare word (`C:\example\Project_X\.venv\Scripts\python.exe`), where Git Bash drops it as an
# escape (`& aieff.cmd run -- E:\...\python.exe ... 2>&1 | Select-Object -Last 25` lost the caller). A quoted word
# must be the whole word, not empty and not end in a backslash: PowerShell
# passes a .cmd its arguments with the legacy quoting, where a concatenated, empty or `\"`-ending word changes.
_PS_ARG_WORD = lazy_pattern(r"""[A-Za-z0-9_./\\:=+-]+|"[^"$`]*[^"$`\\]"|'[^']*[^'\\]'""")
_PS_ARG_REDIRECT = lazy_pattern(rf"""\d?(?:>>?|<)(?:&\d(?!\w)|[ \t]*(?:{_PS_ARG_WORD.pattern}))""")


def literal_argv(text: str, shell: str = "") -> tuple[str, ...] | None:
    """The argv a literal command line passes to its program, without the outer shell's redirects and the pipeline or
    list after it; None when a word could expand (variables, globs, escapes, substitutions) or the syntax is not this
    plain form. shell: "powershell" reads the words as PowerShell does (checkrun.window_shell); any other value as
    Git Bash, the stricter reading."""
    if not text or "\n" in text or "\r" in text:
        return None
    word, redirect = (_PS_ARG_WORD, _PS_ARG_REDIRECT) if shell == "powershell" else (_ARG_WORD, _ARG_REDIRECT)
    argv: list[str] = []
    i, n = 0, len(text)
    while True:
        while i < n and text[i] in " \t":
            i += 1
        if i >= n or _ARG_END.match(text, i):
            break
        if m := redirect.match(text, i):
            i = m.end()
            continue
        m = word.match(text, i)
        if not m or (m.end() < n and text[m.end()] not in " \t|&;<>"):
            return None
        if word is _PS_ARG_WORD:
            argv.append(m.group()[1:-1] if m.group()[0] in "\"'" else m.group())
        else:
            argv.append("".join(p[1:-1] if p[0] in "\"'" else p for p in _ARG_PIECE.findall(m.group())))
        i = m.end()
    if not argv or "=" in argv[0] or argv[0].startswith(("-", "@")):
        return None
    return tuple(argv)


def foreign_paths(cmd: str, cwd: str, root: str) -> bool:
    """True if the command names an existing path outside `root` (other project, absolute or ../ path).
    The program of each part is not a checked file: an interpreter such as C:\\Python313\\python.exe or the
    shared .venv of a main copy lives outside the copy; neither are variable settings (a temp folder such as
    PYTEST_DEBUG_TEMPROOT=D:\\pytest-tmp\\...) and wrappers before it (program_and_args). Before 1.3.1 only the
    first word was skipped, and the hook ignored 135 checks started through `timeout` or a variable."""
    _, rest = split_cd(join_lines(cmd))
    for part in _parts(rest):
        if _is_setup(normalize(part)):
            continue
        prog, args = program_and_args(part)
        if _foreign_args(without_output_values(prog, args), cwd, root):
            return True
    return False


def _foreign_args(args: list[str], cwd: str, root: str) -> bool:
    root_n = os.path.normcase(os.path.abspath(root)).rstrip("\\/")
    for tok in args:
        if "=" in tok and tok.startswith("-"):
            tok = tok.split("=", 1)[1]
        if tok.startswith(("http://", "https://")):
            continue
        if "::" in tok:  # a pytest node id `path/test_x.py::test_a` names the file before it
            tok = tok.split("::", 1)[0]
        if not ("/" in tok or "\\" in tok or re.match(r"^[A-Za-z]:", tok) or tok.startswith("..")):
            continue
        path = to_native_path(tok)
        if not os.path.isabs(path):
            path = os.path.join(cwd or ".", path)
        try:
            path = os.path.abspath(path)
        except (OSError, ValueError):
            continue
        if not os.path.exists(path):
            continue
        p_n = os.path.normcase(path)
        if p_n != root_n and not p_n.startswith(root_n + os.sep):
            return True
    return False


def loose_key(base: str) -> str:
    """Base key without flags that only change how much output is printed (-v, -q, --tb=short ...).
    Only used to match an earlier run that PASSED: these flags do not change pass/fail."""
    return normalize(_OUTPUT_FLAGS.sub(" ", base))

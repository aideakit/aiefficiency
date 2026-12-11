"""Outcome of a verification run: pass only when proven, otherwise fail or unknown.

The process exit code decides a standalone run. When the tool only exposes the last step's code,
a positive outcome also requires a complete terminal summary from the known check runner.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile

from ._lazy import lazy_pattern

TOOLS_ROOT = os.environ.get("AIEFF_TOOLS_ROOT", "")  # optional external tool library (not part of AIEFFICIENCY)
TEST_VERDICT = os.path.abspath(os.path.join(TOOLS_ROOT, "agent", "test-verdict-cli.cjs")) if TOOLS_ROOT else ""
TIMEOUT_S = 8
NO_FINAL_SUMMARY = "no final check summary in the complete captured output"
_NO_RELIABLE_EVIDENCE = "no reliable exit code or complete runner summary"

_QUOTED = lazy_pattern(r"\"(?:\\.|[^\"\\])*\"|'[^']*'")
_COMPOUND = lazy_pattern(r"[|;&]")

# (pattern, outcome) checked on the last lines of the output; first match wins, ALL fail patterns first: an
# "EXIT=0" printed after a pipe (`ruff check . | tail; echo EXIT=$?`) is the pipe's code, so a failure line above
# it must still win.
_SUMMARY = [
    (lazy_pattern(r"test result: FAILED"), "fail"),
    (lazy_pattern(r"^FAIL\b", re.MULTILINE), "fail"),
    (lazy_pattern(r"\bTests?:\s+.*\b[1-9]\d* failed"), "fail"),
    (lazy_pattern(r"\bFound [1-9]\d* errors?\b"), "fail"),
    (lazy_pattern(r"\berror TS\d+"), "fail"),
    (lazy_pattern(r"^# fail [1-9]", re.MULTILINE), "fail"),
    (lazy_pattern(r"\b[1-9]\d* (?:failed|errors?)\b"), "fail"),
    (lazy_pattern(r"^FAILED \(", re.MULTILINE), "fail"),
]


def exit_reliable(cmd: str) -> bool:
    """True when the shell exit code is the exit code of the check itself."""
    from .classify import join_lines, split_cd

    _, rest = split_cd(join_lines(cmd))  # a line break is a new command: its exit code is the last line's
    bare = _QUOTED.sub('""', rest)
    # A plain && chain reaches zero only when every component reached zero.
    bare = re.sub(r"\b2>&1\b", "", bare.strip())
    bare = bare.removeprefix("& ")
    return not _COMPOUND.search(bare.replace("&&", " "))


def _test_verdict(text: str, code: int, runner: str) -> tuple[str, str] | None:
    node = shutil.which("node")
    if not node or not os.path.isfile(TEST_VERDICT):
        return None
    path = None
    try:
        fd, path = tempfile.mkstemp(prefix="aieff-tv-", suffix=".log")
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run([node, TEST_VERDICT, "judge", "--log", path, "--exit-code", str(code), "--kind", runner],
                             capture_output=True, timeout=TIMEOUT_S, creationflags=flags, check=False)
        if res.returncode not in (0, 1, 2):
            return None
        data = json.loads(res.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    finally:
        if path is not None:
            try:
                os.unlink(path)
            except OSError:
                pass
    if not isinstance(data, dict) or data.get("schema") != "agent.test-verdict/1":
        return None
    fmt, status = data.get("format"), data.get("status")
    if not isinstance(fmt, str) or fmt not in ({"tap", "spec"} if runner == "node" else {runner}):
        return None
    summary = data.get("summary")
    problems = data.get("problems")
    if (summary is not None and not isinstance(summary, dict)
            or not isinstance(problems, list) or not all(isinstance(p, dict) for p in problems)):
        return None
    s = summary or {}
    passed, failed, skipped, cancelled = (s.get(k, 0) for k in ("passed", "failed", "skipped", "cancelled"))
    if not all(type(n) is int and n >= 0 for n in (passed, failed, skipped, cancelled)):
        return None
    counts = f"{passed} passed, {failed} failed, {skipped} skipped"
    if failed or cancelled or any(p.get("severity") == "fail" for p in problems):
        return "fail", f"{fmt} summary: {counts}" + (f", {cancelled} cancelled" if cancelled else "")
    if (status == "PASS" and res.returncode == 0 and passed and data.get("ok") is True
            and data.get("truncated") is False and not any(p.get("severity") == "incomplete" for p in problems)):
        return "pass", f"{fmt} summary: {counts}"
    return "unknown", f"{fmt} output without a consistent complete summary"


CARGO_RESULT = lazy_pattern(r"test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored")
_CARGO_ERROR = lazy_pattern(r"^error(?:\[E\d+\])?: ", re.MULTILINE)


def cargo_totals(lines) -> tuple[int, int, int, int, bool] | None:
    """Sum `cargo test` results over every test binary: (binaries, passed, failed, ignored, any FAILED).
    The last line of a workspace run shows only the last binary (e.g. "243 passed" of 7,644)."""
    n = p = f = i = 0
    bad = False
    for line in lines:
        m = CARGO_RESULT.search(line)
        if m:
            n += 1
            p, f, i = p + int(m.group(2)), f + int(m.group(3)), i + int(m.group(4))
            bad = bad or m.group(1) == "FAILED"
    return (n, p, f, i, bad) if n else None


def _cargo_verdict(text: str, totals) -> tuple[str, str] | None:
    totals = totals if totals is not None else cargo_totals(text.splitlines())
    if totals is None:
        return None
    n, p, f, i, bad = totals
    counts = f"cargo: {n} test binar{'y' if n == 1 else 'ies'}, {p} passed, {f} failed, {i} ignored"
    if bad or f:
        return "fail", counts
    if _CARGO_ERROR.search(text):
        return "fail", counts + ", with an error line"
    return "pass", counts


def _summary_lines(text: str) -> tuple[str, str] | None:
    tail = "\n".join(text.rstrip().splitlines()[-60:])
    for pat, outcome in _SUMMARY:
        m = pat.search(tail)
        if m:
            return outcome, f"output line '{m.group(0).strip()[:60]}'"
    return None


_SUMMARY_WINDOW = lazy_pattern(
    r"(?:[ \t]*2>&1)?(?:[ \t]*\|[ \t]*(?:tail(?:[ \t]+(?:-n[ \t]+|-)?\d+)?"
    r"|(?:select-object|select)[ \t]+-last[ \t]+\d+))+$", re.IGNORECASE
)
# Any window, also one that keeps the first lines (`| head -30`, `| Select-Object -First 20`): only a failure the runner
# reported is read through it, never a pass.
_ANY_WINDOW = lazy_pattern(
    r"(?:[ \t]*2>&1)?(?:[ \t]*\|[ \t]*(?:(?:tail|head)(?:[ \t]+(?:-n[ \t]*|-)?\d+)?"
    r"|(?:select-object|select)[ \t]+-(?:last|first)[ \t]+\d+))+$", re.IGNORECASE
)
# The footer the shell's `time` keyword prints after the timed command's output: `real 0m4.550s`, `user …`,
# `sys …`, or with `time -p` plain seconds.
_TIMED = lazy_pattern(r"time(?:[ \t]+-p)?[ \t]")
_TIME_FOOTER = lazy_pattern(r"^real[ \t]+\S+\nuser[ \t]+\S+\nsys[ \t]+\S+\Z", re.MULTILINE)
_SGR = lazy_pattern(r"\x1b\[[0-9;]*m")
_SECONDS = r"\d+(?:\.\d+)?s(?: \(\d+:\d{2}:\d{2}(?:\.\d+)?\))?"
_PYTEST_TERMINAL = lazy_pattern(rf"(?:no tests ran|\d+ [a-z][a-z ]*(?:, \d+ [a-z][a-z ]*)*) in {_SECONDS}")
_PYTEST_PASSED = lazy_pattern(rf"[1-9]\d* passed(?:, \d+ (?:skipped|deselected|xfailed|xpassed|warnings?|rerun))* in {_SECONDS}")
_PYTEST_FAILURE = lazy_pattern(r"\b[1-9]\d* (?:failed|errors?)\b")
_PYTEST_PROGRESS = lazy_pattern(r"(?m)^(?:=+ test session starts =+|collected \d+ items?)(?:\s|$)")
_NODE_TERMINAL = lazy_pattern(
    r"(?m)^(?P<prefix>[#ℹi]) tests (?P<tests>\d{1,9})\n(?P=prefix) suites \d+\n(?P=prefix) pass (?P<passed>\d{1,9})\n"
    r"(?P=prefix) fail (?P<failed>\d{1,9})\n(?P=prefix) cancelled (?P<cancelled>\d{1,9})\n"
    r"(?P=prefix) skipped (?P<skipped>\d{1,9})\n(?P=prefix) todo (?P<todo>\d{1,9})\n"
    r"(?P=prefix) duration_ms \d+(?:\.\d+)?\Z"
)
_NODE_FAILURE = lazy_pattern(
    r"(?m)^(?:[#ℹi] (?:fail|cancelled) [1-9]\d*$|Bail out!|(?:not ok \d+\b|✖ )(?!.* # (?:TODO|SKIP)\b))"
)
_TAP_PLAN = lazy_pattern(r"(?m)^1\.\.([1-9]\d{0,8})\n\Z")
_TAP_POINT = lazy_pattern(r"(?m)^(?:not )?ok ([1-9]\d{0,8})\b")
_TAP_NESTED = lazy_pattern(r"(?m)^[ \t]+(?:not )?ok \d+\b")
_UNITTEST_RAN = lazy_pattern(r"Ran ([1-9]\d{0,8}) tests? in \d+(?:\.\d+)?s")
_UNITTEST_OK = lazy_pattern(r"OK(?: \(((?:skipped|expected failures)=\d{1,9}(?:, (?:skipped|expected failures)=\d{1,9})?)\))?")
_RUFF_FAILURE = lazy_pattern(r"(?m)^Found [1-9]\d* errors?\b")
# One ruff diagnostic is a reported violation, also when a window cut off the final `Found N errors`
# (`ruff check ... | head -30`): the full form `F811 <message>` with `--> <path>:<line>:<col>` on
# the next line, or the concise form `<path>:<line>:<col>: F401 <message>`.
_RUFF_DIAGNOSTIC = lazy_pattern(
    r"(?m)^[A-Z]{1,4}\d{1,4} \S[^\n]*\n[ \t]*--> [^\n]*:\d+:\d+$|^[^\s:][^\n]*?:\d+:\d+: [A-Z]{1,4}\d{1,4} ")
_UNITTEST_FAILURE = lazy_pattern(r"(?m)^FAILED \((?:failures|errors|unexpected successes)=[1-9]\d*[^)\n]*\)$")
_NODE_FAILED_COUNT = lazy_pattern(r"(?m)^[#ℹi] (?:fail|cancelled) [1-9]\d*$")  # the counters of node --test's report
# `npm run <script>` (also pnpm, yarn, bun) shows the script's command in its echo lines: `npm notice run tsc -b` (npm in
# a non-terminal), `> vite build` after `> app@1.0.0 build` (npm, pnpm), `$ vite build` (yarn, bun). The package
# manager reports a failed script with its own error line (receipts 4435-5698, Codex hooks without an exit code).
_SCRIPT_ECHO = lazy_pattern(r"(?m)^(?:npm notice run|>|\$) (\S.*)$")
_SCRIPT_HEADER = lazy_pattern(r"(?:@[\w.-]+/)?[\w.-]+@\S+ [\w:.-]+(?: .*)?")
_SCRIPT_FAILURE = lazy_pattern(
    r"(?m)^(?:npm (?:error|ERR!) |.*\bELIFECYCLE\b|error Command failed with exit code [1-9]"
    r"|error: script \S+ exited with code [1-9])")
_TSC_FAILURE = lazy_pattern(r"(?m)\berror TS\d+:|^Found [1-9]\d* errors?\b")
_VITE_BUILT = lazy_pattern(r"✓ built in (?:\d+ms|\d+\.\d+s|\d+m(?: \d+s)?)")  # Vite's displayTime forms
_VITE_FAILURE = lazy_pattern(r"(?m)^(?:error during build:|✗ Build failed\b)|\bBuild failed with [1-9]\d* errors?\b")


def _runner_parts(cmd: str, window: re.Pattern = _SUMMARY_WINDOW) -> list[str]:
    from . import classify

    _, line = classify.split_cd(classify.join_lines(cmd))
    parts = classify._parts(window.sub("", line.strip()))
    while parts and classify._is_setup(parts[0]):
        parts.pop(0)
    return parts


# Shells that run the command in their arguments: `cmd /c X`, `cmd /c start "" /b /wait X`, `pwsh -Command X`,
# `bash -c X`. Their exit code is not the wrapped check's: `start /wait` exited 0 after `4 failed`, and a
# `/c` that Git Bash turned into `C:/` started an interactive cmd that ran nothing and exited 0.
_RAW_TOKEN = lazy_pattern(r"\"(?:\\.|[^\"\\])*\"|'[^']*'|\S+")
# cmd and `start` switches, also in the path form Git Bash gives them (`/b` -> `B:/`, `/wait` -> `C:/.../Git/wait`).
_CMD_SWITCH = lazy_pattern(
    r"/(?P<a>[a-z]+)(?::\S*)?|[a-z]:/(?:[^/]+/)*?(?P<b>[a-z]+)?", re.IGNORECASE)
_CMD_SWITCH_NAMES = {"a", "u", "q", "d", "e", "f", "v", "s", "c", "k", "t", "x", "y", "b", "i", "wait", "min", "max",
                     "separate", "shared", "low", "normal", "high", "realtime", "abovenormal", "belownormal", "node",
                     "affinity", "machine"}
_START_VALUE_SWITCHES = {"d", "node", "affinity", "machine"}
_PWSH_VALUE_OPTS = {"-executionpolicy", "-ex", "-ep", "-workingdirectory", "-wd", "-inputformat", "-outputformat",
                    "-of", "-windowstyle", "-w", "-configurationname", "-settingsfile", "-version", "-v"}


def _unquote(tok: str) -> str:
    return tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'" else tok


def _cmd_switch(tok: str) -> str | None:
    m = _CMD_SWITCH.fullmatch(_unquote(tok))
    if m is None:
        return None
    name = (m["a"] or m["b"] or "").lower()
    return name if not name or name in _CMD_SWITCH_NAMES else None


def _shell_payload(part: str) -> str | None:
    """The command a shell wrapper runs, or None when `part` is not such a wrapper."""
    toks = _RAW_TOKEN.findall(part)
    i = 1 if toks[:1] == ["&"] else 0
    if i >= len(toks):
        return None
    head = os.path.basename(_unquote(toks[i]).replace("\\", "/")).lower().removesuffix(".exe")
    i += 1
    if head == "cmd":  # also without /c: from Git Bash `/c` arrives as `C:/`
        while i < len(toks) and _cmd_switch(toks[i]) is not None:
            i += 1
        if i < len(toks) and toks[i].lower() == "start":
            i += 1
            if i < len(toks) and toks[i][:1] == '"' and _cmd_switch(toks[i]) is None:
                i += 1  # the window title
            while i < len(toks) and (name := _cmd_switch(toks[i])) is not None:
                i += 2 if name in _START_VALUE_SWITCHES else 1
    elif head in {"pwsh", "powershell"}:
        while i < len(toks) and toks[i].startswith("-"):
            opt = toks[i].lower()
            i += 1
            if opt in {"-c", "-command", "-com", "-comm", "-comma", "-comman"}:
                break
            if opt in _PWSH_VALUE_OPTS:
                i += 1
        else:
            return None
    elif head in {"bash", "sh"}:
        while i < len(toks) and toks[i].startswith("-") and not toks[i].startswith("--"):
            i += 1
            if "c" in toks[i - 1]:
                break
        else:
            return None
    else:
        return None
    rest = toks[i:]
    if len(rest) == 1:
        return _unquote(rest[0])
    return " ".join(rest) or None


def _wrapped_check(cmd: str) -> str | None:
    """The command of a recognised check that a shell wrapper runs (with the outer output window), or None."""
    from . import classify

    parts = _runner_parts(cmd, _ANY_WINDOW)
    if len(parts) != 1 or (inner := _shell_payload(parts[0])) is None or not classify.contains_check(inner):
        return None
    _, line = classify.split_cd(classify.join_lines(cmd))
    window = _ANY_WINDOW.search(line.strip())
    return inner + (line.strip()[window.start():] if window else "")


def _runner_and_args(part: str) -> tuple[str | None, list[str]]:
    from .classify import program_and_args

    prog, args = program_and_args(part)
    while prog:
        head = os.path.basename(prog.replace("\\", "/")).lower().removesuffix(".exe").removesuffix(".cmd")
        if head in {"uv", "poetry", "pipenv", "hatch", "pdm"} and args and args[0] == "run":
            args = args[1:]
            while args and args[0] in {"--no-sync", "--frozen", "--locked", "--offline"}:
                args = args[1:]
            prog, *args = args or [None]
            continue
        if head in {"pytest", "py.test"}:
            return "pytest", args
        if re.fullmatch(r"(?:python[\d.]*|py)", head) and "-m" in args:
            module = args.index("-m") + 1
            if args[module:module + 1] in (["pytest"], ["unittest"]):
                return args[module], args[module + 1:]
        if head == "node" and args and args[0] == "--test":
            return "node", args
        if head == "ruff":
            pos = 0
            while pos < len(args):
                option, equals, _ = args[pos].partition("=")
                if option == "--isolated":
                    pos += 1
                elif option in {"--config", "--color"}:
                    pos += 1 if equals else 2
                else:
                    break
            if args[pos:pos + 1] == ["check"]:
                return "ruff", args[:pos] + args[pos + 1:]
        if head == "npx" and args[:1] in (["tsc"], ["vite"]):  # other npx runners keep their earlier reading
            prog, *args = args
            continue
        if head in {"npm", "pnpm", "yarn", "bun"} and args[:1] in (["run"], ["run-script"]):
            return "script", args[1:]  # the runner is the script's command, shown in the output (_script_runner)
        watch = any(arg in {"-w", "--watch"} for arg in args)  # a watcher is not a check
        if head == "tsc" and not watch:
            return "tsc", args
        if head == "vite" and args[:1] == ["build"] and not watch:
            return "vite", args[1:]
        break
    return None, []


def _script_runner(text: str) -> str | None:
    """tsc or vite when the last command a package-manager script echoed is that check and decides the exit code."""
    from .classify import _parts

    commands = [m[1].strip() for m in _SCRIPT_ECHO.finditer(text) if not _SCRIPT_HEADER.fullmatch(m[1].strip())]
    if not commands or not exit_reliable(commands[-1]):
        return None
    runner = _runner_and_args(_parts(commands[-1])[-1])[0]
    return runner if runner in {"tsc", "vite"} else None


def _ruff_exit_mode(args: list[str]) -> str:
    """Ruff modes which neither check for remaining diagnostics nor report them via exit."""
    opts = args[:args.index("--")] if "--" in args else args
    if any(arg.partition("=")[0] in {"--fix-only", "--diff", "--add-noqa", "--add-ignore",
                                      "--show-files", "--show-settings", "--help", "-h", "--version", "-V"}
           or re.search(r"\bfix-only\s*=\s*true\b", arg) for arg in opts):
        return "no-verdict"
    if "--exit-zero" in opts or any(re.fullmatch(r"-[esnvq]+", arg) and "e" in arg for arg in opts):
        return "report-only"
    # A discovered Ruff configuration can also set fix-only. An empty exit 0 alone cannot disprove that.
    if "--isolated" in opts or "--no-fix-only" in opts:
        return "normal"
    return "report-only"


def _reported_failure(runner: str | None, text: str, lines: list[str]) -> tuple[str, str] | None:
    if runner == "pytest":
        if any(_PYTEST_TERMINAL.fullmatch(ln) and _PYTEST_FAILURE.search(ln) for ln in lines):
            return "fail", "pytest summary reports failed tests or errors"
    elif runner == "node" and _NODE_FAILURE.search(text):
        return "fail", "Node test report contains failures or cancellations"
    elif runner == "unittest" and _UNITTEST_FAILURE.search(text):
        return "fail", "unittest summary reports failure"
    elif runner == "ruff" and (_RUFF_FAILURE.search(text) or _RUFF_DIAGNOSTIC.search(text)):
        return "fail", "ruff reports violations"
    elif runner == "tsc" and _TSC_FAILURE.search(text):
        return "fail", "tsc reports type errors"
    elif runner == "vite" and _VITE_FAILURE.search(text):
        return "fail", "Vite reports a failed build"
    if runner in {"tsc", "vite"} and _SCRIPT_FAILURE.search(text):
        return "fail", "the package manager reports a failed script"
    return None


def _known_final_summary(runner: str | None, text: str, lines: list[str]) -> str | None:
    if not lines:
        return None
    last = lines[-1]
    if runner == "pytest" and _PYTEST_PASSED.fullmatch(last):
        return f"pytest summary: {last}"
    if runner == "unittest" and (ok := _UNITTEST_OK.fullmatch(last)):
        prior = next((line for line in reversed(lines[:-1]) if line), "")
        if ran := _UNITTEST_RAN.fullmatch(prior):
            counters = [part.split("=") for part in (ok[1] or "").split(", ") if part]
            skips = dict(counters)
            if len(skips) == len(counters):
                skipped = int(skips.get("skipped", 0))
                passed = int(ran[1]) - skipped - int(skips.get("expected failures", 0))
                if passed > 0:
                    return f"unittest summary: {passed} passed, 0 failed, {skipped} skipped"
    if runner == "ruff" and last == "All checks passed!":
        return "ruff: All checks passed!"
    if runner == "vite":
        # Rolldown's timing notes may follow the line; within the last 60 lines any failure after it is still read.
        # A test run earlier in the script that reported failures but exited 0 is not covered by the build's line.
        built = [line for line in lines[-60:] if _VITE_BUILT.fullmatch(line)]
        if built and not (_reported_failure("pytest", text, lines) or _reported_failure("unittest", text, lines)
                          or _NODE_FAILED_COUNT.search(text)):
            return f"Vite build: {built[-1]}"
    if runner == "node" and (match := _NODE_TERMINAL.search(text)):
        tests, passed, failed, cancelled, skipped, todo = (
            int(match[k]) for k in ("tests", "passed", "failed", "cancelled", "skipped", "todo")
        )
        if passed and not failed and not cancelled and tests == passed + skipped + todo:
            if match["prefix"] == "#":
                prefix = text[:match.start()]
                plan = _TAP_PLAN.search(prefix)
                points = _TAP_POINT.findall(prefix)
                if not plan or len(points) != int(plan[1]) or any(int(point) != i for i, point in enumerate(points, 1)):
                    return None
                if not _TAP_NESTED.search(prefix) and tests != len(points):
                    return None
            return f"Node test summary: {passed} passed, {skipped} skipped, {todo} todo"
    return None


def judge(cmd: str, text: str, exit_code: int | None, exit_trusted: bool | None = None,
          cargo=None, output_complete: bool = True) -> tuple[str, str]:
    """Return the observed outcome and the evidence used for it."""
    if exit_code is not None and exit_code != 0:
        return "fail", f"exit {exit_code}"
    if (wrapped := _wrapped_check(cmd)) is not None:
        # Only the wrapped check's own report decides: the wrapper's exit 0 proves nothing.
        outcome, how = judge(wrapped, text, exit_code, exit_trusted=False, cargo=cargo, output_complete=output_complete)
        if outcome == "unknown" and output_complete and how == _NO_RELIABLE_EVIDENCE:
            how = NO_FINAL_SUMMARY
        return outcome, how
    from .classify import is_verification

    parts = _runner_parts(cmd)
    runners = [_runner_and_args(part) for part in parts]
    runner = runners[0][0] if len(parts) == 1 and exit_reliable(parts[0]) and is_verification(parts[0]) else None
    ruff_modes = [_ruff_exit_mode(args) for name, args in runners if name == "ruff"]
    trusted = exit_reliable(cmd) if exit_trusted is None else exit_trusted
    clean = "\n".join(line.rstrip() for line in _SGR.sub("", text).rstrip().splitlines())
    if parts and _TIMED.match(parts[0]):
        clean = _TIME_FOOTER.sub("", clean).rstrip()
    lines = [line.strip("= ").strip() for line in clean.splitlines()]
    report_needed = ruff_modes.count("report-only")
    ruff_proven = not report_needed or (output_complete and lines.count("All checks passed!") >= report_needed)
    reliable = trusted and exit_code is not None and ruff_proven
    failure_runner = runner
    if failure_runner is None and len(windowless := _runner_parts(cmd, _ANY_WINDOW)) == 1 and is_verification(windowless[0]):
        failure_runner = _runner_and_args(windowless[0])[0]
    script = _script_runner(clean) if "script" in (runner, failure_runner) else None
    runner = script if runner == "script" else runner
    failure_runner = script if failure_runner == "script" else failure_runner
    if failure := _reported_failure(failure_runner, clean, lines):
        return failure
    if report_needed and _RUFF_FAILURE.search(clean):
        return "fail", "ruff reports violations"
    if not reliable and (summary := _summary_lines(clean)):
        return summary
    cv = _cargo_verdict(clean, cargo)
    if cv is not None and cv[0] == "fail":
        return cv
    if "no-verdict" in ruff_modes:
        return "unknown", "Ruff option does not verify that the files are lint-clean"
    tv = _test_verdict(clean, exit_code or 0, runner) if runner in {"pytest", "unittest", "node"} and clean else None
    if tv is not None and tv[0] == "fail":
        return tv
    known = _known_final_summary(runner, clean, lines) if output_complete else None
    if reliable:
        if cv is not None:
            return cv
        if known and tv is not None and tv[0] == "pass":
            return tv
        if runner in {None, "tsc", "vite"} and (
                _reported_failure("pytest", clean, lines) or _reported_failure("unittest", clean, lines)
                or _NODE_FAILED_COUNT.search(clean)):
            # A wrapper (`bash run_tests.sh`, `python run.py`) whose test run failed but which exits 0 itself, for
            # example through `| tee` (such a run was a PASSED receipt and was reused).
            return "unknown", "exit 0, but the output reports failed tests"
        return "pass", "exit 0 and Ruff clean report" if report_needed else "exit 0"
    if known:
        if tv is None:
            return "pass", known
        if tv[0] == "pass":
            return tv
    # A recognized pytest transcript without a terminal line is stronger evidence than an arbitrary
    # stdout string. A filtered or truncated capture cannot establish that the summary was missing.
    if (runner == "pytest" and output_complete and trusted and exit_reliable(cmd)
            and _PYTEST_PROGRESS.search(clean) and not any(_PYTEST_TERMINAL.fullmatch(line) for line in lines)):
        return "unknown", NO_FINAL_SUMMARY
    if tv is not None and tv[0] == "unknown":
        return tv
    return "unknown", _NO_RELIABLE_EVIDENCE

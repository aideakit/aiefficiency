"""Audit 02.12.2026 (F-08 and the same risk elsewhere on the hook path): shell-command and tool-output patterns
must take linear time, and the rewritten patterns must accept exactly what the 1.4.5 patterns accepted."""

import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

from conftest import run_hook_process

from aiefficiency import classify, events

SRC = Path(__file__).resolve().parents[1] / "src"

# The 1.4.5 patterns, kept verbatim as the reference for the equivalence checks below.
OLD_VALUE = r"(?:\"(?:[^\"`$\\]|\\.|\$(?!\())*\"|'[^']*'|[^\s\"'`$();|&<>]*(?:\$\{?\w+\}?[^\s\"'`$();|&<>]*)*)"
OLD_SETUP = [re.compile(p, re.IGNORECASE) for p in (
    r"^\$env:[A-Za-z_]\w*\s*=\s*" + OLD_VALUE + r"$",
    r"^(?:export\s+)?[A-Za-z_]\w*=" + OLD_VALUE + r"(?:\s+[A-Za-z_]\w*=" + OLD_VALUE + r")*$",
    r"^mkdir\s+-p\s+" + OLD_VALUE + r"$",
)]
OLD_ECHO_SUFFIX = re.compile(
    r"(?:\s*(?:;|&&)\s*(?:echo|printf|write-output|write-host)\b(?:(?!\$\()[^;|&<>`])*)+\s*$",
    re.IGNORECASE,
)
OLD_TRUNCATED = re.compile(r"(?im)^\s*(?:\[\.\.\. .*cut|.*output (?:was )?truncated|…\d+ tokens truncated…)")


def _timed_in_child(code: str, timeout: float = 10.0) -> float:
    """Run a snippet in a child process (a regression would otherwise hang the test session) and return its ms."""
    script = f"import sys, time\nsys.path.insert(0, {str(SRC)!r})\n{code}\n"
    res = subprocess.run([sys.executable, "-I", "-B", "-c", script], capture_output=True, text=True,
                         timeout=timeout, check=True)
    return float(res.stdout.strip().splitlines()[-1])


def test_env_prefix_with_twelve_variable_references_parses_in_under_10_ms():
    code = (
        "from aiefficiency import classify\n"
        "value = ':'.join(['$PYTHONPATH'] + [f'$PROJECT_ROOT/d{i}' for i in range(11)])\n"
        "cmd = f'PYTHONPATH={value} python -m pytest -q'\n"
        "assert value.count('$') == 12\n"
        "best = 1e9\n"
        "for _ in range(5):\n"
        "    t = time.perf_counter()\n"
        "    classify._is_setup(cmd)\n"
        "    classify.is_verification(cmd)\n"
        "    best = min(best, (time.perf_counter() - t) * 1000)\n"
        "print(best)\n"
    )
    assert _timed_in_child(code) < 10


def test_many_echo_suffixes_after_a_failing_tail_parse_in_under_10_ms():
    code = (
        "from aiefficiency import classify\n"
        "cmd = 'pytest -q' + ' ; echo a ' * 24 + '| x'\n"
        "best = 1e9\n"
        "for _ in range(5):\n"
        "    t = time.perf_counter()\n"
        "    classify.is_verification(cmd)\n"
        "    classify.command_key(cmd)\n"
        "    best = min(best, (time.perf_counter() - t) * 1000)\n"
        "print(best)\n"
    )
    assert _timed_in_child(code) < 10


def test_whitespace_heavy_tool_output_is_scanned_in_linear_time():
    code = (
        "from aiefficiency import events\n"
        "texts = ['\\n' * 200_000 + 'x', (' ' * 200 + '\\n') * 1000]\n"
        "best = 1e9\n"
        "for _ in range(3):\n"
        "    t = time.perf_counter()\n"
        "    for text in texts:\n"
        "        ev = events.from_payload({'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',\n"
        "                                  'tool_input': {'command': 'pytest'},\n"
        "                                  'tool_response': {'stdout': text, 'stderr': ''}}, 'claude')\n"
        "        assert ev.output_complete\n"
        "    best = min(best, (time.perf_counter() - t) * 1000)\n"
        "print(best)\n"
    )
    assert _timed_in_child(code) < 100


def test_full_hook_process_on_twelve_variable_references_stays_fast(isolated_state, git_project):
    value = ":".join(["$PYTHONPATH"] + [f"$PROJECT_ROOT/d{i}" for i in range(11)])
    cmd = f"PYTHONPATH={value} python -m pytest -q"
    env = {**os.environ, "AIEFF_STATE_DIR": str(isolated_state)}
    base = {"session_id": "s-regex", "cwd": str(git_project), "tool_name": "Bash", "tool_use_id": "t1",
            "tool_input": {"command": cmd}}
    for payload in ({**base, "hook_event_name": "PreToolUse"},
                    {**base, "hook_event_name": "PostToolUse", "duration_ms": 1000,
                     "tool_response": {"stdout": "3 passed in 1.00s", "stderr": "", "interrupted": False}}):
        started = time.perf_counter()
        res = run_hook_process(payload, env)
        elapsed = time.perf_counter() - started
        assert res.returncode == 0
        assert elapsed < 3.0, (payload["hook_event_name"], elapsed)
    assert not (isolated_state / "errors.log").exists()


# --- equivalence with the 1.4.5 patterns -----------------------------------------------------------------------

_SETUP_TOKENS = ["$", "$", "{", "}", "A", "b", "_", "1", ":", "/", " ", "  ", "=", "\"", "'", "(", ")", "`", "\\",
                 "x", "export ", "$env:", "mkdir -p ", "PATH=", "N2=", ";", "|", "&", "<", ">", "\t", "\n", "-", ".",
                 "$(", "${", "\\\"", "é"]


def _random_setup(rng: random.Random) -> str:
    head = rng.choice(["", "", "export ", "$env:", "mkdir -p ", "PATH=", "$ENV:Name = ", "A=", "export B="])
    body = "".join(rng.choice(_SETUP_TOKENS) for _ in range(rng.randint(0, 12)))
    return head + body


def test_setup_patterns_accept_exactly_what_the_old_patterns_accepted():
    rng = random.Random(20261202)
    samples = [_random_setup(rng) for _ in range(30_000)]
    samples += [
        "PYTHONPATH=src", "export PYTHONPATH=$PWD/src", "PYTHONPATH=$PYTHONPATH:${HOME}/x A=1 B='two words'",
        "$env:PYTHONPATH = 'src'", "$env:PYTHONPATH=\"$PWD\\src\"", "$env:X = \"$(Get-Date)\"", "A=$(pwd)",
        "mkdir -p out/reports", "mkdir -p $TMP/x", "mkdir -p \"$OUT\"", "A=${B}c${D}e", "A=$", "A=${}", "A=$1x",
        "PYTHONPATH=$PYTHONPATH:$PROJECT_ROOT/d0 python -m pytest -q", "A=1\n", "A=x\nB=y", "A=`pwd`",
    ]
    checked = 0
    for text in samples:
        if text.count("$") > 6:
            continue  # the old pattern is exponential there; equivalence is checked where it still finishes
        old = [bool(p.match(text)) for p in OLD_SETUP]
        new = [bool(p.match(text)) for p in classify._SETUP]
        assert old == new, text
        checked += 1
    assert checked > 25_000


def test_echo_suffix_removal_is_unchanged():
    rng = random.Random(4)
    tokens = ["; ", ";", " ; ", "&& ", "&&", "echo", "printf", "Write-Host", " ", "  ", "a", "EXIT=$?", "$(", "$", "|",
              "\n", ">", "<", "&", "`", "x", "\t", "pytest -q", "\"q\""]
    samples = ["pytest -q; echo EXIT=$?", "pytest -q && echo done ; echo $(date)", "pytest -q | tail -5; echo x",
               "ruff check . ; Write-Output \"exit $LASTEXITCODE\"  "]
    samples += ["".join(rng.choice(tokens) for _ in range(rng.randint(0, 14))) for _ in range(30_000)]
    for text in samples:
        if text.count(";") + text.count("&&") > 8:
            continue
        assert OLD_ECHO_SUFFIX.sub("", text) == classify._ECHO_SUFFIX.sub("", text), text


def test_truncation_marker_detection_is_unchanged():
    rng = random.Random(7)
    tokens = ["\n", "\r\n", " ", "\t", "[... ", "cut", "output truncated", "output was truncated", "…12 tokens truncated…",
              "x", "Output", "\f", "\v", " ", "[", "\u2028", "\x1c"]
    samples = ["[... 120 lines cut ...]\nend", "  … output truncated", "\n\n   …3 tokens truncated…", "ok\n"]
    samples += ["".join(rng.choice(tokens) for _ in range(rng.randint(0, 12))) for _ in range(30_000)]
    for text in samples:
        assert bool(OLD_TRUNCATED.search(text)) == bool(events._TRUNCATED.search(text)), repr(text)


OLD_PARTS = re.compile(r"\s*(?:&&|\|\||;|\n)\s*")
OLD_WINDOW_PIPE = re.compile(
    r"(?:\s*2>&1)?(?:\s*\|\s*(?:(?:tail|head)(?:\s+(?:-n\s*|-)?\d+)?"
    r"|(?:select-object|select)\s+-(?:last|first)\s+\d+))\s*$", re.IGNORECASE
)


def test_long_blank_runs_in_a_command_parse_in_linear_time():
    code = (
        "from aiefficiency import classify\n"
        "cmds = ['pytest ' + ' ' * 20_000 + 'x', 'pytest -q' + ' ' * 20_000 + '| tail -5',\n"
        "        'ruff check .' + ' ' * 20_000 + '; echo done']\n"
        "best = 1e9\n"
        "for _ in range(3):\n"
        "    t = time.perf_counter()\n"
        "    for cmd in cmds:\n"
        "        classify.is_verification(cmd)\n"
        "        classify.command_key(cmd)\n"
        "    best = min(best, (time.perf_counter() - t) * 1000)\n"
        "print(best)\n"
    )
    assert _timed_in_child(code) < 100


def test_part_split_and_output_window_are_unchanged():
    rng = random.Random(11)
    tokens = [" ", "  ", "\t", "\n", ";", "&&", "||", "|", "&", "a", "pytest -q", "tail", "head -n 5", "-5", "2>&1",
              "Select-Object -Last 3", "select -first 2", "x", "\r", "\x0b", "é"]
    samples = ["pytest -q | tail -5", "a && b ; c", "a\n\n;b", "a && \n && b", "pytest  2>&1 |  head -n3  "]
    samples += ["".join(rng.choice(tokens) for _ in range(rng.randint(0, 14))) for _ in range(30_000)]
    for text in samples:
        old_parts = [p for p in (part.strip() for part in OLD_PARTS.split(text)) if p]
        new_parts = [p for p in (part.strip() for part in classify._PARTS.split(text)) if p]
        assert old_parts == new_parts, repr(text)
        old, new = OLD_WINDOW_PIPE.search(text), classify._WINDOW_PIPE.search(text)
        assert (old and old.span()) == (new and new.span()), repr(text)

"""Release 1.9.9: an ordinary command's hook imports neither json nor re.

`import json` imports re; re with enum, functools and collections cost about 12 ms of the 50 ms a hook process takes
for an ordinary command, while the rest of the early path costs about 4 ms (whole-process timings). The
payload is decoded by the builtin `_json` scanner (_fastjson), and the event parser reads an identifier, the Codex
output header and a wall time without a regular expression. Each replacement is compared here with the expression it
replaced. The import test fails on 1.9.8."""

import json
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from aiefficiency import _fastjson, events, runtime_launch

SRC = Path(__file__).resolve().parents[1] / "src"
SLOW = ("re", "json", "enum", "sqlite3", "pathlib", "aiefficiency.detectors", "aiefficiency.store")

# The probe prints with repr: importing json in it would hide what the hook imported.
_PROBE = r"""
import sys
sys.path.insert(0, sys.argv[1])
from aiefficiency import hook
out, action = hook.run(sys.argv[2], "", sys.stdin.read())
print(repr((action, out, [m for m in sys.argv[3].split(",") if m in sys.modules])))
"""

OLD_ID = re.compile(r"[\w.:-]{1,192}", re.ASCII)
OLD_HEADER = re.compile(
    r"\AChunk ID: [^\r\n]+\r?\nWall time: ([^\r\n]+)\r?\n"
    r"Process exited with code (-?\d+)\r?\n"
    r"(?:Original token count: \d+\r?\n)?(?:Final output|Output):(?:\r?\n|\Z)"
)
OLD_PENDING = re.compile(
    r"\AChunk ID: [^\r\n]+\r?\nWall time: [^\r\n]+\r?\nProcess running with session ID \d+(?:\r?\n|\Z)"
)
OLD_SECONDS = re.compile(r"(\d{1,8}(?:\.\d{1,9})?) seconds?")
OLD_FAILURE = re.compile(r"\AExit code:?\s*(-?\d+)(?:\r?\n|\Z)")


def _probe(client, payload, env):
    res = subprocess.run([sys.executable, "-I", "-B", "-c", _PROBE, str(SRC), client, ",".join(SLOW)],
                         input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60, check=False)
    assert res.returncode == 0, res.stderr
    return eval(res.stdout)  # the probe's own repr of strings, None and lists


@pytest.fixture
def hook_env(isolated_state):
    import os

    env = {**os.environ, "AIEFF_HOME": str(isolated_state.parent), "AIEFF_STATE_DIR": str(isolated_state),
           "AIEFF_SAMPLE_EVERY": "0"}
    env.pop("AIEFF_MEASURE_EARLY", None)
    return env


def _event(project, name, command, **extra):
    return {"session_id": "s-199", "transcript_path": "", "cwd": str(project), "hook_event_name": name,
            "tool_name": "Bash", "tool_use_id": "t-199", "tool_input": {"command": command}, **extra}


CODEX_OUTPUT = "Chunk ID: a1\nWall time: 0.1 seconds\nProcess exited with code 0\nOriginal token count: 3\nOutput:\nx\n"


@pytest.mark.parametrize("kind", ["pre", "post", "codex-pre", "codex-post", "lesson-words"])
def test_an_ordinary_command_hook_imports_neither_json_nor_re(git_project, isolated_state, hook_env, kind):
    client = "codex" if kind.startswith("codex") else "claude"
    if kind in ("pre", "codex-pre"):
        payload, expected = _event(git_project, "PreToolUse", "ls -la"), "not-verification"
    elif kind == "post":
        payload = _event(git_project, "PostToolUse", "ls -la", duration_ms=20,
                         tool_response={"stdout": "a\nb\n", "stderr": "", "interrupted": False})
        expected = "ordinary-post"
    elif kind == "codex-post":
        payload = {**_event(git_project, "PostToolUse", "ls"), "turn_id": "1", "tool_response": CODEX_OUTPUT}
        expected = "ordinary-post"
    else:  # the screen reads lesson-words.json on every pre event; the first call writes it from the lesson file
        lesson_file = isolated_state.parent / "knowledge" / "lessons.jsonl"
        lesson_file.parent.mkdir(parents=True, exist_ok=True)
        lesson_file.write_text("", encoding="utf-8")
        payload, expected = _event(git_project, "PreToolUse", "git status"), "not-verification"
        _probe(client, payload, hook_env)
        assert (isolated_state / "lesson-words.json").is_file()
    action, out, loaded = _probe(client, payload, hook_env)
    assert (action, out, loaded) == (expected, None, [])


def test_a_check_still_reaches_the_full_path(git_project, hook_env):
    action, _out, loaded = _probe("claude", _event(git_project, "PreToolUse", "python -m pytest -q"), hook_env)
    assert action != "not-verification" and "aiefficiency.detectors" in loaded


JSON_TEXTS = [
    '{}', ' \t\r\n{"a": 1}\n', '{"a": [1, -2.5e3, true, false, null, "x\\u00e9\\ud83d\\ude00"], "b": {"c": {}}}',
    '{"a": 1, "a": 2}', '{"n": NaN, "i": Infinity, "m": -Infinity}', '{"big": 123456789012345678901234567890}',
    '{"a": "tab\\there"}', '{"a": 1} x', '{"a": }', '{"a": "line\nbreak"}', '{', '', '   ', '[1, 2]', '"text"', '12',
    'null', '\ufeff{"a": 1}', '\u00a0{"a": 1}', '{"a": 1}\u00a0', "{'a': 1}", '{"a": 1,}', '{"a": 01}',
    '{"a": "\\x"}', '{"a": "\ud800"}', '{"k": ' + "[" * 50 + "]" * 50 + "}",
]


@pytest.mark.parametrize("load", [_fastjson.loads, runtime_launch._loads], ids=["release", "launcher"])
@pytest.mark.parametrize("text", JSON_TEXTS)
def test_the_short_loader_gives_what_json_loads_gives(load, text):
    try:
        expected = json.loads(text)
    except ValueError as exc:
        with pytest.raises(type(exc)) as got:
            load(text)
        assert str(got.value) == str(exc)
        return
    assert repr(load(text)) == repr(expected)  # repr: nan is not equal to itself


def test_the_short_loader_passes_other_types_to_json_loads():
    assert _fastjson.loads(b'{"a": 1}') == {"a": 1}
    assert _fastjson.loads('{"a": 1}'.encode("utf-16")) == {"a": 1}
    with pytest.raises(TypeError):
        _fastjson.loads(None)


def test_an_identifier_is_what_the_expression_accepted():
    values = ["", "a", "unknown", "a" * 192, "a" * 193, "s-1:2.x_Y", "a b", "a\n", "é", "٣", "a/b", "A-Z_0.9:", 7, None]
    rng = random.Random(199)
    values += ["".join(rng.choice("ab_.:-9 \n/é") for _ in range(rng.randint(1, 6))) for _ in range(500)]
    for value in values:
        old = value if isinstance(value, str) and OLD_ID.fullmatch(value) and value != "unknown" else None
        assert events.identifier(value) == old, repr(value)


def _mutations(rng, base, extra):
    """`base` with random characters removed, replaced and inserted, so the lines break in every place."""
    alphabet = sorted(set(base)) + list(extra)
    for _ in range(4000):
        chars = list(base)
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(chars) + 1)
            pick = rng.random()
            if pick < 0.4 and at < len(chars):
                del chars[at]
            elif pick < 0.7 and at < len(chars):
                chars[at] = rng.choice(alphabet)
            else:
                chars.insert(at, rng.choice(alphabet))
        yield "".join(chars)


HEADERS = [
    CODEX_OUTPUT, CODEX_OUTPUT.replace("\n", "\r\n"), "Chunk ID: a\nWall time: 1 second\nProcess exited with code -1\nOutput:",
    "Chunk ID: a\nWall time: 12.5 seconds\nProcess exited with code 137\nFinal output:\nrest",
    "Chunk ID: a\nWall time: 3 seconds\nProcess running with session ID 42\n", "Chunk ID: a\nWall time: x\nProcess running with session ID 7",
    "Chunk ID: a\nWall time: 0.1 seconds\nProcess exited with code 0\nOriginal token count: 3\nOriginal token count: 4\nOutput:\n",
    "Chunk ID: a\nWall time: 0.1 seconds\nProcess exited with code ٣\nOutput:\n", "Chunk ID: \nWall time: 1\n", "",
    "Chunk ID: a\rb\nWall time: 1 seconds\nProcess exited with code 0\nOutput:\n", "Exit code 1", "Exit code: -2\nboom", "Exit code:\n 3\n",
    "Exit code x", "exit code 1",
]


def test_the_codex_header_reader_matches_the_expressions():
    rng = random.Random(1999)
    texts = list(HEADERS)
    for base in HEADERS[:8]:
        texts.extend(_mutations(rng, base, "\r\n -:٣9x"))
    matched = 0
    for text in texts:
        old = OLD_HEADER.match(text)
        expected = (old.group(1), old.group(2), old.end()) if old else None
        assert events.codex_header(text) == expected, repr(text)
        assert events.codex_pending(text) == bool(OLD_PENDING.match(text)), repr(text)
        failure = OLD_FAILURE.match(text)
        code = int(old.group(2)) if old else int(failure.group(1)) if failure else None
        assert events.parse_exit_code(text) == code, repr(text)
        matched += bool(old) + bool(OLD_PENDING.match(text))
    assert matched > 500  # the generated text exercises the accepting side too


def test_the_wall_time_reader_matches_the_expression():
    rng = random.Random(19990)
    walls = ["1 second", "1 seconds", "0.5 seconds", "12345678 seconds", "123456789 seconds", "1.123456789 seconds",
             "1.1234567890 seconds", "1. seconds", ".5 seconds", "1.2.3 seconds", "1 secondss", " 1 seconds", "1  seconds",
             "٣ seconds", "1 second\n", "", " seconds", "seconds", "1.5 second", "-1 seconds", "1e3 seconds"]
    walls += ["".join(rng.choice("0129. secondsx٣") for _ in range(rng.randint(0, 14))) for _ in range(3000)]
    walls += [f"{rng.choice(['7', '0.25', '12.', '.5', '٣.٣'])}{rng.choice([' second', ' seconds', ' sec', 'seconds'])}"
              for _ in range(200)]
    for wall in walls:
        old = OLD_SECONDS.fullmatch(wall)
        assert events.wall_seconds(wall) == (old.group(1) if old else None), repr(wall)


def test_the_truncation_reader_matches_the_expression():
    rng = random.Random(199900)
    texts = ["", "ok", "[... 12 lines cut", "  [... CUT here", "x [... cut", "[...cut", "Output was truncated", "OUTPUT TRUNCATED",
             "output  truncated", "…12 tokens truncated…", "...12 tokens truncated...", "truncated", "execute cut", "a\n\t[... x cut\nb",
             "the output was\ntruncated", "[... \ncut"]
    words = ["[... ", "cut", "CUT", "output ", "Output ", "was ", "truncated", "TRUNCATED", "…", "tokens ", "12 ", "\n", " ", "x", "\t"]
    texts += ["".join(rng.choice(words) for _ in range(rng.randint(1, 7))) for _ in range(4000)]
    hits = 0
    for text in texts:
        old = events._TRUNCATED.search(text) is not None
        assert events.output_truncated(text) == old, repr(text)
        hits += old
    assert hits > 200


def test_a_codex_post_event_keeps_its_exit_code_duration_and_output(git_project):
    payload = {**_event(git_project, "PostToolUse", "ls"), "tool_response": CODEX_OUTPUT}
    ev = events.from_payload(payload, "codex", "post")
    assert (ev.exit_code, ev.duration_ms, ev.duration_source, ev.response_text, ev.output_complete) == (
        0, 100, "client_wall", "x\n", True)
    pending = {**payload, "tool_response": "Chunk ID: a\nWall time: 3 seconds\nProcess running with session ID 42\n"}
    ev = events.from_payload(pending, "codex", "post")
    assert (ev.exit_code, ev.output_complete) == (None, False)


def _old_move_targets(text):
    """screen._move_targets as in 1.9.8: the expressions decide on every text that holds a hint."""
    from aiefficiency import screen

    if not any(word in text.casefold() for word in screen._MOVE_HINTS):
        return []
    move_re, move_flag_re, dir_opt_re, target_re = screen._move_patterns()
    targets, pushed = [], False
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
        target = screen._readable(found.group(0)) if found else None
        if target is None:
            return "unknown"
        targets.append(target)
    for m in dir_opt_re.finditer(text):
        target = screen._readable(m.group("target"))
        if target is None:
            return "unknown"
        targets.append(target)
    return "unknown" if len(targets) > screen._MAX_MOVES else targets


def test_the_move_pre_check_never_changes_the_folders_read():
    from aiefficiency import screen

    rng = random.Random(1999000)
    words = ["cd", "CD", "chdir", "pushd", "Push-Location", "Set-Location", "sl", "SL", "popd", "Pop-Location", "-C", "-c",
             "--cwd", "--directory", "--Directory", "=", " ", "  ", "\t", "\n", ";", "&&", "|", "(", ")", "{", "}", "x", "E:/a b",
             '"E:/a b"', "'d'", "/d", "-Path", "-LiteralPath:", "Get-Content", "also", "abcd", "git", "\u017fl", "\u212a",
             "\u00df", "\u00a0", "\u2003", "$X", "-", "~", "..", "ls"]
    texts = ["Get-Content a.txt", "Get-ChildItem -Recurse", "grep -c x f", "aieff slot", "echo also abcd", "cd /e/x && ls",
             "git -C E:/x status", "pushd a; popd", "popd", "cd", "(cd x)", "{sl y}", "x;cd z", "cd\u00a0x", "\u017fl x",
             "uv --directory=E:/x run", "tool --cwd E:/x", "a\ncd b", "xcd y", "cd.exe x", "set-location -Path E:/q",
             "git -C\tE:/x status", "git -C = E:/x", "x-C y", "x_-C y", "é-C y", "(-C y", "-C", "-C=", "--cwd", "a --cwd\nb"]
    texts += ["".join(rng.choice(words) for _ in range(rng.randint(1, 8))) for _ in range(6000)]
    moved = 0
    for text in texts:
        expected = _old_move_targets(text)
        assert screen._move_targets(text) == expected, repr(text)
        moved += bool(expected)
    assert moved > 500
    for ch in map(chr, range(sys.maxunicode + 1)):  # what _may_move reads by hand
        assert ch.isspace() == bool(re.fullmatch(r"\s", ch)), hex(ord(ch))
        assert (ch.isalnum() or ch == "_") == bool(re.fullmatch(r"\w", ch)), hex(ord(ch))


@pytest.mark.parametrize("command", ["Get-Content a.txt", "Get-ChildItem -Recurse", "grep -c x notes.txt", "echo also abcd"])
def test_a_command_that_only_looks_like_a_move_imports_no_re(git_project, hook_env, command):
    action, out, loaded = _probe("codex", _event(git_project, "PreToolUse", command), hook_env)
    assert (action, out, loaded) == ("not-verification", None, [])

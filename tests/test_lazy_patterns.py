"""1.9.8 hook cost: module-level regular expressions compile on first use, not when a hook process imports the module."""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from aiefficiency import _lazy
from aiefficiency._lazy import lazy_pattern

SRC = Path(__file__).resolve().parents[1] / "src"
HOOK_PATH_MODULES = (
    "classify", "detectors", "verdict", "redact", "results", "checkrun", "events", "config", "project_receipts",
)

CASES = [
    (r"(?P<word>[a-z]+)(\d+)", 0, "xx abc123 de45"),
    (r"^fail\b", re.MULTILINE, "ok\nfail 1\nfail"),
    (r"TEST\s+(\w+)", re.IGNORECASE | re.DOTALL, "a test  one\ntest two"),
    (r"\d", re.ASCII, "a1b22"),
    (r"", 0, "abc"),
]


@pytest.mark.parametrize(("pattern", "flags", "text"), CASES)
def test_behaves_like_the_compiled_pattern(pattern, flags, text):
    lazy, real = lazy_pattern(pattern, flags), re.compile(pattern, flags)
    assert lazy.pattern == real.pattern
    assert lazy.flags == real.flags and lazy.groups == real.groups and dict(lazy.groupindex) == dict(real.groupindex)
    for name in ("search", "match", "fullmatch"):
        got, want = getattr(lazy, name)(text), getattr(real, name)(text)
        assert (got and (got.span(), got.groups())) == (want and (want.span(), want.groups()))
    assert [m.span() for m in lazy.finditer(text)] == [m.span() for m in real.finditer(text)]
    assert lazy.findall(text) == real.findall(text)
    assert lazy.sub("#", text) == real.sub("#", text)
    assert lazy.subn("#", text, count=1) == real.subn("#", text, count=1)
    assert lazy.split(text) == real.split(text)
    assert [m and m.span() for m in (lazy.search(text, 1),)] == [m and m.span() for m in (real.search(text, 1),)]


def test_compiles_on_first_use_and_only_once(monkeypatch):
    calls = []
    real_compile = re.compile
    monkeypatch.setattr(re, "compile", lambda *a, **k: calls.append(a) or real_compile(*a, **k))
    pat = lazy_pattern(r"a+b", re.IGNORECASE)
    assert pat.pattern == "a+b" and calls == []  # an f-string that builds a larger pattern does not compile it
    assert repr(pat) == "lazy_pattern('a+b', re.IGNORECASE)"
    assert pat.search("xAAB") and len(calls) == 1
    assert pat.match("aab") and pat.findall("ab AB") == ["ab", "AB"] and pat.flags & re.IGNORECASE
    assert len(calls) == 1


def test_unknown_and_private_attributes_do_not_compile_or_recurse(monkeypatch):
    calls = []
    real_compile = re.compile
    monkeypatch.setattr(re, "compile", lambda *a, **k: calls.append(a) or real_compile(*a, **k))
    pat = lazy_pattern("x")
    assert not hasattr(pat, "__len__") and not hasattr(pat, "_nothing") and calls == []
    copied = copy.copy(pat)
    assert copied.pattern == "x" and calls == []
    with pytest.raises(AttributeError):
        pat.no_such_method  # noqa: B018 - compiles, then the compiled pattern refuses
    clone = copy.deepcopy(pat)  # a copy made after the first use keeps working
    assert clone.search("axb")


def test_the_proxy_is_not_a_re_pattern():
    # Documented limit: the object itself is not a re.Pattern; a module that hands a pattern to re.sub keeps re.compile.
    assert not isinstance(lazy_pattern("x"), re.Pattern)


def _module_level_compiles(module: str) -> list[str]:
    tree = ast.parse((SRC / "aiefficiency" / f"{module}.py").read_text(encoding="utf-8"))
    found = []
    for node in tree.body:
        for sub in ast.walk(node) if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else ():
            if isinstance(sub, ast.Call) and ast.unparse(sub.func) == "re.compile":
                found.append(f"{module}.py:{sub.lineno}")
    return found


@pytest.mark.parametrize("module", HOOK_PATH_MODULES)
def test_hook_path_modules_have_no_eager_module_level_compile(module):
    assert _module_level_compiles(module) == []


def test_importing_the_hook_path_modules_compiles_no_pattern_of_their_own():
    probe = (
        "import json, re, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import aiefficiency  # noqa: F401\n"
        "calls = []\n"
        "real = re.compile\n"
        "def counting(*a, **k):\n"
        "    if sys._getframe(1).f_globals.get('__name__', '').startswith('aiefficiency'):\n"
        "        calls.append(str(a[0])[:60])\n"
        "    return real(*a, **k)\n"
        "re.compile = counting\n"
        "import importlib\n"
        "for m in sys.argv[2:]:\n"
        "    importlib.import_module('aiefficiency.' + m)\n"
        "print(json.dumps(calls))\n"
    )
    res = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(SRC), *HOOK_PATH_MODULES], capture_output=True,
                         text=True, timeout=60, check=False)
    assert res.returncode == 0, res.stderr
    compiled_at_import = json.loads(res.stdout)
    assert compiled_at_import == [], compiled_at_import


def test_the_helper_is_exported_next_to_lazy_module():
    assert _lazy.lazy_pattern is lazy_pattern and callable(_lazy.lazy_module)


@pytest.mark.parametrize(
    ("module", "absent"),
    [
        ("signals", ("aiefficiency.results", "xml.etree.ElementTree", "ast", "dataclasses")),
        ("results", ("xml.etree.ElementTree",)),
        ("lessons", ("secrets",)),
        ("fingerprint", ("urllib.parse", "ipaddress")),
    ],
)
def test_modules_load_their_rare_branch_imports_on_first_use(module, absent):
    probe = (
        "import importlib, json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "importlib.import_module('aiefficiency.' + sys.argv[2])\n"
        "print(json.dumps([m for m in sys.argv[3:] if m in sys.modules]))\n"
    )
    res = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(SRC), module, *absent], capture_output=True,
                         text=True, timeout=60, check=False)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == []


def test_signals_repo_helpers_call_results_on_first_use(git_project):
    from aiefficiency import results, signals

    assert signals.repo_common_dir(str(git_project)) == results.repo_common_dir(str(git_project))
    assert signals.repo_info(str(git_project)) == results.repo_info(str(git_project))


def test_a_pre_check_hook_for_an_ordinary_runner_does_not_load_results_or_project_receipts(git_project, tmp_path):
    """A pytest command is a check, so the hook takes the full path (state, fingerprint, stale-check question); it still
    needs neither the JUnit reader (results: ast, xml, dataclasses) nor the project runner's receipts."""
    probe = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from aiefficiency import hook\n"
        "out, action = hook.run('claude', 'pre', sys.argv[2])\n"
        "print(json.dumps({'action': action, 'loaded': [m for m in sys.argv[3:] if m in sys.modules]}))\n"
    )
    payload = {"session_id": "s-lazy", "transcript_path": "", "cwd": str(git_project), "hook_event_name": "PreToolUse",
               "tool_name": "Bash", "tool_use_id": "t-lazy", "tool_input": {"command": "uv run pytest -q tests/test_x.py"}}
    env = {**os.environ, "AIEFF_HOME": str(tmp_path), "AIEFF_STATE_DIR": str(tmp_path / "state"),
           "AIEFF_SAMPLE_EVERY": "0", "AIEFF_BACKUP": "0", "AIEFF_SPEED_AGENT": "0"}
    env.pop("AIEFF_DISABLE", None)
    res = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, str(SRC), json.dumps(payload), "aiefficiency.signals",
         "aiefficiency.results", "aiefficiency.project_receipts", "xml.etree.ElementTree"],
        capture_output=True, text=True, env=env, timeout=60, check=False)
    assert res.returncode == 0, res.stderr
    got = json.loads(res.stdout)
    assert "aiefficiency.signals" in got["loaded"], got  # the full path ran
    assert got["action"] != "ordinary-post" and "aiefficiency.results" not in got["loaded"], got
    assert "aiefficiency.project_receipts" not in got["loaded"] and "xml.etree.ElementTree" not in got["loaded"], got

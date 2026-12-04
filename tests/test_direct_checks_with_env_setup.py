"""Checks run directly with environment setup (27.11.2026): the hooks did not record them.

Of about 20 check runs in that session (main agent and three subagents) only 4 were recorded: every other command
carried a setup step (`$env:NAME='...'`, `NAME=...`, `export NAME=...`, `mkdir -p "$W"`) that the classifier took
for a side effect, or ran a test file directly (`python test_x.py`). The final check mixed in searches and other
steps, so nothing was recorded and nothing said so. Each test failed before the fix (1.2.5)."""

import shutil
import subprocess

import pytest
from conftest import Agent, context, denied

from aiefficiency import classify

# Shapes taken from real session journals (paths changed).
PS_SUBAGENT = ("cd C:/work/tools; $env:TOOLS_PYTHON='C:/Python313/pythonw.exe'; "
               "node --test reporting/mermaid.test.cjs 2>&1 | Select-Object -Last 12")
BASH_MAIN = ('cd C:/work/tools && W="C:/work/tmp/t/ws-agent"; mkdir -p "$W"; TOOLS_TEST_WORKSPACE="$W" '
             "TOOLS_PYTHON=C:/Python313/pythonw.exe node --test agent/cli-probe.test.cjs 2>&1 | tail -15")
EXPORT_FORM = 'T=C:/work/tmp/t; export TOOLS_TEST_WORKSPACE="$T/ws" TOOLS_PYTHON=C:/p/pythonw.exe; node --test a.test.cjs'
DIRECT_FILE = ('cd C:/work/tools/ChangeCheck && TOOLS_TEST_WORKSPACE="C:/work/tmp/t/pytest-dup" '
               "C:/Python313/python.exe -I -B test_python_test_duplicates.py -v 2>&1")
FINAL_MIXED = ('cd C:/work/tools && T=C:/work/tmp/t; W="$T/ws-final"; mkdir -p "$W"; export TOOLS_TEST_WORKSPACE="$W"; '
               'node --test validation/package.test.cjs agent/regression.test.cjs > "$T/final-node-tests.txt" 2>&1; '
               'rg -n "duration_ms" "$T/final-node-tests.txt"')


def test_environment_setup_does_not_hide_a_check():
    for cmd in (PS_SUBAGENT, BASH_MAIN, EXPORT_FORM):
        assert classify.is_verification(cmd), cmd


def test_test_file_run_directly_is_a_check():
    assert classify.is_verification(DIRECT_FILE)
    assert classify.is_verification("py -3 tests/test_api.py")
    assert classify.is_verification("python invoice/core_test.py")
    assert not classify.is_verification("python tools/make_report.py")
    assert not classify.is_verification("cat tests/test_api.py")


def test_real_side_effects_still_make_a_command_no_check():
    assert not classify.is_verification('W=build; rm -rf "$W"; npm test')
    assert not classify.is_verification("mkdir build; npm test")            # without -p it can fail: a real step
    assert not classify.is_verification("A=1; cd sub && npm test")          # a cd in the middle moves the check
    assert not classify.is_verification("$env:X = $(Remove-Item -Recurse out); npm test")  # a command inside
    assert not classify.is_verification('X="$(rm -rf out)"; npm test')
    assert not classify.is_verification("A=1; B=2")                         # setup alone is no check


def test_contains_check_names_the_check_part():
    assert classify.contains_check(FINAL_MIXED).startswith("node --test validation/package.test.cjs")
    assert classify.contains_check("git status; rg foo") == ""
    assert classify.contains_check('aieff run -- node --test a.test.cjs; rg x') == ""
    # aieff through a variable (seen live 27.11 16:39): its own receipt, no hook record and no note
    via_var = 'P=python; A="$P -I -B C:/Tools/AIEFFICIENCY/runtime/aieff.py"; $A run -- "$P" -m unittest discover -s tests | head -2'
    assert classify.contains_check(via_var) == "" and not classify.is_verification(via_var)


def test_powershell_subagent_check_is_recorded_as_history(project):
    from aiefficiency import store

    node = shutil.which("node")
    if not node:
        pytest.skip("Node fixture runner unavailable")
    reporting = project / "reporting"
    reporting.mkdir()
    sample = reporting / "mermaid.test.cjs"
    sample.write_text("require('node:test')('fixture', () => {});\n", encoding="utf-8")
    result = subprocess.run([node, "--test", "--test-reporter=spec", str(sample)], check=True, capture_output=True,
                            encoding="utf-8")
    line = PS_SUBAGENT.replace("C:/work/tools", f'"{project}"')
    a = Agent(project, agent_id="helper1")
    pre, post = a.run(line, stdout="i tests 1\ni pass 1\ni fail 0")
    assert not denied(pre[0]) and post[1] == "recorded-unknown"
    assert not denied(Agent(project).pre(line)[0])
    a.run(line, stdout=result.stdout)
    con = store.connect()
    recorded = con.execute("SELECT agent, outcome, source FROM runs ORDER BY id").fetchall()
    con.close()
    assert ("helper1", "pass", "hook") in [tuple(row) for row in recorded]
    again, action = Agent(project).pre(line)
    assert not denied(again) and action in ("allow", "window-tip")


def test_unrecorded_check_gets_one_timely_note(project):
    a = Agent(project)
    cmd = FINAL_MIXED.replace("C:/work/tools", str(project))
    _, post = a.run(cmd, stdout="done")
    note = context(post[0])
    assert "not recorded" in note and "node --test validation/package.test.cjs" in note
    _, post2 = a.run(cmd.replace("duration_ms", "pass"), stdout="other")
    assert "not recorded" not in context(post2[0]), "once per agent"
    _, post3 = Agent(project, session=a.session, agent_id="helper2").run(cmd, stdout="done")
    assert "not recorded" in context(post3[0]), "a subagent gets its own note"


def test_no_note_for_a_recorded_check_or_a_plain_command(project):
    a = Agent(project)
    _, post = a.run("python -m unittest discover -s tests", stdout="Ran 3 tests in 0.1s\n\nOK")
    assert "not recorded" not in context(post[0])
    _, post = a.run("git status; rg TODO", stdout="clean")
    assert "not recorded" not in context(post[0])

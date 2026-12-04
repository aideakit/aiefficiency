"""Audit 02.12.2026, F-02: an output window on the same check (`| tail -n 3`, `2>&1`, `| Select-Object -Last 5`) got
another identity than the declared command, so a subagent's windowed repeat ran again (live probe
evidence/live_claude_decl.json, +20 s), and the window advice sent agents to `cmd > out.log 2>&1`, which the hooks do
not record. Probe probes/hold_variants.py, variants 2, 3 and 7, rewritten as tests. Each test failed on the code
before the fix, except the marked controls."""

import pytest
from conftest import Agent, context, declare_inputs, denied

from aiefficiency import messages

CMD = "python -m unittest discover -s tests"
UNITTEST_PASS = "......\n----------------------------------------------------------------------\nRan 6 tests in 20.002s\n\nOK\n"
UNITTEST_FAIL = "..F...\n----------------------------------------------------------------------\nRan 6 tests in 20.002s\n\nFAILED (failures=1)\n"


def _passed(project):
    declare_inputs(project, CMD)
    Agent(project).run(CMD, stdout=UNITTEST_PASS, duration_ms=20400)


@pytest.mark.parametrize(("variant", "tool"), [
    (CMD + " 2>&1 | tail -n 3", "Bash"),
    (CMD + " 2>&1 | tail -20", "Bash"),
    (CMD + " | Select-Object -Last 5", "PowerShell"),
    (CMD + " 2>&1", "Bash"),
    (CMD + " | tail", "Bash"),
])
def test_a_window_that_keeps_the_summary_is_the_same_check(project, variant, tool):
    _passed(project)
    out, action = Agent(project).pre(variant, tool=tool)
    assert denied(out) and action == "hold", (variant, out)
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Ran 6 tests" in reason


@pytest.mark.parametrize("variant", [
    CMD,                                    # control: the exact command
    CMD + " -v",                            # control: verbosity only
])
def test_controls_exact_and_verbose_are_held(project, variant):
    _passed(project)
    assert denied(Agent(project).pre(variant)[0])


@pytest.mark.parametrize("variant", [
    CMD + "; echo EXIT=$?",                 # the echo is another command: its exit code is not the check's
    "cd tests/.. && " + CMD,                # a cd moves the check: not a plain window
    CMD + " | head -5",                     # the summary is cut away
    CMD + " | Select-Object -First 5",
    CMD + " 2>&1 | tail -8 && ruff check src",  # a window followed by another check (1.2.8)
    CMD + " | tail -5 | head -2",
    CMD + " > out.log 2>&1",                # writes a file a held repeat would not write
])
def test_other_additions_are_not_held(project, variant):
    _passed(project)
    out, _ = Agent(project).pre(variant)
    assert not denied(out), (variant, out)


def test_a_windowed_run_that_shows_the_summary_holds_the_full_command(project):
    declare_inputs(project, CMD)
    tail = "\n".join(UNITTEST_PASS.splitlines()[-3:])
    Agent(project).run(CMD + " 2>&1 | tail -n 3", stdout=tail, duration_ms=20400)
    out, _ = Agent(project).pre(CMD)
    assert denied(out), out
    assert "Earlier command (differs only in output window" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_windowed_run_that_hid_the_summary_proves_nothing(project):
    """Control: `| tail` makes the exit code the pipe's; without a visible summary the run is not a PASS."""
    declare_inputs(project, CMD)
    Agent(project).run(CMD + " 2>&1 | tail -n 1", stdout="ok", duration_ms=20400)
    assert not denied(Agent(project).pre(CMD)[0])


def test_window_stripping_stays_linear_on_a_long_chain():
    """A chain of 20 000 windows kept window_base busy for 149 s (each pass rescanned the line); both strippers stop
    after a few windows."""
    import time

    from aiefficiency import classify

    for text in ("pytest" + " | tail -1" * 20000, "pytest" + " 2>&1 | tail -1" * 20000, " 2>&1 " * 20000 + "| tail -3"):
        t0 = time.perf_counter()
        classify.window_base(text)
        classify.summary_window_base(text)
        assert time.perf_counter() - t0 < 2.0, text[:40]


def test_window_advice_points_to_the_recorded_launcher(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD + " 2>&1 | tail -n 3", stdout=UNITTEST_FAIL, exit_code=1, duration_ms=20400)
    out, action = a.pre(CMD + " 2>&1 | tail -n 40")
    text = context(out)
    assert action == "window-tip" and not denied(out), (action, out)
    assert f"{messages.aieff()} run -- {CMD}" in text
    assert f"{messages.aieff()} result" in text
    assert "out.log" not in text

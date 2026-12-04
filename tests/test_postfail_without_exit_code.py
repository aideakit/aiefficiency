"""Audit 02.12.2026 F-20: a PostToolUseFailure without an "Exit code N" header has no exit code.

Claude reports a nonzero exit as PostToolUseFailure with an error text that starts with "Exit code N" (Bash and
PowerShell alike: 3 147 such shell errors in the local transcripts, read-only scan of 02.12.2026). Every other shell
error text seen there is about a call that did not run or did not finish: a denial, an input validation error, an
interrupted call, or the older tool-timeout text. Such an event must not become a FAIL with an invented exit 1.
"""

from conftest import Agent, declare_inputs

from aiefficiency import events, store

CMD = "python -m pytest -q"

HEADERLESS = [
    "Command timed out after 2m 0.0s\n....F..",
    "Permission to use Bash with command python -m pytest -q has been denied.",
    "[Tool call interrupted: the session ended before this call's result was recorded, so its outcome is unknown.]",
    "<tool_use_error>InputValidationError: Bash failed due to the following issue:\nThe parameter `timeout` is too big",
    "",
]


def _postfail(error, tool="Bash"):
    return events.from_payload({"hook_event_name": "PostToolUseFailure", "tool_name": tool,
                                "tool_input": {"command": CMD}, "error": error}, "claude")


def test_error_text_without_exit_header_gives_no_exit_code_and_incomplete_output():
    for text in HEADERLESS:
        ev = _postfail(text)
        assert (ev.kind, ev.exit_code, ev.output_complete) == ("postfail", None, False), text


def test_exit_code_header_still_gives_that_code():
    cases = {"Exit code 1\nFAILED tests/test_a.py::test_x - assert 1 == 2\n1 failed in 0.20s": 1,
             "Exit code 3\nNO TESTS RAN": 3, "Exit code 2": 2, "Exit code 1\r\nTraceback (most recent call last):": 1}
    for text, code in cases.items():
        for tool in ("Bash", "PowerShell"):
            ev = _postfail(text, tool)
            assert ev.exit_code == code, (tool, text)
            assert ev.output_complete, (tool, text)


def _receipt(project, error):
    declare_inputs(project, CMD)
    agent = Agent(project)
    agent.pre(CMD)
    agent.call({**agent._base("PostToolUseFailure"), "tool_name": "Bash", "tool_use_id": agent.last_id,
                "duration_ms": 120000, "tool_input": {"command": CMD}, "error": error, "is_interrupt": False})
    con = store.connect()
    try:
        return con.execute("SELECT outcome, exit_code FROM runs WHERE tool_use_id=?", (agent.last_id,)).fetchone()
    finally:
        con.close()


def test_timed_out_call_is_not_recorded_as_a_failure(isolated_state, project):
    row = _receipt(project, HEADERLESS[0])
    assert row["outcome"] not in ("pass", "fail") and row["exit_code"] is None


def test_partial_failure_text_without_exit_header_is_incomplete_not_fail(isolated_state, project):
    """The edge stream A left open: a cut-off run whose partial output already shows "1 failed" (lead, 1.4.6)."""
    row = _receipt(project, "Command timed out after 2m 0.0s\nFAILED tests/test_a.py::test_x\n1 failed, 3 passed in 119.0s")
    con = store.connect()
    try:
        verdict = con.execute("SELECT verdict FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0]
    finally:
        con.close()
    assert (row["outcome"], row["exit_code"], verdict) == ("incomplete", None, "no_exit_code")


def test_nonzero_exit_is_still_recorded_as_a_failure(isolated_state, project):
    row = _receipt(project, "Exit code 1\nFAILED tests/test_a.py::test_x\n1 failed in 0.20s")
    assert (row["outcome"], row["exit_code"]) == ("fail", 1)

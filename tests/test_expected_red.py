import json
import time

import pytest
from conftest import Agent
from test_checkrun import aieff

from aiefficiency import report, store

CMD = "uv run pytest -q"
PROGRESS = "========= test session starts =========\ncollected 3 items\n\ntest_demo.py ..."


def _result(project, run_id=1):
    result = aieff("result", str(run_id), "--json", cwd=project)
    return result.returncode, json.loads(result.stdout)


def _post(agent, response, **tool_input):
    agent.pre(CMD)
    agent.call({**agent._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": agent.last_id,
                "tool_input": {"command": CMD, **tool_input}, "tool_response": response})


def test_mark_expected_red_through_cli_on_hook_failure(git_project):
    agent = Agent(git_project)
    agent.run(CMD, stdout="1 failed", exit_code=23)
    agent.run(CMD + " tests/test_second.py", stdout="1 failed", exit_code=7)
    code, before = _result(git_project)
    assert code == 1 and before["by"]["source"] == "hook" and before["exit_code"] == 23

    note = "Mutation control: verify the assertion detects the broken implementation."
    mark = aieff("mark", "expected-red", "1", "--note", note, cwd=git_project)
    assert mark.returncode == 0, mark.stderr
    assert json.loads(mark.stdout) == {"id": 1, "outcome": "fail", "expected_red": True}
    repeat = aieff("mark", "expected-red", "1", cwd=git_project)
    assert repeat.returncode == 0, repeat.stderr
    code, after = _result(git_project)
    assert code == 1
    assert after == {**before, "expected_red": True, "expected_red_note": note}
    text = aieff("result", "1", cwd=git_project)
    assert "FAILED (exit 23)" in text.stdout and note in text.stdout
    text = aieff("report", "--days", "1", "--project", str(git_project), cwd=git_project)
    assert text.returncode == 0 and "expected red 1, other failures 1" in text.stdout
    result = aieff("report", "--days", "1", "--json", cwd=git_project)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["verification_runs"]["fail"]["count"] == 2
    assert data["verification_failures"] == {"expected_red": 1, "other_fail": 1}
    assert "expected_red" not in data["signals"]

    for _ in range(2):
        removal = aieff("mark", "expected-red", "1", "--remove", cwd=git_project)
        assert removal.returncode == 0, removal.stderr
    assert _result(git_project) == (1, before)
    assert report.build(1)["verification_failures"] == {"expected_red": 0, "other_fail": 2}


def test_mark_rejects_nonfailures_and_does_not_follow_reused_ids(project):
    agent = Agent(project)
    agent.run(CMD, stdout="1 passed")
    agent.run(CMD + " tests/test_bad.py", stdout="1 failed", exit_code=1)
    for invalid_id in ("1", "3", "0", str(2**63)):
        invalid = aieff("mark", "expected-red", invalid_id, cwd=project)
        assert invalid.returncode == 2
    assert aieff("mark", "expected-red", "2", cwd=project).returncode == 0
    con = store.connect()
    try:
        # A restore or repair can replace a receipt independently of its annotation's retention.
        con.execute("UPDATE runs SET t_start=?, t_end=? WHERE id=2", (time.time() - 10, time.time()))
    finally:
        con.close()
    assert not _result(project, 2)[1]["expected_red"]
    assert report.build(1)["verification_failures"] == {"expected_red": 0, "other_fail": 1}
    assert aieff("mark", "expected-red", "2", cwd=project).returncode == 0
    assert report.build(1)["verification_failures"] == {"expected_red": 1, "other_fail": 0}


@pytest.mark.parametrize(("response", "background", "reason"), [
    ({"interrupted": True, "backgroundTaskId": "b1"}, False, "interrupted"),
    ({"backgroundTaskId": "b1"}, False, "background"),
    (None, False, "no_response"),
    ({"stdout": "partial"}, True, "unknown"),
])
def test_incomplete_reason_comes_from_hook_payload(project, response, background, reason):
    _post(Agent(project), response, run_in_background=background)
    code, item = _result(project)
    assert code == 5 and item["status"] == item["outcome"] == "incomplete"
    assert item["outcome_reason"] == reason
    assert report.build(1)["verification_outcome_reasons"] == {"incomplete": {reason: 1}}


@pytest.mark.parametrize(("response", "reason"), [
    (PROGRESS, "no_final_summary"),
    ({"output": PROGRESS, "truncated": True}, "unknown"),
    ({"output": PROGRESS, "timed_out": True}, "unknown"),
    (f"Chunk ID: abc\nWall time: 1.0 seconds\nProcess running with session ID 123\nOutput:\n{PROGRESS}", "unknown"),
    (PROGRESS + "\nno tests ran in 0.21s", "unknown"),
    ("arbitrary stdout", "unknown"),
])
def test_unknown_reason_requires_evidence_in_captured_output(project, response, reason):
    _post(Agent(project, client="codex"), response)
    code, item = _result(project)
    assert code == 5 and item["outcome"] == "unknown"
    assert item["outcome_reason"] == reason


def test_legacy_incomplete_row_remains_readable_without_asserting_a_cause(project):
    _post(Agent(project), None)
    con = store.connect()
    try:
        con.execute("UPDATE runs SET verdict=NULL, source=NULL, receipt_version=0 WHERE id=1")
    finally:
        con.close()
    code, item = _result(project)
    assert code == 5 and item["outcome"] == "incomplete" and item["outcome_reason"] == "unknown"
    assert "Outcome reason unknown." in aieff("result", "1", cwd=project).stdout

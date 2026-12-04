"""Audit 02.12.2026, finding F-18: exit codes of aieff wait / result.

Contract: any FAILED receipt -> 1; else any lost/interrupted/unproven receipt -> 5; else a PASS that no longer
describes the files or environment -> 4; a PASS whose validity is merely unknown -> 0 (the text says so).
Review-receipts probe p6 is the regression input."""

import json

from test_checkrun import PY, aieff


def _two_receipts(project):
    failed = aieff("run", "--", PY, "-c", "import sys; sys.exit(1)", cwd=project)
    passed = aieff("run", "--", PY, "-c", "print('ok')", cwd=project)
    assert (failed.returncode, passed.returncode) == (1, 0)


def test_wait_reports_a_failure_among_several_receipts(project):
    _two_receipts(project)
    assert aieff("wait", "1", "--timeout", "5", cwd=project).returncode == 1
    assert aieff("wait", "1", "2", "--timeout", "5", cwd=project).returncode == 1
    assert aieff("wait", "2", "1", "--timeout", "5", cwd=project).returncode == 1
    assert aieff("wait", "1", "2", "--any", "--timeout", "5", cwd=project).returncode == 1


def test_pass_with_unknown_validity_exits_0_and_says_so(project):
    _two_receipts(project)
    res = aieff("result", "2", cwd=project)
    assert res.returncode == 0, res.stdout
    assert "validity unknown" in res.stdout
    assert json.loads(aieff("result", "2", "--json", cwd=project).stdout)["validity"]["state"] == "unknown"
    waited = aieff("wait", "2", "--timeout", "5", cwd=project)
    assert waited.returncode == 0 and "validity unknown" in waited.stdout


def _item(outcome, state="not_applicable"):
    return {"outcome": outcome, "validity": {"state": state}}


def test_exit_code_precedence_of_several_receipts():
    from aiefficiency.checkrun import EXIT, exit_for, exit_for_all

    assert exit_for(_item("pass", "unknown")) == EXIT["pass"]
    assert exit_for(_item("pass", "holds")) == EXIT["pass"]
    for state in ("changed_since", "env_changed", "changed_during"):
        assert exit_for(_item("pass", state)) == EXIT["stale"]
    assert exit_for(_item("fail", "holds")) == EXIT["fail"]
    for outcome in ("lost", "interrupted", "unknown", "incomplete"):
        assert exit_for(_item(outcome)) == EXIT["other"]
    assert exit_for(_item("running", "running")) == EXIT["running"]
    assert exit_for_all([_item("pass", "changed_since"), _item("fail", "holds"), _item("lost")]) == 1
    assert exit_for_all([_item("pass", "changed_since"), _item("lost")]) == 5
    assert exit_for_all([_item("interrupted"), _item("pass", "holds")]) == 5
    assert exit_for_all([_item("pass", "unknown"), _item("pass", "env_changed")]) == 4
    assert exit_for_all([_item("pass", "unknown"), _item("pass", "holds")]) == 0

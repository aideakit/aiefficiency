"""Audit 02.12.2026 F-19: a value of the wrong type in .aiefficiency.toml is a configuration error, not a crash.

Before 1.4.6 only OSError, ValueError and TypeError were caught: `verify = "x"` raised AttributeError on every hook
event (errors.log, the project silently off) and `aieff run` printed a traceback with exit 1.
"""

import json
import os
import subprocess
import sys

import pytest
from conftest import ENTRY, run_hook_process

from aiefficiency import config

BAD = {
    "verify-string": 'verify = "x"\n',
    "gate-number": "gate = 5\n",
    "inputs-string": '[checks]\ninputs = "x"\n',
    "receipt-string": '[results]\nreceipt = "x"\n',
    "age-infinite": "[gate]\nmax_age_minutes = inf\n",
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_wrong_value_type_becomes_a_config_error(tmp_path, name):
    (tmp_path / config.PROJECT_CONFIG).write_text(BAD[name], encoding="utf-8")
    cfg = config.load(str(tmp_path))
    assert cfg.error.startswith(config.PROJECT_CONFIG + ":"), cfg.error


def test_valid_config_has_no_error(tmp_path):
    (tmp_path / config.PROJECT_CONFIG).write_text('[verify]\nextra = ["node t.cjs"]\n[gate]\nmin_seconds = 1\n',
                                                  encoding="utf-8")
    cfg = config.load(str(tmp_path))
    assert (cfg.error, cfg.extra, cfg.min_seconds) == ("", ["node t.cjs"], 1.0)


def _hook(state, project, event, **extra):
    payload = {"session_id": "s-cfg", "cwd": str(project), "hook_event_name": event, **extra}
    return run_hook_process(payload, {**os.environ, "AIEFF_STATE_DIR": str(state)})


@pytest.mark.parametrize("name", ["verify-string", "gate-number", "inputs-string"])
def test_hook_reports_the_config_error_once_in_the_card_and_logs_nothing(isolated_state, git_project, name):
    (git_project / config.PROJECT_CONFIG).write_text(BAD[name], encoding="utf-8")
    start = _hook(isolated_state, git_project, "SessionStart", source="startup")
    assert start.returncode == 0
    card = json.loads(start.stdout)["hookSpecificOutput"]["additionalContext"]
    lines = [line for line in card.splitlines() if config.PROJECT_CONFIG in line]
    assert len(lines) == 1, card
    cmd = {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "python -m pytest -q"}}
    assert _hook(isolated_state, git_project, "PreToolUse", **cmd).returncode == 0
    post = _hook(isolated_state, git_project, "PostToolUse", duration_ms=20000,
                 tool_response={"stdout": "1 passed in 0.10s", "stderr": "", "interrupted": False}, **cmd)
    assert post.returncode == 0
    assert not (isolated_state / "errors.log").exists()


def test_card_has_no_config_line_without_an_error(isolated_state, git_project):
    (git_project / config.PROJECT_CONFIG).write_text("[gate]\nmin_seconds = 1\n", encoding="utf-8")
    start = _hook(isolated_state, git_project, "SessionStart", source="startup")
    assert start.returncode == 0
    assert config.PROJECT_CONFIG.encode() not in start.stdout
    assert not (isolated_state / "errors.log").exists()


def test_aieff_run_runs_the_command_without_a_traceback(isolated_state, git_project):
    (git_project / config.PROJECT_CONFIG).write_text(BAD["verify-string"], encoding="utf-8")
    res = subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "run", "--", sys.executable, "-c", "print('ran-ok')"],
                         cwd=git_project, capture_output=True, text=True, timeout=120, check=False,
                         env={**os.environ, "AIEFF_STATE_DIR": str(isolated_state)})
    output = res.stdout + res.stderr
    assert "Traceback" not in output, output
    assert res.returncode == 0, output
    assert "ran-ok" in output
    # The start line names the error, so the agent can fix the file (lead, 1.4.6).
    assert "project configuration unavailable: .aiefficiency.toml: [verify] wrong value type" in output, output

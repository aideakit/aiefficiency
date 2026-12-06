"""1.7.0: inside Claude Desktop the wait hints never suggest more than 170 s per call.

Claude Desktop moves any foreground shell command to the background after 180 s whatever the tool timeout
(570 cases in transcripts, all at 180 s), so a hint to wait 257 or 494 s cut the wait itself. Outside Claude
Desktop the texts stay as they were."""

import os
import re
import subprocess
import sys

import pytest
from conftest import ENTRY, declare_inputs

from aiefficiency import checkrun

PY = sys.executable
DESKTOP = "claude-desktop"
OLD_WAIT_HOW = (
    "Claude: give the tool call a timeout above it (ms, up to 600000). Codex: exec_command returns after "
    "at most 30 s on Windows (yield_time_ms 10000-30000); if it returns a session_id, continue with one empty "
    "write_stdin with yield_time_ms up to 300000 (it returns as soon as the wait ends), not with short polls.")


def _entrypoint(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", value)


def _timeouts(text):
    return [int(n) for n in re.findall(r"--timeout (\d+)", text)]


def _hint(monkeypatch, expected_s):
    """The hint for a check that has just started and typically takes expected_s seconds (clock pinned)."""
    monkeypatch.setattr(checkrun, "expected_ms", lambda con, row: int(expected_s * 1000))
    row = {"t_start": 1000.0, "project": "p", "loose_key": "k", "id": 9}
    return checkrun.wait_hint(None, row, now=1000.0)


# --- helper -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [(DESKTOP, True), ("cli", False), ("sdk-cli", False), ("", False), (None, False)])
def test_desktop_is_detected_only_by_its_entrypoint(monkeypatch, value, expected):
    _entrypoint(monkeypatch, value)
    assert checkrun.in_claude_desktop() is expected


# --- wait_hint ----------------------------------------------------------------------------------------------

def test_desktop_hint_never_suggests_more_than_170(monkeypatch):
    _entrypoint(monkeypatch, DESKTOP)
    for expected_s in (60, 300, 1800):                 # suggest = 108, 420, 2370 seconds when uncapped
        hint = _hint(monkeypatch, expected_s)
        assert hint and max(_timeouts(hint)) <= 170, hint
    long_hint = _hint(monkeypatch, 1800)
    assert "`--timeout 170`" in long_hint and "Earlier runs of this check took about" in long_hint
    assert "should be left" in long_hint               # the expected rest is still given for planning


def test_desktop_hint_keeps_a_short_suggestion(monkeypatch):
    _entrypoint(monkeypatch, DESKTOP)
    hint = _hint(monkeypatch, 60)                      # 60 * 1.3 + 30 = 108
    assert "wait once with `--timeout 108`" in hint


@pytest.mark.parametrize("value", [None, "cli", "sdk-cli"])
def test_hint_outside_desktop_is_unchanged(monkeypatch, value):
    _entrypoint(monkeypatch, value)
    hint = _hint(monkeypatch, 300)                     # 300 * 1.3 + 30 = 420
    assert _timeouts(hint) == [420] and "wait once with `--timeout 420` (seconds)." in hint


# --- WAIT_HOW -----------------------------------------------------------------------------------------------

def test_desktop_how_names_the_180_s_cut_and_170(monkeypatch):
    _entrypoint(monkeypatch, DESKTOP)
    how = checkrun.wait_how()
    assert "180 s" in how and "whatever the tool timeout" in how
    assert "`aieff wait N --timeout 170`" in how and "run_in_background" in how
    assert max(_timeouts(how)) <= 170
    assert "up to 600000" not in how                   # the advice that caused the cut is gone
    assert "Codex: exec_command" in how                # the Codex part is untouched


@pytest.mark.parametrize("value", [None, "cli", "sdk-cli"])
def test_how_outside_desktop_is_unchanged(monkeypatch, value):
    _entrypoint(monkeypatch, value)
    assert checkrun.wait_how() == checkrun.WAIT_HOW == OLD_WAIT_HOW


# --- the two printed texts, through the real command -------------------------------------------------------

def _aieff(project, entrypoint, *args):
    env = {**os.environ}
    for name in ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(name, None)
    if entrypoint:
        env["CLAUDE_CODE_ENTRYPOINT"] = entrypoint
    return subprocess.run([PY, "-I", "-B", str(ENTRY), *args], cwd=str(project), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=120, check=False)


def _background_then_still_running(project, entrypoint):
    cmd = [PY, "-c", "import time; time.sleep(6)"]
    declare_inputs(project, cmd)
    started = _aieff(project, entrypoint, "run", "--background", "--", *cmd).stdout
    waited = _aieff(project, entrypoint, "wait", "1", "--timeout", "0")
    _aieff(project, entrypoint, "cancel", "1")
    return started, waited


def test_desktop_background_start_and_still_running_texts(project):
    started, waited = _background_then_still_running(project, DESKTOP)
    assert waited.returncode == 124
    for text in (started, waited.stdout):
        assert "started in the background" in started and ": RUNNING after waiting" in waited.stdout
        assert "180 s" in text and "`aieff wait N --timeout 170`" in text, text
        assert max(_timeouts(text)) <= 170, text
        assert "up to 600000" not in text
    assert "`aieff wait 1 --timeout 170` per call" in started
    assert "Wait again with `--timeout 170`." in waited.stdout   # no earlier runs, so no expected-rest hint


def test_cli_background_start_and_still_running_texts_are_unchanged(project):
    started, waited = _background_then_still_running(project, "cli")
    assert waited.returncode == 124
    for text in (started, waited.stdout):
        assert OLD_WAIT_HOW in text and "180 s" not in text, text
    assert "`aieff wait 1 --timeout <seconds>` once" in started
    assert "Wait again once with a timeout that covers the expected rest." in waited.stdout


def test_no_client_variable_texts_are_unchanged(project):
    started, waited = _background_then_still_running(project, None)
    assert OLD_WAIT_HOW in started and OLD_WAIT_HOW in waited.stdout
    assert "180 s" not in started + waited.stdout

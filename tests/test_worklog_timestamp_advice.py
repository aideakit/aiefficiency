"""Stream L (audit 02.12, section 8.1 "Checking timestamps in logs"): a WORKLOG.md header that is off the
local clock by more than 2 minutes gets one advice line in the pre-shell hook; nothing else does."""

import time

import pytest
from conftest import Agent, context

from aiefficiency import detectors, store


def _at(y, mo, d, h, mi, s=0):
    return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))


NOW = _at(2026, 12, 2, 3, 13, 30)


def _note(command, now=NOW):
    return detectors.worklog_clock_note(command, now)


def _stamp(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


@pytest.mark.parametrize("header, advised", [
    ("2026-12-02 03:13", False),
    ("2026-12-02 03:11", False),   # 2 min apart: silent
    ("2026-12-02 03:15", False),
    ("2026-12-02 03:10", True),    # 3 min apart: advice
    ("2026-12-02 03:16", True),
    ("2026-12-01 03:13", True),    # right time, wrong day
])
def test_two_minutes_apart_is_silent_three_give_the_advice(header, advised):
    note = _note(f"printf '\\n## {header} claude\\n- edit\\n' >> WORKLOG.md")
    assert (note is not None) == advised
    if advised:
        assert header in note[0] and "2026-12-02 03:13" in note[0] and "advice only" in note[0]


def test_a_header_just_across_midnight_is_compared_by_full_date_and_time():
    now = _at(2026, 12, 2, 0, 1, 10)
    assert _note('echo "## 2026-12-01 23:59 codex" >> WORKLOG.md', now) is None
    assert _note('echo "## 2026-12-01 23:58 codex" >> WORKLOG.md', now) is not None
    stale_date = _note('echo "## 2026-12-02 23:59 codex" >> WORKLOG.md', now)
    assert stale_date is not None and "2026-12-02 00:01" in stale_date[0]


def test_a_past_event_time_inside_the_entry_body_is_silent():
    body = ("printf '\\n## 2026-12-02 03:12 claude\\n- check #1167 failed at 2026-11-30 23:50; "
            "fixed 01:10\\n- see the entry ## of 2026-12-01 21:49\\n' >> WORKLOG.md")
    assert _note(body) is None


@pytest.mark.parametrize("command", [
    "printf '\\n## {h} claude\\n- x\\n' >> WORKLOG.md",
    "cat >> \"E:/My Project/WORKLOG.md\" <<'EOF'\n\n## {h} claude\n- x\nEOF",
    "printf '%s\\n' '## {h} claude' '- x' | tee -a WORKLOG.md > /dev/null",
    "Add-Content -Path E:\\P\\WORKLOG.md -Value \"`n## {h} codex`n- x\"",
    "$e = @'\n\n## {h} codex\n- x\n'@\nAdd-Content -LiteralPath WORKLOG.md -Value $e -Encoding utf8",
    "\"`n## {h} codex`n- x\" | Out-File -FilePath WORKLOG.md -Append -Encoding utf8",
    "[IO.File]::AppendAllText('WORKLOG.md', \"`n## {h} codex`n\")",
    "echo \"## {h} claude\" >> worklog.md",
])
def test_every_shell_form_of_an_append_is_checked(command):
    assert _note(command.format(h="2026-12-02 02:13")) is not None
    assert _note(command.format(h="2026-12-02 03:13")) is None


@pytest.mark.parametrize("command", [
    "tail -5 WORKLOG.md",
    "grep -n '## 2026-11-01 10:00' WORKLOG.md >> found.txt",
    "echo '## 2026-11-01 10:00 claude' >> NOTES.md",
    "git log -1 -- WORKLOG.md",
    "Get-Content WORKLOG.md | Select-String '## 2026-11-01 10:00'",
])
def test_reading_or_writing_another_file_is_silent(command):
    assert _note(command) is None


def test_hook_advises_once_with_the_clock_time_for_claude_and_codex(git_project):
    wrong = _stamp(time.time() - 3600)
    for client, tool in (("claude", "Bash"), ("claude", "PowerShell"), ("codex", "Bash")):
        agent = Agent(git_project, client=client)
        out, action = agent.pre(f"printf '\\n## {wrong} {client}\\n- x\\n' >> WORKLOG.md", tool=tool)
        assert action == "worklog-clock", (client, tool)
        text = context(out)
        assert text.count("[AIEFFICIENCY]") == 1 and wrong in text and _stamp(time.time()) in text
        assert out["hookSpecificOutput"].get("permissionDecision") is None, "advice, never a denial"
    con = store.connect()
    try:
        rows = con.execute("SELECT key, client FROM signals WHERE type='worklog_clock' ORDER BY id").fetchall()
    finally:
        con.close()
    assert [tuple(r) for r in rows] == [(wrong, "claude"), (wrong, "claude"), (wrong, "codex")]


def test_a_correct_header_costs_no_database_access(git_project, monkeypatch):
    def no_db(*a, **k):
        raise AssertionError("database opened for a correct WORKLOG header")

    monkeypatch.setattr(store, "connect", no_db)
    out, action = Agent(git_project).pre(f"printf '\\n## {_stamp(time.time())} claude\\n- x\\n' >> WORKLOG.md")
    assert out is None and action == "not-verification"


def test_a_command_without_worklog_never_reaches_the_check(git_project, monkeypatch):
    calls = []
    monkeypatch.setattr(detectors, "worklog_clock_note", lambda *a, **k: calls.append(a))
    Agent(git_project).pre("echo '## 2020-01-01 00:00 claude' >> NOTES.md")
    Agent(git_project).pre("git status")
    assert calls == []

"""The one loss-finder level-2 hint that is on.

A subagent spent 76.5 agent-minutes in `sleep 60` calls. From the second foreground sleep of 30 s or more in one
session (one agent), the shell hook tells that agent how to wait for the event instead. Every other level-2 hint stays
off. `AIEFF_SLEEP_HINT=0` turns this one off too.
"""

import pytest
from conftest import Agent, context

from aiefficiency import sleep_hint


@pytest.mark.parametrize(("command", "seconds"), [
    ("sleep 60", 60), ("sleep 45 && aieff result 12", 45), ("Start-Sleep -Seconds 90", 90), ("Start-Sleep 30", 30),
    ("Start-Sleep -s 40; Get-Content x.log -Tail 5", 40), ("Start-Sleep -Milliseconds 45000", 45),
    ("timeout /t 60 /nobreak", 60), ("ping -n 31 127.0.0.1 > nul", 30), ("sleep 2m", 120),
    ("sleep 5", 5), ("pytest --timeout 300 -q", 0), ("echo sleep", 0), ("git log --grep sleep", 0),
])
def test_sleep_seconds(command, seconds):
    assert sleep_hint.sleep_seconds(command) == seconds


def test_second_long_sleep_of_one_session_gets_the_hint(project):
    agent = Agent(project)
    out, action = agent.pre("sleep 60")
    assert "aieff wait" not in context(out) and action != "sleep-wait"
    out, action = agent.pre("sleep 60")
    text = context(out)
    assert action == "sleep-wait" and "aieff wait" in text and "sleep" in text.casefold()


def test_short_sleeps_and_other_sessions_do_not_count(project):
    first, second = Agent(project), Agent(project)
    for _ in range(3):
        assert "aieff wait" not in context(first.pre("sleep 5")[0])
    assert "aieff wait" not in context(first.pre("sleep 60")[0])
    assert "aieff wait" not in context(second.pre("sleep 60")[0])  # another session: its first long sleep


def test_subagents_count_apart_from_their_lead(project):
    lead = Agent(project)
    sub = Agent(project, session=lead.session, agent_id="sub1")
    lead.pre("sleep 60")
    assert "aieff wait" not in context(sub.pre("sleep 60")[0])
    assert "aieff wait" in context(sub.pre("sleep 60")[0])


def test_the_hint_does_not_repeat_on_every_sleep(project):
    agent = Agent(project)
    shown = [bool("aieff wait" in context(agent.pre("sleep 60")[0])) for _ in range(2 + sleep_hint.REPEAT_EVERY)]
    assert shown[1] and shown[-1] and sum(shown) == 2


def test_codex_gets_it_too(project):
    agent = Agent(project, client="codex")
    agent.pre("sleep 60")
    assert "aieff wait" in context(agent.pre("sleep 60")[0])


def test_off_switch(project, monkeypatch):
    monkeypatch.setenv("AIEFF_SLEEP_HINT", "0")
    agent = Agent(project)
    agent.pre("sleep 60")
    assert "aieff wait" not in context(agent.pre("sleep 60")[0])

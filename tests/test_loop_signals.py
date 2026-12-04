"""Evidence and abstention controls for pull-only loop observations."""

from contextlib import closing

import pytest
from conftest import Agent, declare_inputs

from aiefficiency import attribution, detectors, events, signals, startup, store
from aiefficiency.paths import cwd_key, project_id


def _observations(con, project, agent):
    return signals.loop_opportunities(con, project_id(str(project)), agent.client, agent.session, 0, 20)


@pytest.mark.parametrize(
    ("variants", "expected", "count"),
    [
        (("q", "q", "q", "q"), "same_failure", 3),
        (("q", "v", "q", "v", "q"), "alternating_checks", 4),
    ],
)
def test_read_only_loop_observations_link_distinct_hook_receipts(git_project, variants, expected, count):
    agent = Agent(git_project)
    commands = {"q": "python -m pytest -q", "v": "python -m pytest -q --maxfail=1"}
    declare_inputs(git_project, *commands.values())
    for variant in variants:
        _, result = agent.run(commands[variant], f"FAILED tests/test_{variant}.py::test_check", exit_code=1)
        assert result is not None

    with closing(store.connect()) as con:
        before = con.total_changes
        con.execute("PRAGMA query_only=ON")
        observations = _observations(con, git_project, agent)
        assert con.total_changes == before
        assert len(observations) == 1
        observation = observations[0]
        assert (observation["type"], observation["count"]) == (expected, count)
        assert observation["receipt_ids"] == list(range(1, count + 1))
        assert len(set(observation["tool_call_ids"])) == count
        assert observation["elapsed_ms"] == 30_000 * count


@pytest.mark.parametrize("boundary", ["input", "environment", "parameter", "output", "forced", "overlap", "edit", "different-task", "partial"])
def test_same_failure_requires_identical_sequential_comparable_calls(git_project, monkeypatch, boundary):
    agent = Agent(git_project)
    monkeypatch.setenv("R2_LOOP_TEST_ENV", "before")
    declare_inputs(git_project, "python -m pytest -q", env=("R2_LOOP_TEST_ENV",))
    command, failure = "python -m pytest -q", "FAILED tests/test_main.py::test_case"
    agent.run(command, failure, exit_code=1)
    agent.run(command, failure, exit_code=1)
    if boundary == "input":
        (git_project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    elif boundary == "environment":
        monkeypatch.setenv("R2_LOOP_TEST_ENV", "after")
    elif boundary == "parameter":
        command = "python -m pytest -v"
    elif boundary == "output":
        failure = "FAILED tests/test_main.py::test_different"
    elif boundary == "edit":
        agent.edit(git_project / "mod.py")
    elif boundary == "different-task":
        original_base = agent._base
        monkeypatch.setattr(agent, "_base", lambda event: {**original_base(event), "task_id": "other-task"})

    if boundary == "partial":
        agent.pre(command)
        _, action = agent.call({
            **agent._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": agent.last_id,
            "tool_input": {"command": command}, "tool_response": {"output": failure, "exit_code": 1, "truncated": True},
        })
        assert action == "recorded-fail"
    else:
        agent.run(command, failure, exit_code=1)
    with closing(store.connect()) as con:
        assert all(row["env"] for row in con.execute("SELECT env FROM runs WHERE id <= 2"))
        if boundary == "forced":
            con.execute("UPDATE runs SET independent=1 WHERE id=3")
        if boundary == "overlap":
            con.execute("UPDATE runs SET t_start=(SELECT t_start FROM runs WHERE id=2) WHERE id=3")
        if boundary == "partial":
            assert tuple(con.execute("SELECT outcome,out_hash FROM runs WHERE id=3").fetchone()) == ("fail", None)
        assert _observations(con, git_project, agent) == []


@pytest.mark.parametrize(
    ("response", "action"),
    [
        ("Wait timed out.", "wait-timeout"),
        ({"status": {}, "timed_out": True}, "wait-timeout"),
        ({"status": "idle", "heartbeat": True}, "wait-heartbeat"),
        ({"timed_out": True, "status": {"agent": {"completed": "Wait timed out elsewhere."}}}, "wait-unknown"),
        ({"output": "Partial", "interrupted": True}, "wait-unknown"),
        ("Agent completed after its unrelated network request timed out.", "wait-update"),
        (None, "wait-unknown"),
    ],
)
def test_wait_observation_uses_exact_response_evidence(project, response, action):
    agent = Agent(project, client="codex", agent_id="worker")
    payload = {**agent._base("PostToolUse"), "tool_name": "wait_agent", "tool_use_id": "one",
               "tool_input": {"targets": ["assistant-1"], "timeout_ms": 10000}, "tool_response": response}
    assert agent.call(payload)[1] == action


def test_wait_target_key_is_specific_to_scope_and_explicit_set(project):
    event = events.from_payload({"tool_name": "wait_agent", "tool_input": {"targets": ["a", "b"]}}, "codex")
    original = detectors.wait_target_key(event, str(project))
    event.tool_input = {"targets": ["b", "a", "a"], "timeout_ms": 123}
    assert detectors.wait_target_key(event, str(project)) == original
    assert detectors.wait_target_key(event, str(project / "subfolder")) != original
    event.tool_input = {"targets": ["changed"]}
    assert detectors.wait_target_key(event, str(project)) != original
    for targets in (None, [], "a", ["unknown"], ["a", "contains spaces"]):
        event.tool_input = {"targets": targets}
        assert detectors.wait_target_key(event, str(project)) is None


@pytest.mark.parametrize("conflict", [False, True])
def test_wait_hook_distinguishes_target_conflict_from_exact_replay(project, monkeypatch, conflict):
    agent = Agent(project, client="codex", agent_id="worker")
    monkeypatch.setenv("CODEX_THREAD_ID", agent.session)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "codex_exec")
    calls = [("call-1", "target-a"), ("call-1", "target-b" if conflict else "target-a"),
             ("call-2", "target-a"), ("call-3", "target-a")]
    for i, (call, target) in enumerate(calls):
        monkeypatch.setattr(store.time, "time", lambda i=i: 105.0 + 10 * i)
        agent.call({**agent._base("PostToolUse"), "tool_name": "wait_agent", "tool_use_id": call,
                    "tool_input": {"targets": [target]}, "duration_ms": 4000,
                    "tool_response": {"timed_out": True, "status": {}}})
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM measurements WHERE event='post'").fetchone()[0] == (4 if conflict else 3)
        assert [item["type"] for item in _observations(con, project, agent)] == ([] if conflict else ["empty_waits"])


@pytest.mark.parametrize("boundary", [None, "heartbeat", "unknown", "update", "other-target", "missing-time", "overlap", "long-gap"])
def test_only_comparable_empty_waits_form_a_series(project, monkeypatch, boundary):
    agent = Agent(project, client="codex", agent_id="worker")
    with closing(store.connect()) as con:
        times = (105.0, 115.0, 205.0) if boundary == "long-gap" else (105.0, 115.0, 125.0, 135.0)
        for i, end in enumerate(times):
            monkeypatch.setattr(store.time, "time", lambda end=end: end)
            actor = attribution.Actor("codex", agent.session, "worker", "subagent", "codex-cli", turn="one", call=f"call-{i}")
            duration, key, action = 4000, "target-set", "wait-timeout"
            if i == 1:
                if boundary in ("heartbeat", "unknown", "update"):
                    action = f"wait-{boundary}"
                elif boundary == "other-target":
                    key = "other-target-set"
                elif boundary == "missing-time":
                    duration = None
            if i == 2 and boundary == "overlap":
                duration = 20_000
            store.log_perf(con, "codex", "post", "wait_agent", 1.0, action, project_id(str(project)), agent.session,
                           actor=actor, worktree=cwd_key(str(project)), activity_key=key, elapsed_ms=duration,
                           duration_source="hook_interval", event_key=f"event-{i}")
        observations = _observations(con, project, agent)
        if boundary is not None:
            assert observations == []
        else:
            assert len(observations) == 1
            observation = observations[0]
            assert (observation["type"], observation["count"], observation["elapsed_ms"]) == ("empty_waits", 3, 12_000)
            assert observation["tool_call_ids"] == ["call-0", "call-1", "call-2"]
            assert "Worker progress is unknown." in observation["summary"]


@pytest.mark.parametrize("source", ["compact", "resume"])
def test_recovery_startup_uses_two_lessons_with_observed_role(project, monkeypatch, source):
    calls = []

    def lesson_context(root, **kwargs):
        calls.append((root, kwargs))
        return "Confirmed lessons from recovery"

    monkeypatch.setattr(startup, "lesson_context", lesson_context, raising=False)
    agent = Agent(project)
    rendered, action = agent.call({**agent._base("SessionStart"), "source": source})
    assert action.endswith("lessons")
    assert "Confirmed lessons from recovery" in str(rendered)
    assert calls == [(str(project), {"role": "main", "limit": 2, "include_global": True})]

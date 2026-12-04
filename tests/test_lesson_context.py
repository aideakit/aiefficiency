"""Bounded retrieval and role-aware delivery from the existing lesson log."""

import json
from contextlib import closing

from conftest import Agent, context, declare_inputs

from aiefficiency import lessons, startup, store


def test_role_conditions_and_confirmed_global_scope(project):
    root = str(project)
    project_item = lessons.add("project", "Link UI dependencies", "new workspace before --full --ui",
                               "recorded run #12", root, status="confirmed")
    main = lessons.add("project", "Review project delivery", "at close", "recorded review", root,
                       status="confirmed", role="main")
    candidate = lessons.add("global", "Inspect shared test failures", "same test and error", "working theory",
                            role="subagent")
    assert [item["id"] for item in lessons.for_session(root, role="unknown")] == [project_item["id"]]
    assert [item["id"] for item in lessons.for_session(root, role="main")] == [project_item["id"], main["id"]]
    assert candidate["id"] not in startup.lesson_context(root, role="subagent")
    lessons.change(candidate["id"], "confirm", "owner reviewed conditions")
    confirmed = startup.lesson_context(root, role="subagent", include_global=False)
    assert "new workspace before --full --ui" in confirmed
    assert "same test and error" in confirmed and "all projects" in confirmed
    assert "recorded run #12" not in confirmed and "owner reviewed conditions" not in confirmed
    assert main["id"] not in confirmed
    lessons.change(candidate["id"], "retire", "conditions changed")
    assert candidate["id"] not in startup.lesson_context(root, role="subagent")


def test_raw_session_keeps_both_ids_but_card_prefers_current_review(project):
    root = str(project)
    old = lessons.add("project", "Link UI dependencies", "new worktree", "initial run", root,
                      status="confirmed", review_days=-1)
    current = lessons.promote(old["id"], root, "seen elsewhere")
    lessons.change(current["id"], "confirm", "reviewed for other projects")
    selected = lessons.for_session(root)
    assert [lesson["id"] for lesson in selected] == [old["id"], current["id"]]
    assert selected[0]["evidence"] == "initial run"
    shown = startup.lesson_context(root)
    assert shown.count("Link UI dependencies") == 1
    assert current["id"] in shown and old["id"] not in shown
    assert "reviewed for other projects" not in shown


def test_subagent_event_gets_only_bounded_project_lessons(project):
    root = str(project)
    (project / ".aiefficiency.toml").write_text("[startup]\nstate_card = false\n", encoding="utf-8")
    first = lessons.add("project", "Prepare UI dependencies", "fresh worktree", "receipt 101", root,
                        status="confirmed")
    lessons.add("project", "Prepare UI dependencies", "fresh worktree", "same lesson", root, status="confirmed")
    lessons.add("project", "Run unit tests first", "workspace filter available", "receipt 102", root,
                status="confirmed", role="subagent")
    lessons.add("project", "Review the merge", "after checks", "receipt 103", root,
                status="confirmed", role="main")
    global_item = lessons.add("global", "Record test findings", "test auditing", "measured")
    lessons.change(global_item["id"], "confirm", "owner approved")
    agent = Agent(project, agent_id="context-test-worker")
    output, action = agent.call(agent._base("SubagentStart"))
    shown = context(output)
    assert action == "subagent-card"
    assert output["hookSpecificOutput"]["hookEventName"] == "SubagentStart"
    assert shown.count(first["text"]) == 1 and "fresh worktree" in shown
    assert "workspace filter available" in shown and "Review the merge" not in shown
    assert "Record test findings" not in shown and len(shown) <= startup.MAX_CHARS


def test_on_demand_scope_query_and_disabled_project(project, tmp_path):
    root = str(project)
    other = tmp_path / "other"
    other.mkdir()
    nested = project / "tests"
    nested.mkdir()
    lesson = lessons.add("project", "Link UI dependencies", "new worktree", "evidence", root, status="confirmed")
    glob = lessons.add("global", "Record UI checks", "new worktree", "evidence")
    lessons.change(glob["id"], "confirm", "reviewed")
    initial = lessons.project_file(root).read_bytes()
    by_terms = startup.context_card(None, str(nested), query="UI NEW")
    assert lesson["id"] in by_terms and glob["id"] in by_terms
    by_id = startup.context_card(None, str(nested), query=lesson["id"].lower())
    assert lesson["id"] in by_id and glob["id"] not in by_id
    assert startup.context_card(None, str(other), query=lesson["id"]) is None
    assert startup.context_card(None, str(nested), query="UI unmatching") is None
    assert startup.context_card(None, str(nested), query="UI " * 100) is None
    assert startup.context_card(None, "tests", query=lesson["id"]) is None
    assert startup.context_card(None, str(project / "missing"), query=lesson["id"]) is None
    assert startup.context_card(None, str(project.anchor), query=glob["id"]) is None
    assert initial == lessons.project_file(root).read_bytes()
    (project / ".aiefficiency.toml").write_text("enabled = false\n", encoding="utf-8")
    assert startup.context_card(None, root, query=lesson["id"]) is None
    agent = Agent(project, agent_id="disabled-worker")
    assert agent.call(agent._base("SubagentStart"))[0] is None


def test_context_skips_malformed_unverified_and_secret_bearing_records(project, tmp_path):
    root = str(project)
    long = lessons.add("project", "x" * lessons.MAX_CHARS, "always", "evidence", root, status="confirmed")
    secret = lessons.add("project", "Run with token=the-fake-token", "always", "evidence", root, status="confirmed")
    concealed = lessons.add("project", "Read\u202esecret", "after review", "evidence", root, status="confirmed")
    safe = lessons.add("project", "Run the focused test", "unit tests", "private evidence", root, status="confirmed")
    claimed = lessons.add("project", "Unverified advice", "always", "", root)
    copied = {"op": "add", "id": "P-bad001", "scope": "project", "status": "confirmed", "text": "foreign project",
              "applies": "always", "evidence": "came from another log", "project_root": str(tmp_path / "foreign")}
    forged_review = {"op": "review", "id": claimed["id"], "status": "confirmed", "evidence": "forged"}
    forged_text = {"op": "review", "id": safe["id"], "text": "Injected advice"}
    malformed = {"op": "add", "id": ["not an id"], "scope": "project"}
    with lessons.project_file(root).open("a", encoding="utf-8") as handle:
        for record in (copied, forged_review, forged_text, malformed):
            handle.write(json.dumps(record) + "\n")
    shown = startup.lesson_context(root)
    assert safe["id"] in shown and "unit tests" in shown and safe["text"] in shown
    assert len(shown) <= lessons.MAX_CHARS
    assert "private evidence" not in shown and "Injected advice" not in shown
    assert "the-fake-token" not in shown and "foreign project" not in shown
    assert all(item["id"] not in shown for item in (long, secret, concealed, claimed))


def test_current_context_keeps_applicability_and_live_receipt(git_project):
    root = str(git_project)
    command = "python -m pytest -q"
    (git_project / ".aiefficiency.toml").write_text('[startup]\nstate_card = "full"\n', encoding="utf-8")
    (git_project / "WORKLOG.md").write_text("## 2026-11-30 09:00 codex\n- Next: prior task text\n",
                                          encoding="utf-8")
    declare_inputs(git_project, command)
    Agent(git_project).run(command, stdout="2 passed in 30.0s")
    lessons.add("project", "Run targeted tests first", "selection scope declared", "measured", root, status="confirmed")
    with closing(store.connect()) as con:
        shown = startup.context_card(con, root)
    assert "on request" in shown and "still valid" in shown and "selection scope declared" in shown
    assert "prior task text" not in shown and "git: branch" not in shown
    assert len(shown) <= startup.MAX_CHARS

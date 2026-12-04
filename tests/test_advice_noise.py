"""Audit 02.12 F-16: advice noise (unrecorded-check tip, lessons at their command, stale advice, advise-mode text)."""

import json

from conftest import Agent, context, declare_inputs
from test_long_checks import _long_history, commit, git, repo

from aiefficiency import lessons, paths, signals, store

MIXED = "Get-Process python; pytest -q"
CHECK = "python -m pytest -q"
LONG = "uv run pytest -q"


def _rows(sql, *args):
    con = store.connect()
    try:
        return [tuple(row) for row in con.execute(sql, args).fetchall()]
    finally:
        con.close()


# F-16 a. unrecorded-check tip: once per session, agent and repository -----------------------------------------

def test_unrecorded_tip_is_shown_once_for_all_worktrees_of_one_repository(git_project, tmp_path):
    copies = [git_project]
    for i in range(2):
        copies.append(tmp_path / f"wt{i}")
        git(git_project, "worktree", "add", "-q", "--detach", str(copies[-1]))
    assert len({paths.project_id(str(c)) for c in copies}) == 3, "each worktree is its own project"
    agent = Agent(git_project, session="one-session")
    actions = []
    for copy in copies:
        agent.cwd = str(copy)
        actions.append(agent.run(MIXED)[1][1])
    assert actions.count("unrecorded-check") == 1, actions


def test_unrecorded_tip_still_appears_in_a_second_repository_of_the_same_session(git_project, tmp_path):
    other = repo(tmp_path)
    agent = Agent(git_project, session="one-session")
    first = agent.run(MIXED)[1][1]
    agent.cwd = str(other)
    second = agent.run(MIXED)[1][1]
    third = agent.run(MIXED)[1][1]
    assert first == second == "unrecorded-check" and third != "unrecorded-check", (first, second, third)


# F-16 b. a lesson at its command: once per session, agent and lesson -------------------------------------------

def test_command_lesson_is_shown_once_per_session_agent_and_lesson(project):
    rec = lessons.add("project", "Check the actual clock", "when appending a timed entry", "reviewed evidence",
                      str(project), "confirmed", command_contains=("add-content", "worklog.md"))
    agent = Agent(project)
    shows = ["Check the actual clock" in context(agent.pre(f"Add-Content WORKLOG.md '0{i}:01 entry'")[0])
             for i in range(3)]
    assert shows == [True, False, False]
    helper = Agent(project, session=agent.session, agent_id="helper")
    assert "Check the actual clock" in context(helper.pre("Add-Content WORKLOG.md '04:01 entry'")[0])
    assert sorted(_rows("SELECT agent, key FROM signals WHERE type='lesson_shown'")) == [
        ("", rec["id"]), ("helper", rec["id"])]


def test_lesson_on_a_held_command_waits_for_a_command_that_runs(project):
    declare_inputs(project, CHECK)
    agent = Agent(project)
    agent.run(CHECK, stdout="3 passed in 0.10s")
    rec = lessons.add("project", "Read the receipt before a rerun", "before running pytest again", "reviewed evidence",
                      str(project), "confirmed", command_contains=("pytest",))
    out, action = agent.pre(CHECK)
    assert action == "hold", action
    assert "Read the receipt before a rerun" not in json.dumps(out)
    assert _rows("SELECT key FROM signals WHERE type='lesson_shown'") == []
    out, action = agent.pre("python -m pytest -q -k other")
    assert action != "hold" and "Read the receipt before a rerun" in context(out), action
    assert _rows("SELECT key FROM signals WHERE type='lesson_shown'") == [(rec["id"],)]


# F-16 c. uncommitted files alone are not a reason for "may be outdated" ------------------------------------------

def test_one_uncommitted_file_without_commits_gives_no_stale_advice(tmp_path):
    p = repo(tmp_path)
    con = store.connect()
    _long_history(con, paths.project_id(str(p)), "uv run pytest")
    con.close()
    (p / "scratch.py").write_text("dirty = 1\n", encoding="utf-8")
    assert "may be outdated" not in context(Agent(p).pre(LONG)[0])
    commit(p, "other.py", "Y = 7\n")
    commit(p, "other.py", "Y = 8\n")
    (p / "scratch.py").write_text("dirty = 2\n", encoding="utf-8")
    advice = context(Agent(p).pre(LONG)[0])
    assert "may be outdated" in advice and "uncommitted" in advice and "commits" in advice


def test_stale_reasons_count_uncommitted_files_only_with_branch_activity(tmp_path):
    from aiefficiency import config

    p = repo(tmp_path)
    cfg = config.load(str(p))
    con = store.connect()
    try:
        _long_history(con, "proj", "run_checks --full")
        assert signals.stale_reasons(con, str(p), "proj", "run_checks --full", 3, cfg)[1] == []
        commit(p, "other.py", "Y = 7\n")
        commit(p, "other.py", "Y = 8\n")
        reasons = signals.stale_reasons(con, str(p), "proj", "run_checks --full", 3, cfg)[1]
        assert reasons[0].startswith("the copy has 3") and any("commits" in r for r in reasons)
    finally:
        con.close()


# F-16 d. the advise mode does not claim the earlier result is this run's result ----------------------------------

def test_advise_mode_text_is_short_and_does_not_claim_an_earlier_result(project, monkeypatch):
    declare_inputs(project, CHECK)
    Agent(project).run(CHECK, stdout="3 passed in 0.10s")
    monkeypatch.setenv("AIEFF_MODE", "advise")
    out, action = Agent(project).pre(CHECK)
    text = context(out)
    assert action == "advise" and "Repeat run" in text and "PASSED" in text
    for claim in ("result of that earlier run", "not a new run", "issue the same command again", "Last lines"):
        assert claim not in text, claim
    assert "goes ahead" in text and len(text) < 500

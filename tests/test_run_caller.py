"""Release 1.4.7: `aieff run` finds its caller without AIEFF_TOOL_USE_ID.
The acceptance tests failed on the code before the fix."""

import os
import time
from contextlib import closing

from conftest import Agent
from test_checkrun import PY

from aiefficiency import attribution, checkrun, store
from aiefficiency.paths import cwd_key, project_id


def _no_codex(monkeypatch):
    for key in [k for k in os.environ if k.startswith("CODEX_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("AIEFF_TOOL_USE_ID", raising=False)


def _start(con, folder):
    spec = checkrun.RunSpec([PY, "-c", "pass"], str(folder))
    _, _, info = checkrun.reusable(con, spec)
    rid = checkrun.start_record(con, spec, info)
    return con.execute("SELECT agent,agent_role,tool_use_id FROM runs WHERE id=?", (rid,)).fetchone()


def test_aieff_run_of_a_subagent_is_attributed_without_a_call_id(git_project, monkeypatch):
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-147")
    sub = Agent(git_project, session="sess-147", agent_id="agent-sub-9")
    sub.pre(f"aieff run -- {PY} -c pass")
    with closing(store.connect()) as con:
        assert tuple(_start(con, git_project)) == ("agent-sub-9", "subagent", sub.last_id)
        # The consumed call does not name the next run.
        assert tuple(_start(con, git_project)) == (None, None, None)


def test_two_pending_identical_calls_leave_both_runs_unknown(git_project, monkeypatch):
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-147")
    for agent in ("agent-A", "agent-B"):
        Agent(git_project, session="sess-147", agent_id=agent).pre(f"aieff run -- {PY} -c pass")
    with closing(store.connect()) as con:
        assert tuple(_start(con, git_project)) == (None, None, None)
        assert tuple(_start(con, git_project)) == (None, None, None)
        assert con.execute("SELECT COUNT(*) FROM signals WHERE type='aieff_run_call' AND status='pending'").fetchone()[0] == 2


def test_old_pending_calls_expire_and_never_name_a_run(git_project, monkeypatch):
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-147")
    sub = Agent(git_project, session="sess-147", agent_id="agent-old")
    sub.pre(f"aieff run -- {PY} -c pass")
    with closing(store.connect()) as con:
        con.execute("UPDATE signals SET t=t-121 WHERE type='aieff_run_call'")
        assert tuple(_start(con, git_project)) == (None, None, None)
        assert con.execute("SELECT status FROM signals WHERE type='aieff_run_call'").fetchone()[0] == "expired"


def _codex_without_session(monkeypatch):
    """Codex ran the command without CODEX_THREAD_ID (in one measurement more than half of the Codex `aieff run`
    receipts over 14 days had no session, while the hook had the call with its session)."""
    _no_codex(monkeypatch)
    for key in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_HOME", "C:\\codex-home")


def _caller_of_next_run(con, folder):
    spec = checkrun.RunSpec([PY, "-c", "pass"], str(folder))
    _, _, info = checkrun.reusable(con, spec)
    actor = attribution.caller(con, attribution.cli_actor(), info["project"], info["eff"], tuple(spec.argv))
    rid = checkrun.start_record(con, spec, info, actor)
    return tuple(con.execute("SELECT client,session,tool_use_id FROM runs WHERE id=?", (rid,)).fetchone())


def test_a_run_without_its_session_variable_takes_the_session_of_the_one_pending_call(git_project, monkeypatch):
    _codex_without_session(monkeypatch)
    lead = Agent(git_project, client="codex", session="thread-7")
    lead.pre(f"aieff run -- {PY} -c pass")
    with closing(store.connect()) as con:
        assert _caller_of_next_run(con, git_project) == ("codex", "thread-7", lead.last_id)
        assert _caller_of_next_run(con, git_project) == ("codex", None, None), "the consumed call names no other run"


def test_a_run_without_its_session_variable_stays_unknown_between_two_sessions(git_project, monkeypatch):
    _codex_without_session(monkeypatch)
    for session in ("thread-7", "thread-8"):
        Agent(git_project, client="codex", session=session).pre(f"aieff run -- {PY} -c pass")
    with closing(store.connect()) as con:
        assert _caller_of_next_run(con, git_project) == ("codex", None, None)
        assert con.execute("SELECT COUNT(*) FROM signals WHERE type='aieff_run_call' AND status='pending'").fetchone()[0] == 2


def test_other_session_or_folder_does_not_claim_a_pending_call(git_project, tmp_path, monkeypatch):
    _no_codex(monkeypatch)
    folder = str(git_project)
    argv = (PY, "-c", "pass")
    with closing(store.connect()) as con:
        con.execute("INSERT INTO signals(type,status,session,client,project,key,t,tool_use_id,agent,cwd_key) "
                    "VALUES ('aieff_run_call','pending','sess-147','claude',?,?,?,'call-1','agent-X',?)",
                    (project_id(folder), attribution.digest(argv), time.time(), cwd_key(folder)))
        actor = attribution.Actor("claude", "sess-147")
        assert attribution.caller(con, attribution.Actor("claude", "other"), project_id(folder), folder, argv).agent is None
        assert attribution.caller(con, attribution.Actor("codex", "sess-147"), project_id(folder), folder, argv).agent is None
        assert attribution.caller(con, actor, project_id(folder), str(git_project / "sub"), argv).agent is None
        assert attribution.caller(con, actor, project_id(folder), folder, (PY, "-c", "1")).agent is None
        assert attribution.caller(con, actor, project_id(folder), folder, None).agent is None
        assert attribution.caller(con, actor, project_id(folder), folder, argv).agent == "agent-X"

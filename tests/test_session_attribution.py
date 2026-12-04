import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from conftest import Agent
from test_long_checks import commit, env_cases, git, record, repo

from aiefficiency import attribution, cli, events, session_report, signals, store
from aiefficiency.paths import cwd_key, project_id


def test_claude_agent_metadata_without_identity_remains_unknown():
    event = events.from_payload({
        "hook_event_name": "PostToolUse", "session_id": "session-A", "agent_type": "general-purpose",
    }, "claude")
    assert attribution.hook_actor(event).role is None


def test_parallel_hooks_isolate_agent_client_and_worktree(git_project, tmp_path):
    adjacent = tmp_path / "linked"
    git(git_project, "worktree", "add", "--detach", str(adjacent))
    runs = [
        (Agent(git_project, session="session-A"), "task-1"),
        (Agent(git_project, session="session-A"), "task-2"),
        (Agent(git_project, session="session-A", agent_id="helper-1"), "task-1"),
        (Agent(git_project, client="codex", session="session-A"), "task-1"),
        (Agent(adjacent, session="session-A"), "task-1"),
        (Agent(git_project, session="session-B"), "task-1"),
    ]

    def invoke(item):
        actor, task = item
        common = {"tool_name": "Bash", "tool_use_id": "same-call",
                  "tool_input": {"command": "pytest -q"}, "task_id": task}
        actor.call({**actor._base("PreToolUse"), **common})
        post = {**actor._base("PostToolUseFailure"), **common, "error": "Exit code 1\n1 failed"}
        actor.call(post)
        actor.call(post)

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(invoke, runs))
    with closing(store.connect()) as con:
        rows = con.execute("SELECT * FROM runs ORDER BY id").fetchall()
        assert len(rows) == len(runs) and all(row["outcome"] == "fail" for row in rows)
        assert {row["agent_role"] for row in rows} == {"main", "subagent", None}
        rep = session_report.build(con, str(git_project), "claude", "session-A", 7, 10)
        assert {row["agent"] for row in rep["observed"]["receipts"]} == {"unknown", "helper-1"}
        assert {row["task_id"] for row in rep["observed"]["receipts"]} == {"task-1", "task-2"}
        assert all(row["tool_use_id"] == "same-call" for row in rep["observed"]["receipts"])
        # 1.4.7 (audit F-05): the linked worktree of the same repository belongs to the session report.
        assert rep["coverage"]["observations"] == 8
        assert {row["worktree"] for row in rep["observed"]["receipts"]} == {cwd_key(str(git_project)), cwd_key(str(adjacent))}
        assert rep["worktree"] == cwd_key(str(git_project))
        assert con.execute("SELECT COUNT(*) FROM measurements WHERE event='postfail'").fetchone()[0] == len(runs)


def test_wrong_scope_or_missing_identity_cannot_claim_receipt(git_project, tmp_path):
    a = Agent(git_project)
    a.pre("pytest -q")
    identical = {"tool_name": "Bash", "tool_use_id": a.last_id, "tool_input": {"command": "pytest -q"},
                 "tool_response": {"stdout": "1 passed", "stderr": ""}}
    foreign = tmp_path / "unmarked"
    foreign.mkdir()
    a.call({**a._base("PostToolUse"), **identical, "cwd": str(foreign)})
    a.call({**a._base("PostToolUse"), **identical, "cwd": ""})
    a.call({**a._base("PostToolUse"), **identical, "session_id": None})
    a.call({**a._base("PostToolUse"), **identical, "task_id": "other"})
    a.call({**a._base("PostToolUse"), **identical, "tool_input": {"command": "pytest -v"}})
    with closing(store.connect()) as con:
        assert con.execute("SELECT outcome FROM runs").fetchone()[0] == "running"
        assert con.execute("SELECT COUNT(*) FROM measurements WHERE project IS NULL").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM measurements WHERE session IS NULL").fetchone()[0] == 1
    a.call({**a._base("PostToolUse"), **identical})
    with closing(store.connect()) as con:
        assert con.execute("SELECT outcome FROM runs").fetchone()[0] == "pass"


def test_aieff_run_post_keeps_the_explicit_check_project(git_project, tmp_path):
    neighbor = tmp_path / "adjacent project"
    neighbor.mkdir()
    git(neighbor, "init")
    agent = Agent(git_project, client="codex", session="root-session", agent_id="neighbor-agent")
    command = f'aieff run --force --cwd "{neighbor}" -- pytest -q'
    common = {"tool_name": "Bash", "tool_use_id": "neighbor-check", "turn_id": "neighbor-turn",
              "tool_input": {"command": command}}
    agent.call({**agent._base("PreToolUse"), **common})
    agent.call({**agent._base("PostToolUse"), **common, "tool_response": "1 passed"})
    with closing(store.connect()) as con:
        report = session_report.build(con, str(neighbor), "codex", "root-session", 7, 10)
        assert report["coverage"]["observations"] == 2
        assert report["worktree"] == cwd_key(str(neighbor))
        assert report["observed"]["receipts"] == []
        outer = session_report.build(con, str(git_project), "codex", "root-session", 7, 10)
        assert outer["coverage"]["observations"] == 0
        assert {tuple(r) for r in con.execute("SELECT event,project,agent,tool_use_id FROM measurements")} == {
            (event, project_id(str(neighbor)), "neighbor-agent", "neighbor-check") for event in ("pre", "post")
        }


def test_client_surface_turn_and_tool_elapsed_require_observed_evidence(git_project, monkeypatch):
    payload = {"cwd": str(git_project), "session_id": "session-1", "turn_id": "turn-1", "tool_use_id": "call-1",
               "tool_name": "Bash", "hook_event_name": "PostToolUse",
               "tool_response": "Chunk ID: ok\nWall time: 0.125 seconds\nProcess exited with code 0\nOutput:\nOK"}
    monkeypatch.setenv("CODEX_THREAD_ID", "session-1")
    for key in ("CODEX_SESSION_ID", "CODEX_CONVERSATION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "Codex Desktop")
    ev = events.from_payload(payload, "codex")
    who = attribution.hook_actor(ev)
    assert (who.surface, who.turn, who.call, who.role) == ("codex-desktop", "turn-1", "call-1", None)
    assert (ev.duration_ms, ev.duration_source) == (125, "client_wall")
    monkeypatch.setenv("CODEX_SESSION_ID", "conflicting")
    assert attribution.hook_actor(ev).surface is None
    assert attribution.hook_actor(events.from_payload({**payload, "session_id": ["fabricated"]}, "codex")).session is None


def test_report_waits_links_and_process_lookup_are_scope_safe(git_project, project, monkeypatch, capsys):
    monkeypatch.chdir(git_project)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "wait-owner")
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_CONVERSATION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(attribution, "cli_actor", lambda: attribution.Actor("claude", "wait-owner", surface="claude-code"))
    now = time.time()
    with closing(store.connect()) as con:
        for root in (git_project, project):
            con.execute("INSERT INTO runs(project,root,kind,client,session,outcome,t_start,pid,runner_created_ticks,"
                        "child_pid,child_created_ticks) "
                        "VALUES(?,?,'git','claude','check-owner','pass',?,?,?,?,?)",
                        (project_id(str(root)), str(root), now, 10, 7 if root == git_project else 8, 15, 7))
        assert attribution.process_receipt(con, 10, 7)["receipt_id"] == 1
        assert attribution.process_receipt(con, 10, 8)["receipt_id"] == 2
        assert attribution.process_receipt(con, 10, 9)["status"] == "unknown"
        assert attribution.process_receipt(con, 15, 7)["status"] == "unknown"
        con.execute("UPDATE runs SET child_created_ticks=8 WHERE id=2")
        assert attribution.process_receipt(con, 15, 7)["process_role"] == "child"
        assert attribution.process_receipt(con, 15, 7.0)["status"] == "unknown"
    assert cli.main(["wait", "1", "2", "--timeout", "0", "--json"]) == 0  # two PASSes of unknown validity (F-18)
    assert json.loads(capsys.readouterr().out)["finished"]
    assert cli.main(["report", "--current", "--compare", "check-owner", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["observed"]["receipt_waits"][0]["receipts_in_project"] == [{"id": 1, "provenance": "external"}]
    assert report["observed"]["tool_and_wait_time"][0]["source"] == "monotonic"
    assert report["observed"]["receipts"] == []
    assert [row["id"] for row in report["comparison"]["observed"]["receipts"]] == [1]
    assert report["observed"]["tokens"]["cache_write"] == "unknown"
    assert cli.main(["report", "--session", "", "--json"]) == 2


def test_repeated_common_notice_preserves_first_changed_and_explicit_receipts(tmp_path):
    p = repo(tmp_path)
    base = git(p, "rev-parse", "HEAD^{tree}")
    first_state = commit(p, "other.py", "Y = 2\n")
    now = time.time()
    original, _ = record(p, tmp_path, 1, "other-branch", base, env_cases(), now - 90)
    notices = [
        record(p, tmp_path, n, "current-branch", first_state, env_cases(), now - 80 + n)[0]
        for n in range(2, 12)
    ]
    with closing(store.connect()) as con:
        con.execute("UPDATE runs SET project=?,agent_role='main',session='s',cwd_key=?,identity_key='check',env='pkg',env_post='pkg'",
                    (project_id(str(p)), cwd_key(str(p))))
        con.execute("UPDATE runs SET fp_pre='new',fp_post='new' WHERE id IN (?,?)", (notices[2], notices[3]))
        con.execute("UPDATE runs SET agent_role=NULL WHERE id=?", (notices[4],))
        con.execute("UPDATE runs SET independent=1 WHERE id=?", (notices[6],))
        changed = signals.notes_of(con, notices[7])
        changed["common"]["evidence"] = "new-evidence-with-same-display"
        con.execute("UPDATE run_meta SET notes=? WHERE run_id=?", (json.dumps(changed), notices[7]))
        con.execute("UPDATE run_meta SET notes=? WHERE run_id=?", (json.dumps(changed), notices[8]))
        assert all(signals.notes_of(con, rid)["common"]["first"]["id"] == original for rid in notices)
        assert [bool(signals.automatic_lines(con, rid, allow_suppression=rid != notices[5])) for rid in notices] == [
            True, False, True, False, True, True, True, True, False, True,
        ]
        for rid in notices:
            assert "Likely a shared cause" in signals.note_lines(signals.notes_of(con, rid))[0]
        rep = session_report.build(con, str(p), "claude", "s", 7, 10)
        assert rep["proven_savings"]["automatic_notices_suppressed"] == 3
        assert rep["proven_savings"]["net_time_ms"] == "unknown"

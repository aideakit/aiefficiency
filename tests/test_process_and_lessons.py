import concurrent.futures
import json
import os

from conftest import Agent, context, run_hook_process

from aiefficiency import lessons, store

CMD = "python -m pytest -q"


def _env(state):
    return {**os.environ, "AIEFF_STATE_DIR": str(state)}


def test_process_fail_open_on_garbage_and_corrupt_db(isolated_state, project):
    env = _env(isolated_state)
    r = run_hook_process(None, env, raw=b"\x00not json")
    assert r.returncode == 0 and r.stdout == b""
    isolated_state.mkdir(parents=True, exist_ok=True)
    (isolated_state / "aieff.sqlite3").write_bytes(b"this is not a database" * 100)
    payload = {"session_id": "s", "cwd": str(project), "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_use_id": "1", "tool_input": {"command": CMD}}
    r = run_hook_process(payload, env)
    assert r.returncode == 0 and r.stdout == b""
    assert "DatabaseError" in (isolated_state / "errors.log").read_text(encoding="utf-8")


def test_disable_flag_and_env(isolated_state, project):
    from conftest import declare_inputs

    (project / ".aiefficiency.toml").write_text("[gate]\nhold = true\n", encoding="utf-8")  # the hook hold is off by default (1.8.9)
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD)
    payload = {"session_id": "z", "cwd": str(project), "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_use_id": "9", "tool_input": {"command": CMD}}
    env = _env(isolated_state)
    assert b"deny" in run_hook_process(payload, env).stdout
    (isolated_state / "DISABLED").write_text("x", encoding="utf-8")
    assert run_hook_process(payload, env).stdout == b""
    (isolated_state / "DISABLED").unlink()
    assert run_hook_process(payload, {**env, "AIEFF_DISABLE": "1"}).stdout == b""


def test_parallel_hook_processes(isolated_state, project):
    env = _env(isolated_state)

    def one(i):
        sid = f"s{i}"
        pre = {"session_id": sid, "cwd": str(project), "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_use_id": f"t{i}", "tool_input": {"command": f"pytest -k case{i}"}}
        post = {**pre, "hook_event_name": "PostToolUse", "duration_ms": 10,
                "tool_response": {"stdout": "1 passed", "stderr": "", "interrupted": False}}
        r1, r2 = run_hook_process(pre, env), run_hook_process(post, env)
        return r1.returncode, r2.returncode

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(one, range(16)))
    assert all(r == (0, 0) for r in results)
    con = store.connect()
    assert con.execute("SELECT COUNT(*) FROM runs WHERE outcome='pass'").fetchone()[0] == 16
    con.close()
    assert not (isolated_state / "errors.log").exists()


def test_session_start_shows_only_confirmed_lessons(project):
    root = str(project)
    cand = lessons.add("project", "Use the cached e2e result", "suite unchanged", "", root)
    a = Agent(project)
    out, action = a.call({**a._base("SessionStart"), "source": "startup"})
    assert out is None and action == "no-lessons"
    lessons.change(cand["id"], "confirm", "held 3 identical runs on 26.11", root)
    out, _ = a.call({**a._base("SessionStart"), "source": "startup"})
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "Use the cached e2e result" in text and "suite unchanged" in text
    lessons.change(cand["id"], "retire", "suite was rewritten", root)
    assert a.call({**a._base("SessionStart"), "source": "startup"})[0] is None


def test_lessons_promote_and_review_due(project):
    root = str(project)
    rec = lessons.add("project", "Run unit tests before e2e", "python repos", "measured", root, status="confirmed", review_days=-1)
    shown = lessons.for_session(root)
    assert shown and shown[0]["text"].endswith("(review due)")
    g = lessons.promote(rec["id"], root, "seen in 2 projects")
    assert g["scope"] == "global" and g["status"] == "candidate"
    assert all(x["id"] != g["id"] for x in lessons.for_session(root))
    lessons.change(g["id"], "confirm", "reviewed for v1.1")
    assert any(x["id"] == g["id"] for x in lessons.for_session(root))


def test_confirmed_needs_evidence(project):
    import pytest

    with pytest.raises(ValueError):
        lessons.add("project", "x", "y", "", str(project), status="confirmed")


def test_pre_shell_repeats_a_confirmed_lesson_at_its_command(project):
    agent = Agent(project)
    lessons.add("project", "Check the actual clock", "when appending a timed entry", "reviewed evidence",
                str(project), "confirmed", command_contains=("add-content", "worklog.md"))
    assert "Check the actual clock" not in context(agent.pre("Get-Content WORKLOG.md")[0])
    assert "Check the actual clock" in context(agent.pre("Add-Content WORKLOG.md '08:01 entry'")[0])
    # Once per session, agent and lesson: the next matching command gets no copy.
    assert "Check the actual clock" not in context(agent.pre("Add-Content WORKLOG.md '09:01 entry'")[0])


def test_report(project):
    from conftest import declare_inputs

    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD, duration_ms=30000)
    Agent(project).pre(CMD)
    from aiefficiency import report

    rep = report.build(1)
    assert rep["rerun_holds"]["accepted"] == 1 and rep["rerun_holds"]["estimated_saved_s"] == 30.0
    assert rep["rerun_holds"]["shown_without_observed_override"] == 1
    assert "1 shown without observed override" in report.render_text(rep)
    assert rep["top_held_commands"] == [{"key": CMD, "n": 1}]
    json.dumps(rep)

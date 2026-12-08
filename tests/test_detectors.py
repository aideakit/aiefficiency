import time

from conftest import Agent, context, declare_inputs, denied

from aiefficiency import fingerprint, store

CMD = "python -m pytest -q"


def test_identical_rerun_held_with_result_then_deliberate_repeat_runs(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    pre, post = a.run(CMD, stdout="12 passed in 40.1s", duration_ms=40100)
    assert pre[0] is None and post[0] is None
    out, action = a.pre(CMD)
    assert denied(out) and action == "hold"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "PASSED" in reason and "12 passed" in reason and "40 s" in reason and "earlier run, not a new run" in reason
    assert "only if you need individual test output" in reason
    out, action = a.pre(CMD)  # the agent decides it really needs the run
    assert out is None and action == "override"


def test_other_session_and_subagent_get_the_result(project):
    declare_inputs(project, CMD)
    Agent(project).run(CMD, stdout="3 passed")
    other = Agent(project)
    assert denied(other.pre(CMD)[0])
    sub = Agent(project, session=other.session, agent_id="agent-1")
    out, _ = sub.pre(CMD)
    assert denied(out)
    assert "by another session" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_change_in_any_file_allows_rerun(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD)
    time.sleep(0.02)
    (project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    assert a.pre(CMD)[0] is None
    (project / "new_test.py").write_text("", encoding="utf-8")
    assert Agent(project).pre(CMD)[0] is None


def test_git_project_change_allows_rerun_and_no_index_lock(git_project):
    declare_inputs(git_project, CMD)
    a = Agent(git_project)
    a.run(CMD)
    assert denied(Agent(git_project).pre(CMD)[0])
    assert not (git_project / ".git" / "index.lock").exists()
    time.sleep(0.02)
    (git_project / "mod.py").write_text("X = 3\n", encoding="utf-8")
    assert Agent(git_project).pre(CMD)[0] is None


def test_failed_run_is_not_held_but_identical_failure_is_flagged(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    _, post = a.run(CMD, stdout="1 failed: assert 1 == 2", exit_code=1)
    assert post[0] is None
    pre, post = a.run(CMD, stdout="1 failed: assert 1 == 2", exit_code=1)
    assert pre[0] is None
    assert "Same failure" in context(post[0])
    _, post = a.run(CMD, stdout="1 failed: assert 1 == 2", exit_code=1)
    assert post[0] is None  # said once per state


def test_non_verification_commands_are_never_held(project):
    a = Agent(project)
    a.run("python script.py")
    out, action = a.pre("python script.py")
    assert out is None and action == "not-verification"


def test_different_directory_not_held(project):
    declare_inputs(project, CMD)
    (project / "sub").mkdir()
    Agent(project).run(CMD)
    assert Agent(project / "sub").pre(CMD)[0] is None


def test_shell_window_that_keeps_the_last_lines_is_the_same_check(project):
    # Until 1.4.8 a window had its own identity, so a windowed repeat ran again.
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD, stdout="\n".join(f"line {i}" for i in range(100)))
    out, _ = a.pre(CMD + " 2>&1 | tail -5")
    assert denied(out)
    assert not denied(Agent(project).pre(CMD + " | head -5")[0])
    assert denied(Agent(project).pre(CMD)[0])


def test_window_tip_when_output_was_cut(project):
    a = Agent(project)
    a.run(CMD + " | tail -3")
    out, _ = a.pre(CMD + " | tail -40")
    assert out is not None and not denied(out) and f"run -- {CMD}`: its receipt keeps the full log" in context(out)


def test_advise_mode_and_project_off(project, monkeypatch):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD)
    monkeypatch.setenv("AIEFF_MODE", "advise")
    out, _ = Agent(project).pre(CMD)
    assert not denied(out) and "Repeat run" in context(out)
    monkeypatch.delenv("AIEFF_MODE")
    (project / ".aiefficiency.toml").write_text("enabled = false\n", encoding="utf-8")
    assert Agent(project).pre(CMD) == (None, "not-verification")


def test_old_result_expires(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD)
    con = store.connect()
    con.execute("UPDATE runs SET t_end = t_end - 7 * 3600")
    con.close()
    assert Agent(project).pre(CMD)[0] is None


def test_background_and_interrupted_runs_are_not_reused(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.pre(CMD)
    a.call({**a._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": a.last_id,
            "tool_input": {"command": CMD, "run_in_background": True}, "tool_response": {"backgroundTaskId": "x"}})
    assert Agent(project).pre(CMD)[0] is None


def test_unknown_fingerprint_never_holds(project, monkeypatch):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD)
    monkeypatch.setattr(fingerprint, "MAX_ENTRIES", 0)
    assert Agent(project).pre(CMD)[0] is None


def test_codex_flow(project):
    declare_inputs(project, CMD)
    a = Agent(project, client="codex")
    a.run(CMD, stdout="5 passed")
    out, _ = Agent(project, client="codex").pre(CMD)
    assert denied(out) and "PASSED" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_codex_unknown_exit_is_recorded_without_hold(project):
    declare_inputs(project, CMD)
    a = Agent(project, client="codex")
    a.pre(CMD)
    con = store.connect()
    con.execute("UPDATE runs SET t_start = t_start - 30")
    con.close()
    a.call({**a._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": a.last_id, "tool_input": {"command": CMD},
            "tool_response": "5 passed"})
    out, _ = Agent(project, client="codex").pre(CMD)
    assert not denied(out)
    con = store.connect()
    assert con.execute("SELECT outcome FROM runs ORDER BY id LIMIT 1").fetchone()[0] == "unknown"
    con.close()


def test_repeat_output_shell_third_time_and_once(project):
    """Release 1.8.9 (plan v3 R2): ordinary shell posts exit at the screen with no repeat-output advice."""
    a = Agent(project)
    for _ in range(4):
        out, act = a.run("git status", stdout="clean")[1]
        assert out is None and act == "ordinary-post"


def test_codex_output_timing_noise_ignored(project):
    """Timing headers are still stripped by stable_text; ordinary Codex shell posts exit at the screen."""
    from aiefficiency import detectors

    a = Agent(project, client="codex")
    for _ in range(3):
        out, act = a.run("Get-Process x", stdout="nothing")[1]
        assert out is None and act == "ordinary-post"
    assert detectors.stable_text("Chunk ID: a\nWall time: 0.1 s\nOutput:\nnothing\n") == \
        detectors.stable_text("Chunk ID: b\nWall time: 9.4 s\nOutput:\nnothing\n")


def test_repeat_read_big_file_second_time(project):
    a = Agent(project)
    big = "x" * 5000
    assert a.read(project / "mod.py", big)[0] is None
    assert "Reading mod.py" in context(a.read(project / "mod.py", big)[0])


def test_edit_or_compaction_resets_streak(project):
    a = Agent(project)
    small = "abc"
    a.read(project / "mod.py", small)
    a.read(project / "mod.py", small)
    a.edit(project / "mod.py")
    assert a.read(project / "mod.py", small)[0] is None
    a.read(project / "mod.py", small)
    a.compact()
    assert a.read(project / "mod.py", small)[0] is None


def test_subagent_has_its_own_context(project):
    main = Agent(project)
    sub = Agent(project, session=main.session, agent_id="a1")
    big = "y" * 5000
    main.read(project / "mod.py", big)
    assert sub.read(project / "mod.py", big)[0] is None


def test_advice_is_capped_per_context(project):
    a = Agent(project)
    shown = 0
    for i in range(20):
        f = project / f"f{i}.py"
        for _ in range(3):
            out, _ = a.read(f, f"same {i}")
        shown += bool(context(out))
    assert shown == 12


def test_saved_output_is_redacted(project):
    a = Agent(project)
    a.run(CMD, stdout="token=abcdefghijklmnop123 and sk-ABCDEFGHIJKLMNOPQRSTUV\n1 passed")
    con = store.connect()
    row = con.execute("SELECT out_file, out_tail FROM runs").fetchone()
    con.close()
    with open(row["out_file"], encoding="utf-8") as f:
        text = f.read()
    assert "abcdefghijklmnop123" not in text and "sk-ABCDEF" not in text and "<redacted>" in text
    assert "sk-ABCDEF" not in row["out_tail"]


def test_project_inside_ignored_folder_of_parent_repo(git_project):
    (git_project / ".gitignore").write_text("Temp/\n", encoding="utf-8")
    nested = git_project / "Temp" / "demo"
    nested.mkdir(parents=True)
    (nested / "pyproject.toml").write_text("[project]\nname='n'\n", encoding="utf-8")
    (nested / "lib.py").write_text("A = 1\n", encoding="utf-8")
    declare_inputs(nested, CMD)
    a = Agent(nested)
    a.run(CMD)
    assert denied(Agent(nested).pre(CMD)[0])
    time.sleep(0.02)
    (nested / "lib.py").write_text("A = 2\n", encoding="utf-8")
    assert Agent(nested).pre(CMD)[0] is None


def test_schema_v1_database_is_migrated(isolated_state, project):
    import sqlite3

    isolated_state.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(isolated_state / "aieff.sqlite3")
    con.executescript(store.SCHEMA.replace("root TEXT, kind TEXT,", "root TEXT,"))
    con.execute("PRAGMA user_version=1")
    con.commit()
    con.close()
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD)
    assert denied(Agent(project).pre(CMD)[0])


def test_docs_change_still_held_and_named(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run(CMD)
    time.sleep(0.05)
    (project / "WORKLOG.md").write_text("## entry\n", encoding="utf-8")
    out, _ = Agent(project).pre(CMD)
    assert denied(out)
    assert "WORKLOG.md" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_docs_counted_when_project_says_so(project):
    (project / ".aiefficiency.toml").write_text("[fingerprint]\nignore = []\n", encoding="utf-8")
    a = Agent(project)
    a.run(CMD)
    time.sleep(0.05)
    (project / "README.md").write_text("changed\n", encoding="utf-8")
    assert Agent(project).pre(CMD)[0] is None


def test_git_docs_change_invalidates_and_journal_change_holds(git_project):
    declare_inputs(git_project, CMD)
    a = Agent(git_project)
    a.run(CMD)
    time.sleep(0.05)
    (git_project / "WORKLOG.md").write_text("## entry\n", encoding="utf-8")
    out, _ = Agent(git_project).pre(CMD)
    assert denied(out) and "WORKLOG.md" in out["hookSpecificOutput"]["permissionDecisionReason"]
    (git_project / "NOTES.md").write_text("x\n", encoding="utf-8")  # a doc that a check might read
    out, action = Agent(git_project).pre(CMD)
    assert not denied(out) and action == "allow"
    (git_project / "mod.py").write_text("X = 9\n", encoding="utf-8")
    assert Agent(git_project).pre(CMD)[0] is None


def test_env_file_and_build_folder_count(git_project, project):
    a = Agent(git_project)
    a.run(CMD)
    time.sleep(0.05)
    (git_project / ".gitignore").write_text(".env\n", encoding="utf-8")
    a.run(CMD)
    time.sleep(0.05)
    (git_project / ".env").write_text("DB=other\n", encoding="utf-8")  # ignored by git, still compared
    assert Agent(git_project).pre(CMD)[0] is None
    (project / "build").mkdir()
    (project / "build" / "conf.py").write_text("A = 1\n", encoding="utf-8")
    b = Agent(project)
    b.run(CMD)
    time.sleep(0.05)
    (project / "build" / "conf.py").write_text("A = 2\n", encoding="utf-8")
    assert Agent(project).pre(CMD)[0] is None


UNIT_OK = "test_a ... ok\n\n----------------------------------------------------------------------\nRan 6 tests in 20.0s\n\nOK"
UNIT_FAIL = "FAIL: test_a\n----------------------------------------------------------------------\nRan 6 tests in 20.0s\n\nFAILED (failures=1)"


def test_piped_failure_with_exit_zero_is_not_a_pass(project):
    a = Agent(project)
    cmd = "python -m unittest discover -s tests -v 2>&1 | tail -n 15"
    a.run(cmd, stdout=UNIT_FAIL, exit_code=0)  # the pipe hides the failing exit code
    con = store.connect()
    assert con.execute("SELECT outcome FROM runs").fetchone()[0] == "fail"
    con.close()
    assert not denied(Agent(project).pre(cmd)[0])


def test_echo_exit_suffix_failure_detected(project):
    a = Agent(project)
    cmd = 'python -m pytest -q 2>&1; echo "EXIT=$?"'
    a.run(cmd, stdout="1 failed, 3 passed in 0.5s\nEXIT=1", exit_code=0)
    assert Agent(project).pre(cmd)[0] is None


def test_composed_pass_is_recorded_without_holding_any_invocation(project):
    a = Agent(project)
    command = f'cd "{project}" && python -m unittest discover -s tests -v 2>&1 | tail -n 15'
    _, post = a.run(command, stdout=UNIT_OK)
    assert post[1] == "recorded-pass"
    out, _ = Agent(project).pre(command)
    assert not denied(out)
    for variant in ["python -m unittest discover -s tests -v 2>&1 | tail -20",
                    'python -m unittest discover -s tests 2>&1; echo "EXIT=$?"',
                    "python -m unittest discover -s tests -q"]:
        assert not denied(Agent(project).pre(variant)[0])


def test_variant_of_failed_or_unproven_run_not_held(project):
    a = Agent(project)
    a.run("python -m unittest discover -s tests 2>&1 | tail -5", stdout="something without a summary", exit_code=0)
    assert Agent(project).pre("python -m unittest discover -s tests -v")[0] is None
    assert not denied(Agent(project).pre("python -m unittest discover -s tests 2>&1 | tail -5")[0])


def test_selection_flags_are_not_loosened(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run("python -m pytest -q", stdout="3 passed in 0.1s")
    assert Agent(project).pre("python -m pytest -q -k slow")[0] is None
    assert Agent(project).pre("python -m pytest -q tests/test_other.py")[0] is None


def test_override_with_a_variant_after_hold(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    a.run("python -m pytest -q", stdout="3 passed in 0.1s")
    b = Agent(project)
    assert denied(b.pre("python -m pytest -q")[0])
    out, action = b.pre("python -m pytest -v")
    assert out is None and action == "override"


def test_quick_checks_are_not_held(project, tmp_path):
    declare_inputs(project, "ruff check .")
    a = Agent(project)
    a.run("ruff check .", stdout="All checks passed!", duration_ms=2000)
    assert Agent(project).pre("ruff check .")[0] is None
    other = tmp_path / "other"
    other.mkdir()
    (other / ".aiefficiency.toml").write_text("[gate]\nmin_seconds = 1\n", encoding="utf-8")
    declare_inputs(other, "ruff check .")
    Agent(other).run("ruff check .", stdout="All checks passed!", duration_ms=2000)
    assert denied(Agent(other).pre("ruff check .")[0])

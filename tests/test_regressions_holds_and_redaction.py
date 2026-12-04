"""Regression tests for the findings of the independent review (26.11.2026)."""

import json
import os
import subprocess
import time

from conftest import Agent, context, declare_inputs, denied

from aiefficiency import classify, events, fingerprint, install, store
from aiefficiency.redact import redact

CMD = "python -m pytest -q"
OK = "3 passed in 30.0s"


def _other_project(tmp_path):
    other = tmp_path / "other"
    (other / "tests").mkdir(parents=True)
    (other / "pyproject.toml").write_text("[project]\nname='o'\n", encoding="utf-8")
    (other / "mod.py").write_text("Y = 1\n", encoding="utf-8")
    return other


def test_1_command_on_another_project_is_not_held(project, tmp_path):
    other = _other_project(tmp_path)
    cmd = f'python -m pytest -q "{other / "tests"}"'
    a = Agent(project)
    out, action = a.pre(cmd)
    assert out is None and action == "foreign-path"
    (other / "mod.py").write_text("Y = 2\n", encoding="utf-8")
    assert Agent(project).pre(cmd)[1] == "foreign-path"
    sub = f'(cd "{other}" && pytest)'  # the cd target becomes the working folder: right project, not foreign
    assert os.path.normcase(classify.effective_cwd(str(project), sub)) == os.path.normcase(str(other))
    assert not classify.foreign_paths(sub, str(other), str(other))
    assert classify.foreign_paths(f'pytest "{other / "tests"}"', str(project), str(project))
    assert not classify.foreign_paths(f'pytest "{project / "mod.py"}"', str(project), str(project))


def test_1_cd_forms_are_parsed():
    for cmd in ['cd /d "E:\\p" && pytest', '(cd /e/p && pytest)', 'cd "E:\\p" || exit 1; pytest']:
        target, rest = classify.split_cd(cmd)
        assert target is not None and rest.strip().startswith("pytest"), cmd


def test_2_newer_failure_cancels_older_pass(project):
    declare_inputs(project, CMD)
    Agent(project).run(CMD, stdout=OK)
    b = Agent(project)
    assert denied(b.pre(CMD)[0])
    assert b.pre(CMD)[0] is None  # deliberate rerun ...
    b.post(CMD, stdout="1 failed, 2 passed in 30.0s", exit_code=1)  # ... fails (e.g. database down)
    assert not denied(Agent(project).pre(CMD)[0])


def test_4_edit_during_a_run_is_not_counted_as_tested(project):
    a = Agent(project)
    a.pre(CMD)
    time.sleep(0.02)
    (project / "mod.py").write_text("X = 99\n", encoding="utf-8")  # another agent edits while tests run
    a.post(CMD, stdout=OK)
    assert Agent(project).pre(CMD)[0] is None


def test_5_reinstall_keeps_positions_of_later_foreign_groups(tmp_path, monkeypatch):
    xh = tmp_path / "codex"
    xh.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(xh))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (xh / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "", "hooks": [{"type": "command", "command": "a.exe"}]}]}}), encoding="utf-8")
    install.install(["codex"], rules=False)
    h = json.loads((xh / "hooks.json").read_text(encoding="utf-8"))
    h["hooks"]["PreToolUse"].append({"matcher": "", "hooks": [{"type": "command", "command": "later.exe"}]})
    (xh / "hooks.json").write_text(json.dumps(h), encoding="utf-8")
    monkeypatch.setattr(install, "PYTHONW", "C:/other/pythonw.exe")  # forces a real rewrite of our group
    install.install(["codex"], rules=False)
    pre = json.loads((xh / "hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert pre[0]["hooks"][0]["command"] == "a.exe"
    assert install._ours_only(pre[1]) and "C:/other/pythonw.exe" in pre[1]["hooks"][0]["command"]
    assert pre[2]["hooks"][0]["command"] == "later.exe"
    res = next(r for r in install.uninstall(["codex"], rules=False) if "file" in r)
    assert res["positions_shifted"] == ["PreToolUse: group 2 -> 1"]


def test_6_commands_are_stored_masked(project):
    cmd = "GITHUB_TOKEN=ghp_" + "a" * 36 + " python -m pytest -q"
    Agent(project).run(cmd, stdout=OK)
    con = store.connect()
    row = con.execute("SELECT cmd_key, base_key, loose_key FROM runs").fetchone()
    con.close()
    assert all("ghp_" not in (v or "") for v in row)
    assert not denied(Agent(project).pre(cmd)[0])


def test_7_redaction_formats_and_speed():
    for raw, secret in [('{"api_key": "abc123secret"}', "abc123secret"), ("--password hunter2", "hunter2"),
                        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"), ("postgres://u:pa55@h/db", "pa55"),
                        ("sk_live_" + "b" * 24, "b" * 24), ("AIza" + "C" * 35, "C" * 35), ("glpat-" + "d" * 20, "d" * 20)]:
        assert secret not in redact(raw), raw
    assert redact("tests/test_auth.py::test_login PASSED") == "tests/test_auth.py::test_login PASSED"
    t = time.perf_counter()
    redact("a-" * 8000)
    redact("token-" * 700)
    assert time.perf_counter() - t < 1.0


def test_8_codex_header_exit_code_wins():
    ev = events.from_payload({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "pytest"},
                              "tool_response": 'Chunk ID: a\nWall time: 0.1s\nProcess exited with code 1\n'
                                               'Output:\n{"exit_code": 0}'}, "codex")
    assert ev.exit_code == 1


def test_9_edits_in_bin_or_env_are_seen(project):
    for sub in ("bin", "env", "src/build"):
        d = project / sub
        d.mkdir(parents=True)
        (d / "tool.py").write_text("a\n", encoding="utf-8")
    before = fingerprint.compute(str(project), "walk").value
    time.sleep(0.02)
    (project / "bin" / "tool.py").write_text("b\n", encoding="utf-8")
    assert fingerprint.compute(str(project), "walk").value != before
    (project / "Temp").mkdir()
    mid = fingerprint.compute(str(project), "walk").value
    (project / "Temp" / "scratch.txt").write_text("x", encoding="utf-8")  # top-level Temp stays out
    assert fingerprint.compute(str(project), "walk").value == mid


def test_10_parent_snapshot_refuses_an_uncovered_nested_repository(git_project):
    nested = git_project / "vendor" / "lib"
    nested.mkdir(parents=True)
    (nested / "x.py").write_text("1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=nested, check=True, capture_output=True)
    assert "nested repository" in fingerprint._git_fingerprint(str(git_project), ()).note
    parent = fingerprint.compute(str(git_project), "git")
    assert parent.value is None and "nested repository" in parent.note
    before = fingerprint.compute(str(nested), "git").value
    (nested / "x.py").write_text("2\n", encoding="utf-8")
    assert before and fingerprint.compute(str(nested), "git").value != before
    assert fingerprint.compute(str(git_project), "git").value is None


def test_12_no_second_hold_after_a_deliberate_rerun(project):
    declare_inputs(project, CMD)
    Agent(project).run(CMD, stdout=OK)
    b = Agent(project)
    assert denied(b.pre(CMD)[0])
    assert b.pre(CMD)[1] == "override"
    b.post(CMD, stdout=OK)
    out, action = b.pre(CMD)
    assert out is None and action == "after-override"


def test_13_compound_commands_with_side_effects_are_not_checks():
    assert not classify.is_verification("npm run build && npm run deploy")
    assert not classify.is_verification("cargo build && ./target/debug/app fetch")
    assert not classify.is_verification("gradle publish -x test")
    assert classify.is_verification('cd "/e/p" && pytest -q && ruff check .; echo "EXIT=$?"')
    assert classify.is_verification("python -m pytest -q 2>&1 | tail -5")


def test_redacted_context_has_no_secret_in_hold_message(project):
    declare_inputs(project, CMD)
    Agent(project).run(CMD, stdout="password=hunter2xyz\n" + OK)
    out, _ = Agent(project).pre(CMD)
    assert denied(out) and "hunter2xyz" not in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert not context(None)
    assert os.path.exists(store.db_path())


def test_duplicate_invocations_of_one_call_are_ignored(project):
    declare_inputs(project, CMD)
    a = Agent(project)
    Agent(project).run(CMD, stdout=OK)
    payload = {**a._base("PreToolUse"), "tool_name": "Bash", "tool_use_id": "dup-1", "tool_input": {"command": CMD}}
    first, second = a.call(payload), a.call(payload)
    assert denied(first[0]) and second == (None, "duplicate")
    assert a.call(payload)[1] == "duplicate"  # still one hold, not an override
    con = store.connect()
    assert con.execute("SELECT status FROM signals WHERE type='rerun_hold'").fetchall()[0][0] == "shown"
    con.close()


def test_heredoc_text_is_not_a_check():
    cmd = "{ echo; cat <<'EOF'\n- Checks: pytest 82 passed; ruff check clean\nEOF\n} >> WORKLOG.md"
    assert not classify.is_verification(cmd)
    # writing a file first is a side effect: holding the command would skip it
    assert not classify.is_verification("cat <<'EOF' > conftest.py\nx = 1\nEOF\npytest -q")
    assert classify.is_verification("pytest -q\nruff check .")


def test_codex_code_mode_plain_output_is_reused(project):
    """Codex 0.166 code mode (live check 27.11): tool_response is the plain output, no exit code."""
    out = ("test_a (t.T.test_a) ... ok\n\n" + "-" * 70 + "\nRan 6 tests in 20.002s\n\nOK\n")
    cmd = "python -m unittest discover -s tests -v"
    declare_inputs(project, cmd)
    main = Agent(project, client="codex", session="s1")
    main.pre(cmd)
    from aiefficiency import store as st

    con = st.connect()
    con.execute("UPDATE runs SET t_start = t_start - 21 WHERE tool_use_id=?", (main.last_id,))
    con.close()
    main.call({**main._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": main.last_id,
               "tool_input": {"command": cmd}, "tool_response": out})
    con = st.connect()
    row = con.execute("SELECT outcome, exit_code FROM runs").fetchone()
    con.close()
    assert tuple(row) == ("pass", None)  # exit status is unknown in Codex; the unittest summary proves the pass
    sub = Agent(project, client="codex", session="s1", agent_id="child-1")
    held, _ = sub.pre(cmd)
    reason = held["hookSpecificOutput"]["permissionDecisionReason"]
    assert denied(held) and "main agent" in reason and "not a new run" in reason

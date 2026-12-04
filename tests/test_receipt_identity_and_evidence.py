"""Regression cases for receipt identity, evidence provenance, and applicable snapshots."""

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from conftest import Agent, declare_inputs, denied
from test_checkrun import aieff, no_min_seconds, rows

from aiefficiency import checkrun, classify, config, detectors, fingerprint, startup, store, verdict
from aiefficiency.events import from_payload
from aiefficiency.paths import project_id


def identity(argv, cwd, mode="direct"):
    return checkrun.command_identity(checkrun.display_command(argv), str(cwd), tuple(argv), mode)


def test_identity_compares_argv_and_shell_mode(project):
    assert identity(["rg", "sample"], project) != identity(["rg", "-v", "sample"], project)
    assert identity(["go", "test"], project) != identity(["go", "test", "-race"], project)
    assert identity(["pytest", "a  b.py"], project) != identity(["pytest", "a b.py"], project)
    assert identity(["pytest", "a b.py"], project) != identity(["pytest", "a", "b.py"], project)
    assert identity(["pytest", "-q", "tests"], project) == identity(["pytest", "-vv", "tests"], project)
    assert identity(["pytest", "--", "-v"], project) != identity(["pytest", "--"], project)
    assert identity(["pytest", "-q"], project) != identity(["pytest", "-q"], project, "shell")
    for text in ("pytest -q | tail -5", "pytest -q\nruff check .", "cd tests; pytest -q", "pytest -q; echo EXIT=0"):
        assert checkrun.command_identity(text, str(project)) != identity(["pytest", "-q"], project)


def test_rg_and_secret_values_each_execute(project):
    if not shutil.which("rg"):
        pytest.skip("rg unavailable")
    no_min_seconds(project)
    (project / "sample.txt").write_text("sample\nother\n", encoding="utf-8")
    declare_inputs(project, "rg sample sample.txt", "rg -v sample sample.txt")
    direct = aieff("run", "--", "rg", "sample", "sample.txt", cwd=project)
    inverse = aieff("run", "--", "rg", "-v", "sample", "sample.txt", cwd=project)
    assert direct.returncode == inverse.returncode == 0
    assert "\nlast lines:\nsample\n" in direct.stdout
    assert "\nlast lines:\nother\n" in inverse.stdout
    assert "not run again" in aieff("run", "--", "rg", "-v", "sample", "sample.txt", cwd=project).stdout
    for fixture in ("fixture value one", "fixture value two"):
        result = aieff("run", "--", sys.executable, "-c", "import sys; print(sys.argv[-1])", "--password", fixture,
                       cwd=project)
        assert result.returncode == 0 and "not run again" not in result.stdout and fixture not in result.stdout
    con = store.connect()
    recorded = con.execute("SELECT * FROM runs ORDER BY id").fetchall()
    assert len(recorded) == 4
    assert all(r["identity_key"] is None and "fixture value" not in r["cmd_key"] + r["out_tail"]
               for r in recorded[2:])
    con.close()


def test_quoted_secret_is_masked_in_raw_command_and_output(project):
    name = "synthetic fixture with spaces"
    cmd = f'python -m pytest --password="{name}"'
    a = Agent(project)
    a.run(cmd, stdout=name)
    row = rows()[0]
    assert row["identity_key"] is None and name not in row["cmd_key"] and name not in row["out_tail"]
    assert not denied(Agent(project).pre(cmd)[0])


@pytest.mark.real_verdict
def test_exit_provenance_and_visible_summary(project):
    cmd = "python -m pytest -q | tail -1"
    assert verdict.judge(cmd, "EXIT=0", 0)[0] == "unknown"
    assert verdict.judge(cmd, "2 failed, 1 passed in 0.3s\nEXIT=0", 0)[0] == "fail"
    good = ". [100%]\n1 passed in 0.3s"
    assert verdict.judge(cmd, good, 0)[0] == "pass"
    assert verdict.judge(cmd, good, 0, output_complete=False)[0] == "unknown"
    assert verdict.judge("python -m pytest -q", "", 0)[0] == "pass"
    payload = {"hook_event_name": "PostToolUse", "tool_name": "exec_command", "tool_input": {"command": cmd}}
    for raw in ("Process exited with code 0\nOutput:\nEXIT=0", {"stdout": "exit_code: 0"}):
        assert from_payload({**payload, "tool_response": raw}, "codex").exit_code is None
    Agent(project, client="codex").run(cmd, stdout="EXIT=0")
    assert rows()[0]["outcome"] == "unknown"
    assert not denied(Agent(project).pre("python -m pytest -q")[0])


@pytest.mark.real_verdict
def test_summary_requires_the_terminal_report_of_the_declared_runner():
    pytest = ". [100%]\n1 passed in 0.1s\n"
    unittest = ".\n--------------------------\nRan 1 test in 0.001s\n\nOK\n"
    tap = ("TAP version 13\nok 1 - fixture\n1..1\n# tests 1\n# suites 0\n# pass 1\n# fail 0\n"
           "# cancelled 0\n# skipped 0\n# todo 0\n# duration_ms 10.1\n")
    cmd = "python -m pytest -q | tail -10"
    assert verdict.judge(cmd, "fixture stderr before runner report\n" + pytest, None)[0] == "pass"
    assert verdict.judge(cmd, unittest, None)[0] == "unknown"
    assert verdict.judge(cmd, tap, None)[0] == "unknown"
    assert verdict.judge(cmd, pytest + "stdout after the ending report\n", None)[0] == "unknown"
    assert verdict.judge(cmd, ". [100%]\n1 passed", None)[0] == "unknown"
    assert verdict.judge("python -m pytest -q", unittest, 0)[0] == "pass"
    if shutil.which("node") and os.path.isfile(verdict.TEST_VERDICT):
        node = "node --test | tail -12"
        assert verdict.judge(node, tap, None)[0] == "pass"
        assert verdict.judge(node, tap + "stdout after the ending report\n", None)[0] == "unknown"
        assert verdict.judge(node, tap + "stdout\n# duration_ms 11.0\n", None)[0] == "unknown"


@pytest.mark.parametrize("separate_by", ["session", "agent", "client"])
def test_replayed_tool_ids_are_deduplicated_only_within_their_scope(project, separate_by):
    first = Agent(project, client="claude", session="same-session", agent_id="same-agent")
    other = {"client": first.client, "session": first.session, "agent_id": first.agent_id}
    other["agent_id" if separate_by == "agent" else separate_by] = (
        "codex" if separate_by == "client" else "another-" + separate_by)
    second = Agent(project, **other)
    command = "python -m pytest -q"
    use_id = "same-tool-id"
    store.connect().close()

    def concurrent(event, jobs):
        barrier = Barrier(len(jobs))

        def call(job):
            agent, extra = job
            payload = {**agent._base(event), "tool_name": "Bash", "tool_use_id": use_id,
                       "tool_input": {"command": command}, **extra}
            barrier.wait()
            return agent.call(payload)[1]

        with ThreadPoolExecutor(max_workers=len(jobs)) as workers:
            return list(workers.map(call, jobs))

    starts = concurrent("PreToolUse", [(first, {}), (first, {}), (second, {})])
    assert sorted(starts) == ["allow", "allow", "duplicate"]
    good = {"tool_response": {"stdout": "1 passed in 0.1s", "exit_code": 0}}
    bad = {"tool_response": {"stdout": "1 failed in 0.1s", "exit_code": 1}}
    finishes = concurrent("PostToolUse", [(first, good), (first, good), (second, bad)])
    assert sorted(finishes) == ["duplicate", "recorded-fail", "recorded-pass"]
    stored = [r for r in rows() if r["tool_use_id"] == use_id]
    assert len(stored) == 2
    assert {(r["client"], r["session"], r["agent"], r["outcome"]) for r in stored} == {
        (first.client, first.session, first.agent_id, "pass"),
        (second.client, second.session, second.agent_id, "fail"),
    }


def test_document_restore_and_journal_across_routes(git_project):
    no_min_seconds(git_project)
    doc = git_project / "README.md"
    doc.write_text("A", encoding="utf-8")
    meta = doc.stat()
    doc.write_text("B", encoding="utf-8")
    origin = Agent(git_project)
    cmd = "python -m pytest -q"
    declare_inputs(git_project, cmd)
    origin.run(cmd, stdout="1 passed in 0.1s")
    row = rows()[0]
    assert checkrun.validity(row)["state"] == "holds"
    (git_project / "WORKLOG.md").write_text("journal", encoding="utf-8")
    assert denied(Agent(git_project).pre(cmd)[0])
    assert "still valid" in startup.card(store.connect(), str(git_project))
    doc.write_text("A", encoding="utf-8")
    os.utime(doc, ns=(meta.st_atime_ns, meta.st_mtime_ns))
    assert doc.read_text(encoding="utf-8") == "A"
    assert checkrun.validity(row)["state"] == "changed_since"
    assert not denied(Agent(git_project).pre(cmd)[0])
    assert "still valid" not in (startup.card(store.connect(), str(git_project)) or "")
    spec = checkrun.RunSpec(["python", "-m", "pytest", "-q"], str(git_project))
    previous, running, _ = checkrun.reusable(store.connect(), spec)
    assert previous is None and running is None


def test_deleted_document_and_document_change_during_execution(git_project):
    doc = git_project / "README.md"
    doc.write_text("initial", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["add", "README.md"], ["commit", "-q", "-m", "add docs"]):
        subprocess.run(["git", *cmd], cwd=git_project, env=env, check=True, capture_output=True)
    doc.rename(git_project.parent / "README.md")
    a = Agent(git_project)
    cmd = "python -m pytest -q"
    declare_inputs(git_project, cmd, cmd + " tests/unit")
    a.run(cmd, stdout="1 passed")
    assert checkrun.validity(rows()[0])["state"] == "holds"
    b = Agent(git_project)
    next_cmd = cmd + " tests/unit"
    b.pre(next_cmd)
    doc.write_text("reappeared during check", encoding="utf-8")
    b.post(next_cmd, stdout="1 passed")
    assert checkrun.validity(rows()[-1])["state"] == "changed_during"


@pytest.mark.parametrize("name,kind", [("project", "walk"), ("git_project", "git")])
def test_content_changes_with_old_size_and_mtime(request, name, kind):
    p = request.getfixturevalue(name)
    path = p / "mod.py"
    before = fingerprint.compute(str(p), kind)
    meta = path.stat()
    contents = path.read_bytes().replace(b"1", b"2")
    path.write_bytes(contents)
    os.utime(path, ns=(meta.st_atime_ns, meta.st_mtime_ns))
    assert path.stat().st_size == meta.st_size and path.stat().st_mtime_ns == meta.st_mtime_ns
    assert path.read_bytes() == contents
    current = fingerprint.compute(str(p), kind)
    assert before.value and current.value and current.value != before.value


def test_unreadable_empty_and_ignored_input_controls(project, git_project, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert fingerprint.compute(str(empty), "walk").value
    original = os.scandir

    def scan(path):
        if os.fspath(path) == str(empty):
            raise PermissionError("controlled permission failure")
        return original(path)

    monkeypatch.setattr(fingerprint.os, "scandir", scan)
    assert fingerprint.compute(str(empty), "walk").value is None
    (git_project / ".gitignore").write_text("input.data\n", encoding="utf-8")
    (git_project / "input.data").write_text("ignored input", encoding="utf-8")
    assert "Git-ignored" in fingerprint.input_gap("pytest input.data", str(git_project), str(git_project), "git", ())
    assert not fingerprint.input_gap("pytest mod.py", str(git_project), str(git_project), "git", ())
    outside = tmp_path / "outside.txt"
    outside.write_text("outside input", encoding="utf-8")
    assert "outside" in fingerprint.input_gap(f'pytest "{outside}"', str(project), str(project), "walk", ())


def test_gitlink_is_not_a_complete_snapshot(git_project):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=git_project, text=True).strip()
    subprocess.run(["git", "update-index", "--add", "--cacheinfo", f"160000,{head},submodule"], cwd=git_project,
                   check=True, capture_output=True)
    f = fingerprint.compute(str(git_project), "git")
    assert f.value is None and "submodule" in f.note


def test_environment_transition_survives_restore(project, tmp_path, monkeypatch):
    no_min_seconds(project)
    state = tmp_path / "environment.fixture"
    state.write_text("A", encoding="utf-8")
    observed = []

    def signature(*args):
        sig = state.read_text()
        observed.append(sig)
        return sig

    monkeypatch.setattr(fingerprint, "env_signature", signature)
    con = store.connect()
    code = f"from pathlib import Path; p=Path({str(state)!r}); p.write_text('B'); print(p.read_text())"
    spec = checkrun.RunSpec([sys.executable, "-c", code], str(project))
    declare_inputs(project, spec.argv)
    _, _, info = checkrun.reusable(con, spec)
    ident = checkrun.start_record(con, spec, info)
    d = checkrun.execute(con, ident, spec)
    assert d["tail"] == "B" and state.read_text() == "B"
    assert d["outcome"] == "pass" and d["validity"]["state"] == "env_changed"
    assert "A" in observed and "B" in observed
    state.write_text("A", encoding="utf-8")
    row = con.execute("SELECT * FROM runs WHERE id=?", (ident,)).fetchone()
    assert row["env"] and row["env_post"] and row["env"] != row["env_post"]
    assert checkrun.validity(row)["state"] == "env_changed"
    assert checkrun.reusable(con, spec)[0] is None
    con.close()


def test_ignored_child_policy_is_used_before_classification(git_project):
    child = git_project / "child"
    child.mkdir()
    root_policy = git_project / ".aiefficiency.toml"
    other_policy = child / ".aiefficiency.toml"
    (git_project / ".gitignore").write_text("child/\n", encoding="utf-8")
    root_policy.write_text("enabled=true\n", encoding="utf-8")
    other_policy.write_text("enabled=false\n", encoding="utf-8")
    assert Agent(child).pre("python -m pytest") == (None, "not-verification")
    root_policy.write_text("enabled=false\n", encoding="utf-8")
    other_policy.write_text('enabled=true\n[verify]\nextra=["python custom.py", "git diff --check"]\n', encoding="utf-8")
    assert Agent(child).pre("python custom.py")[1] == "allow"
    assert rows()[-1]["root"] == str(child)
    assert Agent(child).pre("git diff --check")[1] == "allow"
    assert Agent(child).pre("python -m pytest")[1] == "allow"
    ordinary = git_project / "normal"
    ordinary.mkdir()
    assert Agent(ordinary).pre("python -m pytest") == (None, "not-verification")
    root_policy.write_text("enabled=true\n", encoding="utf-8")
    assert Agent(ordinary).pre("python -m pytest")[1] == "allow"
    assert rows()[-1]["root"] == str(git_project)


def test_shell_classification_checks_code_only(project):
    for line in ('python -c "print(\'pytest\')"', "# pytest -q", 'grep "pytest -q" x.txt',
                 "@'\npytest -q\n'@ | Set-Content README.md", "cat <<'EOF'\npytest -q\nEOF\n"):
        assert classify.contains_check(line) == ""
        assert Agent(project).run(line)[1][1] != "unrecorded-check"
    line = "$env:TEST_OPTION='x'; python -m pytest -q"
    assert classify.contains_check(line) == "python -m pytest -q"
    assert Agent(project).pre(line)[1] == "allow"


def test_exact_call_id_does_not_swap_subagent_attribution(project, monkeypatch):
    from aiefficiency import attribution
    from aiefficiency.paths import cwd_key

    con = store.connect()
    who = project_id(str(project))
    argv = ("python", "-m", "pytest", "-q")
    folder = str(project)
    for agent, call in (("A", "id-A"), ("B", "id-B"), ("C", "duplicate"), ("D", "duplicate")):
        con.execute("INSERT INTO signals(type,status,session,client,project,key,t,tool_use_id,agent,cwd_key) "
                    "VALUES ('aieff_run_call','pending','fixture','claude',?,?,?,?,?,?)",
                    (who, attribution.digest(argv), time.time(), call, agent, cwd_key(folder)))
    root_actor = attribution.Actor("claude", "fixture")
    monkeypatch.delenv("AIEFF_TOOL_USE_ID", raising=False)
    assert attribution.caller(con, root_actor, who, folder, argv) == root_actor
    monkeypatch.setenv("AIEFF_TOOL_USE_ID", "duplicate")
    assert attribution.caller(con, root_actor, who, folder, argv) == root_actor
    assert con.execute("SELECT COUNT(*) FROM signals WHERE tool_use_id='duplicate' AND status='pending'").fetchone()[0] == 2
    monkeypatch.setenv("AIEFF_TOOL_USE_ID", "id-A")
    assert attribution.caller(con, root_actor, who, folder, (*argv[:-1], "-v")) == root_actor
    assert attribution.caller(con, root_actor, who, str(project / "nested"), argv) == root_actor
    assert attribution.caller(con, root_actor, "other", folder, argv) == root_actor
    assert attribution.caller(con, root_actor, who, folder, argv).agent == "A"
    monkeypatch.setenv("AIEFF_TOOL_USE_ID", "id-B")
    assert attribution.caller(con, root_actor, who, folder, argv).agent == "B"
    assert attribution.caller(con, root_actor, who, folder, argv) == root_actor
    args = ["python", "-m", "pytest", "-q"]
    spec = checkrun.RunSpec(args, str(project))
    event = Agent(project, client="claude", session="fixture", agent_id="A")
    event.pre("aieff run -- " + " ".join(args))
    monkeypatch.setattr(checkrun, "identity", lambda: {"client": "claude", "session": "fixture"})
    monkeypatch.setenv("AIEFF_TOOL_USE_ID", event.last_id)
    _, _, info = checkrun.reusable(con, spec)
    receipt = checkrun.start_record(con, spec, info)
    by = con.execute("SELECT agent,tool_use_id FROM runs WHERE id=?", (receipt,)).fetchone()
    assert tuple(by) == ("A", event.last_id)
    con.close()


def test_filtered_cwd_precedes_limit_and_read_reuses_snapshot(project, monkeypatch):
    no_min_seconds(project)
    cmd = "python -m pytest -q"
    declare_inputs(project, cmd)
    Agent(project).run(cmd, stdout="1 passed")
    con = store.connect()
    row = con.execute("SELECT * FROM runs").fetchone()
    assert row["fp_pre"] and row["env"] and row["identity_key"]
    _, _, info = checkrun.reusable(con, checkrun.RunSpec(["python", "-m", "pytest", "-q"], str(project)))
    for ii in range(11):
        con.execute("INSERT INTO runs(project, identity_key, cwd_key, t_start, t_end, fp_pre,fp_post,"
                    "env,env_post,outcome,source,receipt_version,duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (row["project"], row["identity_key"], checkrun.cwd_key(str(project / "other")), time.time(),
                     time.time(), row["fp_pre"], row["fp_post"], row["env"], row["env_post"], "fail", "run",
                     checkrun.RECEIPT_VERSION, 20000))
    assert detectors.latest_reusable(con, row["project"], row["identity_key"], str(project), info["fp"],
                                     config.load(str(project)), time.time(), row["env"])["id"] == row["id"]
    id_here = checkrun.start_record(con, checkrun.RunSpec(["python", "-m", "pytest", "-q"], str(project)), info)
    for ii in range(6):
        con.execute("INSERT INTO runs(project, identity_key, cwd_key, t_start, fp_pre,env,outcome,source,receipt_version)"
                    " VALUES (?,?,?,?,?,?,?,?,?)", (row["project"], row["identity_key"], checkrun.cwd_key(str(project / "other")),
                                                    time.time(), row["fp_pre"], row["env"], "running", "run",
                                                    checkrun.RECEIPT_VERSION))
    assert checkrun.running_same(con, row["project"], row["identity_key"], str(project), row["fp_pre"],
                                 env=row["env"])["id"] == id_here
    calls = {"fp": 0, "env": 0}

    def count(module, name, label):
        original = getattr(module, name)

        def counted(*args, **kwargs):
            calls[label] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, counted)

    count(fingerprint, "compute", "fp")
    count(fingerprint, "env_signature", "env")
    snaps = {}
    descriptions = [checkrun.describe(con, row, 0, snaps) for _ in range(10)]
    assert calls == {"fp": 1, "env": 10}
    assert all(d["tail"] == "" and d["validity"]["state"] == "holds" for d in descriptions)
    assert checkrun.describe(con, row, 0)["validity"] == descriptions[0]["validity"]
    con.close()


@pytest.mark.parametrize("race", ["cancelled", "natural", "denied", "timeout"])
def test_cancel_intent_and_result_race(project, monkeypatch, race):
    monkeypatch.setattr(checkrun.procwin, "IS_WIN", True)
    con = store.connect()
    spec = checkrun.RunSpec([sys.executable, "-c", "print('ok')"], str(project))
    _, _, info = checkrun.reusable(con, spec)
    id_ = checkrun.start_record(con, spec, info)
    con.execute("UPDATE runs SET pid=12345, pid_created=2.0 WHERE id=?", (id_,))
    reader = store.connect()
    monkeypatch.setattr(checkrun.procwin, "alive", lambda *_: False)

    def terminate(*args):
        current = reader.execute("SELECT * FROM runs WHERE id=?", (id_,)).fetchone()
        assert current["cancel_requested"]
        assert checkrun.mark_lost_if_dead(reader, current)["outcome"] == "running"
        if race == "natural":
            reader.execute("UPDATE runs SET outcome='pass', verdict='exit 0', cancel_requested=NULL WHERE id=?", (id_,))
        return race in {"cancelled", "timeout"}

    monkeypatch.setattr(checkrun.procwin, "terminate", terminate)
    monkeypatch.setattr(checkrun.procwin, "wait_exit", lambda *_: race != "timeout")
    result = checkrun.cancel(con, id_, "fixture")
    actual = con.execute("SELECT outcome,cancel_requested FROM runs WHERE id=?", (id_,)).fetchone()
    expected = {"cancelled": "interrupted", "natural": "pass", "denied": "running", "timeout": "running"}
    assert actual["outcome"] == expected[race] and actual["cancel_requested"] is None
    assert result["cancelled"] is (race == "cancelled")
    reader.close()
    con.close()


def test_cancel_refuses_a_pid_without_process_identity(monkeypatch):
    con = store.connect()
    try:
        con.execute("INSERT INTO runs (id,outcome,source,pid) VALUES (1,'running','run',12345)")
        monkeypatch.setattr(checkrun.procwin, "IS_WIN", True)

        def unexpected(*_args):
            pytest.fail("cancellation tried to stop a PID without a known instance")

        monkeypatch.setattr(checkrun.procwin, "terminate", unexpected)
        assert not checkrun.cancel(con, 1, "fixture")["cancelled"]
        assert tuple(con.execute("SELECT outcome,cancel_requested FROM runs WHERE id=1").fetchone()) == ("running", None)
    finally:
        con.close()


def test_expiry_respects_concurrent_runner_registration(project):
    con, writer = store.connect(), store.connect()
    try:
        spec = checkrun.RunSpec([sys.executable, "-c", "print('ok')"], str(project))
        _, _, info = checkrun.reusable(con, spec)
        receipt = checkrun.start_record(con, spec, info)
        con.execute("UPDATE runs SET t_start=0 WHERE id=?", (receipt,))
        stale = con.execute("SELECT * FROM runs WHERE id=?", (receipt,)).fetchone()
        writer.execute("UPDATE runs SET pid=?,pid_created=?,runner_created_ticks=? WHERE id=?",
                       (os.getpid(), checkrun.procwin.own_created(), checkrun.procwin.own_created_ticks(), receipt))
        result = checkrun.mark_lost_if_dead(con, stale)
        assert result["outcome"] == "running" and result["pid"] == os.getpid()
    finally:
        writer.close()
        con.close()


def test_late_runner_cannot_execute_expired_receipt(project, tmp_path):
    con = store.connect()
    try:
        marker = tmp_path / "runner-started"
        spec = checkrun.RunSpec([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"], str(project))
        _, _, info = checkrun.reusable(con, spec)
        receipt = checkrun.start_record(con, spec, info)
        con.execute("UPDATE runs SET t_start=0 WHERE id=?", (receipt,))
        row = con.execute("SELECT * FROM runs WHERE id=?", (receipt,)).fetchone()
        assert checkrun.mark_lost_if_dead(con, row)["outcome"] == "lost"
        assert checkrun.execute(con, receipt, spec)["outcome"] == "lost"
        assert not marker.exists()
    finally:
        con.close()


@pytest.mark.skipif(os.name != "nt", reason="exact Windows process creation time")
def test_runner_cannot_replace_known_filetime_for_same_pid(project, tmp_path):
    con = store.connect()
    try:
        marker = tmp_path / "runner-started"
        spec = checkrun.RunSpec([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"], str(project))
        _, _, info = checkrun.reusable(con, spec)
        receipt = checkrun.start_record(con, spec, info)
        previous_ticks = checkrun.procwin.own_created_ticks() - 1
        con.execute("UPDATE runs SET pid=?,pid_created=?,runner_created_ticks=? WHERE id=?",
                    (os.getpid(), checkrun.procwin.created_seconds(previous_ticks), previous_ticks, receipt))
        row = con.execute("SELECT * FROM runs WHERE id=?", (receipt,)).fetchone()
        assert checkrun.runner_alive(row) is False
        assert checkrun.execute(con, receipt, spec)["outcome"] == "lost"
        assert not marker.exists()
        assert con.execute("SELECT runner_created_ticks FROM runs WHERE id=?", (receipt,)).fetchone()[0] == previous_ticks
    finally:
        con.close()


def test_structured_hook_argv_and_workdir_preserve_scope(project):
    sub = project / "sub"
    sub.mkdir()
    cmd = ["python", "-m", "pytest", "test a.py"]
    payload = {"hook_event_name": "PreToolUse", "tool_name": "exec_command", "cwd": str(project),
               "tool_input": {"command": cmd, "workdir": "sub"}}
    ev = from_payload(payload, "codex")
    plan = detectors.plan_pre_shell(ev)
    assert ev.argv == tuple(cmd)
    assert ev.cwd == str(sub)
    assert plan.identity == identity(cmd, sub)
    assert plan.identity != identity(cmd, project)


def test_legacy_pass_is_history_only(project):
    no_min_seconds(project)
    cmd = "python -m pytest -q"
    Agent(project).run(cmd, stdout="1 passed")
    con = store.connect()
    con.execute("UPDATE runs SET receipt_version=0")
    legacy = con.execute("SELECT * FROM runs").fetchone()
    assert legacy["outcome"] == "pass" and checkrun.validity(legacy)["state"] == "unknown"
    assert not denied(Agent(project).pre(cmd)[0])
    assert aieff("result", "1", "--json", cwd=project).returncode == 0  # a PASS of unknown validity (F-18)
    assert json.loads(aieff("result", "1", "--json", cwd=project).stdout)["outcome"] == "pass"
    con.close()

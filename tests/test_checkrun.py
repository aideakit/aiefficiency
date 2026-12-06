"""Check receipts: aieff run / result / wait / cancel, and how the hooks use the receipts."""

import json
import os
import subprocess
import sys
import time

import pytest
from conftest import ENTRY, Agent, context, declare_inputs, denied

PY = sys.executable
WIN = sys.platform == "win32"
# A Windows path with backslashes runs as written in PowerShell; Git Bash would remove them.
SHELL = "PowerShell" if WIN else "Bash"


def aieff(*args, cwd, timeout=120):
    env = {**os.environ}
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CLAUDECODE", None)
    res = subprocess.run([PY, "-I", "-B", str(ENTRY), *args], cwd=str(cwd), capture_output=True, text=True,
                         encoding="utf-8", errors="replace", env=env, timeout=timeout, check=False)
    return res


def rows(project=None):
    from aiefficiency import store

    con = store.connect()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY id")]
    finally:
        con.close()


def no_min_seconds(project):
    (project / ".aiefficiency.toml").write_text("[gate]\nmin_seconds = 0\n", encoding="utf-8")


PASS_CMD = [PY, "-c", "print('Ran 3 tests in 0.1s'); print(); print('OK')"]
FAIL_CMD = [PY, "-c", "import sys; print('boom'); sys.exit(3)"]


def test_run_records_a_receipt_with_outcome_and_provenance(project):
    declare_inputs(project, PASS_CMD)
    res = aieff("run", "--label", "smoke", "--", *PASS_CMD, cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "check #1: PASSED" in res.stdout
    assert "HOLDS for the current files" in res.stdout
    r = rows()[0]
    assert r["source"] == "run" and r["outcome"] == "pass" and r["label"] == "smoke"
    assert r["fp_pre"] and r["fp_post"] == r["fp_pre"]
    assert r["pid"] and os.path.isfile(r["out_file"])
    with open(r["out_file"], encoding="utf-8") as f:
        assert "OK" in f.read()


def test_failing_check_keeps_its_exit_code_and_fails(project):
    res = aieff("run", "--", *FAIL_CMD, cwd=project)
    assert res.returncode == 3
    assert "FAILED (exit 3)" in res.stdout
    assert rows()[0]["outcome"] == "fail"


def test_same_state_reuses_the_receipt_and_force_runs_again(project):
    no_min_seconds(project)
    declare_inputs(project, PASS_CMD)
    aieff("run", "--", *PASS_CMD, cwd=project)
    res = aieff("run", "--", *PASS_CMD, cwd=project)
    assert res.returncode == 0
    assert "not run again: check #1" in res.stdout and "add --force" in res.stdout
    assert len(rows()) == 1  # reading or reusing never writes a receipt
    res = aieff("run", "--force", "--", *PASS_CMD, cwd=project)
    assert "check #2: PASSED" in res.stdout
    assert len(rows()) == 2


def test_short_checks_are_not_reused_by_default(project):
    declare_inputs(project, PASS_CMD)
    aieff("run", "--", *PASS_CMD, cwd=project)
    res = aieff("run", "--", *PASS_CMD, cwd=project)
    assert "check #2" in res.stdout  # under [gate] min_seconds: simply run again


def test_failed_receipt_is_not_reused(project):
    no_min_seconds(project)
    declare_inputs(project, FAIL_CMD)
    aieff("run", "--", *FAIL_CMD, cwd=project)
    res = aieff("run", "--", *FAIL_CMD, cwd=project)
    assert "check #2" in res.stdout


def test_file_change_after_the_run_makes_the_receipt_stale(project):
    no_min_seconds(project)
    declare_inputs(project, PASS_CMD)
    aieff("run", "--", *PASS_CMD, cwd=project)
    time.sleep(0.05)
    (project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    res = aieff("result", "1", cwd=project)
    assert res.returncode == 4  # pass, but not for the current files
    assert "does NOT describe the current files" in res.stdout
    res = aieff("run", "--", *PASS_CMD, cwd=project)
    assert "check #2" in res.stdout


def test_changed_doc_runs_again_changed_journal_reuses(project):
    """Same rule as the hook: a changed doc that is not a journal may be an input of the check."""
    no_min_seconds(project)
    declare_inputs(project, PASS_CMD)
    aieff("run", "--", *PASS_CMD, cwd=project)
    time.sleep(0.05)
    (project / "WORKLOG.md").write_text("## entry\n", encoding="utf-8")
    res = aieff("run", "--", *PASS_CMD, cwd=project)
    assert "not run again: check #1" in res.stdout
    (project / "NOTES.md").write_text("x\n", encoding="utf-8")
    res = aieff("run", "--", *PASS_CMD, cwd=project)
    assert "check #2: PASSED" in res.stdout
    stale = aieff("result", "1", "--json", cwd=project)
    assert stale.returncode == 4 and json.loads(stale.stdout)["validity"]["state"] == "changed_since"


def test_doc_change_beyond_the_listed_docs_is_seen(tmp_path, monkeypatch):
    from aiefficiency import fingerprint

    monkeypatch.setattr(fingerprint, "MAX_IGNORED_LISTED", 0)  # nothing listed by name
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("a\n", encoding="utf-8")
    t = time.time() + 1
    os.utime(tmp_path / "README.md", (t, t))
    fp = fingerprint.compute(str(tmp_path), "walk")
    assert fp.ignored == [] and fp.docs_changed_after(t - 0.5) and not fp.docs_changed_after(t + 0.5)
    (tmp_path / "WORKLOG.md").write_text("j\n", encoding="utf-8")
    os.utime(tmp_path / "WORKLOG.md", (t + 5, t + 5))
    assert not fingerprint.compute(str(tmp_path), "walk").docs_changed_after(t + 0.5)  # journals do not count


def test_files_changed_during_the_run_vouch_for_no_state(project):
    cmd = [PY, "-c", "open('made.py','w').write('Y=1'); print('Ran 1 test in 0.0s'); print(); print('OK')"]
    res = aieff("run", "--", *cmd, cwd=project)
    assert "does not describe a single state" in res.stdout
    r = rows()[0]
    assert r["fp_post"] is None and "changed while it ran" in r["note"]


def test_changed_during_receipt_cannot_be_reused_after_restoring_start_state(project, monkeypatch):
    no_min_seconds(project)
    module = project / "mod.py"
    original = module.read_bytes()
    stat = module.stat()
    script = (
        "import os; from pathlib import Path; "
        "os.getenv('AIEFF_TEST_CHANGE') == 'yes' and Path('mod.py').write_text('X = 200'); "
        "print('Ran 1 test in 0.0s'); print(); print('OK'); "
        "raise SystemExit(3 if os.getenv('AIEFF_TEST_FAIL') == 'yes' else 0)"
    )
    cmd = [PY, "-c", script]
    declare_inputs(project, cmd, env=("AIEFF_TEST_CHANGE", "AIEFF_TEST_FAIL"))

    monkeypatch.setenv("AIEFF_TEST_CHANGE", "yes")
    monkeypatch.setenv("AIEFF_TEST_FAIL", "no")
    result = aieff("run", "--", *cmd, cwd=project)
    assert "check #1: PASSED" in result.stdout
    monkeypatch.setenv("AIEFF_TEST_CHANGE", "no")
    module.write_bytes(original)
    os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    result = aieff("result", "1", "--json", cwd=project)
    assert result.returncode == 4, result.stdout + result.stderr
    assert json.loads(result.stdout)["validity"]["state"] == "changed_during"

    result = aieff("run", "--", *cmd, cwd=project)
    assert result.returncode == 0 and "check #2: PASSED" in result.stdout, result.stdout + result.stderr
    changed, stable = rows()
    assert changed["fp_pre"] == stable["fp_pre"] == stable["fp_post"] and changed["fp_post"] is None
    assert "not run again: check #2" in aieff("run", "--", *cmd, cwd=project).stdout

    monkeypatch.setenv("AIEFF_TEST_FAIL", "yes")
    result = aieff("run", "--force", "--", *cmd, cwd=project)
    assert result.returncode == 3 and "check #3: FAILED" in result.stdout, result.stdout + result.stderr
    result = aieff("run", "--", *cmd, cwd=project)
    assert result.returncode == 3 and "check #4: FAILED" in result.stdout, result.stdout + result.stderr


def test_hook_does_not_hold_changed_during_receipt_after_restoring_start_state(project):
    no_min_seconds(project)

    command = "python -m pytest -q"
    declare_inputs(project, command)
    path = project / "mod.py"
    original = path.read_bytes()
    stat = path.stat()
    agent = Agent(project)
    agent.pre(command)
    path.write_bytes(b"X = 200\n")
    agent.post(command, stdout="1 passed in 10.0s")
    path.write_bytes(original)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert rows()[0]["fp_post"] is None

    out, action = Agent(project).pre(command)
    assert not denied(out) and action == "allow"


def test_background_run_then_wait_returns_the_receipt(project):
    cmd = [PY, "-c", "import time; time.sleep(1.5); print('Ran 2 tests in 1.5s'); print(); print('OK')"]
    declare_inputs(project, cmd)
    t0 = time.time()
    res = aieff("run", "--background", "--", *cmd, cwd=project)
    assert res.returncode == 0 and time.time() - t0 < 10
    assert "started in the background" in res.stdout
    res = aieff("wait", "1", "--timeout", "60", cwd=project)
    assert res.returncode == 0, res.stdout
    assert "check #1: PASSED" in res.stdout and "in the background" in res.stdout
    r = rows()[0]
    assert r["bg"] == 1 and r["outcome"] == "pass"


def test_wait_with_a_short_timeout_returns_while_running(project):
    cmd = [PY, "-c", "import time; time.sleep(8)"]
    aieff("run", "--background", "--", *cmd, cwd=project)
    res = aieff("wait", "1", "--timeout", "0", cwd=project)
    assert res.returncode == 124
    assert "check #1: RUNNING after waiting" in res.stdout  # the state in words, not only exit code 124
    aieff("cancel", "1", cwd=project)


def test_identical_running_check_is_awaited_not_started_twice(project):
    cmd = [PY, "-c", "import time; time.sleep(2); print('Ran 1 test in 2s'); print(); print('OK')"]
    declare_inputs(project, cmd)
    aieff("run", "--background", "--", *cmd, cwd=project)
    time.sleep(0.8)
    res = aieff("run", "--", *cmd, cwd=project)
    assert "already running" in res.stdout and "check #1: PASSED" in res.stdout
    assert len(rows()) == 1


def _unittest_project(project, sleep_s: float):
    (project / "tests").mkdir(exist_ok=True)
    (project / "tests" / "test_x.py").write_text(
        f"import time, unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        time.sleep({sleep_s})\n",
        encoding="utf-8")
    command = [PY, "-m", "unittest", "discover", "-s", "tests"]
    declare_inputs(project, command)
    return command


def test_hook_holds_a_second_start_while_an_identical_receipt_runs(project):
    from aiefficiency import messages

    cmd = _unittest_project(project, 4)
    aieff("run", "--background", "--", *cmd, cwd=project)
    time.sleep(0.8)
    display = subprocess.list2cmdline(cmd) if WIN else " ".join(cmd)
    a = Agent(project)
    out, action = a.pre(display, tool=SHELL)
    assert denied(out) and action == "hold-running"
    assert f"{messages.aieff()} wait 1" in out["hookSpecificOutput"]["permissionDecisionReason"]
    out, action = a.pre(display, tool=SHELL)  # deliberate repeat runs
    assert not denied(out) and action == "override"
    aieff("cancel", "1", cwd=project)


def test_hook_reuses_a_receipt_recorded_by_aieff_run(project):
    no_min_seconds(project)
    cmd = _unittest_project(project, 0)
    res = aieff("run", "--", *cmd, cwd=project)
    assert "PASSED" in res.stdout, res.stdout
    display = subprocess.list2cmdline(cmd) if WIN else " ".join(cmd)
    out, action = Agent(project).pre(display, tool=SHELL)
    assert denied(out) and action == "hold"
    assert "check" not in action and "by another session" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_hook_ignores_aieff_commands():
    from aiefficiency import classify

    assert not classify.is_verification("python -I -B C:/Tools/AIEFFICIENCY/bin/aieff.py run -- uv run pytest -q")
    assert not classify.is_verification('& "C:/py.exe" -I -B "C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.py" wait 5 --timeout 500')
    assert classify.is_verification("uv run pytest -q")


@pytest.mark.skipif(not WIN, reason="job objects are Windows-only")
def test_timeout_stops_the_whole_tree(project, tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    code = ("import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open(r'{pidfile}', 'w').write(str(p.pid)); time.sleep(60)")
    res = aieff("run", "--timeout", "2", "--", PY, "-c", code, cwd=project)
    assert res.returncode == 124
    assert "INTERRUPTED (timeout)" in res.stdout
    from aiefficiency import procwin

    time.sleep(0.5)
    assert procwin.alive(int(pidfile.read_text())) is False


@pytest.mark.skipif(not WIN, reason="job objects are Windows-only")
def test_cancel_ends_runner_and_tree(project, tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    code = ("import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open(r'{pidfile}', 'w').write(str(p.pid)); time.sleep(60)")
    aieff("run", "--background", "--", PY, "-c", code, cwd=project)
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.1)
    res = aieff("cancel", "1", cwd=project)
    assert json.loads(res.stdout)["cancelled"] is True
    r = rows()[0]
    assert r["outcome"] == "interrupted" and "cancelled" in r["note"]
    from aiefficiency import procwin

    time.sleep(0.5)
    assert procwin.alive(int(pidfile.read_text())) is False
    assert procwin.alive(r["pid"], r["pid_created"]) is False


def test_receipt_of_a_dead_runner_becomes_lost(project):
    from aiefficiency import checkrun, store

    p = subprocess.Popen([PY, "-c", "pass"])
    p.wait()
    con = store.connect()
    con.execute("INSERT INTO runs(project, root, kind, cwd, cmd_key, loose_key, t_start, outcome, source, pid) "
                "VALUES('x', ?, 'walk', ?, 'c', 'c', ?, 'running', 'run', ?)", (str(project), str(project), time.time(), p.pid))
    row = con.execute("SELECT * FROM runs").fetchone()
    d = checkrun.describe(con, row)
    con.close()
    assert d["outcome"] == "lost" and d["status"] == "lost"


def test_secrets_are_masked_in_log_and_receipt(project):
    # A fake key put together at run time, so secret scanners of this repository do not flag the test itself.
    code = ("print('api_key=' + 'sk' + '-ant-' + 'abcdefghijklmnopqrstuvwxyz0123'); print('Ran 1 test in 0s'); "
            "print(); print('OK')")
    cmd = [PY, "-c", code]
    aieff("run", "--", *cmd, cwd=project)
    r = rows()[0]
    with open(r["out_file"], encoding="utf-8") as f:
        log = f.read()
    assert "abcdefghijklmnop" not in log and "abcdefghijklmnop" not in (r["out_tail"] or "")


def test_result_list_and_json(project):
    declare_inputs(project, PASS_CMD)
    aieff("run", "--", *PASS_CMD, cwd=project)
    res = aieff("result", "--list", cwd=project)
    assert res.returncode == 0, res.stderr
    assert "#1" in res.stdout and "holds" in res.stdout
    res = aieff("result", "--json", cwd=project)
    d = json.loads(res.stdout)
    assert d["id"] == 1 and d["validity"]["state"] == "holds" and d["by"]["source"] == "run"


def test_result_list_reports_corrupt_state_database(project, isolated_state):
    isolated_state.mkdir()
    database = isolated_state / "aieff.sqlite3"
    damaged = b"not a SQLite database\n" * 10
    database.write_bytes(damaged)

    res = aieff("result", "--list", cwd=project)

    assert res.returncode == 2, res.stderr
    assert res.stdout == ""
    assert res.stderr.splitlines() == [f"error: state database in {isolated_state}: file is not a database"]
    assert database.read_bytes() == damaged


def test_cargo_results_are_summed_over_all_binaries():
    from aiefficiency.verdict import judge

    text = ("running 7401 tests\ntest result: ok. 7401 passed; 0 failed; 18 ignored; 0 measured; 0 filtered out\n"
            "running 243 tests\ntest result: ok. 243 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out")
    assert judge("cargo test --workspace | tail -n 5", text, None)[0] == "unknown"
    outcome, how = judge("cargo test --workspace", text, 0)
    assert outcome == "pass" and "2 test binaries, 7644 passed, 0 failed, 18 ignored" in how
    bad = text + "\ntest result: FAILED. 10 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out"
    assert judge("cargo test", bad, 101)[0] == "fail"


def test_trusted_exit_code_decides_without_summary():
    from aiefficiency.verdict import judge

    assert judge("a | b", "no summary", 0, exit_trusted=True) == ("pass", "exit 0")
    assert judge("a | b", "no summary", 0)[0] == "unknown"


def test_claude_background_check_gets_one_tip(project):
    from aiefficiency import messages

    a = Agent(project)
    for _ in range(2):
        a.pre("uv run pytest -q")
        out, action = a.call({**a._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": a.last_id,
                              "tool_input": {"command": "uv run pytest -q", "run_in_background": True},
                              "tool_response": {"stdout": "", "backgroundTaskId": "b1"}})
        if _ == 0:
            assert action == "incomplete-tip" and f"{messages.aieff()} run" in context(out)
        else:
            assert action == "incomplete" and not context(out)


def test_output_folder_in_fingerprint_ignore_is_left_out(project, git_project):
    from aiefficiency import fingerprint

    for root, kind in ((project, "walk"), (git_project, "git")):
        (root / "_OUT").mkdir()
        before = fingerprint.compute(str(root), kind, ("*.md", "_OUT/")).value
        (root / "_OUT" / "run1.json").write_text("{}", encoding="utf-8")
        after = fingerprint.compute(str(root), kind, ("*.md", "_OUT/"))
        assert after.value == before and not after.ignored
        (root / "mod.py").write_text("X = 9\n", encoding="utf-8")
        assert fingerprint.compute(str(root), kind, ("*.md", "_OUT/")).value != before


# --- environment signature -------------------------------------------------------

def test_env_signature_follows_the_program_and_its_packages(tmp_path):
    from aiefficiency import fingerprint

    venv = tmp_path / "venv"
    (venv / "Scripts").mkdir(parents=True)
    (venv / "Lib" / "site-packages").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    exe = venv / "Scripts" / "python.exe"
    exe.write_bytes(b"MZ")
    proj = tmp_path / "proj"
    proj.mkdir()
    cmd = f'"{exe}" -m pytest -q'
    a = fingerprint.env_signature(cmd, str(proj), str(proj))
    assert a and a == fingerprint.env_signature(cmd, str(proj), str(proj))
    time.sleep(0.05)
    (venv / "Lib" / "site-packages" / "newpkg-1.0.dist-info").mkdir()  # a package installed outside the project
    b = fingerprint.env_signature(cmd, str(proj), str(proj))
    assert b != a
    exe.write_bytes(b"MZ2")  # the interpreter itself replaced
    assert fingerprint.env_signature(cmd, str(proj), str(proj)) != b
    assert fingerprint.env_signature(f"& {cmd}", str(proj), str(proj)) == fingerprint.env_signature(cmd, str(proj), str(proj))


def test_receipt_does_not_hold_after_the_environment_changed(project):
    from aiefficiency import checkrun, store

    no_min_seconds(project)
    declare_inputs(project, PASS_CMD)
    aieff("run", "--", *PASS_CMD, cwd=project)
    con = store.connect()
    con.execute("UPDATE runs SET env='0000000000000000'")  # as if packages of the interpreter changed since
    row = con.execute("SELECT * FROM runs").fetchone()
    d = checkrun.describe(con, row)
    con.close()
    assert d["validity"]["state"] == "env_changed" and checkrun.exit_for(d) == 4
    res = aieff("run", "--", *PASS_CMD, cwd=project)
    assert "check #2" in res.stdout  # not reused


def test_hook_does_not_reuse_a_run_made_with_another_environment(project):
    no_min_seconds(project)
    cmd = _unittest_project(project, 0)
    aieff("run", "--", *cmd, cwd=project)
    from aiefficiency import store

    con = store.connect()
    con.execute("UPDATE runs SET env='0000000000000000'")
    con.close()
    display = subprocess.list2cmdline(cmd) if WIN else " ".join(cmd)
    out, action = Agent(project).pre(display)
    assert not denied(out) and action == "allow"


def test_cargo_receipt_sums_every_binary_of_a_long_log(project):
    filler = "x" * 200
    code = ("import sys\n"
            "for i in range(15):\n"
            "    for _ in range(300): print('test some::case ... ok ' + '" + filler + "')\n"
            "    n = 7401 if i == 0 else 17\n"
            "    print(f'test result: ok. {n} passed; 0 failed; {18 if i == 0 else 0} ignored; 0 measured; 0 filtered out')\n")
    res = aieff("run", "--", PY, "-c", code, cwd=project)
    assert "cargo: 15 test binaries, 7639 passed, 0 failed, 18 ignored" in res.stdout, res.stdout[-800:]
    r = rows()[0]
    assert r["outcome"] == "pass" and os.path.getsize(r["out_file"]) > 512 * 1024


def test_cargo_crash_after_some_binaries_fails(project):
    code = ("import sys\n"
            "print('test result: ok. 10 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out')\n"
            "print('error: test failed, to rerun pass `-p core --lib`')\n"
            "sys.exit(101)\n")
    res = aieff("run", "--", PY, "-c", code, cwd=project)
    assert res.returncode == 101 and "FAILED" in res.stdout
    assert rows()[0]["outcome"] == "fail"


def test_crash_of_the_check_process_is_a_failure(project):
    res = aieff("run", "--", PY, "-c", "import os; print('Ran 3 tests'); os.abort()", cwd=project)
    assert res.returncode != 0 and "FAILED" in res.stdout
    r = rows()[0]
    assert r["outcome"] == "fail" and r["exit_code"] != 0


@pytest.mark.skipif(not WIN, reason="job objects are Windows-only")
def test_killed_runner_leaves_an_unknown_receipt_and_no_orphans(project, tmp_path):
    from aiefficiency import procwin

    pidfile = tmp_path / "grandchild.pid"
    code = ("import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open(r'{pidfile}', 'w').write(str(p.pid)); time.sleep(60)")
    aieff("run", "--background", "--", PY, "-c", code, cwd=project)
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.1)
    r = rows()[0]
    assert procwin.terminate(r["pid"], r["pid_created"])  # the runner dies without writing anything
    time.sleep(0.8)
    res = aieff("result", "1", cwd=project)
    assert "UNKNOWN: its runner ended without recording a result" in res.stdout
    assert rows()[0]["outcome"] == "lost"
    assert procwin.alive(int(pidfile.read_text())) is False


def test_card_after_compaction_names_the_next_step(project):
    from aiefficiency import startup, store

    (project / "WORKLOG.md").write_text("## 2026-11-27 07:00 claude\n- did X\n- Next: run the API tests\n", encoding="utf-8")
    con = store.connect()
    try:
        assert startup.card(con, str(project), "claude") is None  # a new session: nothing to say
        text = startup.card(con, str(project), "claude", "compact")
    finally:
        con.close()
    assert "after a context compaction" in text and "run the API tests" in text


def test_waiting_messages_suggest_one_timeout_from_earlier_runs(project):
    cmd = [PY, "-c", "import time; time.sleep(1.2); print('Ran 1 test in 1.2s'); print(); print('OK')"]
    declare_inputs(project, cmd)
    aieff("run", "--", *cmd, cwd=project)
    res = aieff("run", "--force", "--background", "--", *cmd, cwd=project)
    assert "Earlier runs of this check took about" in res.stdout and "--timeout" in res.stdout
    res = aieff("wait", "2", "--timeout", "0", cwd=project)
    assert res.returncode == 124 and "Earlier runs of this check took about" in res.stdout
    res = aieff("wait", "2", "--timeout", "60", cwd=project)
    assert res.returncode == 0


# --- who ran it: client and session from one context ------------------------------------

CLAUDE_SESSION = "00000000-1111-4222-8333-444444444444"
CODEX_THREAD = "01900000-aaaa-7bbb-8ccc-dddddddddddd"
CODEX_UNDER_CLAUDE = ["python.exe", "pwsh.exe", "codex-command-runner-0.172.0.exe", "codex.exe", "node.exe",
                      "sh.exe", "bash.exe", "claude.exe", "explorer.exe"]   # seen in a Codex sandbox
CLAUDE_UNDER_CODEX = ["python.exe", "bash.exe", "claude.exe", "pwsh.exe", "codex-command-runner-0.172.0.exe",
                      "codex.exe", "explorer.exe"]


def _identity(monkeypatch, env: dict, ancestors):
    from aiefficiency import checkrun, procwin

    for k in list(os.environ):
        if k.startswith(("CLAUDE", "CODEX_")):
            monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(procwin, "ancestor_names", lambda: ancestors, raising=False)
    return checkrun.identity()


def test_identity_plain_claude(monkeypatch):
    who = _identity(monkeypatch, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": CLAUDE_SESSION}, ["python.exe", "claude.exe"])
    assert who == {"client": "claude", "session": CLAUDE_SESSION}


def test_identity_plain_codex(monkeypatch):
    who = _identity(monkeypatch, {"CODEX_THREAD_ID": CODEX_THREAD, "CODEX_CI": "1"}, ["python.exe", "codex.exe"])
    assert who == {"client": "codex", "session": CODEX_THREAD}


def test_identity_codex_started_from_claude_keeps_the_codex_pair(monkeypatch):
    env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": CLAUDE_SESSION, "CODEX_THREAD_ID": CODEX_THREAD}
    assert _identity(monkeypatch, env, CODEX_UNDER_CLAUDE) == {"client": "codex", "session": CODEX_THREAD}


def test_identity_claude_started_from_codex_keeps_the_claude_pair(monkeypatch):
    env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": CLAUDE_SESSION, "CODEX_THREAD_ID": CODEX_THREAD}
    assert _identity(monkeypatch, env, CLAUDE_UNDER_CODEX) == {"client": "claude", "session": CLAUDE_SESSION}


def test_identity_conflict_without_a_usable_process_chain_is_marked_ambiguous(monkeypatch):
    env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": CLAUDE_SESSION, "CODEX_THREAD_ID": CODEX_THREAD}
    for chain in (None, ["python.exe", "cmd.exe", "explorer.exe"]):
        assert _identity(monkeypatch, env, chain) == {"client": "ambiguous", "session": ""}


def test_identity_outside_both_clients_is_unchanged(monkeypatch):
    assert _identity(monkeypatch, {}, ["python.exe", "pwsh.exe"]) == {"client": "cli", "session": ""}
    assert _identity(monkeypatch, {"CODEX_HOME": "codex-home"}, None) == {"client": "codex", "session": ""}


def test_ancestor_names_starts_with_this_process():
    from aiefficiency import procwin

    names = procwin.ancestor_names()
    if names is None:
        pytest.skip("no process chain on this system")
    assert names and os.path.basename(sys.executable).lower() == names[0].lower()

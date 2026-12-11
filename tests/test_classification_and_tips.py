import json
import time
from contextlib import closing

import pytest
from conftest import Agent, context, denied
from test_long_checks import commit, env_cases, git, record, repo

from aiefficiency import checkrun, classify, signals, store
from aiefficiency.paths import cwd_key, project_id


@pytest.mark.parametrize("command", [
    r"(Get-Content scripts\run_checks.py | Measure-Object -Line).Lines",
    r"Get-Content scripts\run_checks.py | Measure-Object -Line",
    r"wc -l scripts/run_checks.py",
    r"Add-Content WORKLOG.md 'python -m scripts.run_checks --tests'",
    r'''& "C:\Program Files\Python\python.exe" -X utf8 scripts/worklog_append.py --text 'python scripts/run_checks.py' ''',
    r"python scripts/worklog_append.py --text 'aieff run --cwd elsewhere -- pytest -q'",
    r"Get-Process run_checks | Select-Object Name,CPU",
    r"Get-CimInstance Win32_Process | Where-Object CommandLine -Match 'run_checks'",
    r'''python -c "import psutil; print([p for p in psutil.process_iter() if 'run_checks' in p.name()])"''',
])
def test_inspection_and_recordkeeping_create_no_receipt_or_tip(project, command):
    (project / ".aiefficiency.toml").write_text('[verify]\nextra=["run_checks"]\n', encoding="utf-8")
    assert not classify.contains_check(command, ["run_checks"])
    agent = Agent(project)
    assert agent.pre(command, tool="PowerShell") == (None, "not-verification")
    out, action = agent.post(command, stdout="1 passed", tool="PowerShell")
    assert not context(out) and action != "unrecorded-check"
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


@pytest.mark.parametrize("command, part", [
    (r"Get-Process run_checks; python scripts/run_checks.py --tests test_api.py", "python scripts/run_checks.py"),
    (r"Get-Process run_checks | python scripts/run_checks.py", "python scripts/run_checks.py"),
    ("pytest -q | Measure-Object", "pytest -q"),
    ("pytest -q 2>&1 | tail -n 10 prior.log", "pytest -q"),
    ("pytest -q | ruff check .", "pytest -q"),
    ("pytest -q > results.log; Get-Content results.log", "pytest -q"),
    ("pytest -q; echo done >> WORKLOG.md", "pytest -q"),
    ("aieff result 42; pytest -q", "pytest -q"),
])
def test_mixed_command_identifies_real_check_without_recording_its_combined_result(project, command, part):
    (project / ".aiefficiency.toml").write_text('[verify]\nextra=["run_checks"]\n', encoding="utf-8")
    assert classify.contains_check(command, ["run_checks"]).startswith(part)
    assert not classify.is_verification(command, ["run_checks"])
    agent = Agent(project)
    pre, post = agent.run(command, stdout="1 passed in 0.21s")
    assert pre == (None, "not-verification")
    assert post[1] == "unrecorded-check" and part in context(post[0])
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_real_python_check_without_input_declaration_keeps_history_only(git_project):
    cmd = r'''& "C:\Program Files\Python\python.exe" -Xutf8 -I -B scripts/run_checks.py --tests test_api.py'''
    assert classify.is_verification(cmd)
    assert classify.is_verification("python -m scripts.run_checks --tests test_api.py")
    # Since 1.9.2 a literal run_checks --tests/--full call has built-in inputs (test_run_checks_builtin_inputs.py);
    # --changed keeps no declaration: its plan reads the shared receipt store.
    cmd = "python -X utf8 scripts/run_checks.py --changed"
    agent = Agent(git_project)
    _, post = agent.run(cmd, stdout="1 passed")
    assert post[1] == "recorded-pass"
    with closing(store.connect()) as con:
        row = con.execute("SELECT * FROM runs").fetchone()
        assert checkrun.validity(row)["state"] != "holds"
    assert not denied(agent.pre(cmd)[0])


def test_simple_output_window_stays_recordable(project):
    agent = Agent(project)
    for window in ("tail -10", "Select-Object -Last 10"):
        # A new state for each window: on the same files the second window is a held repeat.
        (project / "mod.py").write_text(f"X = {window!r}\n", encoding="utf-8")
        command = f"python -m pytest -q 2>&1 | {window}"
        pre, post = agent.run(command, stdout="1 passed in 0.21s")
        assert not denied(pre[0])
        assert post[1] == "recorded-pass" and not context(post[0])


def test_argv_literal_shell_operator_does_not_create_a_check(project):
    agent = Agent(project)
    command = ["echo", "literal;pytest"]
    assert agent.pre(command, tool="exec_command") == (None, "not-verification")
    out, action = agent.post(command, stdout=command[-1], tool="exec_command")
    assert not context(out) and action != "unrecorded-check"
    real = ["python", "-m", "pytest", "-k", "literal | expression"]
    assert agent.pre(real, tool="exec_command")[1] == "allow"
    assert agent.post(real, stdout="1 passed in 0.21s", tool="exec_command")[1] == "recorded-pass"


def test_unrecorded_tip_is_scoped_to_project_client_session_and_agent(project, git_project):
    command = "Get-Process python; pytest -q"
    session = "shared-session"
    primary = Agent(project, session=session)
    control = [
        primary,
        primary,
        Agent(git_project, session=session),
        Agent(project, client="codex", session=session),
        Agent(project, session=session, agent_id="worker"),
        Agent(project, session="other-session"),
    ]
    assert [a.run(command)[1][1] == "unrecorded-check" for a in control] == [True, False, True, True, True, True]


def test_same_common_cause_is_quiet_across_turns_within_one_verified_scope(tmp_path):
    git_project = repo(tmp_path)
    now = time.time()
    initial = git(git_project, "rev-parse", "HEAD^{tree}")
    record(git_project, tmp_path, 1, "other-branch", initial, env_cases(), now - 80)
    state = commit(git_project, "other.py", "Y = 2\n")
    notices = [
        record(git_project, tmp_path, n, "current-branch", state, env_cases(), now - 75 + n)[0]
        for n in range(2, 8)
    ]
    with closing(store.connect()) as con:
        for turn, run in enumerate(notices, 1):
            con.execute(
                "UPDATE runs SET project=?, client='codex', session='session', agent='agent', agent_role='subagent', "
                "surface='codex-cli', task_id='task', cwd_key=?, identity_key='check', env='pkg', env_post='pkg', "
                "turn_id=? WHERE id=?",
                (project_id(str(git_project)), cwd_key(str(git_project)), f"turn-{turn}", run),
            )
        con.execute("UPDATE runs SET independent=1 WHERE id=?", (notices[2],))
        con.execute("UPDATE runs SET surface=NULL WHERE id=?", (notices[4],))
        con.execute("UPDATE runs SET task_id='other-task' WHERE id=?", (notices[5],))
        notes = signals.notes_of(con, notices[1])
        notes["unstable"]["history"] = [{"test": "test_with_distinct_history", "passes": 3, "latest": 1}]
        con.execute("UPDATE run_meta SET notes=? WHERE run_id=?", (json.dumps(notes), notices[1]))
        output = [signals.automatic_lines(con, run_id, allow_suppression=i != 3)
                  for i, run_id in enumerate(notices)]
        shown = [any("Likely a shared cause" in line for line in lines) for lines in output]
        assert shown == [True, False, True, True, True, True]
        assert any("test_with_distinct_history" in line for line in output[1])
        assert all(signals.note_lines(signals.notes_of(con, run_id)) for run_id in notices)

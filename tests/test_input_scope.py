"""A past verdict applies only when the command's input scope is established."""

import json
import os
import re
import subprocess
import sys
import time
from contextlib import closing

import pytest
from conftest import ENTRY, Agent, context, declare_inputs, denied

from aiefficiency import checkrun, procwin, startup, store

COMMAND = ["python", "-m", "unittest", "test_fixture"]
DISPLAY = " ".join(COMMAND)
KEY = "AIEFF_AUDIT_FIXTURE"
# Without a declaration and with the built-in one (audit F-01, route (a)) switched off, nothing is reused.
UNDECLARED = "default_inputs = false\n"


def set_policy(project, entries="", *, start_card="true"):
    (project / ".aiefficiency.toml").write_text(
        f'[gate]\nmin_seconds=0\n[startup]\nstate_card={start_card}\n[checks]\nfull="{DISPLAY}"\n' + entries,
        encoding="utf-8",
    )


def declaration(argv=COMMAND, *, files=(), env=()):
    return f"[[checks.inputs]]\nargv={json.dumps(argv)}\nfiles={json.dumps(files)}\nenv={json.dumps(env)}\n"


def cli(project, *args):
    return subprocess.run(
        [sys.executable, "-I", "-B", str(ENTRY), *args], cwd=project, capture_output=True,
        encoding="utf-8", errors="replace", timeout=60, check=False,
    )


def check(project, *opts):
    return cli(project, "run", *opts, "--", *COMMAND)


def receipt(project, result):
    run_id = re.search(r"check #(\d+) started", result.stdout).group(1)
    output = cli(project, "result", run_id, "--json")
    return output.returncode, json.loads(output.stdout)


@pytest.mark.parametrize("source", ["environment", "file"])
@pytest.mark.parametrize("declared", [False, True])
def test_external_input_change_through_cli_hook_plan_and_card(git_project, monkeypatch, source, declared):
    project = git_project
    monkeypatch.setenv(KEY, "yes")
    file = project / "local-settings.txt"
    file.write_text("yes", encoding="utf-8")
    (project / ".gitignore").write_text("__pycache__/\nlocal-settings.txt\n", encoding="utf-8")
    expr = f"os.environ[{KEY!r}]" if source == "environment" else 'Path("local-settings.txt").read_text()'
    (project / "test_fixture.py").write_text(
        f"import os, unittest\nfrom pathlib import Path\n\nclass Test(unittest.TestCase):\n"
        f"    def test_fixture(self):\n        self.assertEqual({expr}, 'yes')\n",
        encoding="utf-8",
    )
    extras = {"env": [KEY]} if source == "environment" else {"files": [file.name]}
    set_policy(project, declaration(**extras) if declared else UNDECLARED)

    first = check(project)
    assert first.returncode == 0, first.stdout
    repeat = check(project)
    assert repeat.returncode == 0
    assert ("not run again:" in repeat.stdout) is declared
    rc, row = receipt(project, first)
    assert rc == 0  # holds, or (undeclared) a PASS of unknown validity (F-18)
    assert (row["validity"]["state"] == "holds") is declared
    watch = Agent(project)
    assert denied(watch.pre(DISPLAY)[0]) is declared
    plan_before = cli(project, "plan", "--json")
    assert json.loads(plan_before.stdout)["full_receipt_holds"] is declared
    assert ("still valid" in context(watch.call(watch._base("SessionStart"))[0])) is declared

    if source == "environment":
        monkeypatch.setenv(KEY, "no")
    else:
        file.write_text("no", encoding="utf-8")
    rc, row = receipt(project, first)
    assert rc == (4 if declared else 0) and row["validity"]["state"] != "holds"
    assert not denied(Agent(project).pre(DISPLAY)[0])
    assert not json.loads(cli(project, "plan", "--json").stdout)["full_receipt_holds"]
    assert "still valid" not in context(watch.call(watch._base("SessionStart"))[0])
    assert check(project).returncode == 1
    assert check(project, "--force").returncode == 1


@pytest.mark.parametrize("problem", ["missing-env", "missing-file", "duplicate", "sensitive-env", "override"])
def test_hook_observes_a_pass_even_when_input_scope_is_unavailable(project, monkeypatch, problem):
    key = "AIEFF_AUDIT_SECRET" if problem == "sensitive-env" else KEY
    if problem == "missing-env":
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, "fixture-value")
    files = ["missing.txt"] if problem == "missing-file" else []
    extras = declaration(files=files, env=[key])
    set_policy(project, extras * 2 if problem == "duplicate" else extras)
    agent = Agent(project)
    if problem == "override":
        call = {"tool_name": "Bash", "tool_use_id": "instance", "tool_input": {
            "command": COMMAND, "env": {key: "different"}}}
        assert not denied(agent.call({**agent._base("PreToolUse"), **call})[0])
        agent.call({**agent._base("PostToolUse"), **call, "tool_response": {"exit_code": 0, "stdout": ""}})
    else:
        agent.run(DISPLAY, stdout="Ran 1 test in 0s\n\nOK\n")
    with closing(store.connect()) as con:
        row = con.execute("SELECT * FROM runs").fetchone()
        receipt = checkrun.describe(con, row)
    assert receipt["outcome"] == "pass" and receipt["validity"]["state"] == "unknown"
    assert "fixture-value" not in json.dumps(receipt)
    assert not denied(Agent(project).pre(DISPLAY)[0])


@pytest.mark.parametrize("scope", ["undeclared", "match", "changed"])
def test_running_reservations_require_the_same_proven_inputs(project, monkeypatch, scope):
    monkeypatch.setenv(KEY, "yes")
    set_policy(project, declaration(env=[KEY]) if scope != "undeclared" else UNDECLARED)
    with closing(store.connect()) as con:
        spec = checkrun.RunSpec(COMMAND, str(project))
        _, _, info = checkrun.reusable(con, spec)
        run_id = checkrun.start_record(con, spec, info)
        con.execute("UPDATE runs SET pid=?, pid_created=? WHERE id=?",
                    (os.getpid(), procwin.own_created(), run_id))
        if scope == "changed":
            monkeypatch.setenv(KEY, "no")
        _, running, _ = checkrun.reusable(con, spec)
        assert (running is not None) is (scope == "match")
        assert denied(Agent(project).pre(DISPLAY)[0]) is (scope == "match")
        card = startup.running_line(con, info["project"], time.time())
        assert (card is not None) is (scope == "match")


def test_old_receipt_without_an_input_declaration_is_history(project):
    set_policy(project, declaration())
    Agent(project).run(DISPLAY, stdout="Ran 1 test in 0s\n\nOK\n")
    with closing(store.connect()) as con:
        con.execute("UPDATE runs SET receipt_version=2")
        row = con.execute("SELECT * FROM runs").fetchone()
        receipt = checkrun.describe(con, row)
    assert receipt["outcome"] == "pass" and receipt["validity"]["state"] == "unknown"
    assert not denied(Agent(project).pre(DISPLAY)[0])


@pytest.mark.parametrize("source", ["run", "hook"])
def test_declared_file_changed_during_pass_stays_inapplicable_after_restore(git_project, source):
    project = git_project
    (project / ".gitignore").write_text("local-settings.txt\n", encoding="utf-8")
    file = project / "local-settings.txt"
    file.write_text("yes", encoding="utf-8")
    if source == "run":
        script = "from pathlib import Path; Path('local-settings.txt').write_text('no')"
        argv = [sys.executable, "-c", script]
        declare_inputs(project, argv, files=[file.name])
        assert cli(project, "run", "--", *argv).returncode == 0
    else:
        declare_inputs(project, COMMAND, files=[file.name])
        a = Agent(project)
        assert not denied(a.pre(DISPLAY)[0])
        file.write_text("no", encoding="utf-8")
        a.post(DISPLAY, stdout="Ran 1 test in 0s\n\nOK\n")
    file.write_text("yes", encoding="utf-8")
    with closing(store.connect()) as con:
        row = con.execute("SELECT * FROM runs").fetchone()
        result = checkrun.describe(con, row)
    assert result["outcome"] == "pass" and result["validity"]["state"] == "env_changed"

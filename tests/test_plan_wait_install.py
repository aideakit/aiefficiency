"""aieff plan, the subagent card, the Codex wait_agent adapter and its opt-in installation."""

import json
import os
import subprocess
import sys
import time

import pytest
from conftest import Agent, context, declare_inputs


def _git(p, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *args], cwd=p, check=True, env=env, capture_output=True)


def _pyproj(tmp_path):
    p = tmp_path / "pp"
    (p / "src" / "pkg").mkdir(parents=True)
    (p / "tests").mkdir()
    (p / "pyproject.toml").write_text("[project]\nname='pp'\n[tool.pytest.ini_options]\n", encoding="utf-8")
    (p / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (p / "src" / "pkg" / "core.py").write_text("A = 1\n", encoding="utf-8")
    (p / "src" / "pkg" / "util.py").write_text("B = 1\n", encoding="utf-8")
    (p / "src" / "pkg" / "lonely.py").write_text("C = 1\n", encoding="utf-8")
    (p / "tests" / "test_core.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    (p / "tests" / "test_misc.py").write_text("from pkg.util import B\n\ndef test_b():\n    pass\n", encoding="utf-8")
    _git(p, "init", "-q")
    _git(p, "add", ".")
    _git(p, "commit", "-q", "-m", "init")
    return p


def _plan(p):
    from aiefficiency import fingerprint, plan, store

    root, kind = fingerprint.resolve_root(str(p))
    con = store.connect()
    try:
        return plan.build(root, kind, None, con)
    finally:
        con.close()


def test_plan_maps_changes_to_tests_and_flags_gaps(tmp_path):
    p = _pyproj(tmp_path)
    for f in ("core.py", "util.py", "lonely.py"):
        (p / "src" / "pkg" / f).write_text("X = 2\n", encoding="utf-8")
    (p / "NOTES.md").write_text("n\n", encoding="utf-8")
    res = _plan(p)
    cmds = [t["command"] for t in res["targeted"]]
    assert len(cmds) == 1 and "tests/test_core.py" in cmds[0] and "tests/test_misc.py" in cmds[0]
    assert cmds[0].startswith("python -m pytest -q") or "pytest" in cmds[0]
    assert res["uncovered"] == ["src/pkg/lonely.py"]
    assert res["docs_only"] == ["NOTES.md"]
    assert any("no matched check" in t for t in res["full_triggers"])


def test_plan_follows_project_rules_and_full_triggers(tmp_path):
    p = _pyproj(tmp_path)
    (p / ".aiefficiency.toml").write_text(
        '[checks]\nfull = "python -m pytest -q"\nfull_when = ["src/pkg/core.py"]\n'
        '[[checks.rule]]\npaths = ["src/pkg/lonely.py"]\nrun = "python -m pytest -q tests/test_misc.py"\n', encoding="utf-8")
    _git(p, "add", ".")
    _git(p, "commit", "-q", "-m", "cfg")
    (p / "src" / "pkg" / "lonely.py").write_text("C = 2\n", encoding="utf-8")
    (p / "src" / "pkg" / "core.py").write_text("A = 2\n", encoding="utf-8")
    res = _plan(p)
    assert res["changes_complete"], res["reference"]
    assert set(res["changed"]) == {"src/pkg/core.py", "src/pkg/lonely.py"}
    # The project rule and the test found for core.py use the same runner: one invocation covers both.
    assert len(res["targeted"]) == 1
    t = res["targeted"][0]
    assert "tests/test_misc.py" in t["command"] and "tests/test_core.py" in t["command"]
    assert "project rule" in t["covers"]["src/pkg/lonely.py"]
    assert any("full_when" in t for t in res["full_triggers"])
    assert not res["uncovered"]


def test_plan_shared_test_config_widens_without_asking_for_a_test(tmp_path):
    p = _pyproj(tmp_path)
    (p / "conftest.py").write_text("import pytest\n", encoding="utf-8")
    res = _plan(p)
    assert any(t.startswith("conftest.py is a manifest") for t in res["full_triggers"])
    assert "conftest.py" not in res["uncovered"]
    assert not any("no matched check" in t for t in res["full_triggers"])


def test_plan_marks_commands_whose_receipt_holds(tmp_path):
    p = _pyproj(tmp_path)
    (p / "src" / "pkg" / "core.py").write_text("A = 3\n", encoding="utf-8")
    cmd = "python -m pytest -q tests/test_core.py"
    declare_inputs(p, cmd)
    Agent(p).run(cmd, stdout="1 passed in 30.0s")
    res = _plan(p)
    assert res["receipts_holding"] and res["receipts_holding"][0]["command"] == cmd
    assert res["targeted"][0]["holds"] is True


def test_plan_on_rust_crate(tmp_path):
    p = tmp_path / "rs"
    (p / "crates" / "core" / "src").mkdir(parents=True)
    (p / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/core"]\n', encoding="utf-8")
    (p / "crates" / "core" / "Cargo.toml").write_text('[package]\nname = "my-core"\nversion = "0.1.0"\n', encoding="utf-8")
    (p / "crates" / "core" / "src" / "lib.rs").write_text("pub fn a() {}\n", encoding="utf-8")
    _git(p, "init", "-q")
    _git(p, "add", ".")
    _git(p, "commit", "-q", "-m", "init")
    (p / "crates" / "core" / "src" / "lib.rs").write_text("pub fn a() { }\n", encoding="utf-8")
    res = _plan(p)
    assert [t["command"] for t in res["targeted"]] == ["cargo test -p my-core"]


def test_subagent_start_gets_running_and_valid_checks(project):
    from aiefficiency import checkrun, procwin, store

    cmd = "uv run pytest -q"
    declare_inputs(project, cmd)
    con = store.connect()
    spec = checkrun.RunSpec(cmd.split(), str(project))
    _, _, info = checkrun.reusable(con, spec)
    run_id = checkrun.start_record(con, spec, info)
    con.execute("UPDATE runs SET pid=?, pid_created=? WHERE id=?", (os.getpid(), procwin.own_created(), run_id))
    con.close()
    a = Agent(project, agent_id="sub1")
    out, action = a.call({**a._base("SubagentStart"), "agent_type": "general-purpose"})
    assert action == "subagent-card"
    text = context(out)
    from aiefficiency import messages

    assert f"checks running now: #{run_id}" in text and f"{messages.aieff()} wait {run_id}" in text
    assert out["hookSpecificOutput"]["hookEventName"] == "SubagentStart"


def test_subagent_start_is_silent_without_receipts(project):
    a = Agent(project, agent_id="sub1")
    out, action = a.call({**a._base("SubagentStart"), "agent_type": "general-purpose"})
    assert out is None and action == "subagent-nothing"


def _wait(a, timeout_ms, response=None, *, name="wait_agent"):
    a.n += 1
    tool_use_id = f"{a.session}-{a.agent_id or 'main'}-wait-{a.n}"
    payload = {"tool_name": name, "tool_use_id": tool_use_id, "tool_input": {"timeout_ms": timeout_ms}}
    pre = a.call({**a._base("PreToolUse"), **payload})
    post = None
    if response is not None:
        post = a.call({**a._base("PostToolUse"), **payload, "tool_response": response})
    return pre, post


def test_wait_agent_first_and_second_short_waits_are_kept(project):
    a = Agent(project, client="codex")
    (out, action), _ = _wait(a, 10000, "Wait timed out.")
    assert out is None and action == "wait-as-is"
    (out, action), _ = _wait(a, 10000, "Wait timed out.")  # a deliberate second short wait stays short
    assert out is None and action == "wait-as-is"


def test_wait_agent_chain_of_timeouts_gets_one_long_wait(project):
    a = Agent(project, client="codex")
    _wait(a, 10000, "Wait timed out.")
    _wait(a, 10000, "Wait timed out.")
    (out, action), _ = _wait(a, 10000)
    assert action == "wait-extended"
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow" and hso["updatedInput"] == {"timeout_ms": 300000}


@pytest.mark.parametrize("completed_waits", [1, 2])
@pytest.mark.parametrize("tool_response", ["mod.py", "Chunk ID: work\nProcess exited with code 0\nOutput:\nmod.py"],
                         ids=["code-mode", "shell-envelope"])
def test_observed_codex_shell_result_breaks_wait_chain(project, completed_waits, tool_response):
    a = Agent(project, client="codex")
    for _ in range(completed_waits):
        _wait(a, 10000, "Wait timed out.")

    # A Codex PostToolUse carrying an ordinary Bash result is already registered.
    _, action = a.call({**a._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": "work",
                        "tool_input": {"command": "Get-ChildItem"},
                        "tool_response": tool_response})
    assert action == "streak-1"

    for _ in range(2):
        (out, action), _ = _wait(a, 10000, "Wait timed out.")
        assert out is None and action == "wait-as-is"
    (out, action), _ = _wait(a, 10000)
    assert action == "wait-extended"
    assert out["hookSpecificOutput"]["updatedInput"] == {"timeout_ms": 300000}


def test_wait_agent_change_can_be_switched_off(project, monkeypatch):
    a = Agent(project, client="codex")
    for _ in range(2):
        _wait(a, 10000, "Wait timed out.")
    (project / ".aiefficiency.toml").write_text("[wait]\nextend_agent_waits = false\n", encoding="utf-8")
    assert _wait(a, 10000)[0][1] == "wait-as-is"
    (project / ".aiefficiency.toml").unlink()
    monkeypatch.setenv("AIEFF_MODE", "advise")
    assert _wait(a, 10000)[0][1] == "wait-as-is"


def test_wait_agent_after_an_update_is_kept(project):
    a = Agent(project, client="codex")
    _wait(a, 10000, "Wait timed out.")
    _wait(a, 10000, "Wait timed out.")
    _wait(a, 10000, "agent 019a finished: completed")
    (out, action), _ = _wait(a, 10000)
    assert out is None and action == "wait-as-is"


@pytest.mark.parametrize("newer_age,older_age", [(31, 32), (0, 901)])
def test_wait_agent_after_a_pause_or_an_old_timeout_is_kept(project, newer_age, older_age):
    from aiefficiency import store

    a = Agent(project, client="codex")
    _wait(a, 10000, "Wait timed out.")
    _wait(a, 10000, "Wait timed out.")
    con = store.connect()
    now = time.time()
    con.execute("UPDATE signals SET t = ? - CASE id WHEN 1 THEN ? ELSE ? END WHERE type='wait_result'",
                (now, older_age, newer_age))
    con.close()
    (out, action), _ = _wait(a, 10000)
    assert out is None and action == "wait-as-is"


def test_wait_agent_replayed_post_does_not_count_as_a_second_wait(project):
    a = Agent(project, client="codex")
    payload = {**a._base("PostToolUse"), "tool_name": "collaborationwait_agent", "tool_use_id": "replay",
               "tool_input": {"timeout_ms": 10000}, "tool_response": "Wait timed out."}
    a.call(payload)
    a.call(payload)
    (out, action), _ = _wait(a, 10000)
    assert out is None and action == "wait-as-is"


@pytest.mark.parametrize("event", ["other-agent", "pre-only", "missing-response", "interrupted"])
def test_other_or_unfinished_shell_work_keeps_wait_chain(project, event):
    a = Agent(project, client="codex")
    _wait(a, 10000, "Wait timed out.")
    _wait(a, 10000, "Wait timed out.")
    worker = Agent(project, client="codex", session=a.session, agent_id="other") if event == "other-agent" else a
    hook_event = "PreToolUse" if event == "pre-only" else "PostToolUse"
    payload = {**worker._base(hook_event), "tool_name": "Bash", "tool_use_id": "work",
               "tool_input": {"command": "Get-ChildItem"}}
    if event == "other-agent":
        payload["tool_response"] = "mod.py"
    if event == "interrupted":
        payload["tool_response"] = {"output": "partial output", "interrupted": True}
    worker.call(payload)
    (out, action), _ = _wait(a, 10000)
    assert action == "wait-extended"
    assert out["hookSpecificOutput"]["updatedInput"] == {"timeout_ms": 300000}


def test_wait_agent_keeps_other_arguments_and_long_timeouts(project):
    a = Agent(project, client="codex")
    _wait(a, 10000, "Wait timed out.")
    _wait(a, 10000, "Wait timed out.")
    pre = a.call({**a._base("PreToolUse"), "tool_name": "wait_agent", "tool_use_id": "x",
                  "tool_input": {"timeout_ms": 5000, "targets": ["a1"]}})
    assert pre[0]["hookSpecificOutput"]["updatedInput"] == {"timeout_ms": 300000, "targets": ["a1"]}
    _wait(a, 10000, "Wait timed out.")
    out, action = a.call({**a._base("PreToolUse"), "tool_name": "wait_agent", "tool_use_id": "y",
                          "tool_input": {"timeout_ms": 900000}})
    assert out is None and action == "wait-as-is"


def test_wait_agent_under_codex_namespaced_names(project):
    """Codex 0.172 sends namespaced tools to hooks as namespace+name glued together (flat_tool_name):
    `collaborationwait_agent` in the installed build (seen in its logs), `multi_agent_v1wait_agent` for v1."""
    for name in ("collaborationwait_agent", "multi_agent_v1wait_agent"):
        a = Agent(project, client="codex")
        for _ in range(2):
            _wait(a, 10000, '{"message":"Wait timed out.","timed_out":true}', name=name)
        out, action = a.call({**a._base("PreToolUse"), "tool_name": name, "tool_use_id": "x",
                              "tool_input": {"timeout_ms": 10000}})
        assert action == "wait-extended", name
        assert out["hookSpecificOutput"]["updatedInput"] == {"timeout_ms": 300000}


def _codex_matches(pattern: str, tool_name: str) -> bool:
    """Codex 0.172 hooks/src/engine/matcher.rs: empty or * = all; only [A-Za-z0-9_|] = exact alternatives;
    anything else = unanchored regex search."""
    import re

    if pattern in ("", "*"):
        return True
    if all(ch.isascii() and (ch.isalnum() or ch in "_|") for ch in pattern):
        return tool_name in pattern.split("|")
    return re.search(pattern, tool_name) is not None


def test_codex_wait_matcher_selects_every_wait_agent_name_and_nothing_else():
    from aiefficiency import install

    m = install.CODEX_WAIT_MATCHER
    for name in ("wait_agent", "collaborationwait_agent", "multi_agent_v1wait_agent"):
        assert _codex_matches(m, name), name
    for name in ("wait", "Bash", "spawn_agent", "collaborationspawn_agent", "wait_agents"):
        assert not _codex_matches(m, name), name
    assert not _codex_matches("^wait_agent$", "collaborationwait_agent")  # the 1.2.1 matcher missed it


def test_codex_wait_groups_from_1_2_1_are_kept_and_updated_in_place(tmp_path, monkeypatch):
    from aiefficiency import install

    home = _codex_home(tmp_path, monkeypatch)
    install.install(["codex"], rules=False, codex_wait=True)
    doc = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    for ev in ("PreToolUse", "PostToolUse"):  # what 1.2.1 wrote
        doc["hooks"][ev][2]["matcher"] = "^wait_agent$"
    (home / "hooks.json").write_text(json.dumps(doc), encoding="utf-8")
    assert install.codex_wait_installed()
    install.install(["codex"], rules=False)  # plain reinstall: keeps the groups, new matcher at the same place
    doc = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    for ev in ("PreToolUse", "PostToolUse"):
        assert [g["matcher"] for g in doc["hooks"][ev]] == ["", "^Bash$", install.CODEX_WAIT_MATCHER]


def _codex_home(tmp_path, monkeypatch):
    from aiefficiency import install

    home = tmp_path / "codexhome"
    home.mkdir()
    foreign = {"hooks": {
        "PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": "other pre"}]}],
        "PostToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": "other post"}]}],
    }}
    (home / "hooks.json").write_text(json.dumps(foreign), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(install, "PYTHONW", sys.executable)
    return home


def test_codex_wait_hook_is_opt_in_sticky_and_removable(tmp_path, monkeypatch):
    from aiefficiency import install

    home = _codex_home(tmp_path, monkeypatch)
    install.install(["codex"], rules=False)
    doc = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    assert [g["matcher"] for g in doc["hooks"]["PreToolUse"]] == ["", "^Bash$"]
    install.install(["codex"], rules=False, codex_wait=True)
    doc = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    assert [g["matcher"] for g in doc["hooks"]["PreToolUse"]] == ["", "^Bash$", install.CODEX_WAIT_MATCHER]
    assert [g["matcher"] for g in doc["hooks"]["PostToolUse"]] == ["", "^Bash$", install.CODEX_WAIT_MATCHER]
    res = install.install(["codex"], rules=False)  # a plain reinstall keeps it and changes nothing
    assert not next(r for r in res if r.get("file", "").endswith("hooks.json"))["changed"]
    install.install(["codex"], rules=False, codex_wait=False)
    doc = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    assert [g["matcher"] for g in doc["hooks"]["PreToolUse"]] == ["", "^Bash$"]
    assert doc["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "other pre"


def test_deploy_writes_the_agent_cli_launcher(tmp_path):
    from aiefficiency import install

    res = install.deploy()
    assert res["deployed"]
    info = install.runtime_info()
    assert info["cli_launcher_ok"] and info["launcher_ok"]
    env = {**os.environ, "AIEFF_HOME": str(tmp_path)}
    r = subprocess.run([sys.executable, "-I", "-B", str(install.CLI_LAUNCHER), "--version"], capture_output=True, text=True,
                       env=env, timeout=60, check=False)
    from aiefficiency import __version__

    assert r.stdout.strip() == __version__
    r = subprocess.run([sys.executable, "-I", "-B", str(install.CLI_LAUNCHER), "deploy"], capture_output=True, text=True,
                       env=env, timeout=60, check=False)
    assert r.returncode == 2 and "maintenance commands run from the repository" in r.stderr


def test_runtime_info_from_the_release_compares_with_the_repo_source(tmp_path):
    """`status` through runtime\\aieff.py runs from the release copy: it must compare that copy with HOME/src."""
    import shutil

    from aiefficiency import install

    install.deploy()
    shutil.copytree(install.REPO / "src" / "aiefficiency", tmp_path / "src" / "aiefficiency",
                    ignore=shutil.ignore_patterns("__pycache__"))
    rel = install.RUNTIME / "releases" / install.runtime_info()["current"]
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); from aiefficiency import install; "
            "print(json.dumps(install.runtime_info()))")
    env = {**os.environ, "AIEFF_HOME": str(tmp_path)}
    r = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(rel)], capture_output=True, text=True, env=env,
                       timeout=60, check=False)
    info = json.loads(r.stdout)
    assert info["current_matches_repo"] is True
    rules = ("import json, sys; sys.path.insert(0, sys.argv[1]); from aiefficiency import install; "
             "print(json.dumps(str(install.RULES_SRC)))")
    shutil.copytree(install.REPO / "rules", tmp_path / "rules")
    r = subprocess.run([sys.executable, "-I", "-B", "-c", rules, str(rel)], capture_output=True, text=True, env=env,
                       timeout=60, check=False)
    assert json.loads(r.stdout) == str(tmp_path / "rules" / "agent_rules_block.md")  # status can say "current"
    (tmp_path / "src" / "aiefficiency" / "events.py").write_text("# changed\n", encoding="utf-8")
    r = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(rel)], capture_output=True, text=True, env=env,
                       timeout=60, check=False)
    assert json.loads(r.stdout)["current_matches_repo"] is False


def test_cli_explains_a_state_database_it_cannot_open(tmp_path, monkeypatch, capsys):
    """Codex workspace-write sandbox: the state folder is outside the writable roots (acceptance 27.11)."""
    import sqlite3

    from aiefficiency import cli, store

    def refuse():
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(store, "connect", refuse)
    rc = cli.main(["result", "--list", "--project", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 2 and "unable to open database file" in err and "writable" in err

import json
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from conftest import Agent, declare_inputs

from aiefficiency import hook, plan, report, store
from aiefficiency.events import Event


def test_explicit_policy_sees_docs_and_quotes_paths(git_project):
    (git_project / ".aiefficiency.toml").write_text(
        '[checks]\nfull="check-all"\nfull_when=["docs/**"]\n'
        '[[checks.rule]]\npaths=["docs/**"]\nrun="check-docs {files}"\n', encoding="utf-8"
    )
    docs = git_project / "docs"
    docs.mkdir()
    (docs / "two words.md").write_text("a", encoding="utf-8")
    result = plan.build(str(git_project), "git")
    assert any("docs/two words.md matches" in reason for reason in result["full_triggers"])
    target = next(rec for rec in result["targeted"] if "docs/two words.md" in rec["covers"])
    assert shlex.split(target["command"]) == ["check-docs", "docs/two words.md"]
    assert result["changes_complete"]


def test_both_sides_of_rename_and_unknown_on_failure(git_project, monkeypatch):
    subprocess.run(["git", "mv", "mod.py", "after.py"], cwd=git_project, check=True)
    result = plan.build(str(git_project), "git")
    assert {"mod.py", "after.py"} <= set(result["changed"])
    monkeypatch.setattr(plan, "_git", lambda *args: None)
    result = plan.build(str(git_project), "git")
    assert result["changes_complete"] is False
    assert "unknown" in plan.render(result).lower()


@pytest.mark.parametrize("timeouts", [1, 2])
def test_plan_bounds_recovery_from_git_status_timeout(git_project, monkeypatch, timeouts):
    command = "python -m pytest -q tests/test_mod.py"
    (git_project / ".aiefficiency.toml").write_text(
        f'[checks]\nfull="{command}"\nfull_when=["mod.py"]\n'
        f'[[checks.rule]]\npaths=["mod.py"]\nrun="{command}"\n', encoding="utf-8"
    )
    (git_project / "mod.py").write_text("X = 123\n", encoding="utf-8")
    declare_inputs(git_project, command)
    Agent(git_project).run(command, stdout="1 passed in 30.0s")
    original_run = subprocess.run
    status_calls = []

    def with_timeout(argv, **kwargs):
        if argv[4:] == ["status", "--porcelain=v1", "-z", "--untracked-files=all"]:
            status_calls.append(kwargs["timeout"])
            if len(status_calls) <= timeouts:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return original_run(argv, **kwargs)

    monkeypatch.setattr(plan.subprocess, "run", with_timeout)
    with closing(store.connect()) as con:
        result = plan.build(str(git_project), "git", con=con)
    assert len(status_calls) == 2
    if timeouts == 1:
        assert result["changes_complete"]
        target = next(item for item in result["targeted"] if "mod.py" in item["covers"])
        assert target["command"] == command
        assert target["holds"] and result["full_receipt_holds"]
        assert any("full_when" in trigger for trigger in result["full_triggers"])
    else:
        assert not result["changes_complete"]
        assert "git status failed" in result["reference"]
        assert not result["targeted"] and not result["full_receipt_holds"]


def test_project_overhead_excludes_unscoped_old_rows(project):
    con = store.connect()
    with con:
        con.execute("INSERT INTO perf VALUES(?,?,?,?,?,?)", (time.time(), "cli", "foreign", "shell", 3200, "allow"))
    con.close()
    assert "foreign" not in report.build(root=str(project))["hook_overhead"]
    assert "foreign" in report.build()["hook_overhead"]


def test_git_precheck_preserves_compound_commands_and_project_overrides(git_project):
    ev = Event("codex", "pre", cwd=str(git_project))
    ev.command = "git status --short"
    assert hook._plain_git_inspection(ev)
    ev.command = "git status\npytest"
    assert not hook._plain_git_inspection(ev)
    (git_project / ".aiefficiency.toml").write_text('[verify]\nextra=["git status"]\n', encoding="utf-8")
    ev.command = "git status"
    assert not hook._plain_git_inspection(ev)


def test_early_measurement_uses_effective_nested_scope(git_project, monkeypatch):
    from aiefficiency.paths import project_id

    nested = git_project / "scratch"
    nested.mkdir()
    (git_project / ".gitignore").write_text("scratch/\n", encoding="utf-8")
    (nested / "pyproject.toml").touch()
    monkeypatch.setenv("AIEFF_MEASURE_EARLY", "1")
    payload = {"hook_event_name": "PreToolUse", "cwd": str(nested), "tool_name": "Bash",
               "tool_input": {"command": "git status"}, "session_id": "outer-caller"}
    assert hook.run("claude", "pre", json.dumps(payload))[1] == "not-verification"
    con = store.connect()
    try:
        row = con.execute("SELECT project,session,action FROM measurements").fetchone()
        assert tuple(row) == (project_id(str(nested)), "outer-caller", "not-verification")
    finally:
        con.close()


def test_post_and_startup_reuse_only_the_current_events_scope(git_project, monkeypatch):
    from aiefficiency import fingerprint
    from aiefficiency.paths import project_id

    nested = git_project / "scratch"
    nested.mkdir()
    (git_project / ".gitignore").write_text("scratch/\n", encoding="utf-8")
    (nested / "pyproject.toml").write_text("[project]\nname='nested'\n", encoding="utf-8")
    cmd = "python -m pytest -q"
    declare_inputs(nested, cmd)
    agent = Agent(nested)
    agent.run(cmd, stdout="1 passed in 30.0s")
    lookups = []
    resolve = fingerprint.resolve_root

    def counted(cwd):
        lookups.append(cwd)
        return resolve(cwd)

    monkeypatch.setattr(fingerprint, "resolve_root", counted)
    assert agent.read("notes", "content")[1] == "streak-1"
    assert lookups == [str(nested)]
    lookups.clear()
    startup, _ = agent.call(agent._base("SessionStart"))
    assert "still valid" in startup["hookSpecificOutput"]["additionalContext"]
    assert lookups == [str(nested)]
    monkeypatch.setattr(fingerprint, "resolve_root", lambda _cwd: (str(git_project), "unknown"))
    assert agent.read("notes", "content") == (None, "scope-unknown")
    assert agent.call(agent._base("SessionStart")) == (None, "scope-unknown")
    with closing(store.connect()) as con:
        rows = con.execute("SELECT project FROM measurements WHERE event IN ('post','sessionstart') ORDER BY rowid").fetchall()
        assert [row[0] for row in rows][-4:] == [project_id(str(nested)), project_id(str(nested)), None, None]


def test_unknown_project_or_truncated_status_is_incomplete(git_project, monkeypatch):
    assert not plan.build(str(git_project), "unknown")["changes_complete"]
    monkeypatch.setattr(plan, "_git", lambda *args: "R  half-of-a-rename\0")
    assert not plan.build(str(git_project), "git")["changes_complete"]


def test_nested_neighbors_keep_repeat_advice_and_measurements_local(git_project):
    from aiefficiency.paths import project_id

    (git_project / ".gitignore").write_text("local/\n", encoding="utf-8")
    projects = [git_project / "local" / name for name in ("one", "two")]
    for root in projects:
        (root / "src").mkdir(parents=True)
        (root / ".aiefficiency.toml").write_text("enabled = true\n", encoding="utf-8")
    one, two = (Agent(root / "src", session="same-session", agent_id="same-agent") for root in projects)
    with closing(store.connect()), ThreadPoolExecutor(max_workers=2) as executor:
        both = list(executor.map(lambda agent: agent.read("relative.py", "same output")[1], (one, two)))
    assert both == ["streak-1", "streak-1"]
    assert one.read("relative.py", "same output")[1] == "streak-2"
    assert two.read("relative.py", "same output")[1] == "streak-2"
    assert one.read("relative.py", "same output")[1] == "repeat-output"
    (projects[1] / ".aiefficiency.toml").write_text("enabled = false\n", encoding="utf-8")
    assert two.read("relative.py", "same output") == (None, "disabled")
    with closing(store.connect()) as con:
        keys = [project_id(str(root)) for root in projects]
        signals = con.execute("SELECT project FROM signals WHERE type='repeat_output'").fetchall()
        measured = con.execute("SELECT project FROM measurements WHERE event='post' ORDER BY rowid").fetchall()
        assert [row[0] for row in signals] == [keys[0]]
        assert sorted(row[0] for row in measured[:2]) == sorted(keys)
        assert [row[0] for row in measured[2:]] == [keys[0], keys[1], keys[0], keys[1]]


def test_linked_git_worktree_has_its_own_receipts(git_project):
    from aiefficiency import fingerprint
    from aiefficiency.paths import project_id

    linked = git_project.with_name("linked")
    subprocess.run(["git", "worktree", "add", "--detach", str(linked)], cwd=git_project,
                   check=True, capture_output=True, timeout=30)
    assert (linked / ".git").is_file()
    assert fingerprint.resolve_root(str(linked)) == (str(linked), "git")
    cmd = "python -m pytest -q"
    for root in (git_project, linked):
        declare_inputs(root, cmd)
        _, post = Agent(root).run(cmd, stdout="1 passed in 30.0s")
        assert post[1].startswith("recorded-pass")
    with closing(store.connect()) as con:
        rows = con.execute("SELECT project, cwd FROM runs WHERE outcome='pass' ORDER BY id").fetchall()
        assert [tuple(r) for r in rows] == [(project_id(str(root)), str(root)) for root in (git_project, linked)]


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("git", 3)])
def test_nested_git_failure_never_holds_or_attributes_to_the_parent(git_project, monkeypatch, failure):
    from aiefficiency import checkrun, fingerprint
    from aiefficiency.paths import project_id

    child = git_project / "child"
    child.mkdir()
    (child / "pyproject.toml").write_text("[project]\nname='child'\n", encoding="utf-8")
    git = fingerprint._git

    def fail_scope(root, *args, **kwargs):
        if args[:2] == ("check-ignore", "-q"):
            raise failure
        return git(root, *args, **kwargs)

    monkeypatch.setattr(fingerprint, "_git", fail_scope)
    a = Agent(child)
    assert a.pre("python -m pytest -q") == (None, "allow")
    assert a.read("relative.py", "same output") == (None, "scope-unknown")
    assert a.call(a._base("SessionStart")) == (None, "scope-unknown")
    with closing(store.connect()) as con:
        rows = con.execute("SELECT project, root, kind, fp_pre FROM runs").fetchall()
        assert [tuple(row) for row in rows] == [(project_id(str(child)), str(child), "unknown", None)]
        assert [row[0] for row in con.execute("SELECT project FROM measurements")] == [None, None, None]
        spec = checkrun.RunSpec(argv=["python", "-m", "pytest"], cwd=str(child))
        previous, running, info = checkrun.reusable(con, spec)
        assert previous is None and running is None
        assert (info["kind"], info["root"], info["project"], info["fp"].value) == (
            "unknown", str(child), project_id(str(child)), None)
    monkeypatch.setattr(fingerprint, "_git", git)
    assert a.post("python -m pytest -q", stdout="1 passed in 30.0s")[1].startswith("recorded-pass")
    with closing(store.connect()) as con:
        row = con.execute("SELECT outcome, fp_pre, fp_post FROM runs").fetchone()
        assert tuple(row) == ("pass", None, None)
        assert con.execute("SELECT project FROM measurements ORDER BY rowid DESC LIMIT 1").fetchone()[0] is None


def test_rollback_refuses_v8_even_if_an_old_writer_reset_version(tmp_path):
    from aiefficiency import install

    old = install.RUNTIME / "releases" / "old" / "aiefficiency"
    old.mkdir(parents=True)
    (old / "store.py").write_text("SCHEMA_VERSION = 7\n", encoding="utf-8")
    new = old.parent.parent / "new" / "aiefficiency"
    new.mkdir(parents=True)
    (new / "store.py").write_text("SCHEMA_VERSION = 8\n", encoding="utf-8")
    (install.RUNTIME / "current").write_text("new", encoding="utf-8")
    (install.RUNTIME / "previous").write_text("old", encoding="utf-8")
    con = store.connect()
    try:
        con.execute("PRAGMA user_version=7")
    finally:
        con.close()
    with pytest.raises(RuntimeError, match="rollback blocked"):
        install.rollback()
    assert (install.RUNTIME / "current").read_text(encoding="utf-8") == "new"
    assert (install.RUNTIME / "previous").read_text(encoding="utf-8") == "old"


def test_batch_directory_resolution_is_request_local(project, monkeypatch):
    from aiefficiency import checkrun, fingerprint

    calls = []
    def resolve(cwd):
        calls.append(cwd)
        return cwd, "walk"

    monkeypatch.setattr(fingerprint, "resolve_root", resolve)
    batch = {}
    for _ in range(10):
        assert checkrun.batch_root(str(project), batch) == (str(project), "walk")
    other = str(project / "nested")
    checkrun.batch_root(other, batch)
    checkrun.batch_root(str(project), {})
    assert calls == [str(project), other, str(project)]

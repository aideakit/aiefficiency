"""Subagent lessons and continuation stay in their verified project scope."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from conftest import ENTRY, Agent, context, declare_inputs

from aiefficiency import checkrun, lessons, messages, procwin, startup, store

CMD = "python -m pytest -q"


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def linked(git_project, tmp_path):
    copy = tmp_path / "linked checkout"
    _git(git_project, "worktree", "add", "--detach", str(copy))
    return copy


def _start_subagent(cwd, client="claude"):
    agent = Agent(cwd, client=client, agent_id="worker")
    return agent.call(agent._base("SubagentStart"))


def _lesson(root, text, applies="new worktree", **kwargs):
    return lessons.add("project", text, applies, "internal evidence", str(root), status="confirmed", **kwargs)


def test_linked_worker_receives_exact_and_confirmed_main_lessons(linked, git_project):
    (linked / ".aiefficiency.toml").write_text("[startup]\nstate_card = false\n", encoding="utf-8")
    main_only = _lesson(git_project, "Integration close", role="main")
    old = _lesson(git_project, "Old checkout step", review_days=-1)
    unspecified = _lesson(git_project, "Unknown conditions", applies="")
    current = _lesson(git_project, "Prepare UI dependencies", role="subagent")
    local = _lesson(linked, "Use a focused test")
    text = context(_start_subagent(linked)[0])
    assert text.index(local["id"]) < text.index(current["id"])
    assert "new worktree" in text
    assert all(lesson["id"] not in text for lesson in (main_only, old, unspecified))
    assert "internal evidence" not in text and len(text) <= startup.MAX_CHARS
    requested = startup.context_card(None, str(linked), query=current["id"], role="subagent")
    assert current["id"] in requested and local["id"] not in requested


def test_clone_or_wider_start_does_not_inherit_checkout_lessons(git_project, tmp_path):
    saved = _lesson(git_project, "Resolve UI dependencies")
    clone = tmp_path / "independent clone"
    _git(tmp_path, "clone", "--quiet", str(git_project), str(clone))
    assert saved["id"] not in context(_start_subagent(tmp_path)[0])
    assert saved["id"] not in context(_start_subagent(clone)[0])
    assert startup.context_card(None, str(clone), query=saved["id"], role="subagent") is None


def test_disabled_main_does_not_export_lessons(linked, git_project):
    saved = _lesson(git_project, "Use dedicated runtime")
    (git_project / ".aiefficiency.toml").write_text("enabled = false\n", encoding="utf-8")
    assert saved["id"] not in context(_start_subagent(linked)[0])
    assert startup.context_card(None, str(linked), query=saved["id"], role="subagent") is None


def test_linked_context_rejects_an_inventory_from_a_different_repository(linked, git_project, tmp_path, monkeypatch):
    clone = tmp_path / "independent clone"
    _git(tmp_path, "clone", "--quiet", str(git_project), str(clone))
    foreign = _lesson(clone, "Work in the independent clone", role="subagent")
    inventory = f"worktree {clone}\0\0worktree {linked}\0\0"
    monkeypatch.setattr(startup, "_git", lambda *_args: inventory)
    assert startup.context_card(None, str(linked), query=foreign["id"], role="subagent") is None


def test_existing_claude_start_hook_fails_open_with_lesson_on_sqlite_error(project, monkeypatch):
    item = _lesson(project, "Check the declared inputs")

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("isolated state unavailable")

    monkeypatch.setattr(store, "connect", unavailable)
    output, action = _start_subagent(project)
    assert action == "subagent-card" and item["id"] in context(output)
    assert _start_subagent(project, client="codex")[0] is None


def test_continuation_keeps_git_checkpoint_and_scoped_current_receipts(linked, git_project):
    checkpoint = git_project / "STATE.md"
    checkpoint.write_text("Body belongs to the task artifact", encoding="utf-8")
    running_cmd = "python -m unittest -q"
    declare_inputs(linked, CMD, running_cmd)
    Agent(linked).run(CMD, stdout="2 passed in 1.0s")
    declare_inputs(git_project, CMD)
    Agent(git_project).run(CMD, stdout="2 passed in 1.0s")
    with closing(store.connect()) as con:
        own, other = (row["id"] for row in con.execute("SELECT id FROM runs ORDER BY id"))
        spec = checkrun.RunSpec(running_cmd.split(), str(linked))
        _, _, info = checkrun.reusable(con, spec)
        live = checkrun.start_record(con, spec, info)
        con.execute("UPDATE runs SET pid=?, pid_created=? WHERE id=?", (os.getpid(), procwin.own_created(), live))
        output = startup.context_card(con, str(linked), continuation=True, checkpoint=str(checkpoint))
        assert f"#{own}" in output and f"#{other}" not in output
        assert f"checks running now: #{live}" in output and f"{messages.aieff()} wait {live}" in output
        assert _git(linked, "rev-parse", "HEAD") in output and "detached" in output
        assert str(checkpoint) in output and "Body belongs" not in output
        assert len(output) <= startup.MAX_CHARS
        (linked / "mod.py").write_text("X = 2\n", encoding="utf-8")
        changed = startup.context_card(con, str(linked), continuation=True)
        assert f"#{own}" not in changed and f"#{live}" not in changed


def test_continuation_rejects_outside_and_missing_checkpoints(git_project, tmp_path):
    outside = tmp_path / "STATE.md"
    outside.write_text("Outside", encoding="utf-8")
    for candidate in (str(outside), "../STATE.md", "missing.md"):
        with pytest.raises(ValueError, match="checkpoint"):
            startup.context_card(None, str(git_project), continuation=True, checkpoint=candidate)


def test_resume_exposes_receipt_pointer(git_project):
    declare_inputs(git_project, CMD)
    agent = Agent(git_project)
    agent.run(CMD, stdout="3 passed in 1.0s")
    with closing(store.connect()) as con:
        receipt = con.execute("SELECT id FROM runs").fetchone()["id"]
    output, _ = agent.call({**agent._base("SessionStart"), "source": "resume"})
    assert f"#{receipt}" in context(output)


def test_continuation_cli_with_missing_state(git_project, tmp_path):
    checkpoint = git_project / "STATE.md"
    checkpoint.write_text("private task details", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(ENTRY), "context", "--project", str(git_project),
         "--continuation", "--checkpoint", "STATE.md"],
        check=False, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "AIEFF_HOME": str(tmp_path), "AIEFF_STATE_DIR": str(tmp_path / "missing-state")},
    )
    assert result.returncode == 0, result.stderr
    assert str(checkpoint) in result.stdout and "private task details" not in result.stdout
    assert not (tmp_path / "missing-state").exists()

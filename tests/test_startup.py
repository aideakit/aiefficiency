"""Project state card at session start (iteration 1.1)."""

import os
import subprocess
import time

from conftest import Agent, context, declare_inputs

from aiefficiency import lessons, startup, store

CMD = "python -m pytest -q"
OK = "3 passed in 30.0s"
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}


def _git(p, *args):
    subprocess.run(["git", *args], cwd=p, check=True, env=GIT_ENV, capture_output=True)


FULL = '[startup]\nstate_card = "full"\n'


def _start(cwd, source="startup"):
    a = Agent(cwd)
    return a.call({**a._base("SessionStart"), "source": source})


def test_card_shows_git_worklog_and_valid_check(git_project):
    (git_project / "WORKLOG.md").write_text(
        "# Log\n\n## 2026-11-20 10:00 codex\n- old entry\n- Next: old step\n\n"
        "## 2026-11-26 22:50 claude\n- Installed hooks in Claude Code\n- Next: run the A/B comparison\n",
        encoding="utf-8")
    (git_project / ".aiefficiency.toml").write_text(FULL, encoding="utf-8")
    declare_inputs(git_project, CMD)
    _git(git_project, "add", ".")
    _git(git_project, "commit", "-q", "-m", "Add work log")
    (git_project / "draft.txt").write_text("x", encoding="utf-8")
    Agent(git_project).run(CMD, stdout=OK)
    out, action = _start(git_project)
    text = context(out)
    assert action == "state"
    assert "branch" in text and '"Add work log"' in text and "uncommitted: 1 (draft.txt)" in text
    assert "2026-11-26 22:50 by claude" in text and "Installed hooks" in text and "run the A/B comparison" in text
    assert "old step" not in text  # only the last entry
    assert f"`{CMD}` passed" in text and "still valid: files and declared inputs unchanged since" in text
    (git_project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    assert "files changed since" in context(_start(git_project)[0])


def test_card_is_bounded_and_masks_secrets(git_project):
    token = "ghp_" + "a" * 36
    (git_project / ".aiefficiency.toml").write_text(FULL, encoding="utf-8")
    _git(git_project, "commit", "-q", "--allow-empty", "-m", f"rotate GITHUB_TOKEN={token}")
    (git_project / "WORKLOG.md").write_text(
        "## 2026-11-27 01:00 claude\n" + "very long line " * 400 + f"\n- Next: use password=hunter2secret {token}\n",
        encoding="utf-8")
    text = context(_start(git_project)[0])
    assert token not in text and "hunter2secret" not in text
    assert len(text) <= startup.MAX_CHARS


def test_large_worklog_reads_only_the_tail(project):
    old = "".join(f"## 2026-10-{d:02d} 09:00 codex\n- entry {d}\n" + "filler " * 300 + "\n" for d in range(1, 29))
    (project / "WORKLOG.md").write_text(old + "## 2026-11-27 00:10 claude\n- the newest entry\n", encoding="utf-8")
    assert os.path.getsize(project / "WORKLOG.md") > startup.WORKLOG_TAIL_BYTES
    (project / ".aiefficiency.toml").write_text(FULL, encoding="utf-8")
    t = time.perf_counter()
    text = context(_start(project)[0])
    assert "2026-11-27 00:10 by claude" in text and "the newest entry" in text
    assert time.perf_counter() - t < 2.0


def test_no_card_without_data_or_when_disabled(project, git_project):
    assert _start(project) == (None, "no-lessons")  # no git, no log, no checks
    (git_project / ".aiefficiency.toml").write_text("[startup]\nstate_card = false\n", encoding="utf-8")
    assert _start(git_project)[1] == "no-lessons"
    assert startup.card(store.connect(), os.path.expanduser("~")) is None
    assert startup.card(store.connect(), "") is None


def test_lessons_still_arrive_if_the_card_fails(project, monkeypatch):
    root = str(project)
    rec = lessons.add("project", "Use the cached e2e result", "suite unchanged", "measured", root, status="confirmed")

    def boom(con, cwd, client="claude"):
        raise RuntimeError("broken card")

    monkeypatch.setattr(startup, "card", boom)
    out, action = _start(project)
    assert action == "lessons" and rec["text"] in context(out)


def test_card_and_lessons_together_and_after_compaction(git_project):
    lessons.add("project", "Run unit tests first", "python repos", "measured", str(git_project), status="confirmed")
    declare_inputs(git_project, CMD)
    Agent(git_project).run(CMD, stdout=OK)
    out, action = _start(git_project, source="compact")
    text = context(out)
    assert action == "state+lessons"
    assert text.index("Project state") < text.index("Confirmed lessons")


def test_failed_and_unproven_checks(git_project):
    declare_inputs(git_project, CMD, "python -m unittest")
    Agent(git_project).run(CMD, stdout="Tests: 1 failed, 4 passed", exit_code=1)
    a = Agent(git_project, client="codex")  # Codex sends plain output without an exit code
    a.pre("python -m unittest")
    a.call({**a._base("PostToolUse"), "tool_name": "Bash", "tool_use_id": a.last_id,
            "tool_input": {"command": "python -m unittest"}, "tool_response": "something odd"})
    text = context(_start(git_project)[0])
    assert f"`{CMD}` FAILED" in text
    assert "python -m unittest" not in text  # unproven outcomes are left out of the card


def test_default_card_is_compact(git_project):
    """Default: no git or work-log lines (no measured benefit), only still-valid checks and rules gaps."""
    (git_project / "WORKLOG.md").write_text("## 2026-11-26 22:50 claude\n- Next: something\n", encoding="utf-8")
    assert _start(git_project) == (None, "no-lessons")  # nothing actionable: no card at all
    declare_inputs(git_project, CMD)
    Agent(git_project).run(CMD, stdout=OK)
    text = context(_start(git_project)[0])
    assert "still valid" in text and "git:" not in text and "WORKLOG" not in text
    (git_project / "mod.py").write_text("X = 3\n", encoding="utf-8")
    assert _start(git_project) == (None, "no-lessons")  # a stale check is not shown by default

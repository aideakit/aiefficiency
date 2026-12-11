"""Loss finder, level 1 (`aieff report --losses`): a multi-agent integration exercise lost hours to lock queues,
stopped full runs, Python calls hanging on an empty stdin, foreground polling and compactions, and only a manual
analysis found them. The report now finds them from transcripts, receipts and the database.
Fixtures are small synthetic transcripts: no real transcript is read (CLAUDE_CONFIG_DIR points into tmp_path)."""

from __future__ import annotations

import json
import re
from contextlib import closing
from datetime import UTC, datetime

import pytest
from test_period_summary import START, _iso, _receipt
from test_queue_and_stopped_runs import WAIT, _dead_pid, _log, _wrapped

from aiefficiency import cli, losses, store

PROJECT_T = START  # transcript times are relative to the period-summary fixtures' START


def _ts(offset: float) -> str:
    return datetime.fromtimestamp(PROJECT_T + offset, UTC).isoformat().replace("+00:00", "Z")


class Transcript:
    """Writes Claude Code-shaped transcript lines for one session (or one subagent of it)."""

    def __init__(self, home, project, session, agent=None):
        folder = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(project))
        self.path = (folder / session / "subagents" / f"agent-{agent}.jsonl") if agent else folder / f"{session}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.project, self.session, self.n = str(project), session, 0
        self.lines = []

    def add(self, record):
        record.setdefault("sessionId", self.session)
        record.setdefault("cwd", self.project)
        self.lines.append(json.dumps(record))
        self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        return self

    def shell(self, at, seconds, command, result="ok", *, tool="Bash", background=False, task=None, end_turn=False):
        self.n += 1
        tid = f"toolu_{self.session[:4]}_{self.n}"
        self.add({"type": "assistant", "timestamp": _ts(at), "message": {
            "content": [{"type": "tool_use", "id": tid, "name": tool,
                         "input": {"command": command, **({"run_in_background": True} if background else {})}}],
            "stop_reason": "tool_use"}})
        self.add({"type": "user", "timestamp": _ts(at + seconds),
                  "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": result}]},
                  "toolUseResult": {"stdout": "", "stderr": "", **({"backgroundTaskId": task} if task else {})}})
        return tid

    def tool(self, at, name, data):
        self.n += 1
        self.add({"type": "assistant", "timestamp": _ts(at), "message": {
            "content": [{"type": "tool_use", "id": f"toolu_x{self.n}", "name": name, "input": data}],
            "stop_reason": "tool_use"}})

    def end_turn(self, at):
        self.add({"type": "assistant", "timestamp": _ts(at), "message": {"content": [{"type": "text", "text": "x"}],
                                                                         "stop_reason": "end_turn"}})

    def prompt(self, at, origin, text="go"):
        self.add({"type": "user", "timestamp": _ts(at), "turnOrigin": origin, "message": {"content": text}})


TIMEOUT = ("Command did not complete within its 120s timeout and was moved to the background (ID: b1). "
           "Output is being written to: C:/t/b1.output")


@pytest.fixture
def homes(tmp_path, monkeypatch):
    claude, codex = tmp_path / "claude-home", tmp_path / "codex-home"
    claude.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    return claude


def _build(project, sessions=None, until=3600):
    return losses.build(None, str(project), PROJECT_T - 60, PROJECT_T + until, sessions)


def _cls(rep, name):
    return next(row for row in rep["proven"] + rep["possible"] if row["class"] == name)


def test_python_on_empty_stdin_that_hit_the_timeout_is_a_proven_loss(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    main = Transcript(homes, project, "s-main")
    main.shell(0, 120, "cd /e/x && python3 - <<'EOF' 2>/dev/null || echo nopython\nEOF\necho ok", TIMEOUT)
    # Earlier steps printed; the Python call still waited for nothing (E9 18:36:37).
    main.shell(200, 121, "rg -n x a.py | head; python - <<'EOF'\nEOF", "a.py:1:x\n" + TIMEOUT)
    # Control: a long test run that timed out silently is only a possible loss.
    main.shell(400, 120, "pytest -q tests/test_big.py", TIMEOUT)
    rep = _build(project)
    hang = _cls(rep, "stdin_python_hang")
    assert (hang["count"], hang["agent_s"], hang["basis"]) == (2, 241.0, "proven")
    silent = _cls(rep, "silent_timeout")
    assert (silent["count"], silent["basis"]) == (1, "possible")
    assert silent["examples"][0]["command"] == "pytest -q tests/test_big.py"


def test_foreground_waits_count_but_checks_with_a_trailing_sleep_do_not(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    main = Transcript(homes, project, "s-main")
    main.shell(0, 300, "cd E:/p && .venv/Scripts/python.exe scripts/wait_for.py --receipt abc --timeout 590")
    main.shell(400, 90, "for i in $(seq 1 50); do [ -s out.txt ] && break; ls run_checks*; sleep 5; done; cat out.txt")
    # A poll loop after another step still waits, even though the loop names the check's log.
    main.shell(520, 60, "python report.py; until grep -q GREEN run_checks.log; do sleep 10; done")
    main.shell(600, 40, "pytest -q tests; sleep 2")                      # a check, not a wait
    main.shell(700, 10, "sleep 10")                                      # under 30 s
    main.shell(800, 1, "sleep 600", background=True, task="bX")          # background: the agent was free
    wait = _cls(_build(project), "foreground_wait")
    assert (wait["count"], wait["agent_s"]) == (3, 450.0)


def test_overlapping_waits_of_two_agents_merge_into_wall_minutes_and_are_not_summed(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    Transcript(homes, project, "s-main").end_turn(0)
    Transcript(homes, project, "s-main", agent="a1").shell(100, 100, "sleep 100")
    Transcript(homes, project, "s-main", agent="a2").shell(150, 100, "sleep 100")
    wait = _cls(_build(project), "foreground_wait")
    assert (wait["agent_s"], wait["wall_s"]) == (200.0, 150.0)
    assert wait["by_role_s"] == {"subagent": 200.0}


def test_compactions_are_counted_with_their_summary_time(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    main = Transcript(homes, project, "s-main")
    main.end_turn(0)
    main.add({"type": "system", "subtype": "compact_boundary", "timestamp": _ts(300),
              "compactMetadata": {"trigger": "auto", "preTokens": 367060, "durationMs": 88612}})
    comp = _cls(_build(project), "compaction")
    assert (comp["count"], comp["agent_s"], comp["by_agent_count"]) == (1, 88.6, {"s-main": 1})


def test_long_serial_commands_are_grouped_by_the_script_that_does_the_work(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    main = Transcript(homes, project, "s-main")
    for i, prep in enumerate(("make_r1.py", "make_s2.py", "make_final.py")):
        main.shell(i * 200, 120, f"python {prep} && node C:/example/tools/mutation-proof.cjs --x 2>&1 | tail -5")
    for i in range(4):                                                   # different inline programs: no family
        main.shell(1000 + i * 200, 100, f'python -c "print({i})"')
    serial = _cls(_build(project), "long_serial")
    assert serial["families"] == [{"agent": "s-main", "family": "node mutation-proof.cjs", "runs": 3, "seconds": 360.0}]


def test_large_documents_read_again_and_again_are_counted_but_source_code_is_not(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "PLAN.md").write_text("x" * 30_000, encoding="utf-8")
    (project / "big.py").write_text("x" * 30_000, encoding="utf-8")
    main = Transcript(homes, project, "s-main")
    for i in range(3):
        main.tool(i * 10, "Read", {"file_path": str(project / "PLAN.md")})
        main.tool(i * 10 + 1, "Read", {"file_path": str(project / "big.py")})
    for i in range(2):
        main.shell(100 + i * 10, 1, f"sed -n 1,80p {project.as_posix()}/PLAN.md")
        main.shell(105 + i * 10, 1, f"cat {project.as_posix()}/big.py")
    sub = Transcript(homes, project, "s-main", agent="a1")
    sub.tool(5, "Read", {"file_path": str(project / "big.py")})
    rereads = _build(project)["rereads"]
    assert [(r["file"], r["reads"], r["by_role"]) for r in rereads] == [
        ("plan.md", 5, {"main": 5, "Read": 3, "shell": 2})]


def _repo(path, name):
    """A folder with a `.git` directory: enough for the re-read grouping, which looks at the file system only."""
    (path / name / ".git").mkdir(parents=True)
    return path / name


def _linked_worktree(main, folder, *, commondir=True):
    """A worktree folder as `git worktree add` leaves it: a `.git` file pointing into `<main>/.git/worktrees/<name>`."""
    folder.mkdir(parents=True)
    gitdir = main / ".git" / "worktrees" / folder.name
    gitdir.mkdir(parents=True)
    (folder / ".git").write_text(f"gitdir: {gitdir.as_posix()}\n", encoding="utf-8")
    if commondir:
        (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    return folder


def test_same_named_documents_of_two_repositories_are_two_rows_each_with_its_own_size(homes, tmp_path):
    ours, other = _repo(tmp_path, "OURS"), _repo(tmp_path, "OTHER")
    (ours / "WORKLOG.md").write_text("x" * 30_000, encoding="utf-8")
    (other / "WORKLOG.md").write_text("x" * 90_000, encoding="utf-8")
    main = Transcript(homes, ours, "s-main")
    for i in range(5):
        main.tool(i * 10, "Read", {"file_path": str(ours / "WORKLOG.md")})
        main.tool(i * 10 + 1, "Read", {"file_path": str(other / "WORKLOG.md")})
    rep = _build(ours)
    rows = {r["repo"]: r for r in rep["rereads"]}
    assert sorted(rows) == ["OTHER", "OURS"]
    assert [(r["file"], r["path"], r["reads"], r["paths"]) for r in rows.values()] == [("worklog.md", "worklog.md", 5, 1)] * 2
    assert (rows["OURS"]["bytes"], rows["OURS"]["own_repo"]) == (30_000, True)
    assert (rows["OTHER"]["bytes"], rows["OTHER"]["own_repo"]) == (90_000, False)
    text = losses.render(rep)
    assert "worklog.md (OTHER): 5 reads" in text and "worklog.md: 5 reads" in text    # only the other repository is named


def test_copies_of_one_file_in_worktrees_of_one_repository_are_one_document(homes, tmp_path):
    ours = _repo(tmp_path, "OURS")
    second = _linked_worktree(ours, tmp_path / "wt-a")
    third = _linked_worktree(ours, tmp_path / "wt-b", commondir=False)    # main folder found two levels up instead
    (ours / "docs").mkdir()
    for folder, size in ((ours, 30_000), (second, 25_000), (third, 40_000)):
        (folder / "docs").mkdir(exist_ok=True)
        (folder / "docs" / "PLAN.md").write_text("x" * size, encoding="utf-8")
    main = Transcript(homes, ours, "s-main")
    for i, folder in enumerate((ours, second, third, ours, second)):
        main.tool(i * 10, "Read", {"file_path": str(folder / "docs" / "PLAN.md")})
    (row,) = _build(ours)["rereads"]
    assert (row["repo"], row["path"], row["reads"], row["paths"], row["bytes"]) == ("OURS", "docs/plan.md", 5, 3, 40_000)
    assert row["own_repo"] is True and row["edited_in_window"] is False


def test_an_edit_in_a_worktree_marks_the_document_as_edited_in_the_main_folder_too(homes, tmp_path):
    ours = _repo(tmp_path, "OURS")
    second = _linked_worktree(ours, tmp_path / "wt-a")
    for folder in (ours, second):
        (folder / "PLAN.md").write_text("x" * 30_000, encoding="utf-8")
    main = Transcript(homes, ours, "s-main")
    for i in range(5):
        main.tool(i * 10, "Read", {"file_path": str(ours / "PLAN.md")})
    main.tool(100, "Edit", {"file_path": str(second / "PLAN.md"), "old_string": "a", "new_string": "b"})
    (row,) = _build(ours)["rereads"]
    assert row["edited_in_window"] is True


def test_a_document_outside_any_repository_is_its_own_row(homes, tmp_path):
    ours = _repo(tmp_path, "OURS")
    notes = tmp_path / "loose"
    notes.mkdir()
    (notes / "notes.md").write_text("x" * 30_000, encoding="utf-8")
    (ours / "notes.md").write_text("x" * 30_000, encoding="utf-8")
    main = Transcript(homes, ours, "s-main")
    for i in range(5):
        main.tool(i * 10, "Read", {"file_path": str(notes / "notes.md")})
        main.tool(i * 10 + 1, "Read", {"file_path": str(ours / "notes.md")})
    rep = _build(ours)
    rows = {r["repo"]: r for r in rep["rereads"]}
    assert set(rows) == {None, "OURS"}
    assert (rows[None]["own_repo"], rows[None]["reads"], rows[None]["paths"]) == (False, 5, 1)
    assert rows[None]["path"].endswith("loose/notes.md") and rows["OURS"]["path"] == "notes.md"
    assert "notes.md (outside a repository): 5 reads" in losses.render(rep)


def test_a_project_outside_any_repository_owns_the_documents_under_it(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "PLAN.md").write_text("x" * 30_000, encoding="utf-8")
    main = Transcript(homes, project, "s-main")
    for i in range(5):
        main.tool(i * 10, "Read", {"file_path": str(project / "PLAN.md")})
    rep = _build(project)
    assert [(r["repo"], r["own_repo"]) for r in rep["rereads"]] == [(None, True)]
    assert "outside a repository" not in losses.render(rep)


def test_owner_time_and_notification_waits_are_reported_apart_from_losses(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    main = Transcript(homes, project, "s-main")
    main.end_turn(0)
    main.prompt(600, "human")
    main.end_turn(700)
    main.prompt(1000, "task_notification", "<task-notification><tool-use-id>t</tool-use-id><status>completed</status>")
    rep = _build(project)
    assert (rep["owner_wait_s"], rep["notification_wait_s"]) == (600.0, 300.0)
    assert all(row["count"] == 0 for row in rep["proven"])


def test_coverage_names_unparsed_lines_and_unknown_record_types(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    main = Transcript(homes, project, "s-main")
    main.end_turn(0)
    main.add({"type": "brand-new-kind", "timestamp": _ts(5)})
    main.path.write_text(main.path.read_text(encoding="utf-8") + "{not json\n", encoding="utf-8")
    cov = _build(project)["coverage"]
    assert cov["claude"]["unparsed_lines"] == 1
    assert cov["claude"]["unrecognized_record_types"] == {"brand-new-kind": 1}
    # One bad line of three is above the 1 % bar; the database is not used either (not a Git worktree).
    assert cov["status"] == "incomplete"
    assert any("unparsed" in reason for reason in cov["reasons"])


def test_session_filter_keeps_the_sessions_it_started_and_drops_unrelated_and_outside_ones(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    lead = Transcript(homes, project, "s-lead")
    lead.shell(0, 121, "python3 -", TIMEOUT)
    started = Transcript(homes, project, "s-started")
    started.add({"type": "derived-from", "sessions": [{"type": "claude_code_session", "id": "s-lead", "via": "launch"}]})
    started.shell(10, 121, "python3 -", TIMEOUT)
    Transcript(homes, project, "s-other").shell(20, 121, "python3 -", TIMEOUT)
    # Same folder-name prefix, but the records' cwd is another folder: not this project.
    elsewhere = tmp_path / "proj-old"
    outside = Transcript(homes, elsewhere, "s-outside")
    outside.shell(30, 121, "python3 -", TIMEOUT)
    rep = _build(project, {"s-lead"})
    assert _cls(rep, "stdin_python_hang")["count"] == 2
    assert {a["agent"] for a in rep["agents"]} == {"s-lead", "s-started"}
    assert _cls(_build(project), "stdin_python_hang")["count"] == 3
    assert _build(project)["coverage"]["claude"]["sessions_outside_project"] == 1


def test_the_report_keeps_no_prompt_text_heredoc_body_or_tool_output(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    main = Transcript(homes, project, "s-main")
    main.prompt(0, "human", "PRIVATE OWNER PROMPT")
    main.shell(10, 121, "python3 - <<'EOF'\nPRIVATE HEREDOC BODY\nEOF", "PRIVATE TOOL OUTPUT\n" + TIMEOUT)
    main.shell(150, 60, "cat > notes.txt <<'EOF'\nPRIVATE HEREDOC BODY\nEOF\nsleep 60", "PRIVATE TOOL OUTPUT")
    main.shell(300, 60, "sleep 60 # token=abcdef0123456789abcdef")
    assert _cls(_build(project), "foreground_wait")["count"] == 2      # both commands are in the report, masked
    text = json.dumps(_build(project)) + losses.render(_build(project))
    assert "PRIVATE" not in text
    assert "abcdef0123456789abcdef" not in text


def test_lock_queue_and_stopped_runs_come_from_receipts_database_and_transcript_stops(homes, git_project, capsys):
    folder = git_project / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    for seq, (begin, waited) in enumerate(((100, 60.0), (130, 60.0)), 1):  # queues 40-100 and 70-130
        path = _receipt(folder, git_project, seq, begin, begin + 20, mode="tests", workers="8")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["lock"] = {"door": "main", "waited_s": waited}
        path.write_text(json.dumps(data), encoding="utf-8")
    dead = _dead_pid()
    with closing(store.connect()) as con:
        stopped = _wrapped(con, git_project, 500, None, ["--full"], outcome="running", pid=dead,
                           log=_log("q.log", WAIT))
        con.execute("UPDATE runs SET client='claude', session='s-main', tool_use_id=? WHERE id=?",
                     ("toolu_s-ma_1", stopped))
        con.commit()
    main = Transcript(homes, git_project, "s-main")
    main.shell(500, 1, f"aieff run -- python scripts/run_checks.py --full --root={git_project}",
               "Command running in background with ID: bT", background=True, task="bT")
    main.tool(800, "TaskStop", {"task_id": "bT"})
    db_bytes = store.db_path().read_bytes()

    assert cli.main(["report", "--losses", "--from", _iso(0), "--to", _iso(3600), "--project", str(git_project),
                     "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    queue = _cls(rep, "lock_queue")
    assert [m["queued_s"] for m in queue["by_mode"] if m["mode"] == "tests"] == [120.0]   # run-minutes
    assert queue["wall_s"] == 90.0                                                         # merged
    assert queue["agent_s"] == 90.0          # one (unattributed) agent's two waits overlap: merged, not 120
    stop = _cls(rep, "stopped_runs")
    assert stop["by_mode"] == {"full/queued": {"runs": 1, "seconds": 300.0}}
    assert stop["examples"][0]["end_source"] == "transcript stop"
    assert rep["coverage"]["database"] == "available"
    assert db_bytes == store.db_path().read_bytes()          # read-only

    assert cli.main(["report", "--losses", "--from", _iso(0), "--to", _iso(3600), "--project", str(git_project)]) == 0
    text = capsys.readouterr().out
    assert "stopped_runs" in text and "full/queued 1 (5.0 min)" in text
    assert "Proven losses (measured)" in text and "do not add rows" in text


def test_losses_rejects_other_report_modes(capsys):
    assert cli.main(["report", "--losses", "--summary"]) != 0
    assert "--losses takes only" in capsys.readouterr().err


def test_a_session_the_database_links_is_read_even_from_another_folder(homes, git_project, tmp_path, capsys):
    with closing(store.connect()) as con:
        run = _wrapped(con, git_project, 10, 30, ["--tests", "tests/test_a.py"], outcome="pass")
        con.execute("UPDATE runs SET client='claude', session='s-parent' WHERE id=?", (run,))
        con.commit()
    parent = tmp_path / "parent-folder"
    Transcript(homes, parent, "s-parent").shell(0, 121, "python3 -", TIMEOUT)
    assert cli.main(["report", "--losses", "--from", _iso(0), "--to", _iso(3600), "--project", str(git_project),
                     "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["coverage"]["claude"]["sessions_linked_by_database"] == 1
    assert _cls(rep, "stdin_python_hang")["count"] == 1


def test_hooks_do_not_import_the_loss_finder():
    for module in ("hook", "detectors", "messages", "events", "startup"):
        source = (losses.__file__.rsplit("losses.py", 1)[0] + f"{module}.py")
        with open(source, encoding="utf-8") as handle:
            assert "losses" not in handle.read(), module


@pytest.mark.parametrize("command, family", [
    ("python make_r1.py && TOOLS_PYTHON=x node C:/example/tools/mutation-proof.cjs --a 2>&1 | tail -5",
     "node mutation-proof.cjs"),
    ("timeout 170 python scripts/probe.py --x", "python probe.py"),
    ("cd /e/x && C:/Tools/AIEFFICIENCY/runtime/aieff.cmd run -- python scripts/run_checks.py --tests a.py | tail -3",
     "aieff run_checks.py"),
    ("pytest -q tests | tail -3", "pytest"),
])
def test_command_family(command, family):
    assert losses.command_family(command) == family


def test_a_forked_session_does_not_count_its_parents_records_twice(homes, tmp_path):
    """a multi-agent session: a fork/clear copied the lead's records and its subagents' transcripts under the same
    uuids; every executor wait was counted twice."""
    project = tmp_path / "proj"
    project.mkdir()
    lead = Transcript(homes, project, "s-lead")
    executor = Transcript(homes, project, "s-lead", agent="a1")
    executor.shell(0, 100, "sleep 100")
    lead.shell(200, 60, "sleep 60")
    for i, line in enumerate(lead.lines):
        lead.lines[i] = json.dumps({**json.loads(line), "uuid": f"u-lead-{i}"})
    for i, line in enumerate(executor.lines):
        executor.lines[i] = json.dumps({**json.loads(line), "uuid": f"u-a1-{i}"})
    lead.path.write_text("\n".join(lead.lines) + "\n", encoding="utf-8")
    executor.path.write_text("\n".join(executor.lines) + "\n", encoding="utf-8")
    # A real fork is created long after its parent; files written in a row often share the coarse creation stamp,
    # and then the name decides ("s-fork" < "s-lead"): wait until the clock has moved past the lead's stamp.
    import time
    while time.time() <= losses._created(lead.path)[0] + 0.05:
        time.sleep(0.02)
    fork = Transcript(homes, project, "s-fork")
    fork.lines = [json.dumps({"type": "derived-from", "sessionId": "s-fork", "sessions": [
        {"type": "claude_code_session", "id": "s-lead", "via": "fork"},
        {"type": "claude_code_session", "id": "s-lead", "via": "launch", "started": "s-fork"}]})] + lead.lines
    fork.path.write_text("\n".join(fork.lines) + "\n", encoding="utf-8")
    copy = fork.path.parent / "s-fork" / "subagents" / "agent-a1.jsonl"
    copy.parent.mkdir(parents=True)
    copy.write_text(executor.path.read_text(encoding="utf-8"), encoding="utf-8")
    fork.shell(400, 45, "sleep 45")                                   # the fork's own work is counted
    assert losses._created(fork.path) > losses._created(lead.path)   # precondition: the fork is born later
    import os
    later = time.time() + 5                                           # the fork is the newer transcript
    for path in (fork.path, copy):
        os.utime(path, (later, later))
    rep = _build(project, {"s-lead"})
    wait = _cls(rep, "foreground_wait")
    assert (wait["count"], wait["agent_s"]) == (3, 205.0)
    assert {e["agent"] for e in wait["examples"]} == {"s-lead/a1", "s-lead", "s-fork"}   # copies stay with the writer
    assert rep["coverage"]["claude"]["duplicate_records"] == len(lead.lines) + len(executor.lines)


def test_language_server_findings_in_context_are_counted_and_foreign_ones_named(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    own, executor = project / "own.py", project / "Temp" / "wt" / "service.py"
    lead = Transcript(homes, project, "s-lead")
    lead.tool(0, "Edit", {"file_path": str(own), "old_string": "a", "new_string": "b"})
    for at, path in ((5, own), (60, executor), (70, executor)):
        lead.add({"type": "attachment", "timestamp": _ts(at), "attachment": {
            "type": "diagnostics", "isNew": True,
            "files": [{"uri": "file:///" + path.as_posix(), "diagnostics": [{"message": "x" * 300}]}]}})
    diag = _build(project)["diagnostics"]
    assert (diag["inserts"], diag["foreign_inserts"]) == (3, 2)
    assert diag["bytes"] > 900 and diag["agents"][0]["agent"] == "s-lead"


# --- 1.6.8: Codex rollouts and the start queue of Codex runs ------------------------------------------------------

class Rollout:
    """Writes Codex-shaped rollout lines (`<CODEX_HOME>/sessions/YYYY/MM/DD/rollout-…-<id>.jsonl`)."""

    def __init__(self, home, project, session, parent=None):
        day = datetime.fromtimestamp(PROJECT_T)
        folder = home / "sessions" / f"{day.year:04}" / f"{day.month:02}" / f"{day.day:02}"
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"rollout-2026-11-30T18-00-00-{session}.jsonl"
        source = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}} if parent else "vscode"
        self.lines = [json.dumps({"timestamp": _ts(-30), "type": "session_meta",
                                  "payload": {"id": session, "cwd": str(project), "source": source}})]
        self.n = 0
        self._write()

    def _write(self):
        self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")

    def add(self, at, kind, payload):
        self.lines.append(json.dumps({"timestamp": _ts(at), "type": kind, "payload": payload}))
        self._write()

    def exec(self, at, seconds, *commands, poll=False):
        self.n += 1
        code = ("text(await tools.write_stdin({session_id:7,chars:\"\",yield_time_ms:40000}))" if poll else
                "const r = await Promise.allSettled([" + ",".join(
                    f"tools.exec_command({{cmd:{json.dumps(c)},yield_time_ms:60000}})" for c in commands) + "]);")
        self.add(at, "response_item", {"type": "custom_tool_call", "call_id": f"c{self.n}", "name": "exec", "input": code})
        self.add(at + seconds, "response_item", {"type": "custom_tool_call_output", "call_id": f"c{self.n}",
                                                 "output": [{"type": "input_text", "text": "Script completed\nOutput:\n"}]})

    def call(self, at, seconds, name, arguments):
        self.n += 1
        self.add(at, "response_item", {"type": "function_call", "call_id": f"f{self.n}", "name": name,
                                       "arguments": json.dumps(arguments)})
        self.add(at + seconds, "response_item", {"type": "function_call_output", "call_id": f"f{self.n}", "output": "ok"})


def test_codex_commands_feed_the_same_loss_classes(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    rollout = Rollout(homes.parent / "codex-home", project, "cx-main")
    rollout.exec(0, 60, "Start-Sleep -Seconds 60")                                     # a wait
    rollout.exec(100, 45, poll=True)                                                   # polls a running command
    rollout.call(200, 31, "sleep", {"duration_ms": 30000})                            # the sleep tool
    rollout.call(300, 40, "shell", {"command": ["pwsh", "-c", "Start-Sleep 40"]})      # older function-call form
    for i in range(3):                                                                 # one family, run serially
        rollout.exec(400 + i * 200, 120, "python make.py", "node C:/example/tools/mutation-proof.cjs --x")
    rollout.exec(1100, 10, "git status")                                               # short: nothing
    rep = _build(project)
    wait = _cls(rep, "foreground_wait")
    assert (wait["count"], wait["agent_s"]) == (4, 176.0)
    assert {e["command"] for e in wait["examples"]} >= {"write_stdin (poll of a running command)", "sleep"}
    assert _cls(rep, "long_serial")["families"] == [
        {"agent": "cx-main", "family": "node mutation-proof.cjs", "runs": 3, "seconds": 360.0}]
    assert rep["coverage"]["codex"]["main_sessions"] == 1
    assert [a["client"] for a in rep["agents"]] == ["codex"]


def test_codex_subagent_follows_its_parent_and_waits_are_not_losses(homes, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    codex_home = homes.parent / "codex-home"
    main = Rollout(codex_home, project, "cx-main")
    main.add(0, "event_msg", {"type": "task_complete"})
    main.add(300, "event_msg", {"type": "task_started"})                    # the owner's next turn
    main.add(400, "event_msg", {"type": "task_complete"})
    main.add(450, "inter_agent_communication_metadata", {"trigger_turn": True})
    main.add(500, "event_msg", {"type": "task_started"})                    # woken by a helper
    main.call(600, 60, "wait_agent", {"timeout_ms": 60000})
    sub = Rollout(codex_home, project, "cx-sub", parent="cx-main")
    sub.exec(10, 50, "Start-Sleep 50")
    Rollout(codex_home, project, "cx-other").exec(10, 50, "Start-Sleep 50")
    elsewhere = tmp_path / "proj-other"
    Rollout(codex_home, elsewhere, "cx-elsewhere").exec(10, 50, "Start-Sleep 50")
    rep = _build(project, {"cx-main"})
    assert {(a["agent"], a["role"]) for a in rep["agents"]} == {("cx-main", "main"), ("cx-sub", "subagent")}
    assert (rep["owner_wait_s"], rep["notification_wait_s"]) == (300.0, 160.0)
    assert _cls(rep, "foreground_wait")["by_role_s"] == {"subagent": 50.0}
    assert _build(project)["coverage"]["codex"]["main_sessions"] == 2          # cx-main, cx-other; not elsewhere


@pytest.mark.parametrize("command, launch", [
    ("pwsh -File Temp/x/run_codex_review.ps1 -Worktree Temp/w -Prompt p.md -OutDir o", True),
    ("& .\\Temp\\run_codex_review.ps1 -Worktree w", True),
    ("Get-Content p -Raw | codex exec -s read-only -C E:/w --ephemeral -o out -", True),
    ("sed -n 1,40p Temp/run_codex_review.ps1", False),
    ("grep -n x src/adapters/codex_exec.py", False),
    ("pytest tests/test_codex_review.py", False),
    ("python -m pytest tests/test_codex_review.py -q", False),
])
def test_codex_launch_is_running_not_reading(command, launch):
    assert losses.is_codex_launch(command) is launch


def _codex_start(con, session, at, folder):
    con.execute("INSERT INTO measurements (t, project, version, client, session, event, worktree) VALUES (?,?,?,?,?,?,?)",
                (PROJECT_T + at, str(folder).lower(), "1.6.8", "codex", session, "sessionstart", str(folder).lower()))


def test_a_codex_review_start_queue_is_measured_from_launch_to_the_codex_session(homes, git_project, capsys):
    review, other = git_project / "Temp" / "w1", git_project / "Temp" / "w2"
    review.mkdir(parents=True)
    with closing(store.connect()) as con:
        _codex_start(con, "cx-r1", 130, review)        # first launch: 30 s queue
        _codex_start(con, "cx-r2", 400, review)        # second launch at 110: 290 s queue (mutex held by the first)
        _codex_start(con, "cx-w2", 115, other)         # another review folder: not these launches' session
        _codex_start(con, "cx-far", 200, git_project.parent / "elsewhere")
        con.commit()
    lead = Transcript(homes, git_project, "s-lead")
    for at in (100, 110):
        lead.shell(at, 1, f"pwsh -File Temp/run_codex_review.ps1 -Worktree {review.as_posix()} -Prompt p.md -OutDir o",
                   "Command running in background with ID: b", background=True, task=f"b{at}")
    lead.shell(120, 1, "sed -n 1,40p Temp/run_codex_review.ps1")             # reading the script is no launch
    assert cli.main(["report", "--losses", "--from", _iso(0), "--to", _iso(3600), "--project", str(git_project),
                     "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    queue = _cls(rep, "agent_start_queue")
    assert (queue["count"], queue["basis"]) == (2, "proven")
    assert sorted(e["seconds"] for e in queue["examples"]) == [30.0, 290.0]
    assert (queue["agent_s"], queue["wall_s"]) == (300.0, 300.0)               # one agent: [100,130] + [110,400] merged
    codex = rep["coverage"]["codex"]
    assert (codex["launches_matched"], codex["launches_unmatched"]) == (2, 0)
    assert codex["database_sessions_without_transcript"] == 3                  # ephemeral review runs keep no rollout
    assert rep["coverage"]["status"] == "complete"

import json
import os
import subprocess
import time
from contextlib import closing
from datetime import UTC, datetime

import pytest

from aiefficiency import cli, repository_report, results, session_report, store
from aiefficiency.paths import cwd_key, project_id


def _git(root, *args):
    subprocess.run(["git", *map(str, args)], cwd=root, check=True, capture_output=True)


def _worktree(root, dest):
    _git(root, "worktree", "add", "--detach", dest)
    return dest


def _run(con, root, *, now=None, outcome="pass", elapsed=80, source="runner", repo=None, kind="git"):
    started = time.time() - 10 if now is None else now
    run_id = con.execute(
        "INSERT INTO runs (root,project,kind,t_start,t_end,outcome,duration_ms,duration_source,source,cmd_key,"
        "client,session,task_id,tool_use_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (str(root), project_id(str(root)), kind, started, started + 1, outcome, elapsed, source,
         "run", "pytest -q", "codex", "one-session", "one-task", "one-call"),
    ).lastrowid
    if repo is not None:
        con.execute("INSERT INTO run_meta(run_id,repo) VALUES (?,?)", (run_id, repo))
    return run_id


def _wait(con, root, *, action="join_done", elapsed=31, ids=(), single=None, serialized=None, worktree=True):
    con.execute(
        "INSERT INTO measurements(t,project,version,event,action,elapsed_ms,duration_source,worktree,"
        "run_id,receipt_ids,client,session) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (time.time(), project_id(str(root)), "test", "receipt_wait", action, elapsed, "monotonic",
         cwd_key(str(root)) if worktree else None, single, json.dumps(ids) if serialized is None else serialized,
         "codex", "one-session"),
    )


def _groups(report):
    return {row["worktree"]: row for row in report["native"]["worktrees"]}


def test_current_repository_unions_analytics_only_and_filters_foreign_wait_links(git_project, tmp_path):
    sibling = _worktree(git_project, tmp_path / "linked tree with spaces")
    nested_clone = sibling / "nested clone"
    _git(sibling, "clone", "--quiet", git_project, nested_clone)
    separate = tmp_path / "another clone"
    _git(tmp_path, "clone", "--quiet", git_project, separate)

    with closing(store.connect()) as con:
        common = results.repo_common_dir(str(git_project))
        main = _run(con, git_project, repo=common, elapsed=0)
        linked = _run(con, sibling, outcome="fail", elapsed=220, repo=cwd_key(str(sibling)))
        outside_window = _run(con, sibling, now=time.time() - 2 * 86400)
        nested = _run(con, nested_clone, repo=results.repo_common_dir(str(nested_clone)))
        foreign = _run(con, separate)
        _run(con, sibling, now=time.time() - 100, outcome="unknown", elapsed=None, source=None)
        _run(con, sibling, kind="walk")
        _wait(con, git_project, ids=(linked, outside_window, nested, foreign, 90_000), single=main)
        _wait(con, sibling, action="explicit_interrupted", elapsed=None, serialized="{bad")
        _wait(con, sibling, action="explicit_timeout", elapsed=25, single=foreign)
        _wait(con, nested_clone, single=nested)
        _wait(con, git_project, single=main, worktree=False)

        assert repository_report.build(con, str(git_project), 1, 10)["native"] == repository_report.build(
            con, str(sibling), 1, 10,
        )["native"]
        report = repository_report.build(con, str(sibling), 1, 1)
        groups = _groups(report)
        assert set(groups) == {cwd_key(str(git_project)), cwd_key(str(sibling))}
        assert report["native"]["coverage"] == {
            "recorded_repository": 1, "current_registered_path": 2, "unverifiable_candidate_runs": 0,
            "unverifiable_waits": 1, "state_available": True, "live_worktrees": 2,
        }
        assert [x["id"] for x in groups[cwd_key(str(sibling))]["receipts"]] == [linked]
        assert report["native"]["totals"]["receipt_time"] == [
            {"count": 1, "duration_source": "runner", "ms": 220, "outcome": "fail", "timed": 1},
            {"count": 1, "duration_source": "runner", "ms": 0, "outcome": "pass", "timed": 1},
            {"count": 1, "duration_source": "unknown", "ms": None, "outcome": "unknown", "timed": 0},
        ]
        assert groups[cwd_key(str(sibling))]["receipt_waits"][0]["receipt_ids"] == []
        assert groups[cwd_key(str(sibling))]["receipt_waits"][0]["reason"] == "unknown"
        full = repository_report.build(con, str(git_project), 1, 10)
        untimed = next(wait for wait in _groups(full)[cwd_key(str(sibling))]["receipt_waits"]
                       if wait["action"] == "explicit_interrupted")
        assert untimed["receipt_ids"] == []
        assert untimed["elapsed_ms"] is None
        joined = next(row for row in _groups(full)[cwd_key(str(git_project))]["receipt_waits"] if row["action"] == "join_done")
        assert joined["reason"] == "equivalent_running_check"
        assert set(joined["receipt_ids"]) == {main, linked, outside_window}
        assert joined["elapsed_ms"] == 31
        assert f"#{linked} fail 220 ms" in repository_report.render(full)

        session = session_report.build(con, str(git_project), "codex", "one-session", 1, 10)
        # 1.4.7 (audit F-05): the session report covers the live worktrees of the repository, not other clones.
        ids = {row["id"] for row in session["observed"]["receipts"]}
        assert {main, linked} <= ids and not ids & {nested, foreign, outside_window}
        assert set(_groups(repository_report.build(con, str(nested_clone), 1, 10))) == {cwd_key(str(nested_clone))}


def test_missing_worktree_requires_stored_common_directory_and_same_origin_wait(git_project, tmp_path):
    original = _worktree(git_project, tmp_path / "old")
    moved = tmp_path / "moved"
    with closing(store.connect()) as con:
        common = results.repo_common_dir(str(git_project))
        proved = _run(con, original, repo=common)
        legacy = _run(con, original)
        foreign_meta = _run(con, git_project, repo=cwd_key(str(tmp_path / "another" / ".git")))
        main = _run(con, git_project, repo=common)
        _wait(con, original, single=proved)
        _wait(con, original, single=main)
        _git(git_project, "worktree", "move", original, moved)
        report = repository_report.build(con, str(moved), 1, 10)
        history = _groups(report)[cwd_key(str(original))]
        assert history["status"] == "historical"
        assert [r["id"] for r in history["receipts"]] == [proved]
        assert [r["receipt_ids"] for r in history["receipt_waits"]] == [[proved]]
        assert report["native"]["coverage"]["unverifiable_waits"] == 1
        assert report["native"]["coverage"]["unverifiable_candidate_runs"] == 1
        assert foreign_meta not in [r["id"] for r in _groups(report)[cwd_key(str(git_project))]["receipts"]]

        _git(tmp_path, "clone", "--quiet", git_project, original)
        replacement = repository_report.build(con, str(moved), 1, 10)
        assert cwd_key(str(original)) not in _groups(replacement)
        assert replacement["native"]["coverage"]["unverifiable_candidate_runs"] == 2
        clone_report = repository_report.build(con, str(original), 1, 10)
        assert clone_report["native"]["coverage"]["unverifiable_candidate_runs"] == 2
        assert not {proved, legacy} & {row["id"] for group in _groups(clone_report).values() for row in group["receipts"]}


def test_scope_handles_git_overrides_and_rejects_ignored_walks(git_project, tmp_path, monkeypatch):
    inside = git_project / "inside"
    inside.mkdir()
    ignored = git_project / "ignored"
    ignored.mkdir()
    (git_project / ".git" / "info" / "exclude").write_text("ignored/\n", encoding="utf-8")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "--quiet", git_project, other)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    with closing(store.connect()) as con:
        native = _run(con, git_project)
        _run(con, other)
        report = repository_report.build(con, str(inside), 1, 10)
        assert list(_groups(report)) == [cwd_key(str(git_project))]
        assert _groups(report)[cwd_key(str(git_project))]["receipts"][0]["id"] == native
        for folder in (ignored, tmp_path, git_project / "missing"):
            with pytest.raises(ValueError, match="Git worktree"):
                repository_report.build(con, str(folder), 1, 10)


def test_inventory_parser_distinguishes_bare_main_and_prunable_records(tmp_path):
    main = os.fsencode(tmp_path / "bare")
    linked = os.fsencode(tmp_path / "work tree")
    prunable = os.fsencode(tmp_path / "prunable")
    raw = b"worktree " + main + b"\0bare\0\0worktree " + linked + b"\0detached\0\0"
    raw += b"worktree " + prunable + b"\0prunable missing worktree\0\0"
    assert results.parse_registered_worktrees(raw) == (None, (cwd_key(os.fsdecode(linked)),))
    assert results.parse_registered_worktrees(raw[:-1]) == (None, ())


def _project_receipt(folder, copy, sequence, start, tree):
    def timestamp(value):
        return datetime.fromtimestamp(value, UTC).isoformat(timespec="seconds")

    receipt = folder / f"full_{tree}_20261130T182010_{sequence:06}.json"
    receipt.write_text(json.dumps({
        "schema": 1, "tree": tree, "copy": str(copy), "mode": "full", "verdict": "green", "partial": False,
        "started": timestamp(start), "finished": timestamp(start + 5), "duration_s": 5, "workers": "off", "pytest": {},
    }), encoding="utf-8")
    return receipt


def test_optional_project_receipts_compose_read_only_through_cli(git_project, tmp_path, capsys):
    sibling = _worktree(git_project, tmp_path / "linked")
    folder = git_project / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    tree = "a" * 40
    before = time.time() - 180
    wrapped_path = _project_receipt(folder, sibling, 1, before + 10, tree)
    _project_receipt(folder, sibling, 2, before + 40, tree)
    _project_receipt(folder, sibling, 3, before + 70, tree)
    args = ["report", "--repository", "--project-receipts", "--project", str(git_project), "--json"]
    assert cli.main(args) == 0
    only_external = json.loads(capsys.readouterr().out)
    assert not only_external["native"]["coverage"]["state_available"]
    assert only_external["combined_attempts"]["observed_attempts"] == 3
    assert not store.db_path().exists()

    with closing(store.connect()) as con:
        wrapped = _run(con, git_project, now=before + 9)
        possibly_wrapped = _run(con, git_project, now=before + 8)
        reused = _run(con, git_project, now=before + 25)
        uncertain = _run(con, git_project, now=before + 39)
        _run(con, git_project, now=before + 150)
        _run(con, git_project, now=before + 155, outcome="lost", elapsed=None, source=None)
        command = subprocess.list2cmdline(["python", "scripts/run_checks.py", "--full", "--root", str(sibling)])
        for rid, end, tail in (
            (wrapped, before + 16, f"GREEN tree={tree[:7]} full: 3 passed; receipt={wrapped_path}"),
            (possibly_wrapped, before + 16, ""),
            (reused, before + 26, f"already verified: {wrapped_path}"),
            (uncertain, before + 46, ""),
        ):
            con.execute("UPDATE runs SET cmd_key=?,cwd=?,t_end=?,out_tail=? WHERE id=?",
                        (command, str(git_project), end, tail, rid))
    before_bytes = store.db_path().read_bytes()
    before_receipts = {path.name: path.read_bytes() for path in folder.iterdir()}
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    combined = report["combined_attempts"]
    assert combined["observed_attempts"] == 4
    assert combined["native_attempts"] == 2
    assert combined["project_receipt_additions"] == 2
    assert combined["wrapped_native_run_ids"] == [wrapped]
    assert combined["reused_native_run_ids"] == [reused]
    assert combined["uncertain_native_run_ids"] == [possibly_wrapped, uncertain]
    assert combined["uncertain_project_receipts"] == 1
    destinations = {group["worktree"]: group["observed_attempts"] for group in combined["worktrees"]}
    assert destinations == {cwd_key(str(git_project)): 1, cwd_key(str(sibling)): 3}
    assert sum(group["count"] for group in report["native"]["totals"]["receipt_time"]) == 6

    assert cli.main(args[:-1]) == 0
    output = capsys.readouterr().out
    assert "Observed attempts: 4" in output
    assert f"wrapped (#{wrapped})" in output
    assert "full, workers off, green: 3 runs, 15 s" in output
    assert before_bytes == store.db_path().read_bytes()
    assert before_receipts == {path.name: path.read_bytes() for path in folder.iterdir()}

    assert cli.main(["report", "--repository", "--durations"]) == 2
    assert "cannot be combined" in capsys.readouterr().err

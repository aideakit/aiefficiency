from __future__ import annotations

import json
import os
import stat
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiefficiency import project_receipts

TREE = "0123456789abcdef0123456789abcdef01234567"
START = "2026-11-30T18:20:10+02:00"
END = "2026-11-30T18:20:20+02:00"
T0 = datetime.fromisoformat(START).timestamp()
T1 = datetime.fromisoformat(END).timestamp()


@pytest.fixture
def store(tmp_path):
    main = tmp_path / "main checkout"
    linked = tmp_path / "another checkout"
    folder = main / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    linked.mkdir()
    inventory = os.path.normcase(str(main / ".git")), tuple(os.path.normcase(str(root)) for root in (main, linked))
    return main, linked, folder, inventory


def write_receipt(folder, copy, seq=1, **fields):
    data = {
        "schema": 1,
        "tree": TREE,
        "copy": str(copy),
        "mode": "full",
        "verdict": "green",
        "partial": False,
        "started": START,
        "finished": END,
        "duration_s": 10.321,
        "workers": "off",
        "pytest": {"tests": 3, "passed": 2, "failed": 0, "errors": 0, "skipped": 1},
        "warnings": ["private raw producer output"],
        "options": {"ui": False, "slow_recovery": False},
        **fields,
    }
    path = folder / f"{data['mode']}_{TREE}_20261130T182010_{seq:06}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, data


def wrapper(root, run_id, *, tail="", target=None, hint=None, t0=T0 - 0.1, t1=T1 + 1):
    argv = ["python", "scripts/run_checks.py", "--full"]
    if target:
        argv.extend(("--root", str(target)))
    return {"id": run_id, "root": str(root), "cwd": str(root), "source": "run",
            "cmd_key": subprocess.list2cmdline(argv), "outcome": "pass", "t_start": t0,
            "t_end": t1, "out_tail": tail, "receipt": str(hint) if hint else None}


def collect(store, native=(), *, cutoff=T0 - 1, until=T1 + 1):
    main, _, _, inventory = store
    return project_receipts.collect(str(main), cutoff, native, inventory=inventory, until=until)


def test_aggregates_verdict_selection_and_observed_duration_across_worktrees(store):
    main, linked, folder, _ = store
    write_receipt(folder, main, mode="full", workers="8",
                  escalated_from={"mode": "changed", "selected_files": 12, "total_files": 13},
                  options={"ui": True, "slow_recovery": False})
    write_receipt(folder, linked, 2, mode="changed", partial=True, workers="auto",
                  selection={"complete": False, "method": "direct", "tests": ["tests/test_changed.py"]},
                  started="2026-11-30T18:20:11+02:00", duration_s=8.129)
    write_receipt(folder, linked, 3, mode="tests", verdict="red", duration_s=0.25,
                  steps=[{"name": "pytest", "command": subprocess.list2cmdline(
                      ["python", "-m", "pytest", "--junitxml=some path.xml", "-n", "8", "--dist", "loadgroup",
                       "tests/a test.py::test_case[private value]", "tests/test_b.py"])}])
    write_receipt(folder, main, 4, mode="changed", verdict="incomplete",
                  pytest={"skipped": "not run"}, duration_s=3.0)

    report = collect(store)
    assert report["totals"] == {
        "runs": 4, "duration_s": 21.7, "pytest_tests": 9, "pytest_runs_with_counts": 3, "known_waits": 0, "wait_s": 0.0,
    }
    assert len(report["groups"]) == 4
    records = report["records"]
    assert records[0]["partial"] is True
    assert records[0]["selection"]["complete"] is False
    assert records[0]["selection"]["target_count"] == 1
    assert records[0]["worktree"] == os.path.normcase(str(linked))
    assert {row["verdict"] for row in records} == {"green", "red", "incomplete"}
    by_mode = {row["mode"]: row for row in records}
    assert by_mode["full"]["selection"]["requested_mode"] == "changed"
    assert by_mode["full"]["selection"]["selected_files_before_escalation"] == 12
    assert by_mode["full"]["ui"] is True
    assert by_mode["tests"]["selection"]["target_count"] == 2
    assert by_mode["tests"]["selection"]["target_set_id"]
    assert all(row["wait_s"] is None and row["wait_observed"] is None for row in records)
    for value in ("private raw producer output", "private value", "some path.xml", "tests/test_changed.py"):
        assert value not in json.dumps(report)


def test_collapses_copies_and_rejects_receipts_outside_current_worktrees(store, tmp_path):
    main, _, folder, _ = store
    first, data = write_receipt(folder, main)
    other, _ = write_receipt(folder, main, 2)
    other.write_text(json.dumps(data, sort_keys=True, indent=2), encoding="utf-8")
    clone = tmp_path / "another repository"
    clone.mkdir()
    write_receipt(folder, clone, 3)
    write_receipt(folder, main / "Temp" / "removed", 4)
    bad, _ = write_receipt(folder, main, 5)
    bad.write_text('{"unfinished":', encoding="utf-8")
    write_receipt(folder, main, 6, schema=2)
    write_receipt(folder, main, 7, duration_s=float("nan"))
    write_receipt(folder, main, 8, started="2026-11-30T18:20:09")
    write_receipt(folder, main, 9, started="2026-11-30T18:20:09+02:00")
    (folder / f"{first.name}.tmp").write_text(json.dumps(data), encoding="utf-8")
    (folder / "unrelated.json").write_text('{"not read": true}', encoding="utf-8")

    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    report = collect(store, cutoff=T0)
    assert report["counts"] == {"scanned": 9, "invalid": 4, "unverified_worktree": 2, "duplicates": 1,
                                "outside_window": 1, "unlinked": 1, "wrapped": 0, "uncertain": 0}
    assert len(report["diagnostics"]) == 2
    assert report["records"][0]["file"] == first.name
    assert report["records"][0]["source_id"] == collect(store, cutoff=T0)["records"][0]["source_id"]
    assert before == {path.name: path.read_bytes() for path in folder.iterdir()}


def test_links_wrapper_by_exact_output_and_target_without_replacing_runner_verdict(store):
    main, linked, folder, _ = store
    path, _ = write_receipt(folder, linked, verdict="red")
    weak = wrapper(main, 6, target=linked, hint=path)
    exact = wrapper(main, 7, target=linked, tail=(
        "waiting: full-run machine lock held by caller\n"
        f"RED tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}\n"))
    report = collect(store, [weak, exact])
    record = report["records"][0]
    assert record["correlation"] == "wrapped"
    assert record["native_run_ids"] == [7]
    assert record["possible_native_run_ids"] == [6]
    assert record["verdict"] == "red"
    assert record["wait_observed"] is True
    # 1.6.6: without lock.waited_s the wait is the launch-to-start time of the one wrapped call (launched 0.1 s early).
    assert record["wait_s"] == 0.1 and record["wait_source"] == "launch_to_start"
    assert report["totals"]["runs"] == 1


def test_report_links_target_root_with_a_different_launch_root(store):
    main, linked, folder, _ = store
    path, _ = write_receipt(folder, linked)
    argv = ["python", str(main / "scripts" / "run_checks.py"), "--full", "--root", str(linked)]
    row = wrapper(linked, 8, tail=f"GREEN tree={TREE[:7]} full: 2 passed, 10.3s; receipt={path}")
    row["cwd"] = str(main)
    row["cmd_key"] = "& " + subprocess.list2cmdline(argv)
    assert collect(store, [row])["records"][0]["native_run_ids"] == [8]


def test_keeps_ambiguous_possible_wrappers_out_of_verified_links(store):
    main, linked, folder, _ = store
    path, data = write_receipt(folder, linked)
    summary = json.dumps({**data, "receipt": str(path)})
    weak = wrapper(main, 1, target=linked, hint=path)
    wrong_copy = wrapper(main, 2, tail=summary)
    compound = wrapper(main, 3, target=linked, tail=summary)
    compound["cmd_key"] += "; python -m pytest"
    report = collect(store, [weak, wrong_copy, compound])
    record = report["records"][0]
    assert record["correlation"] == "uncertain"
    assert record["native_run_ids"] == []
    assert record["possible_native_run_ids"] == [1, 2, 3]
    assert report["counts"]["uncertain"] == 1

    exact = wrapper(main, 4, target=linked, tail=summary)
    duplicate = {**exact, "id": 5}
    assert collect(store, [exact])["records"][0]["native_run_ids"] == [4]
    record = collect(store, [exact, duplicate])["records"][0]
    assert record["correlation"] == "uncertain"
    assert record["native_run_ids"] == []
    assert record["possible_native_run_ids"] == [4, 5]


def test_reuse_identifies_only_the_later_caller_even_when_original_precedes_window(store):
    main, linked, folder, _ = store
    path, data = write_receipt(folder, main)
    exact = wrapper(main, 1, tail=f"GREEN tree={TREE[:7]} full: 2 passed, 10.3s; receipt={path}")
    use_text = wrapper(linked, 2, tail=f"already verified: {path}", t0=T1 + 5, t1=T1 + 6)
    use_json = wrapper(linked, 3, tail=json.dumps({**data, "reused_from": str(path)}), t0=T1 + 7, t1=T1 + 8)
    fake_room = wrapper(linked, 4, tail=f"already verified: {path}", t0=T1 + 9, t1=T1 + 10)
    fake_room["cmd_key"] = "python -m pytest; echo run_checks.py"
    fake_early = wrapper(linked, 5, tail=f"already verified: {path}")
    native = [exact, use_text, use_json, fake_room, fake_early]
    report = collect(store, native, until=T1 + 20)
    assert report["reused_native_ids"] == [2, 3]
    assert report["records"][0]["native_run_ids"] == [1]
    report = collect(store, native[1:], cutoff=T1 + 4, until=T1 + 20)
    assert report["reused_native_ids"] == [2, 3]
    assert report["records"] == []


def test_does_not_open_receipt_reparse_points(store, monkeypatch):
    main, _, folder, _ = store
    path, _ = write_receipt(folder, main)
    original_lstat, original_open = Path.lstat, Path.open

    def marked_lstat(candidate):
        info = original_lstat(candidate)
        if candidate == path:
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    def guarded_open(candidate, *args, **kwargs):
        assert candidate != path
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", marked_lstat)
    monkeypatch.setattr(Path, "open", guarded_open)
    report = collect(store)
    assert report["records"] == []
    assert report["counts"]["invalid"] == 1


@pytest.fixture
def live_store(git_project, tmp_path):
    linked = tmp_path / "another checkout"
    subprocess.run(["git", "worktree", "add", "--quiet", "--detach", str(linked)],
                   cwd=git_project, check=True, capture_output=True)
    for root in (git_project, linked):
        script = root / "scripts" / "run_checks.py"
        script.parent.mkdir()
        script.touch()
        script.with_name("__init__.py").touch()
    folder = git_project / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    return git_project, linked, folder


def finalized_receipt(folder, copy, seq=1, **fields):
    receipt, data = write_receipt(folder, copy, seq, **fields)
    os.utime(receipt, (T1 + 0.1, T1 + 0.1))
    return receipt, data


def has_receipt(cwd, command, output, start=T0 - 0.1, end=T1 + 0.5, **kwargs):
    return project_receipts.has_recorded_check(str(cwd), command, output, start, end, **kwargs)


@pytest.mark.parametrize("verdict,partial,output_flag", [("green", False, "GREEN"), ("green", True, "GREEN-PARTIAL"),
                                                        ("red", False, "RED"), ("incomplete", False, "INCOMPLETE")])
def test_fresh_recorded_attempt_accepts_the_runner_verdict(live_store, verdict, partial, output_flag):
    main, linked, folder = live_store
    mode = "changed" if partial else "full"
    path, data = finalized_receipt(folder, linked, mode=mode, verdict=verdict, partial=partial)
    python = "C:/Program Files/Python/python.exe" if os.name == "nt" else "/opt/Program Files/Python/python"
    script = (main / "scripts/run_checks.py").as_posix()
    command = f'& "{python}" "{script}" --{mode} --root "{linked}"'
    summary = f"{output_flag} tree={TREE[:7]} {mode}: 2 passed, 1 skipped, 10.3s; receipt={path}"
    assert has_receipt(main, command, summary)
    assert has_receipt(main, command + " --json", json.dumps({**data, "receipt": str(path)}))
    assert has_receipt(main, command, summary, argv=(python, script, f"--{mode}", "--root", str(linked)))
    assert not has_receipt(main, f"python scripts/run_checks.py --{mode}", summary)


def test_receipt_must_be_named_in_the_complete_matching_output(live_store, monkeypatch):
    main, _, folder = live_store
    path, data = finalized_receipt(folder, main)
    other, _ = finalized_receipt(folder, main, 2)
    original = project_receipts._read_receipt
    read_paths = []

    def read_candidate(candidate, **kwargs):
        read_paths.append(candidate)
        return original(candidate, **kwargs)

    def no_history(*args):
        pytest.fail("hook enumerated project receipt history")

    monkeypatch.setattr(project_receipts, "_read_receipt", read_candidate)
    monkeypatch.setattr(Path, "iterdir", no_history)
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    cmd = "python -m scripts.run_checks --full"
    assert has_receipt(main, cmd, "waiting: full-run machine lock held by caller\n" + summary)
    assert read_paths == [path]
    assert not has_receipt(main, cmd, "run exited successfully")
    assert not has_receipt(main, cmd, f"receipt={path}")
    assert not has_receipt(main, cmd, summary[:-1])
    assert not has_receipt(main, cmd, summary.replace(", 10.3s", ""))
    assert not has_receipt(main, cmd, summary.replace("GREEN", "RED"))
    assert not has_receipt(main, cmd, summary + "\n" + summary.replace(str(path), str(other)))
    assert not has_receipt(main, cmd, summary + f"\nalready verified: {path}")
    assert not has_receipt(main, cmd, summary + '\n{"receipt":')
    assert not has_receipt(main, cmd, f"already verified: {path}")
    assert not has_receipt(main, cmd + " --json", json.dumps({**data, "warnings": [], "receipt": str(path)}))
    assert not has_receipt(main, cmd + " --json", json.dumps({**data, "schema": True, "receipt": str(path)}))
    assert not has_receipt(main, cmd + " --json", json.dumps({**data, "reused_from": str(path)}))


@pytest.mark.parametrize("start,end", [(T0 + 1.1, T1 + 2), (T0 - 0.5, T1 - 0.5), (T1 + 2, T1 + 12),
                                        (T0, T0), (float("nan"), T1 + 0.5), (T0, float("inf"))])
def test_another_shell_interval_does_not_prove_a_record(live_store, start, end):
    main, _, folder = live_store
    path, _ = finalized_receipt(folder, main)
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    assert not has_receipt(main, "python scripts/run_checks.py --full", summary, start, end)


def test_receipt_timestamp_and_file_write_must_both_be_fresh(live_store):
    main, _, folder = live_store
    path, _ = finalized_receipt(folder, main)
    os.utime(path, (T0 - 0.2, T0 - 0.2))
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    assert not has_receipt(main, "python scripts/run_checks.py --full", summary)


def test_module_source_must_be_resolved_from_the_launch_worktree(live_store, monkeypatch):
    main, _, folder = live_store
    path, _ = finalized_receipt(folder, main)
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    command = "-m scripts.run_checks --full"
    assert has_receipt(main, f"python {command}", summary)
    assert not has_receipt(main, f"python -I {command}", summary)
    assert not has_receipt(main, f"python -P {command}", summary)
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    assert not has_receipt(main, f"python {command}", summary)


def test_explicit_tests_require_the_actual_selectors_in_the_receipt(live_store):
    main, _, folder = live_store
    selector = "tests/api test.py::test_case[value]"
    steps = [{"name": "pytest", "command": subprocess.list2cmdline(
        ["python", "-m", "pytest", f"--junitxml={folder / 'pytest.xml'}", "-n", "8", "--dist", "loadgroup", selector])}]
    path, _ = finalized_receipt(folder, main, mode="tests", verdict="red", steps=steps)
    summary = f"RED tree={TREE[:7]} tests: 2 passed, 1 skipped, 10.3s; receipt={path}"
    cmd = f'python scripts/run_checks.py --tests "{selector}"'
    assert has_receipt(main, cmd, summary)
    assert not has_receipt(main, 'python scripts/run_checks.py --tests "tests/api test.py::test_other"', summary)
    assert not has_receipt(main, 'python scripts/run_checks.py --full', summary)
    assert not has_receipt(main, cmd + ' --ui', summary)
    assert not has_receipt(main, cmd + ' --timeout NaN', summary)
    outputless, _ = finalized_receipt(folder, main, 2, mode="tests", verdict="red", pytest={"skipped": "not run"}, steps=[])
    assert not has_receipt(main, cmd, f"RED tree={TREE[:7]} tests: not run, 10.3s; receipt={outputless}")


def test_escalation_is_a_changed_request_even_with_a_full_receipt(live_store):
    main, _, folder = live_store
    path, _ = finalized_receipt(folder, main, escalated_from={"mode": "changed", "selected_files": 5, "total_files": 5})
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    assert has_receipt(main, "python scripts/run_checks.py --changed", summary)
    assert not has_receipt(main, "python scripts/run_checks.py --full", summary)


def test_explicit_worker_base_and_python_require_matching_receipt_options(live_store):
    main, _, folder = live_store
    executable = main / "python.exe"
    path, _ = finalized_receipt(folder, main, options={"workers": "off", "base": TREE}, python={"executable": str(executable)})
    cmd = "python scripts/run_checks.py --full"
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    assert has_receipt(main, f'{cmd} --workers off --base {TREE} --python "{executable}"', summary)
    assert not has_receipt(main, cmd, summary)
    assert not has_receipt(main, f"{cmd} --workers 2", summary)
    assert not has_receipt(main, f"{cmd} --workers off --base master", summary)
    assert not has_receipt(main, f"{cmd} --workers off --base {'a' * 40}", summary)
    assert not has_receipt(main, f"{cmd} --workers off --python python", summary)


def test_no_guards_selection_links_its_receipt(live_store):
    """A `--tests <node> --no-guards` run wrote its receipt, but `--no-guards` was not a known runner option, so the run
    named no project receipt. The runner adds no guard tests then and records no `guards`."""
    main, _, folder = live_store
    node = "tests/test_api.py::test_one"
    step = subprocess.list2cmdline(["python", "-m", "pytest", "--junitxml=results.xml", node])
    path, _ = finalized_receipt(folder, main, mode="tests", steps=[{"name": "pytest", "command": step}])
    summary = f"GREEN tree={TREE[:7]} tests: 1 passed, 22.6s; receipt={path}"
    cmd = f"python scripts/run_checks.py --tests {node}"
    assert has_receipt(main, cmd, summary)
    assert has_receipt(main, cmd + " --no-guards", summary)
    assert has_receipt(main, f"python scripts/run_checks.py --no-guards --tests {node}", summary)
    assert not has_receipt(main, cmd + " --no-guards --no-guards", summary)
    assert not has_receipt(main, cmd + " --no-guards=1", summary)


def test_fail_fast_full_links_its_receipt_and_only_its_own(live_store):
    """1.8.1: the project runner adds `run_checks --full --fail-fast` (a working full run that stops at the
    first failure). Unknown, the flag would make the whole call unrecognized, as `--no-guards` did before 1.7.8. A
    receipt that records `options.fail_fast` belongs to such a call only, and a plain full call never takes it."""
    main, _, folder = live_store
    plain, _ = finalized_receipt(folder, main)
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={plain}"
    assert has_receipt(main, "python scripts/run_checks.py --full --fail-fast", summary)  # the runner records no flag
    assert has_receipt(main, "python scripts/run_checks.py --full", summary)
    stopped, _ = finalized_receipt(folder, main, 2, options={"fail_fast": True})
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={stopped}"
    assert has_receipt(main, "python scripts/run_checks.py --full --fail-fast", summary)
    assert not has_receipt(main, "python scripts/run_checks.py --full", summary)


def test_no_guards_rejects_a_receipt_with_guard_tests(live_store):
    """A receipt that records added guard tests was not written by a `--no-guards` attempt."""
    main, _, folder = live_store
    guards = ["tests/unit/test_skeleton.py"]
    step = subprocess.list2cmdline(["python", "-m", "pytest", "--junitxml=results.xml", "tests/test_api.py", *guards])
    path, _ = finalized_receipt(folder, main, mode="tests", steps=[{"name": "pytest", "command": step}], guards=guards)
    summary = f"GREEN tree={TREE[:7]} tests: 35 passed, 15.1s; receipt={path}"
    cmd = "python scripts/run_checks.py --tests tests/test_api.py"
    assert has_receipt(main, cmd, summary)
    assert not has_receipt(main, cmd + " --no-guards", summary)


def test_preflight_failure_cannot_prove_a_continuing_attempt(live_store):
    main, _, folder = live_store
    skipped = "ruff or hygiene failed (--keep-going runs the tests)"
    path, _ = finalized_receipt(folder, main, verdict="red", pytest={"skipped": skipped})
    summary = f"RED tree={TREE[:7]} full: {skipped}, 10.3s; receipt={path}"
    cmd = "python scripts/run_checks.py --full"
    assert has_receipt(main, cmd, summary)
    assert not has_receipt(main, cmd + " --keep-going", summary)


def test_receipt_scope_is_checked_before_opening_a_file(live_store, tmp_path, monkeypatch):
    main, linked, folder = live_store
    foreign = tmp_path / "foreign"
    outside = foreign / "Artifacts" / "receipts"
    outside.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet"], cwd=foreign, check=True, capture_output=True)
    foreign_script = foreign / "scripts" / "run_checks.py"
    foreign_script.parent.mkdir()
    foreign_script.touch()
    path, _ = finalized_receipt(outside, main)
    canonical, _ = finalized_receipt(folder, main)
    original = project_receipts._read_receipt
    paths = []

    def read_candidate(candidate, **kwargs):
        paths.append(candidate)
        return original(candidate, **kwargs)

    monkeypatch.setattr(project_receipts, "_read_receipt", read_candidate)
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    assert not has_receipt(main, "python scripts/run_checks.py --full", summary)
    assert not has_receipt(main, f'python scripts/run_checks.py --full --receipts-dir "{outside}"', summary)
    summary = summary.replace(str(path), str(canonical))
    assert not has_receipt(foreign, "python scripts/run_checks.py --full", summary)
    assert not has_receipt(main, f'python scripts/run_checks.py --full --root "{foreign}"', summary)
    assert not has_receipt(main, f'python "{foreign_script}" --full', summary)
    assert not paths
    assert not has_receipt(linked, "python scripts/run_checks.py --full", summary)
    assert paths == [canonical]


def test_hook_rejects_reparse_receipt_and_directory(live_store, monkeypatch):
    main, _, folder = live_store
    path, _ = finalized_receipt(folder, main)
    command = "python scripts/run_checks.py --full"
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    original_lstat, original_open, original_resolve = Path.lstat, Path.open, Path.resolve

    def marked_lstat(candidate):
        info = original_lstat(candidate)
        if candidate == path:
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    def guarded_open(candidate, *args, **kwargs):
        assert candidate != path
        return original_open(candidate, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "lstat", marked_lstat)
        patched.setattr(Path, "open", guarded_open)
        assert not has_receipt(main, command, summary)

    def redirected_directory(candidate, *args, **kwargs):
        if candidate == folder:
            return main / "redirected" / "receipts"
        return original_resolve(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", redirected_directory)
    monkeypatch.setattr(Path, "open", guarded_open)
    assert not has_receipt(main, command, summary)


def test_hook_rejects_a_hardlinked_receipt(live_store, tmp_path):
    main, _, folder = live_store
    path, _ = finalized_receipt(folder, main)
    os.link(path, tmp_path / "receipt-outside-store.json")
    summary = f"GREEN tree={TREE[:7]} full: 2 passed, 1 skipped, 10.3s; receipt={path}"
    assert not has_receipt(main, "python scripts/run_checks.py --full", summary)


@pytest.mark.parametrize("verdict,flag", [("red", "RED"), ("incomplete", "INCOMPLETE")])
def test_partial_red_and_incomplete_get_a_diagnostic_note_but_no_proof(live_store, verdict, flag):
    """A3: a stopped --fail-fast run is linked in the note for diagnosis with a *-PARTIAL status; it still
    proves nothing for a merge gate or reuse (has_recorded_check / recorded_check stay None)."""
    main, linked, folder = live_store
    path, _ = finalized_receipt(folder, linked, verdict=verdict, partial=True, options={"fail_fast": True})
    script = (main / "scripts/run_checks.py").as_posix()
    command = f"python {script} --full --fail-fast --root {linked}"
    argv = ("python", script, "--full", "--fail-fast", "--root", str(linked))
    summary = f"{flag} tree={TREE[:7]} full: 1 failed, 0 passed, 4.3s; receipt={path}"
    assert not has_receipt(main, command, summary)
    assert project_receipts.recorded_check(str(main), command, summary, T0 - 0.1, T1 + 0.5) is None
    note = project_receipts.run_note(str(main), argv, command, summary, T0 - 0.1, T1 + 0.5)
    assert f"{flag}-PARTIAL full tree={TREE[:7]}" in note and str(path) in note and "not usable" in note, note
    # the same checks as for a green receipt: a different tree label or a stale write gives no note
    assert not project_receipts.run_note(str(main), argv, command, summary, T1 + 5, T1 + 9)
    assert not project_receipts.run_note(str(main), argv, command, summary.replace(TREE[:7], "0000000"), T0 - 0.1, T1 + 0.5)

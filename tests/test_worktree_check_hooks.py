import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ENTRY, Agent, context
from test_project_receipts import write_receipt

from aiefficiency import messages, paths, store
from aiefficiency.results import repo_common_dir


def _git(folder, *args, old=False):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if old:
        env.update(GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
    subprocess.run(["git", *args], cwd=folder, env=env, check=True, capture_output=True)


@pytest.fixture
def check_worktree(git_project):
    main = git_project
    target = main / "Temp" / "clean candidate"
    (main / ".gitignore").write_text("/Temp/\n/Artifacts/\n", encoding="utf-8")
    (main / "scripts").mkdir()
    (main / "scripts" / "run_checks.py").write_text("# fixture runner\n", encoding="utf-8")
    full = 'python scripts/run_checks.py --full "--root=Temp/clean candidate"'
    (main / ".aiefficiency.toml").write_text(f"[checks]\nfull={json.dumps(full)}\n", encoding="utf-8")
    _git(main, "add", ".")
    _git(main, "commit", "-qm", "check configuration", old=True)
    _git(main, "worktree", "add", "--detach", str(target))
    _git(main, "commit", "--allow-empty", "-qm", "recent main change")
    _git(main, "commit", "--allow-empty", "-qm", "another recent main change")
    (main / "mod.py").write_text("X = 2\n", encoding="utf-8")
    return main, target, full


def test_cli_stale_advice_checks_the_selected_branch(check_worktree, isolated_state):
    main, target, _ = check_worktree
    cmd = [sys.executable, "-I", "-B", str(ENTRY), "run", "--force", "--",
           "python", "scripts/run_checks.py", "--full", "--root=Temp/clean candidate"]
    env = {**os.environ, "AIEFF_HOME": str(isolated_state.parent)}

    def run():
        result = subprocess.run(cmd, cwd=main, env=env, capture_output=True, encoding="utf-8", timeout=30, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    quiet = run()
    assert "uncommitted" not in quiet and "the branch got" not in quiet
    _git(target, "commit", "--allow-empty", "-qm", "recent target change")
    _git(target, "commit", "--allow-empty", "-qm", "another recent target change")
    active = run()
    assert "the branch got 2 commits" in active
    assert "uncommitted" not in active


@pytest.mark.parametrize("structured", [False, True])
def test_wrapper_hooks_scope_advice_and_attribution_to_selected_worktree(check_worktree, structured):
    main, target, full = check_worktree
    command = (["aieff", "run", "--", "python", "scripts/run_checks.py", "--full", "--root=Temp/clean candidate"]
               if structured else "aieff run -- " + full)
    agent = Agent(main)
    pre, action = agent.pre(command)
    assert action == "aieff-run"
    assert "uncommitted" not in context(pre) and "the branch got" not in context(pre)
    agent.post(command, stdout="done")
    con = store.connect()
    try:
        rows = con.execute("SELECT event,worktree FROM measurements WHERE session=? ORDER BY t",
                           (agent.session,)).fetchall()
        assert [tuple(row) for row in rows] == [(event, paths.cwd_key(target)) for event in ("pre", "post")]
        handoff = con.execute("SELECT project,cwd_key FROM signals WHERE type='aieff_run_call'").fetchall()
        if structured:
            assert [tuple(row) for row in handoff] == [(paths.project_id(target), paths.cwd_key(main))]
    finally:
        con.close()


def test_preflight_history_matches_test_selection_workers_and_effective_root(check_worktree):
    main, target, _ = check_worktree
    folder = main / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    test = "tests/test_api.py"
    now = datetime.now(UTC)
    for seq, copy, workers, selector, seconds in (
        (1, target, "off", test, 660),
        (2, target, "8", test, 10),
        (3, main, "off", test, 10),
        (4, target, "off", "tests/test_quick.py", 2),
    ):
        args = ["python", "-m", "pytest", "--junitxml=results.xml"]
        if workers != "off":
            args += ["-n", workers, "--dist", "loadgroup"]
        write_receipt(folder, copy, seq, mode="tests", workers=workers, duration_s=seconds,
                      started=(now - timedelta(seconds=seconds + 120 - seq)).isoformat(),
                      finished=(now - timedelta(seconds=120 - seq)).isoformat(),
                      options={"workers": workers, "ui": False, "slow_recovery": False},
                      steps=[{"name": "pytest", "command": subprocess.list2cmdline([*args, selector])}])

    def preflight(root, workers, selector):
        argv = ["python", "scripts/run_checks.py", "--root", str(root), "--workers", workers, "--tests", selector]
        return context(Agent(main).pre(argv)[0])

    assert "11.0 min" in preflight(target, "off", test)
    assert "one stream" in preflight(target, "off", test)
    assert "Last comparable" not in preflight(target, "8", test)
    assert "Last comparable" not in preflight(main, "off", test)
    assert "Last comparable" not in preflight(target, "off", "tests/test_quick.py")
    assert "Last comparable" not in preflight(target, "auto", test)


def test_full_preflight_reports_only_recent_fast_failures_from_this_repository(check_worktree):
    main, target, _ = check_worktree
    repo = repo_common_dir(str(target))
    now = datetime.now(UTC).timestamp()
    con = store.connect()
    try:
        for rid, common, age, mode, seconds, status, test in (
            (1, repo, 50, "full", 2, "complete", "guard"),
            (2, repo, 86401, "full", 2, "complete", "old"),
            (3, repo + "_foreign", 50, "full", 2, "complete", "foreign"),
            (4, repo, 50, "tests", 2, "complete", "targeted"),
            (5, repo, 50, "full", 25, "complete", "slow"),
            (6, repo, 50, "full", 2, "incomplete", "unverified"),
        ):
            file = f"tests/test_{test}.py"
            receipt = f'{mode}_{"0" * 40}_20261130T182010_{rid:06}.json'
            con.execute("INSERT INTO runs(id, outcome) VALUES(?,'fail')", (rid,))
            con.execute("INSERT INTO run_meta(run_id, repo, t, receipt, ingest_status) VALUES(?,?,?,?,?)",
                        (rid, common, now - age, receipt, status))
            con.execute("INSERT INTO tests(run_id, test, outcome, seconds, file) VALUES(?,?,'fail',?,?)",
                        (rid, f'tests.test_{test}::test_{test}', seconds, file))
    finally:
        con.close()
    full = ["python", "scripts/run_checks.py", "--root", str(target), "--full"]
    advice = context(Agent(main).pre(full)[0])
    assert "tests/test_guard.py::test_guard (#1)" in advice
    assert advice.count("::") == 1
    # Since stream L (audit 8.1) the same hint comes before a selective run too.
    assert "tests/test_guard.py::test_guard (#1)" in context(Agent(main).pre([*full[:-1], "--tests", "tests/test_guard.py"])[0])


@pytest.mark.parametrize("case", ["green", "red", "missing", "other-selection", "other-worktree", "truncated", "independent"])
def test_compound_check_tip_requires_a_matching_project_receipt(check_worktree, case):
    main, target, _ = check_worktree
    selected, repository = target, main
    if case == "independent":
        target = target.parent / "independent Git"
        selected = target / "subdirectory"
        selected.mkdir(parents=True)
        _git(target, "init", "-q")
        repository = target
    folder = repository / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    agent = Agent(main, client="codex" if case == "green" else "claude")
    cmd = f'git status --short; python scripts/run_checks.py --root="{selected}" --tests tests/test_api.py'
    if case != "red":
        cmd += " --json"
    agent.pre(cmd)
    result = ""
    if case != "missing":
        stamp = datetime.now(UTC)
        arg = "tests/test_other.py" if case == "other-selection" else "tests/test_api.py"
        step = subprocess.list2cmdline(["python", "-m", "pytest", "--junitxml=results.xml", arg])
        path, data = write_receipt(
            folder, main if case == "other-worktree" else target,
            mode="tests", verdict="red" if case == "red" else "green",
            started=stamp.isoformat(), finished=stamp.isoformat(), duration_s=0,
            steps=[{"name": "pytest", "command": step}],
        )
        os.utime(path, (stamp.timestamp(), stamp.timestamp()))
        if case == "red":
            result = f"RED tree={data['tree'][:7]} tests: 2 passed, 1 skipped, 0.0s; receipt={path}"
        else:
            result = json.dumps({**data, "receipt": str(path)})
        if case == "truncated":
            result += "\n…25 tokens truncated…"
    out, action = agent.post(cmd, stdout=result, exit_code=1 if case == "red" else 0)
    recorded = case in ("green", "red", "independent")
    assert (action == "unrecorded-check") == (not recorded)
    assert ("not recorded" in context(out)) == (not recorded)
    if not recorded:
        assert "For the next planned run" in context(out)
        assert (f'{messages.aieff()} run -- python scripts/run_checks.py --root="{selected}" --tests tests/test_api.py'
                in context(out))
    con = store.connect()
    try:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM signals WHERE type='unrecorded_check'").fetchone()[0] == int(not recorded)
    finally:
        con.close()
    if case == "red":
        assert json.loads(path.read_text(encoding="utf-8"))["verdict"] == "red"

"""Scoped preflight using the real check runner, plus project policy and stale evidence controls."""

import json
import os
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

from conftest import ENTRY, declare_inputs
from test_checkrun import aieff

from aiefficiency import fingerprint, plan, store

COMMAND = "python check.py"


def _git(root, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)


def _setup(root, monkeypatch, *, busy=False, files=(), env=(), full=COMMAND):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    (root / ".gitignore").write_text("/Temp/\n", encoding="utf-8")
    (root / ".aiefficiency.toml").write_text(
        f'[gate]\nmin_seconds = 0\n[checks]\nfull = "{full}"\nfull_when = ["mod.py"]\n'
        '[[checks.rule]]\npaths = ["mod.py"]\nrun = "python mod.py"\n', encoding="utf-8",
    )
    declare_inputs(root, COMMAND, files=files, env=env)
    declare_inputs(root, "python mod.py")
    # Temp signals control the lifetime of this fixture runner and stay outside the project snapshot.
    script = (
        "import time\nfrom pathlib import Path\n"
        "Path('Temp/started').touch()\n"
        "until = time.monotonic() + 25\n"
        "while not Path('Temp/release').exists() and time.monotonic() < until:\n"
        "    time.sleep(0.03)\n"
        "if not Path('Temp/release').exists():\n"
        "    raise SystemExit(8)\n"
        if busy else ""
    )
    (root / "check.py").write_text(script + "print('Ran 1 test in 0.0s\\n\\nOK')\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "check policy")


def _plan(root, *, independent=False, base=None):
    exact, kind = fingerprint.resolve_root(str(root))
    with closing(store.connect()) as con:
        return plan.build(exact, kind, base, con, preflight=True, independent=independent)


@contextmanager
def _active(root, command=COMMAND):
    temp = root / "Temp"
    temp.mkdir()
    with subprocess.Popen(
        [sys.executable, "-I", "-B", str(ENTRY), "run", "--force", "--", *command.split()],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    ) as process:
        try:
            until = time.monotonic() + 12
            while not (temp / "started").exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.03)
            assert (temp / "started").is_file(), "the fixture command did not start"
            with closing(store.connect()) as con:
                row = con.execute("SELECT id FROM runs WHERE outcome='running'").fetchone()
            assert row is not None
            yield row["id"]
        finally:
            (temp / "release").touch()
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stdout + stderr


def test_preflight_waits_for_equivalent_full_check_and_keeps_independent_path(git_project, monkeypatch):
    _setup(git_project, monkeypatch, busy=True)
    (git_project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    with _active(git_project) as run_id:
        planned = _plan(git_project)
        preflight = planned["preflight"]
        assert preflight["state"] == "observed", preflight
        assert [(item["id"], item["command"]) for item in preflight["equivalent"]] == [(run_id, COMMAND)]
        assert not preflight["full_overlap"]
        assert any("full_when" in trigger for trigger in planned["full_triggers"])
        assert f"aieff wait {run_id}" in plan.render(planned)
        independent = _plan(git_project, independent=True)
        assert not independent["preflight"]["equivalent"]
        assert not independent["full_receipt_holds"]
        assert independent["full_triggers"] == planned["full_triggers"]
        assert "aieff run --force" in plan.render(independent)
        with monkeypatch.context() as log_only:
            log_only.setenv("AIEFF_MODE", "advise")
            assert not _plan(git_project)["preflight"]["equivalent"]
        waiting = aieff("wait", str(run_id), "--timeout", "0", cwd=git_project)
        assert waiting.returncode == 124, waiting.stdout + waiting.stderr

    result = aieff("wait", str(run_id), "--timeout", "0", "--json", cwd=git_project)
    assert result.returncode == 0, result.stdout + result.stderr
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    later = aieff("run", "--force", "--", *COMMAND.split(), cwd=git_project)
    assert later.returncode == 0, later.stdout + later.stderr
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2


def test_matching_full_check_in_sibling_worktree_is_overlap_only(git_project, tmp_path, monkeypatch):
    _setup(git_project, monkeypatch, busy=True)
    sibling = tmp_path / "sibling worktree"
    _git(git_project, "worktree", "add", "--detach", str(sibling))
    with _active(sibling):
        planned = _plan(git_project)
        observed = planned["preflight"]
        assert observed["state"] == "observed", observed
        assert not observed["equivalent"] and not observed["full_overlap"]
        assert observed["linked_full_overlap_count"] == 1
        assert str(sibling) not in str(observed)
        assert str(sibling) not in plan.render(planned)


def test_preflight_checks_targeted_command_if_full_is_unconfigured(git_project, monkeypatch):
    _setup(git_project, monkeypatch, busy=True, full="")
    (git_project / "mod.py").write_bytes((git_project / "check.py").read_bytes())
    with _active(git_project, command="python mod.py") as run_id:
        planned = _plan(git_project)
        assert planned["full_triggers"] and not planned["full"]
        assert planned["preflight"]["state"] == "observed"
        assert [(item["id"], item["command"]) for item in planned["preflight"]["equivalent"]] == [
            (run_id, "python mod.py"),
        ]


def test_unrelated_project_and_changed_inputs_never_get_wait_advice(git_project, tmp_path, monkeypatch):
    _setup(git_project, monkeypatch, busy=True)
    unrelated = tmp_path / "unrelated"
    _git(git_project, "clone", "--local", ".", str(unrelated))
    with _active(git_project) as run_id:
        other = _plan(unrelated)["preflight"]
        assert other["state"] == "none_observed", other
        assert not other["equivalent"] and not other["full_overlap"]
        assert other["linked_full_overlap_count"] == 0
        unknown_base = _plan(git_project, base="unknown-base")["preflight"]
        assert unknown_base["state"] == "unknown"
        assert not unknown_base["equivalent"] and not unknown_base["full_overlap"]
        (git_project / "mod.py").write_text("X = 3\n", encoding="utf-8")
        changed = _plan(git_project)["preflight"]
        assert changed["state"] == "partial", changed
        assert not changed["equivalent"]
        assert [item["id"] for item in changed["full_overlap"]] == [run_id]


def test_unknown_liveness_and_worktree_inventory_are_visible(git_project, monkeypatch):
    from aiefficiency import checkrun

    _setup(git_project, monkeypatch, busy=True)
    original_git = plan._git
    with _active(git_project):
        monkeypatch.setattr(checkrun, "runner_alive", lambda row: None)
        monkeypatch.setattr(plan, "_git", lambda root, *args: None if args[0] == "worktree" else original_git(root, *args))
        observed = _plan(git_project)["preflight"]
        assert observed["state"] == "unknown", observed
        assert not observed["equivalent"] and not observed["full_overlap"]
        assert any("confirmed live" in gap for gap in observed["gaps"])
        assert any("inventory" in gap for gap in observed["gaps"])


def test_plan_keeps_full_trigger_with_pass_and_uses_latest_finished_outcome(git_project, monkeypatch):
    _setup(git_project, monkeypatch)
    (git_project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    run = aieff("run", "--force", "--", *COMMAND.split(), cwd=git_project)
    assert run.returncode == 0, run.stdout + run.stderr
    before = _plan(git_project)
    assert before["full_receipt_holds"]
    assert "full_when" in plan.render(before)
    assert not _plan(git_project, independent=True)["full_receipt_holds"]
    # An older start can finish later with a stale result. It must not veto the applicable pass.
    with closing(store.connect()) as con:
        row = dict(con.execute("SELECT * FROM runs").fetchone())
        del row["id"]
        row.update(t_start=row["t_start"] - 1, t_end=row["t_end"] + 1, outcome="fail", exit_code=1)
        columns = ",".join(row)
        params = ",".join("?" for _ in row)
        insert = f"INSERT INTO runs({columns}) VALUES({params})"
        stale = dict(row, fp_post="changed-during")
        con.execute(insert, tuple(stale.values()))
        assert _plan(git_project)["full_receipt_holds"]
        # A later applicable failure on identical inputs does veto the pass.
        row["t_end"] += 1
        failed_id = con.execute(insert, tuple(row.values())).lastrowid
    after = _plan(git_project)
    assert not after["full_receipt_holds"]
    assert "full_when" in plan.render(after)
    actual = aieff("result", str(failed_id), "--json", cwd=git_project)
    assert actual.returncode == 1
    assert json.loads(actual.stdout)["validity"]["state"] == "holds"


def test_declared_ignored_input_and_environment_invalidate_pass(git_project, monkeypatch):
    name = "AIEFF_EXECUTION_ADVICE_TEST_INPUT"
    monkeypatch.setenv(name, "first")
    _setup(git_project, monkeypatch, files=("Temp/policy.txt",), env=(name,))
    policy = git_project / "Temp" / "policy.txt"
    policy.parent.mkdir()
    policy.write_text("first\n", encoding="utf-8")
    initial = aieff("run", "--force", "--", *COMMAND.split(), cwd=git_project)
    assert initial.returncode == 0, initial.stdout + initial.stderr
    assert _plan(git_project)["full_receipt_holds"]
    with monkeypatch.context() as changed_environment:
        changed_environment.setenv(name, "second")
        assert not _plan(git_project)["full_receipt_holds"]
    policy.write_text("second\n", encoding="utf-8")
    changed = _plan(git_project)
    assert changed["changes_complete"] and not changed["changed"]
    assert not changed["full_receipt_holds"]

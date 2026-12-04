"""Audit 02.12.2026, stream E of 1.4.7: output options are not inputs (F-03), nested project config (F-29)."""

import subprocess

import pytest
from conftest import Agent, declare_inputs, denied

from aiefficiency import checkrun, classify, detectors, fingerprint, store
from aiefficiency.events import Event


def _row(agent):
    con = store.connect()
    try:
        return con.execute("SELECT * FROM runs WHERE tool_use_id=?", (agent.last_id,)).fetchone()
    finally:
        con.close()


# --- F-03: values of output-only options name where a check writes, not what it reads -----------------------

@pytest.fixture
def outside(tmp_path):
    folder = tmp_path / "pytest-tmp" / "x"
    folder.mkdir(parents=True)
    return folder


@pytest.mark.parametrize("template", [
    "python -m pytest -q --basetemp {out}",
    "python -m pytest -q --basetemp={out}",
    "pytest --junitxml={out}/junit.xml",
    "pytest --junit-xml {out}/junit.xml",
    "uv run pytest -q --html={out}/report.html",
    "python -m pytest --cov-report=xml:{out}/cov.xml",
    "python -m pytest --cov-report html:{out}",
    "python -m pytest -o cache_dir={out}",
    "python -m pytest -ocache_dir={out}",
    "python -m pytest --override-ini=cache_dir={out}",
    "python -m pytest --override-ini cache_dir={out}",
    "python -m pytest --result-log={out}/log.txt",
    "python scripts/run_checks.py --full --receipts-dir {out}",
    "python scripts/run_checks.py --full --receipts-dir={out}",
])
def test_output_option_values_are_not_inputs_outside_the_project(git_project, outside, template):
    cmd = template.format(out=outside)
    root = str(git_project)
    assert fingerprint.input_gap(cmd, root, root, "git", ()) == ""
    assert fingerprint.input_gap(cmd, root, root, "git", (), argv=tuple(cmd.split())) == ""
    assert not classify.foreign_paths(cmd, root, root)


@pytest.mark.parametrize("template", [
    "python -m pytest -q --rootdir {other}",
    "python -m pytest -q -c {other}/pytest.ini",
    "python -m pytest -q {other}",
    "python -m pytest -q --basetemp {out} {other}",  # an output option does not hide a real input after it
    "node test.cjs --html {other}",  # the pytest list applies to pytest only
    "python scripts/other.py --receipts-dir {other}",  # and --receipts-dir to run_checks only
])
def test_inputs_outside_the_project_stay_unknown(git_project, outside, tmp_path, template):
    other = tmp_path / "other"
    other.mkdir()
    (other / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    cmd = template.format(out=outside, other=other)
    root = str(git_project)
    assert fingerprint.input_gap(cmd, root, root, "git", ()) == "command names an input outside the project"
    assert classify.foreign_paths(cmd, root, root)


def test_run_checks_receipt_store_is_not_a_selected_root_input(tmp_path):
    parsed = classify.parse_run_checks("python scripts/run_checks.py --full --receipts-dir E:/store --root=wt --tests "
                                       "tests/a.py --receipts-dir=E:/store2", str(tmp_path))
    assert parsed.input_argv == ("python", "scripts/run_checks.py", "--full", "--tests", "tests/a.py")
    assert parsed.args == ("--full", "--tests", "tests/a.py") and parsed.test_inputs == (4,)
    assert parsed.target == str(tmp_path / "wt")


def test_hook_records_pytest_with_outside_basetemp_and_keeps_foreign_rootdir_unknown(git_project, outside, tmp_path):
    agent = Agent(git_project)
    for cmd in (f"python -m pytest -q --basetemp {outside}", f"python -m pytest -q --junitxml={outside}/j.xml"):
        _, action = agent.pre(cmd)
        assert action == "allow", cmd
        row = _row(agent)
        assert row is not None and row["fp_pre"], cmd
        agent.post(cmd, stdout="1 passed")
        assert _row(agent)["fp_post"] == row["fp_pre"], cmd
    other = tmp_path / "other"
    other.mkdir()
    _, action = agent.pre(f"python -m pytest -q --rootdir {other}")
    assert action == "foreign-path"


@pytest.mark.parametrize("ignored", [True, False])
def test_basetemp_inside_the_project(git_project, ignored):
    """Choice for an in-project --basetemp: its value is not an input either way. A Git-ignored folder is outside
    the snapshot, so the receipt stays reusable; a tracked-area folder is part of the project state, so writing
    into it during the run honestly makes the receipt changed_during (fp_post empty)."""
    if ignored:
        (git_project / ".gitignore").write_text("/.pt-tmp/\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=git_project, check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "ignore"],
                       cwd=git_project, check=True, capture_output=True)
    basetemp = git_project / ".pt-tmp"
    basetemp.mkdir()
    (basetemp / "old.txt").write_text("previous run", encoding="utf-8")
    cmd = "python -m pytest -q --basetemp .pt-tmp"
    declare_inputs(git_project, cmd)
    agent = Agent(git_project)
    _, action = agent.pre(cmd)
    assert action == "allow"
    fp_pre = _row(agent)["fp_pre"]
    assert fp_pre
    (basetemp / "old.txt").unlink()
    (basetemp / "test_a0").mkdir()
    (basetemp / "test_a0" / "out.txt").write_text("written by the run", encoding="utf-8")
    agent.post(cmd, stdout="1 passed")
    row = _row(agent)
    if ignored:
        assert row["fp_post"] == fp_pre
        assert checkrun.validity(row)["state"] == "holds"
        assert denied(Agent(git_project).pre(cmd)[0])
    else:
        assert row["fp_post"] is None


# --- F-29: the nearest .aiefficiency.toml between the working folder and the Git root applies ------------------

def _nested_repo(tmp_path, parent_on, nested_on, name="repo"):
    repo = tmp_path / name
    sub = repo / "sub"
    sub.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='parent'\n", encoding="utf-8")
    (sub / "pyproject.toml").write_text("[project]\nname='nested'\n", encoding="utf-8")
    (sub / "lib.py").write_text("A = 1\n", encoding="utf-8")
    (repo / ".aiefficiency.toml").write_text(f"enabled = {str(parent_on).lower()}\n", encoding="utf-8")
    (sub / ".aiefficiency.toml").write_text(f"enabled = {str(nested_on).lower()}\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo, sub


def _plan(cwd, command="pytest -q"):
    ev = Event(client="claude", kind="pre", tool="shell", cwd=str(cwd))
    ev.command = command
    return detectors.plan_pre_shell(ev)


@pytest.mark.parametrize("parent_on,nested_on", [(True, False), (False, True)])
def test_nested_project_config_wins_over_the_git_root(tmp_path, parent_on, nested_on):
    repo, sub = _nested_repo(tmp_path, parent_on, nested_on)
    plan = _plan(sub)
    if nested_on:
        assert plan is not None and plan.cfg.enabled and plan.root == str(sub)
    else:
        assert plan is None
    assert fingerprint.resolve_root(str(sub)) == (str(sub), "walk")
    con = store.connect()  # aieff run resolves the same project and settings (probe p4, first half)
    try:
        info = checkrun.reusable(con, checkrun.RunSpec(["python", "-c", "print('ok')"], str(sub)))[2]
    finally:
        con.close()
    assert info["root"] == str(sub) and info["cfg"].enabled == nested_on
    # From the Git root itself the parent's own settings apply.
    parent = _plan(repo)
    assert (parent is not None) == parent_on


def test_nested_project_receipt_holds_under_its_own_config(tmp_path):
    _, sub = _nested_repo(tmp_path, False, True)
    cmd = "python -m pytest -q"
    declare_inputs(sub, cmd)
    agent = Agent(sub)
    agent.run(cmd, stdout="3 passed")
    row = _row(agent)
    assert row["root"] == str(sub) and row["fp_post"]
    assert checkrun.validity(row)["state"] == "holds"
    assert denied(Agent(sub).pre(cmd)[0])


def test_nested_folder_without_its_own_config_keeps_the_git_root(tmp_path):
    repo, _ = _nested_repo(tmp_path, True, True)
    plain = repo / "pkg"
    plain.mkdir()
    (plain / "pyproject.toml").write_text("[project]\nname='pkg'\n", encoding="utf-8")
    plan = _plan(plain)
    assert plan is not None and plan.root == str(repo) and plan.kind == "git"
    assert fingerprint.resolve_root(str(plain)) == (str(repo), "git")

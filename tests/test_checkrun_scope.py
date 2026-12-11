"""The check's selected Git worktree and its launch directory are separate inputs."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from conftest import declare_inputs
from test_checkrun import PY, aieff, no_min_seconds, rows

from aiefficiency import checkrun, classify


def _runner(root):
    script = root / "scripts" / "run_checks.py"
    script.parent.mkdir()
    script.write_text(
        "import os\nprint('launched in ' + os.getcwd())\nprint('Ran 1 test in 0.1s\\n\\nOK')\n", encoding="utf-8",
    )
    return script


def test_run_checks_from_main_checkout_uses_nested_worktree(git_project, tmp_path):
    (git_project / ".gitignore").write_text("Temp/\n", encoding="utf-8")
    target = git_project / "Temp" / "test worktree"
    target.parent.mkdir()
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(target)], cwd=git_project,
                   check=True, capture_output=True)
    script = _runner(target)
    run = aieff("run", "--cwd", str(git_project), "--", PY, str(script), "--root", str(target), cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    result = aieff("result", "1", "--json", cwd=tmp_path)
    receipt = json.loads(result.stdout)
    assert Path(receipt["root"]) == target, receipt
    assert Path(receipt["cwd"]) == git_project
    assert f"launched in {git_project}" in receipt["tail"]
    assert receipt["project_state_at_start"].startswith("git "), receipt
    assert receipt["validity"]["state"] == "holds", receipt["validity"]  # the built-in run_checks declaration


@pytest.mark.parametrize("module", [False, True])
def test_independent_selected_worktree_uses_its_policy_and_checks_runner_code(git_project, tmp_path, module):
    script = _runner(git_project)
    if module:
        (script.parent / "__init__.py").write_text("", encoding="utf-8")
    (git_project / ".aiefficiency.toml").write_text("enabled = false\n", encoding="utf-8")
    target = tmp_path / "independent copy"
    target.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=target, check=True, capture_output=True)
    no_min_seconds(target)
    runner = ["-m", "scripts.run_checks"] if module else [script.relative_to(git_project).as_posix()]
    run = aieff("run", "--cwd", str(git_project), "--", PY, *runner, "--roo=../independent copy", cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    result = aieff("result", "1", "--json", cwd=tmp_path)
    receipt = json.loads(result.stdout)
    assert Path(receipt["root"]) == target
    assert Path(receipt["cwd"]) == git_project
    assert result.returncode == 0 and receipt["validity"]["state"] == "unknown"  # unknown validity is no stale code
    assert "command names an input outside the project" in receipt["project_state_at_start"]


def test_scoped_receipt_reuses_full_argv_and_stales_on_selected_tree_change(git_project, tmp_path):
    script = _runner(git_project)
    no_min_seconds(git_project)
    input_file = "options % input.txt"
    (git_project / input_file).write_text("fixture\n", encoding="utf-8")
    cmd = [PY, script.relative_to(git_project).as_posix(), "--ro=.", f"--config={input_file}"]
    declare_inputs(git_project, cmd)
    run = aieff("run", "--cwd", str(git_project), "--", *cmd, cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    result = aieff("result", "1", "--json", cwd=tmp_path)
    assert result.returncode == 0 and json.loads(result.stdout)["validity"]["state"] == "holds"
    reread = aieff("wait", "1", "--json", cwd=tmp_path)
    assert reread.returncode == 0 and "holds" in reread.stdout
    assert "not run again: check #1" in aieff("run", "--", *cmd, cwd=git_project).stdout

    (git_project / input_file).write_text("modified\n", encoding="utf-8")
    stale = aieff("result", "1", "--json", cwd=tmp_path)
    assert stale.returncode == 4 and json.loads(stale.stdout)["validity"]["state"] == "changed_since"


def test_duplicate_selectors_cannot_be_reused_even_with_a_declaration(git_project):
    _runner(git_project)
    no_min_seconds(git_project)
    cmd = [PY, "scripts/run_checks.py", "--root", ".", "--ro=."]
    declare_inputs(git_project, cmd)
    assert aieff("run", "--", *cmd, cwd=git_project).returncode == 0
    result = aieff("result", "1", "--json", cwd=git_project)
    assert result.returncode == 0 and json.loads(result.stdout)["validity"]["state"] == "unknown"
    assert "effective Git worktree is uncertain" in json.loads(result.stdout)["project_state_at_start"]
    assert aieff("run", "--", *cmd, cwd=git_project).returncode == 0
    assert len(rows()) == 2


@pytest.mark.parametrize("selector", ['--root "candidate space"', '--roo="candidate space"', '"--ro=candidate space"'])
def test_literal_scope_parser_handles_quoted_selector_continuation_and_call_operator(tmp_path, selector):
    parsed = classify.parse_run_checks(
        f'& "Tools With Spaces/python.exe" -B scripts/run_checks.py \x60\n {selector} --full -- --root literal',
        str(tmp_path),
    )
    assert parsed and parsed.target == str(tmp_path / "candidate space")
    assert parsed.script == str(tmp_path / "scripts" / "run_checks.py")
    assert parsed.input_argv == ("Tools With Spaces/python.exe", "-B", "scripts/run_checks.py",
                                 "--full", "--", "--root", "literal")
    assert parsed.args == ("--full", "--", "--root", "literal")


@pytest.mark.parametrize("arguments", [
    '--root "$env:TARGET"',
    '--root target && echo "two commands"',
    '--root target | echo "piped"',
    "--root target*",
    "--root . --root target",
    "--root --full",
    "--roo=",
    "--r target",
])
def test_scope_parser_rejects_unproven_selection(tmp_path, arguments):
    command = f"python -m scripts.run_checks {arguments}"
    assert classify.parse_run_checks(command, str(tmp_path)) is None


def test_root_selection_resolves_existing_descendant_and_requires_supported_runner(git_project):
    child = git_project / "child"
    child.mkdir()
    assert checkrun.run_scope(str(git_project), "python other.py --root child") == (str(git_project), "git")
    assert checkrun.run_scope(str(git_project), "python -m scripts.run_checks --root child") == (str(git_project), "git")
    assert checkrun.run_scope(str(git_project), "python -m scripts.run_checks --root missing") == (str(git_project), "unknown")
    assert checkrun.run_scope(str(git_project), "python -m scripts.run_checks -- --root child") == (str(git_project), "git")


def test_shell_run_checks_after_literal_cd_selects_target_at_start_and_completion(git_project, tmp_path):
    launch = tmp_path / "launch folder"
    launch.mkdir()
    script = _runner(git_project)
    cd = "cd /d" if os.name == "nt" else "cd"
    command = f'{cd} "{launch}" && "{PY}" "{script}" --root "{git_project}"'
    run = aieff("run", "--shell", "--", command, cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    result = aieff("result", "1", "--json", cwd=tmp_path)
    receipt = json.loads(result.stdout)
    assert Path(receipt["root"]) == git_project, receipt
    assert Path(receipt["cwd"]) == launch
    assert f"launched in {launch}" in receipt["tail"]
    assert receipt["project_state_at_start"].startswith("git ")
    assert rows()[0]["fp_pre"] == rows()[0]["fp_post"] and rows()[0]["fp_pre"]


def test_target_relative_test_selector_checks_ignored_target_even_when_absent_from_launch(git_project, tmp_path):
    script = _runner(git_project)
    (git_project / ".gitignore").write_text("selected/\n", encoding="utf-8")
    (git_project / "selected").mkdir()
    (git_project / "selected" / "test_with_space.py").write_text("def test_example(): pass\n", encoding="utf-8")
    command = [PY, str(script), "--tests", "selected/test_with_space.py::test_example", "--root", str(git_project)]
    run = aieff("run", "--", *command, cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    result = aieff("result", "1", "--json", cwd=tmp_path)
    receipt = json.loads(result.stdout)
    assert Path(receipt["root"]) == git_project
    assert receipt["project_state_at_start"] == "unknown (command names a Git-ignored input)"


@pytest.mark.parametrize("in_target", [True, False])
def test_target_relative_test_selector_prefers_target_to_launch_fallback(git_project, tmp_path, in_target):
    script = _runner(git_project)
    (tmp_path / "test picked.py").write_text("", encoding="utf-8")
    if in_target:
        (git_project / "test picked.py").write_text("", encoding="utf-8")
    command = [PY, str(script), "--te=test picked.py::example", "--root", str(git_project)]
    assert aieff("run", "--", *command, cwd=tmp_path).returncode == 0
    result = aieff("result", "1", "--json", cwd=tmp_path)
    receipt = json.loads(result.stdout)
    assert Path(receipt["root"]) == git_project
    if in_target:
        assert receipt["project_state_at_start"].startswith("git ")
    else:
        assert receipt["project_state_at_start"] == "unknown (command names an input outside the project)"


@pytest.mark.parametrize("unsafe_module_lookup", ["namespace", "safe-path"])
def test_selected_module_requires_proven_package_lookup(git_project, monkeypatch, unsafe_module_lookup):
    script = _runner(git_project)
    if unsafe_module_lookup == "safe-path":
        (script.parent / "__init__.py").write_text("", encoding="utf-8")
        monkeypatch.setenv("PYTHONSAFEPATH", "1")
    run = aieff("run", "--", PY, "-m", "scripts.run_checks", "--root", ".", cwd=git_project)
    assert run.returncode == (0 if unsafe_module_lookup == "namespace" else 1)
    result = aieff("result", "1", "--json", cwd=git_project)
    receipt = json.loads(result.stdout)
    assert Path(receipt["root"]) == git_project
    assert receipt["project_state_at_start"] == "unknown (run_checks module source is uncertain)"


def _main_checkout_runner_and_worktree(git_project):
    (git_project / ".gitignore").write_text("Temp/\n", encoding="utf-8")
    script = _runner(git_project)
    (script.parent / "helper.py").write_text("HELPER = 1\n", encoding="utf-8")
    target = git_project / "Temp" / "wt"
    target.parent.mkdir()
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(target)], cwd=git_project,
                   check=True, capture_output=True)
    no_min_seconds(target)
    return script, target


@pytest.mark.parametrize("module", [False, True])
def test_main_checkout_runner_for_linked_worktree_is_a_known_input(git_project, tmp_path, module):
    """The project runner launches its main copy's scripts/run_checks.py with --root <linked worktree>."""
    script, target = _main_checkout_runner_and_worktree(git_project)
    if module:
        (script.parent / "__init__.py").write_text("", encoding="utf-8")
    runner = ["-m", "scripts.run_checks"] if module else ["scripts/run_checks.py"]
    cmd = [PY, *runner, "--help", "--root", str(target)]
    declare_inputs(target, cmd)
    run = aieff("run", "--", *cmd, cwd=git_project)
    assert run.returncode == 0, run.stdout + run.stderr
    receipt = json.loads(aieff("result", "1", "--json", cwd=tmp_path).stdout)
    assert Path(receipt["root"]) == target and Path(receipt["cwd"]) == git_project
    assert receipt["project_state_at_start"].startswith("git "), receipt["project_state_at_start"]
    assert receipt["validity"]["state"] == "holds", receipt["validity"]

    (git_project / "mod.py").write_text("X = 2\n", encoding="utf-8")
    (git_project / "notes.txt").write_text("outside the runner folder\n", encoding="utf-8")
    unchanged = json.loads(aieff("result", "1", "--json", cwd=tmp_path).stdout)
    assert unchanged["validity"]["state"] == "holds", unchanged

    with script.open("a", encoding="utf-8") as runner_file:
        runner_file.write("# edited in the main copy\n")
    stale = aieff("result", "1", "--json", cwd=tmp_path)
    assert stale.returncode == 4 and json.loads(stale.stdout)["validity"]["state"] == "changed_since", stale.stdout

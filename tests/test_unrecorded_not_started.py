"""The unrecorded-check tip for a check whose program never started (session 7a6db0f1, 02.12.2026).

`<missing>/ruff.exe check ...; git add ...; git commit ...` went on after "No such file or directory", and the tip offered
`aieff run -- <missing>/ruff.exe check ...`: the same broken command, with no sign that the check never ran."""

import shutil
import subprocess

import pytest
from conftest import Agent, context

from aiefficiency import classify, store

MISSING = "E:/nowhere/.venv/Scripts/ruff.exe"
CHECK = f"{MISSING} check tests/test_x.py"
COMMAND = f"{CHECK}; git add tests/test_x.py; git commit -m wip"


def _details():
    con = store.connect()
    try:
        return [r[0] for r in con.execute("SELECT detail FROM signals WHERE type='unrecorded_check'")]
    finally:
        con.close()


@pytest.mark.parametrize("output", [
    f"bash: line 1: {MISSING}: No such file or directory",
    f"/usr/bin/bash: line 1: {MISSING}: No such file or directory\n[master 1a2b3c4] wip",
    f"C:/Program Files/Git/usr/bin/bash.exe: line 3: {MISSING}: Permission denied",
    f"sh: 1: {MISSING}: not found",
    f"zsh: no such file or directory: {MISSING}",
    f"& : The term '{MISSING}' is not recognized as the name of a cmdlet, function, script file, or operable",
    f"\x1b[31;1m{MISSING}: \x1b[31;1mThe term '{MISSING}' is not recognized as a name of a cmdlet, function",
    f"'{MISSING}' is not recognized as an internal or external command,",
])
def test_shell_launch_failure_of_the_check_program_is_found(output):
    assert classify.launch_failure(CHECK, output) == MISSING
    assert classify.launch_failure(f'& "{MISSING}" check tests/test_x.py', output) == MISSING


@pytest.mark.parametrize("output", [
    "",
    "Found 1 error.\ntests/test_x.py:1:1: F401 unused import",
    "E902 No such file or directory (os error 2)\n--> tests/test_x.py:1:1",
    f"{MISSING}: No such file or directory",  # no shell prefix: the program's own words
    "bash: line 1: git: command not found",  # another step's program
    "The system cannot find the path specified.",  # cmd names no program
])
def test_other_failures_are_not_a_launch_failure(output):
    assert classify.launch_failure(CHECK, output) is None


def test_real_shell_messages_are_recognized(tmp_path):
    shells = []
    if shutil.which("bash"):
        shells.append(([shutil.which("bash"), "-c", f"{CHECK}; true"], CHECK))
    if shutil.which("powershell"):
        shells.append((["powershell", "-NoProfile", "-Command", f'& "{MISSING}" check tests/test_x.py'],
                       f'& "{MISSING}" check tests/test_x.py'))
    if not shells:
        pytest.skip("no bash or PowerShell here")
    for argv, part in shells:
        r = subprocess.run(argv, capture_output=True, text=True, cwd=tmp_path, timeout=60, check=False)
        assert classify.launch_failure(part, r.stdout + r.stderr) == MISSING, (argv[0], r.stdout, r.stderr)


def test_tip_says_the_check_did_not_run_instead_of_offering_the_broken_command(project):
    _, (out, action) = Agent(project).run(
        COMMAND, stdout=f"/usr/bin/bash: line 1: {MISSING}: No such file or directory\n[master 1a2b3c4] wip")
    text = context(out)
    assert action == "unrecorded-check"
    assert "did not run" in text and f"`{MISSING}`" in text, text
    assert f"run -- {MISSING}" not in text, text
    assert _details() == ["not_started"]


def test_a_check_that_ran_and_failed_keeps_the_ordinary_tip(project):
    _, (out, action) = Agent(project).run(COMMAND, stdout="Found 1 error.\n[master 1a2b3c4] wip")
    text = context(out)
    assert action == "unrecorded-check"
    assert "did not run" not in text and f"run -- {CHECK}" in text, text
    assert _details() == [""]

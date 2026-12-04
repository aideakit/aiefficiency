"""Independent review of 1.5.x (02.12.2026): items V-6 (P0.8), V-7 (P3.2,
P3.3, P3.4) and V-8 (P1.1, P2.1), ported from its reproducers onto the project fixtures. Each test failed on 1.5.1 for
the reason its docstring names, except the marked controls."""

import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from conftest import Agent, context, denied
from test_checkrun import PY, aieff

from aiefficiency import checkrun, config, detectors, startup, store

WIN = sys.platform == "win32"
CMD = "python -B -m pytest -q -p no:cacheprovider"
PYTEST_PASS = "....\n============================== 3 passed in 20.01s ==============================\n"
CODEX_PS = WIN  # Codex runs its shell text with pwsh.exe on Windows (commit 6b7b790), with bash elsewhere


def _git(root, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *args], cwd=root, check=True, env=env, capture_output=True)


def _git_project(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "mod.py").write_text("X = 1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _passed(project, command=CMD, tool="Bash", client="claude"):
    agent = Agent(project, client=client)
    agent.pre(command, tool=tool)
    agent.post(command, stdout=PYTEST_PASS, duration_ms=20000, tool=tool)


def _validity(run_id=1):
    con = store.connect()
    try:
        row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return checkrun.validity(row, {}, built_in=True)
    finally:
        con.close()


# --- V-6 / P0.8: a summary window counts as the same check only in the shell where it works ----------------------

@pytest.mark.parametrize(("client", "tool", "window"), [
    ("claude", "Bash", " | Select-Object -Last 5"),        # the reproducer: Git Bash exits 127, the hook held the PASS
    ("claude", "Bash", " 2>&1 | select -Last 5"),
    ("claude", "PowerShell", " | tail -n 5"),              # PowerShell has no tail
    ("claude", "PowerShell", " 2>&1 | tail -5"),
    ("codex", "exec_command", " | tail -5" if CODEX_PS else " | Select-Object -Last 5"),
])
def test_window_identity_rejects_a_consumer_of_another_shell(git_project, client, tool, window):
    _passed(git_project)
    out, action = Agent(git_project, client=client).pre(CMD + window, tool=tool)
    assert not denied(out), (client, tool, window, action, out)


@pytest.mark.parametrize(("client", "tool", "window"), [
    ("claude", "Bash", " | tail -n 5"),
    ("claude", "Bash", " 2>&1 | tail -5"),
    ("claude", "Bash", " | tail"),
    ("claude", "PowerShell", " | Select-Object -Last 5"),
    ("claude", "PowerShell", " 2>&1 | select -Last 5"),
    ("claude", "PowerShell", " 2>&1"),
    ("codex", "exec_command", " | Select-Object -Last 5" if CODEX_PS else " | tail -5"),
])
def test_control_a_window_in_its_own_shell_is_held(git_project, client, tool, window):
    _passed(git_project, client=client)  # one client: Codex and Claude receipts differ by LANG/LC_ALL since 1.5.5
    out, action = Agent(git_project, client=client).pre(CMD + window, tool=tool)
    assert denied(out) and action == "hold", (client, tool, window, action, out)


def test_control_git_bash_has_no_select_object(tmp_path):
    """Control for the premise of P0.8: the PowerShell tail fails in Git Bash."""
    bash = Path("C:/Program Files/Git/bin/bash.exe") if WIN else shutil.which("bash")
    if not bash or not Path(bash).is_file():
        pytest.skip("Git Bash is absent")
    res = subprocess.run([str(bash), "--noprofile", "--norc", "-c", "echo 1 | Select-Object -Last 5"], cwd=tmp_path,
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
    assert res.returncode == 127 and "Select-Object" in res.stderr, res.stdout + res.stderr


def test_a_windowed_receipt_is_reconstructed_by_its_recorded_identity(git_project):
    """The receipt keeps the command text, not the Claude tool that ran it. 1.5.2 gave such a receipt no built-in inputs;
    1.5.3 (review 1.5.2, Codex P3.2) tries each shell family and keeps the one whose identity the hook recorded, so
    `aieff result` agrees with the hold (the other family: test_review_153_a, a window the shell refused)."""
    text = CMD + " 2>&1 | tail -n 3"
    _passed(git_project, text)
    assert denied(Agent(git_project).pre(CMD)[0])  # control: the hook knew the shell and holds the bare check
    state = _validity()
    assert state["state"] == "holds", state


@pytest.mark.skipif(not CODEX_PS, reason="Codex runs PowerShell only on Windows")
def test_control_a_windowed_codex_receipt_is_reconstructed(git_project):
    """Control: a Codex row names its shell family (PowerShell on Windows)."""
    _passed(git_project, CMD + " | Select-Object -Last 5", tool="exec_command", client="codex")
    from aiefficiency.detectors import codex_shell_env

    with codex_shell_env():  # `aieff result` in the Codex shell (1.5.5)
        state = _validity()
    assert state["state"] == "holds", state


# --- V-7 / P3.2: a direct argv with a spaced word is reconstructed from its stored text --------------------------

def test_result_reconstructs_direct_argv_with_spaces(git_project):
    """1.5.1 held the repeat, but `aieff result` said "validity unknown: no unique input declaration" and the resume card
    skipped the receipt: simple_argv refuses the quoted word of the stored text."""
    (git_project / "test_example.py").write_text("def test_example():\n    assert True\n", encoding="utf-8")
    (git_project / ".aiefficiency.toml").write_text("[gate]\nmin_seconds = 0\n", encoding="utf-8")
    _git(git_project, "add", ".")
    _git(git_project, "commit", "-q", "-m", "fixture")
    args = [PY, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-k", "example or smoke"]
    first = aieff("run", "--", *args, cwd=git_project)
    assert first.returncode == 0 and "PASSED" in first.stdout, first.stdout + first.stderr
    repeat = aieff("run", "--", *args, cwd=git_project)
    assert "not run again" in repeat.stdout, repeat.stdout + repeat.stderr  # control
    result = aieff("result", "1", cwd=git_project)
    assert "HOLDS for the current files" in result.stdout, result.stdout + result.stderr
    con = store.connect()
    try:
        resumed = startup.card(con, str(git_project), source="resume") or ""
    finally:
        con.close()
    assert "receipt #1" in resumed and "still valid" in resumed, resumed


@pytest.mark.parametrize("argv", [
    ["python", "-m", "pytest", "-k", "example or smoke"],
    ["C:\\Program Files\\Python\\python.exe", "-m", "pytest", "-k", 'a "b" c', ""],
    ["pytest", "tests\\", "-k", "x\\\" y"],
])
def test_display_command_parses_back_exactly(argv):
    text = checkrun.display_command(argv)
    assert checkrun.parse_display_command(text) == tuple(argv)


@pytest.mark.parametrize("text", ["pytest  -q", 'pytest "-q"', "pytest\t-q", ""])
def test_a_text_display_command_does_not_render_is_not_parsed(text):
    assert checkrun.parse_display_command(text) is None


# --- V-7 / P3.3: resume from a parent folder keeps a nested project's built-in receipt ----------------------------

def test_resume_checks_builtin_receipt_in_nested_project(tmp_path):
    """1.5.1: _below_lines called _project_lines without receipt_ids, so the parent's resume card dropped the receipt."""
    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / "pyproject.toml").write_text("[project]\nname='outer'\n", encoding="utf-8")
    child = _git_project(outer / "child")
    _passed(child)
    con = store.connect()
    try:
        local = startup.card(con, str(child), source="resume") or ""
        parent = startup.card(con, str(outer), source="resume") or ""
        plain = startup.card(con, str(outer)) or ""
    finally:
        con.close()
    assert "receipt #1" in local and "still valid" in local, local  # control
    assert "child: recorded checks: receipt #1" in parent and "still valid" in parent, parent
    assert "still valid" not in plain, plain  # control: a new session does not pay for the snapshot


# --- V-7 / P3.4: the documented opt-out sits in the table the loader reads ---------------------------------------

def test_documented_checks_opt_out_uses_same_table_as_loader(tmp_path):
    """The config.py example put default_inputs after [[checks.rule]]: written as false there it parsed as
    checks.rule[0].default_inputs and left built-in inputs on."""
    doc = textwrap.dedent(config.__doc__.split("\n", 1)[1])
    sample = doc[doc.index("[checks]"):]
    assert sample.count("default_inputs = true") == 1, sample
    (tmp_path / ".aiefficiency.toml").write_text(sample.replace("default_inputs = true", "default_inputs = false"),
                                                 encoding="utf-8")
    cfg = config.load(str(tmp_path))
    assert not cfg.error, cfg.error
    assert cfg.default_inputs is False


# --- V-8 / P1.1: the WORKLOG clock advice does not wait for a busy database --------------------------------------

def test_clock_advice_does_not_wait_for_busy_state(project):
    """1.5.1 waited for the write lock (busy timeout 2 s) to record the optional worklog_clock signal."""
    holder = store.connect()
    holder.execute("BEGIN IMMEDIATE")
    try:
        start = time.perf_counter()
        out, action = Agent(project).pre("Add-Content -LiteralPath WORKLOG.md -Value '## 2000-01-01 01:00 codex'",
                                         tool="PowerShell")
        elapsed = time.perf_counter() - start
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert action == "worklog-clock" and "The WORKLOG.md entry header says" in context(out), (action, out)
    assert elapsed < 1.0, f"{elapsed:.2f} s with the state database busy"


# --- V-8 / P2.1: only an append to WORKLOG.md gets the clock advice ----------------------------------------------

@pytest.mark.parametrize("text", [
    "Write-Output 'Add-Content WORKLOG.md \"## 2000-01-01 01:00 codex\"'",
    "Add-Content -LiteralPath 'notes.md' -Value \"## 2000-01-01 01:00 copied from WORKLOG.md\"",
])
def test_clock_advice_requires_an_append_to_worklog(project, text):
    out, _ = Agent(project).pre(text, tool="PowerShell")
    assert "The WORKLOG.md entry header says" not in context(out), out


@pytest.mark.parametrize("command", [
    "echo 'printf \"## 2000-01-01 01:00 x\" >> WORKLOG.md'",
    "echo \"## 2000-01-01 01:00 x\" >> notes.md  # see WORKLOG.md",
    "printf '## 2000-01-01 01:00 x' | tee -a notes.md WORKLOG.md.bak",
    "printf '## 2000-01-01 01:00 x' | tee WORKLOG.md",
    "'## 2000-01-01 01:00 x' | Out-File -FilePath WORKLOG.md",
    "'## 2000-01-01 01:00 x' | Out-File -Append -FilePath notes.md -Encoding WORKLOG.md",
    "[IO.File]::AppendAllText('notes.md', \"## 2000-01-01 01:00 WORKLOG.md\")",
    "$e = @'\nAdd-Content WORKLOG.md '## 2000-01-01 01:00 x'\n'@\nWrite-Output $e",
    "cat <<'EOF'\n## 2000-01-01 01:00 x >> WORKLOG.md\nEOF",
])
def test_a_mention_of_worklog_without_an_append_to_it_is_silent(command):
    assert detectors.worklog_clock_note(command) is None


@pytest.mark.parametrize("command", [
    "Add-Content WORKLOG.md '## 2000-01-01 01:00 x'",
    "Add-Content -Value '## 2000-01-01 01:00 x' -Path notes.md,WORKLOG.md",
    "Add-Content -Encoding utf8 -Value '## 2000-01-01 01:00 x' \"$root/WORKLOG.md\"",
    "'## 2000-01-01 01:00 x' | Out-File WORKLOG.md -Append",
    "'## 2000-01-01 01:00 x' | Tee-Object -FilePath WORKLOG.md -Append",
    "printf '## 2000-01-01 01:00 x' | tee --append WORKLOG.md",
    "printf '## 2000-01-01 01:00 x' >>WORKLOG.md",
    "[System.IO.File]::AppendAllText(\"$PWD\\WORKLOG.md\", '## 2000-01-01 01:00 x')",
    "& { Add-Content -LiteralPath WORKLOG.md -Value '## 2000-01-01 01:00 x' }",
])
def test_control_each_append_form_to_worklog_is_checked(command):
    assert detectors.worklog_clock_note(command) is not None

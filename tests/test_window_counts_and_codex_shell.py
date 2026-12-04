"""Release 1.5.3, stream B: defects found by the two independent reviews of 1.5.2 in the code of its stream B
(Claude: P0-conditional, P2-1, P3-2, P3-3; Codex: P0.7, P0.8, P2.1). Each test failed on e9f4ec2 for the reason
its docstring names, except the marked controls; the Codex reproducers spawned real shells, these carry their
scenarios in-process."""

import sys
import time

import pytest
from conftest import Agent, denied

from aiefficiency import checkrun, classify, detectors, events, store

WIN = sys.platform == "win32"
CMD = "python -B -m pytest -q -p no:cacheprovider"
PYTEST_PASS = "....\n============================== 3 passed in 20.01s ==============================\n"
H = "## 2000-01-01 01:00 codex"


def _passed(project, command=CMD, tool="Bash", client="claude"):
    agent = Agent(project, client=client)
    agent.pre(command, tool=tool)
    agent.post(command, stdout=PYTEST_PASS, duration_ms=20000, tool=tool)


def _codex_call(agent, event, tool_input, response=None):
    payload = {**agent._base(event), "tool_name": "exec_command", "tool_use_id": agent.last_id, "tool_input": tool_input}
    if response is not None:
        payload["tool_response"] = response
    return agent.call(payload)


def _codex_pre(project, command, shell=None, agent=None):
    agent = agent or Agent(project, client="codex")
    agent.n += 1
    agent.last_id = f"{agent.session[:8]}-main-{agent.n}"
    tool_input = {"cmd": command, **({"shell": shell} if shell is not None else {})}
    return _codex_call(agent, "PreToolUse", tool_input)


def _codex_passed(project, command, shell):
    agent = Agent(project, client="codex")
    _codex_pre(project, command, shell, agent)
    con = store.connect()
    try:
        con.execute("UPDATE runs SET t_start = t_start - 20 WHERE tool_use_id=?", (agent.last_id,))
    finally:
        con.close()
    resp = f"Chunk ID: abc\nWall time: 20.0 seconds\nProcess exited with code 0\nOutput:\n{PYTEST_PASS}"
    _codex_call(agent, "PostToolUse", {"cmd": command, "shell": shell}, resp)


def _codex_event(command, shell):
    return events.from_payload({"session_id": "s", "cwd": "E:/x", "hook_event_name": "PreToolUse",
                                "tool_name": "exec_command", "tool_use_id": "t",
                                "tool_input": {"cmd": command, "shell": shell}}, "codex")


# --- 1 / Codex P0.7: a window count the shell refuses is no window ---------------------------------------------------

@pytest.mark.parametrize(("shell", "window"), [
    ("powershell", " | Select-Object -Last 2147483648"),   # the reproducer: "Cannot bind parameter 'Last'" (Int32)
    ("powershell", " 2>&1 | select -Last 99999999999999999999"),
    ("bash", " | tail -n 99999999999999999999999"),          # GNU tail: "invalid number of lines", exit 1
    ("bash", " 2>&1 | tail -99999999999999999999999"),
])
def test_a_window_count_out_of_range_is_kept_in_the_text(shell, window):
    assert classify.summary_window_base(CMD + window, shell) is None


def test_powershell_window_out_of_range_is_not_held(git_project):
    """1.5.2 stripped `| Select-Object -Last 2147483648` and held the old PASS; PowerShell exits 1 on that text."""
    _passed(git_project, tool="PowerShell")
    out, action = Agent(git_project).pre(CMD + " | Select-Object -Last 2147483648", tool="PowerShell")
    assert not denied(out), (action, out)


@pytest.mark.parametrize(("shell", "window"), [
    ("powershell", " | Select-Object -Last 2147483647"),
    ("powershell", " | select -Last 0005"),
    ("bash", " 2>&1 | tail -n 2147483647"),
    ("bash", " | tail -5"),
])
def test_control_a_window_count_in_range_is_stripped(shell, window):
    assert classify.summary_window_base(CMD + window, shell) == CMD


# --- 2 / Codex P0.8: `2>&1` attached to a word is part of that word ----------------------------------------------------

@pytest.mark.parametrize(("shell", "suffix"), [
    ("bash", " good2>&1"),                # Git Bash: the argument is good2
    ("bash", " good2>&1 | tail -5"),
    ("powershell", " good2>&1"),          # pwsh 7: `good2>` and a background job `&`; Windows PowerShell: parse error
    ("powershell", " good2>&1 | Select-Object -Last 5"),
    ("", " good2>&1"),
])
def test_an_attached_stderr_merge_is_not_stripped(shell, suffix):
    base = classify.summary_window_base(CMD + suffix, shell)
    assert base != CMD + " good", base


def test_bash_attached_stderr_merge_is_not_held(git_project):
    """1.5.2 held `pytest ... good2>&1` on the PASS of `pytest ... good`; Git Bash runs good2 and failed."""
    _passed(git_project, CMD + " good")
    out, action = Agent(git_project).pre(CMD + " good2>&1")
    assert not denied(out), (action, out)


def test_control_a_separate_stderr_merge_is_held(git_project):
    _passed(git_project, CMD + " good")
    out, action = Agent(git_project).pre(CMD + " good 2>&1")
    assert denied(out) and action == "hold", (action, out)


# --- 3 / both reviews, conditional P0: Codex exec_command names its shell -------------------------------------------

@pytest.mark.parametrize("shell", ["bash", "sh", "C:\\Program Files\\Git\\bin\\bash.exe", "/usr/bin/bash", "BASH.EXE",
                                   "cmd.exe", "zsh"])
def test_codex_non_powershell_shell_with_powershell_window_is_not_held(git_project, shell):
    """Git Bash exits 127 on `| Select-Object -Last 5` (variants.py); 1.5.2 read every Codex text as pwsh on Windows."""
    _passed(git_project)
    out, action = _codex_pre(git_project, CMD + " | Select-Object -Last 5", shell)
    assert not denied(out), (action, out)


@pytest.mark.parametrize("shell", ["bash", "/bin/sh", "C:\\Program Files\\Git\\usr\\bin\\bash.exe"])
def test_codex_bash_shell_with_tail_window_is_held(git_project, shell):
    """`| tail -5` works in bash: 1.5.2 kept it as text on Windows and ran the repeat (a lost hold).
    The receipt is Codex's own: a Claude receipt differs by the Codex shell's LANG/LC_ALL since 1.5.5."""
    _codex_passed(git_project, CMD, shell)
    out, action = _codex_pre(git_project, CMD + " | tail -5", shell)
    assert denied(out) and action == "hold", (action, out)


@pytest.mark.parametrize("shell", ["pwsh", "powershell", "C:\\Program Files\\PowerShell\\7\\pwsh.exe", "powershell.exe"])
def test_codex_powershell_shell_window(git_project, shell):
    """A named PowerShell keeps PowerShell windows on every platform (on POSIX 1.5.2 read Codex text as bash)."""
    _codex_passed(git_project, CMD, shell)
    held, action = _codex_pre(git_project, CMD + " | Select-Object -Last 5", shell)
    assert denied(held) and action == "hold", (action, held)
    kept, action = _codex_pre(git_project, CMD + " | tail -5", shell)
    assert not denied(kept), (action, kept)


@pytest.mark.skipif(not WIN, reason="the Codex default shell is PowerShell only on Windows")
def test_control_codex_without_shell_field_stays_powershell(git_project):
    _codex_passed(git_project, CMD, None)
    held, action = _codex_pre(git_project, CMD + " | Select-Object -Last 5")
    assert denied(held) and action == "hold", (action, held)
    assert detectors.shell_tool(events.from_payload({"tool_name": "exec_command", "tool_input": {"cmd": "x"}},
                                                    "codex")) == "codex"


def test_codex_bash_receipt_with_tail_window_holds_the_bare_check(git_project):
    """The post side (matches_call, inputs) reads the same shell: a Codex bash PASS behind `| tail -5` is the bare
    check's receipt."""
    _codex_passed(git_project, CMD + " | tail -5", "bash")
    out, action = _codex_pre(git_project, CMD, "bash")
    assert denied(out) and action == "hold", (action, out)


@pytest.mark.parametrize("text", [CMD + " /e/proj/tests", CMD + " tests\\unit"])
def test_codex_bash_text_has_the_identity_of_claude_bash(text):
    """Git Bash rewrites /e/x and backslashes (shell_rewrites_argv): a Codex bash text is the Claude Bash identity, not
    the PowerShell one."""
    ev = _codex_event(text, "bash")
    assert detectors.shell_tool(ev) == "Bash"
    assert checkrun.hook_identity(text, "E:/x", None, detectors.shell_tool(ev)) == \
        checkrun.hook_identity(text, "E:/x", None, "Bash")
    if WIN:
        assert checkrun.hook_identity(text, "E:/x", None, "Bash") != checkrun.hook_identity(text, "E:/x", None, "PowerShell")


def test_codex_shell_field_is_read_only_from_a_string():
    ev = events.from_payload({"tool_name": "exec_command", "tool_input": {"cmd": "x", "shell": ["bash"]}}, "codex")
    assert detectors.shell_tool(ev) == "codex"
    claude = events.from_payload({"tool_name": "PowerShell", "tool_input": {"command": "x", "shell": "bash"}}, "claude")
    assert detectors.shell_tool(claude) == "PowerShell"


# --- 4 / WORKLOG append detection --------------------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    f"$log = Join-Path $root 'WORKLOG.md'; Add-Content -Path $log -Value '{H}'",
    f"$log = 'E:\\proj\\WORKLOG.md'; Add-Content $log '{H}'",
    f"Add-Content (Join-Path $root 'WORKLOG.md') '{H}'",
    f"Add-Content -Path (Join-Path $PWD 'WORKLOG.md') -Value '{H}'",
    f"if (Test-Path WORKLOG.md) {{ Add-Content WORKLOG.md '{H}' }}",
    f"try {{ Add-Content -LiteralPath WORKLOG.md -Value '{H}' }} catch {{ }}",
    f"$p = \"$root\\WORKLOG.md\"; [IO.File]::AppendAllText($p, \"`n{H}`n\")",
])
def test_append_forms_advised_by_151_are_advised(command):
    """Claude P3-2: 1.5.1 advised on these, 1.5.2 read only a verb at the start of a part with a literal target."""
    assert detectors.worklog_clock_note(command) is not None


@pytest.mark.parametrize("command", [
    f"ac WORKLOG.md '{H}'",
    f"[IO.File]::AppendAllLines('WORKLOG.md', [string[]]@('{H}'))",
    f"python -c \"open('WORKLOG.md','a').write('{H}\\n')\"",
    (f"python - <<'EOF'\nfrom pathlib import Path\nwith Path('WORKLOG.md').open('a', encoding='utf-8') as f:\n"
     f"    f.write('\\n{H}\\n')\nEOF"),
    f"echo '{H}' >> /e/My\\ Docs/WORKLOG.md",
    f"printf '%s\\n' '{H}' | command tee -a WORKLOG.md",   # Codex P2.1: Git Bash appended, the hook stayed silent
    f"LOG=WORKLOG.md; printf '%s\\n' '{H}' >> \"$LOG\"",
    f"& Add-Content -LiteralPath 'WORKLOG.md' -Value '{H}'",
])
def test_other_append_forms_are_advised(command):
    assert detectors.worklog_clock_note(command) is not None


@pytest.mark.parametrize("command", [
    f"Write-Output ok # x >> WORKLOG.md\n'{H}'",               # Codex P2.1: PowerShell ran it, no file appeared
    f"# Add-Content WORKLOG.md '{H}'",
    f"echo ok  # tee -a WORKLOG.md\necho '{H}'",
    f"Write-Output ok <# Add-Content WORKLOG.md #> '{H}'",
    f"printf '{H}' | tee -a notes.md < WORKLOG.md",            # Claude P2-1: `< WORKLOG.md` is input
    f"printf '{H}' | tee -a notes.md <WORKLOG.md",
    f"printf '%s\\n' '{H}' >> 'WORKLOG.md.bak'",
    f"$log = 'notes.md'; Add-Content -Path $log -Value '{H}'",  # an unresolved target, WORKLOG.md never named
])
def test_a_comment_or_an_input_appends_nothing(command):
    assert detectors.worklog_clock_note(command) is None


@pytest.mark.parametrize("command", [
    "Add-Content WORKLOG.md '## {now} claude'; Select-String -Path WORKLOG.md -Pattern '" + H + "'",
    "Add-Content WORKLOG.md '## {now} claude'\nrg -n '" + H + "' WORKLOG.md",
    "echo '## {now} claude' >> WORKLOG.md && Get-Content WORKLOG.md | Select-String '" + H + "'",
])
def test_a_header_in_a_reading_command_is_not_the_appended_text(command):
    """Claude P2-1: the header was read anywhere in the command; a search or read of the log appends nothing."""
    now = time.time()
    command = command.replace("{now}", time.strftime("%Y-%m-%d %H:%M", time.localtime(now)))
    assert detectors.worklog_clock_note(command, now) is None


@pytest.mark.parametrize("command", [
    "$h = '" + H + "'; Add-Content WORKLOG.md $h",
    "{ echo; echo '" + H + "'; } >> WORKLOG.md",
    "cat >> WORKLOG.md <<'EOF'\n" + H + "\nEOF",
    "rg -c x WORKLOG.md; echo '" + H + "' >> WORKLOG.md",
])
def test_control_a_header_in_a_writing_statement_is_read(command):
    assert detectors.worklog_clock_note(command) is not None


# --- 5 / Claude P3-3: _signal(no_wait=True, once_per_session=True) -----------------------------------------------------

def test_no_wait_once_per_session_reports_a_skipped_insert(tmp_path):
    """store.write_now returned True although the NOT EXISTS guard inserted nothing."""
    ev = events.from_payload({"session_id": "s1", "cwd": str(tmp_path), "hook_event_name": "PreToolUse",
                              "tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "echo"}}, "claude")
    con = store.connect()
    try:
        first = detectors._signal(con, ev, "p", "probe", "k", None, once_per_session=True, no_wait=True)
        second = detectors._signal(con, ev, "p", "probe", "k", None, once_per_session=True, no_wait=True)
        count = con.execute("SELECT COUNT(*) FROM signals WHERE type='probe'").fetchone()[0]
    finally:
        con.close()
    assert first is True and count == 1
    assert second is False

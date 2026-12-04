"""Release 1.5.5: the Codex shell's environment in Codex hook inputs (Codex Desktop live probe on 1.5.2, 02.12, step 4).
Codex runs each shell command with LANG, LC_CTYPE and LC_ALL = C.UTF-8 (and NO_COLOR, TERM=dumb, PAGER=cat ...), while
its hook process has none of them: the hook receipt named an environment the command never had, and `aieff result` in
the Codex shell answered "environment variables LANG, LC_ALL". Each test failed on 1.5.4 (6efaa21) except the controls."""

import os

import pytest
from conftest import Agent, denied

from aiefficiency import checkrun, store

CMD = "python -m pytest -q"
PASS = "....\n============================== 3 passed in 20.01s ==============================\n"
LOCALE = ("LANG", "LC_CTYPE", "LC_ALL")


def _validity(run_id=1):
    con = store.connect()
    try:
        return checkrun.validity(con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    finally:
        con.close()


@pytest.fixture
def hook_process(monkeypatch):
    """The hook process: no locale variables, as Codex and Claude Code start it on this machine."""
    for name in LOCALE:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_a_codex_hook_receipt_holds_in_the_codex_shell(git_project, hook_process):
    Agent(git_project, client="codex").run(CMD, stdout=PASS, duration_ms=20000)
    for name in LOCALE:
        hook_process.setenv(name, "C.UTF-8")  # `aieff result` typed in the Codex shell
    v = _validity()
    assert v["state"] == "holds", v


def test_a_codex_hook_receipt_in_another_environment_names_the_locale(git_project, hook_process):
    Agent(git_project, client="codex").run(CMD, stdout=PASS, duration_ms=20000)
    v = _validity()  # a shell without the Codex table, such as Claude's Bash tool
    assert v["state"] == "env_changed" and "LANG" in v["detail"] and "LC_ALL" in v["detail"], v


def test_control_codex_repeats_are_still_held_and_the_hook_environment_is_restored(git_project, hook_process):
    codex = Agent(git_project, client="codex")
    codex.run(CMD, stdout=PASS, duration_ms=20000)
    assert denied(codex.pre(CMD)[0])
    assert not any(name in os.environ for name in LOCALE)


def test_a_claude_receipt_does_not_hold_a_codex_repeat(git_project, hook_process):
    """The intended cost: Codex runs the repeat with LANG/LC_ALL = C.UTF-8, which the Claude run did not have (git
    and other MSYS programs pick their message language by it). 0 of 24 recorded holds on 02.12 were cross-client."""
    Agent(git_project).run(CMD, stdout=PASS, duration_ms=20000)
    assert not denied(Agent(git_project, client="codex").pre(CMD)[0])


def test_control_a_claude_hook_receipt_is_unchanged(git_project, hook_process):
    Agent(git_project).run(CMD, stdout=PASS, duration_ms=20000)
    assert _validity()["state"] == "holds", _validity()

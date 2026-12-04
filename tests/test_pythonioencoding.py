"""Release 1.5.4: PYTHONIOENCODING by what it does (review 1.5.2, Codex P0.1, against V-1 of review 1.5.x).
1.5.2 left the variable out, since the Claude Code PowerShell tool sets utf-8:surrogateescape and the hook process does
not; then `aieff result` and the hook disagreed (V-1). Left out, `ascii` (a child process cannot print non-ASCII) was
held on a utf-8 receipt. Each test failed on 1.5.3 (179e231) except the marked controls."""

import pytest
from conftest import Agent, denied

from aiefficiency import checkrun, fingerprint, store

CMD = "python -m pytest -q"
PASS = "....\n============================== 3 passed in 20.01s ==============================\n"


def _validity(run_id=1):
    con = store.connect()
    try:
        return checkrun.validity(con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    finally:
        con.close()


@pytest.mark.parametrize("utf8,raw,expected", [
    ("1", None, None),
    ("1", "", None),
    ("1", "utf-8:surrogateescape", None),  # the Claude Code PowerShell tool
    ("1", "UTF8", None),
    ("1", "utf-8:strict", "utf-8:strict"),
    ("1", "ascii", "ascii:surrogateescape"),
    ("1", ":replace", "utf-8:replace"),
    (None, "utf-8:surrogateescape", "utf-8:surrogateescape"),
    (None, "utf-8", "utf-8:strict"),
    (None, None, None),
])
def test_python_stdio_is_what_the_variable_does(utf8, raw, expected):
    env = {k: v for k, v in (("PYTHONUTF8", utf8), ("PYTHONIOENCODING", raw)) if v is not None}
    assert fingerprint.python_stdio(env) == expected


def test_a_stdio_encoding_that_changes_output_is_not_held(git_project, monkeypatch):
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    Agent(git_project).run(CMD, stdout=PASS, duration_ms=20000)
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    v = _validity()
    assert v["state"] == "env_changed" and "PYTHONIOENCODING" in v["detail"], v
    assert not denied(Agent(git_project).pre(CMD)[0])


def test_control_the_powershell_tool_value_keeps_the_receipt(git_project, monkeypatch):
    """Control (V-1): the value the Claude Code PowerShell tool adds is the default of UTF-8 mode."""
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    Agent(git_project).run(CMD, stdout=PASS, duration_ms=20000)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8:surrogateescape")
    assert _validity()["state"] == "holds", _validity()
    assert denied(Agent(git_project).pre(CMD)[0])


def test_control_a_signature_without_the_variable_is_unchanged(monkeypatch):
    """Control: no new part in the default case, so receipts of 1.5.3 keep holding after the update."""
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8:surrogateescape")
    args = ("a" * 64, ".", (), (), ("PYTHONPATH",))
    assert fingerprint.input_signature(*args, stdio=True) == fingerprint.input_signature(*args)

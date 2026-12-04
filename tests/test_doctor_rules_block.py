"""doctor fails when the rules block in a client's global file is not the current source (audit F-06)."""

import json

import pytest

from aiefficiency import cli, install


@pytest.fixture
def homes(tmp_path, monkeypatch):
    claude, codex = tmp_path / "claude", tmp_path / "codex"
    claude.mkdir()
    codex.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    return claude, codex


def _doctor(capsys):
    code = cli.cmd_doctor(None)
    out = json.loads(capsys.readouterr().out)
    return code, next(s for s in out["steps"] if s["step"] == "rules block current"), out


def test_doctor_passes_with_the_current_block(homes, capsys):
    claude, _ = homes
    (claude / "CLAUDE.md").write_text("# mine\n\n" + install._rules_text(), encoding="utf-8")
    code, step, out = _doctor(capsys)
    assert step["ok"] is True and "fix" not in step
    assert code == (0 if out["ok"] else 1)


def test_doctor_fails_on_a_stale_block(homes, capsys):
    claude, codex = homes
    (claude / "CLAUDE.md").write_text(install._rules_text(), encoding="utf-8")
    stale = install._rules_text().replace("Treat [AIEFFICIENCY] notices", "Treat old notices")
    (codex / "AGENTS.md").write_text(stale, encoding="utf-8")
    code, step, out = _doctor(capsys)
    assert step["ok"] is False and str(codex / "AGENTS.md") in step["fix"] and "aieff install" in step["fix"]
    assert out["ok"] is False and code == 1


def test_doctor_fails_without_any_block(homes, capsys):
    code, step, _ = _doctor(capsys)
    assert step["ok"] is False and step["fix"].startswith("no rules block installed") and code == 1

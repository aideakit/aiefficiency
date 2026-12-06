"""Reviewer subagents in "don't ask" mode could not run `aieff result`.

`aieff install` adds allow rules for the read-only `aieff result|report|slot` to the Claude user settings and
`aieff uninstall` removes exactly them; nothing else in `permissions` changes. Codex gets no such rules (its approvals
are not a settings file AIEFFICIENCY writes).
"""

import json
from pathlib import Path

import pytest

from aiefficiency import install

SETTINGS = {
    "permissions": {"allow": ["Bash(git status *)"], "deny": ["Bash(git push *)"], "defaultMode": "default"},
    "model": "opus",
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    ch = tmp_path / "claude"
    ch.mkdir()
    (ch / "settings.json").write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ch))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    return ch


def _settings(home: Path) -> dict:
    return json.loads((home / "settings.json").read_text(encoding="utf-8"))


def test_rules_cover_the_three_read_commands_for_both_shell_tools():
    assert set(install.CLAUDE_READ_ALLOW) == {f"{tool}(aieff {cmd} *)" for tool in ("Bash", "PowerShell")
                                              for cmd in ("result", "report", "slot")}


def test_install_adds_the_rules_once_and_keeps_foreign_permissions(home):
    res = install.install(["claude"], rules=False)
    assert any(r.get("allow_added") for r in res)
    perms = _settings(home)["permissions"]
    assert perms["allow"][0] == "Bash(git status *)"
    assert perms["allow"][1:] == list(install.CLAUDE_READ_ALLOW)
    assert perms["deny"] == SETTINGS["permissions"]["deny"] and perms["defaultMode"] == "default"
    before = (home / "settings.json").read_bytes()
    again = [r for r in install.install(["claude"], rules=False) if r["file"].endswith("settings.json")]
    assert not again[0]["changed"] and (home / "settings.json").read_bytes() == before


def test_install_into_settings_without_permissions(home):
    (home / "settings.json").write_text(json.dumps({"model": "opus"}), encoding="utf-8")
    install.install(["claude"], rules=False)
    s = _settings(home)
    assert s["permissions"] == {"allow": list(install.CLAUDE_READ_ALLOW)} and s["model"] == "opus"


def test_dry_run_writes_nothing_and_names_the_rules(home):
    before = (home / "settings.json").read_bytes()
    res = install.install(["claude"], rules=False, dry=True)
    entry = next(r for r in res if r["file"].endswith("settings.json"))
    assert entry["changed"] and entry["allow_added"] == list(install.CLAUDE_READ_ALLOW)
    assert (home / "settings.json").read_bytes() == before


def test_uninstall_removes_only_our_rules(home):
    install.install(["claude"], rules=False)
    install.uninstall(["claude"], rules=False)
    assert _settings(home)["permissions"] == SETTINGS["permissions"]


def test_uninstall_from_settings_that_had_no_permissions(home):
    (home / "settings.json").write_text(json.dumps({"model": "opus"}), encoding="utf-8")
    install.install(["claude"], rules=False)
    install.uninstall(["claude"], rules=False)
    assert _settings(home) == {"model": "opus", "hooks": {}} or _settings(home) == {"model": "opus"}

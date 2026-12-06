import json
import shutil
from pathlib import Path

import pytest

from aiefficiency import install

CLAUDE_SETTINGS = {
    "permissions": {"deny": ["Bash(git push *)"]},
    "model": "opus",
    "hooks": {
        "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "C:\\Tools\\ExampleHooks\\example-hook.exe", "args": ["hook"]}]}],
        "PreToolUse": [
            {"matcher": "AskUserQuestion", "hooks": [{"type": "command", "command": "pythonw.exe", "args": ["guard.py"]}]},
            {"matcher": "", "hooks": [{"type": "command", "command": "C:\\Tools\\ExampleHooks\\example-hook.exe", "args": ["pre"]}]},
        ],
        "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "x.exe"}]}],
    },
    "theme": "dark",
}
CODEX_HOOKS = {"hooks": {
    "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "& \"example-hook.exe\" hook --event session-start"}]},
                     {"matcher": "^(startup)$", "hooks": [{"type": "command", "command": "& \"pythonw.exe\" marker.py", "timeout": 5}]}],
    "PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": "& \"example-hook.exe\" hook --event pre-tool-use"}]}],
    "PostToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": "& \"example-hook.exe\" hook --event post-tool-use"}]}],
}}


@pytest.fixture
def homes(tmp_path, monkeypatch):
    ch, xh = tmp_path / "claude", tmp_path / "codex"
    ch.mkdir()
    xh.mkdir()
    (ch / "settings.json").write_text(json.dumps(CLAUDE_SETTINGS, indent=4), encoding="utf-8")
    (ch / "CLAUDE.md").write_text("# Rules\n\nKeep this.\n", encoding="utf-8")
    (xh / "hooks.json").write_text(json.dumps(CODEX_HOOKS, indent=2), encoding="utf-8")
    (xh / "AGENTS.md").write_text("# Codex rules\n", encoding="utf-8")
    (xh / "config.toml").write_text(
        "[hooks.state.'" + str(xh / "hooks.json") + ":pre_tool_use:0:0']\ntrusted_hash = \"sha256:x\"\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ch))
    monkeypatch.setenv("CODEX_HOME", str(xh))
    return ch, xh


def _load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


def test_install_is_idempotent_and_preserves_foreign_settings(homes):
    ch, xh = homes
    res = [r for r in install.install(["claude", "codex"]) if "file" in r]
    assert all(r["changed"] for r in res)
    first = {p: Path(p).read_bytes() for p in (ch / "settings.json", ch / "CLAUDE.md", xh / "hooks.json", xh / "AGENTS.md")}
    res2 = [r for r in install.install(["claude", "codex"]) if "file" in r]
    assert not any(r["changed"] for r in res2)
    assert first == {p: Path(p).read_bytes() for p in first}
    s = _load(ch / "settings.json")
    # The read-only aieff allow rules are ours; foreign permissions stay as they were
    assert s["permissions"] == {**CLAUDE_SETTINGS["permissions"], "allow": list(install.CLAUDE_READ_ALLOW)}
    assert s["theme"] == "dark"
    assert s["hooks"]["PreToolUse"][:2] == CLAUDE_SETTINGS["hooks"]["PreToolUse"]
    assert install._count_ours(s["hooks"]) == {e: len(v) for e, v in install._specs(install.CLAUDE_EVENTS).items()}
    assert (ch / "CLAUDE.md").read_text(encoding="utf-8").startswith("# Rules\n\nKeep this.\n")
    assert install.status()["claude_rules"]["current"] is True


def test_codex_existing_indices_do_not_shift(homes):
    _, xh = homes
    install.install(["codex"])
    h = _load(xh / "hooks.json")["hooks"]
    for event, groups in CODEX_HOOKS["hooks"].items():
        assert h[event][: len(groups)] == groups
        assert install._is_ours(h[event][-1]["hooks"][0])
    trust = install.codex_trust()
    assert trust and not any(t["trust_entry"] for t in trust)
    assert "trusted_hash" in (xh / "config.toml").read_text(encoding="utf-8")
    assert (xh / "config.toml").read_text(encoding="utf-8").count("[hooks.state") == 1  # we never add trust


def test_uninstall_restores_semantics_and_text(homes):
    ch, xh = homes
    install.install(["claude", "codex"])
    install.uninstall(["claude", "codex"])
    assert _load(ch / "settings.json") == CLAUDE_SETTINGS
    assert _load(xh / "hooks.json") == CODEX_HOOKS
    assert (ch / "CLAUDE.md").read_text(encoding="utf-8") == "# Rules\n\nKeep this.\n"
    assert (xh / "AGENTS.md").read_text(encoding="utf-8") == "# Codex rules\n"
    assert not any(r["changed"] for r in install.uninstall(["claude", "codex"]))


def test_backups_written(homes, isolated_state):
    install.install(["claude"])
    backups = list((isolated_state / "backups").rglob("settings.json"))
    assert backups and json.loads(backups[0].read_text(encoding="utf-8")) == CLAUDE_SETTINGS


def test_rules_block_updates_in_place(homes, monkeypatch, tmp_path):
    ch, _ = homes
    install.install(["claude"])
    src = tmp_path / "block.md"
    src.write_text("## AIEFFICIENCY\nnew text\n", encoding="utf-8")
    monkeypatch.setattr(install, "RULES_SRC", src)
    install.install(["claude"])
    txt = (ch / "CLAUDE.md").read_text(encoding="utf-8")
    assert txt.count("BEGIN AIEFFICIENCY") == 1 and "new text" in txt


def test_refuses_concurrent_change(homes, monkeypatch):
    _, _ = homes
    real = install._atomic_write

    def racing(path, before, data, retries=3):
        Path(path).write_text(Path(path).read_text(encoding="utf-8") + " ", encoding="utf-8")
        return real(path, before, data, retries)

    monkeypatch.setattr(install, "_atomic_write", racing)
    with pytest.raises(RuntimeError, match="changed while installing"):
        install.install(["claude"], rules=False)


def test_real_files_roundtrip_if_present(tmp_path, monkeypatch):
    """Install/uninstall on copies of this machine's real settings: foreign content must survive exactly."""
    real_c, real_x = Path.home() / ".claude", Path.home() / ".codex"
    if not (real_c / "settings.json").exists():
        pytest.skip("no real Claude settings")
    ch, xh = tmp_path / "c", tmp_path / "x"
    ch.mkdir()
    xh.mkdir()
    for name in ("settings.json", "CLAUDE.md"):
        if (real_c / name).exists():
            shutil.copy2(real_c / name, ch / name)
    for name in ("hooks.json", "AGENTS.md", "config.toml"):
        if (real_x / name).exists():
            shutil.copy2(real_x / name, xh / name)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ch))
    monkeypatch.setenv("CODEX_HOME", str(xh))
    before = {n: _load(p) for n, p in (("c", ch / "settings.json"), ("x", xh / "hooks.json")) if p.exists()}
    md_before = {p: p.read_bytes() for p in (ch / "CLAUDE.md", xh / "AGENTS.md") if p.exists()}
    install.install(["claude", "codex"])
    install.uninstall(["claude", "codex"])
    for n, p in (("c", ch / "settings.json"), ("x", xh / "hooks.json")):
        if n in before:
            expected = dict(before[n])
            hooks = before[n].get("hooks", {})
            stripped = install._strip_ours(hooks)
            expected["hooks"] = {k: v for k, v in stripped.items() if v or not install._count_ours({k: hooks.get(k, [])})}
            if n == "c":  # uninstall also removes our read-only allow rules when an earlier install left them
                expected = install._without_allow(expected, install.CLAUDE_READ_ALLOW)
            assert _load(p) == expected
    for p, b in md_before.items():
        clean = install._BLOCK_RE.sub("", b.decode("utf-8")).rstrip("\r\n").encode("utf-8")
        assert p.read_bytes().rstrip(b"\r\n") == clean


def test_crlf_files_keep_crlf(homes):
    ch, xh = homes
    for p in (ch / "settings.json", ch / "CLAUDE.md", xh / "hooks.json"):
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    original_md = (ch / "CLAUDE.md").read_bytes()
    install.install(["claude", "codex"], rules=True)
    for p in (ch / "settings.json", ch / "CLAUDE.md", xh / "hooks.json"):
        data = p.read_bytes()
        assert data.count(b"\n") == data.count(b"\r\n"), p
    assert install.status()["claude_rules"]["current"] is True
    install.uninstall(["claude", "codex"])
    assert (ch / "CLAUDE.md").read_bytes() == original_md
    assert _load(ch / "settings.json") == CLAUDE_SETTINGS


def test_deploy_launcher_runs_and_rollback(tmp_path, monkeypatch, isolated_state):
    import os
    import subprocess
    import sys

    first = install.deploy()
    assert first["deployed"] and install.runtime_info()["current"] == first["current"]
    assert install.deploy()["deployed"] is False  # same code: nothing to do
    proj = tmp_path / "p"
    proj.mkdir()
    payload = {"session_id": "s", "turn_id": "t", "cwd": str(proj), "hook_event_name": "PreToolUse", "model": "m",
               "permission_mode": "default", "tool_name": "Bash", "tool_use_id": "1", "tool_input": {"command": "ls"}}
    env = {**os.environ, "AIEFF_STATE_DIR": str(isolated_state)}
    env.pop("AIEFF_HOME", None)
    r = subprocess.run([sys.executable, "-I", "-B", str(install.LAUNCHER), "--client", "codex", "--event", "pre"],
                       input=json.dumps(payload).encode(), capture_output=True, env=env, timeout=60, check=False)
    assert r.returncode == 0 and r.stdout == b""
    released = install.RUNTIME / "releases" / first["current"] / "aiefficiency" / "hook.py"
    released.write_text(released.read_text(encoding="utf-8") + "\n# local change\n", encoding="utf-8")
    second = install.deploy()
    assert second["deployed"] and second["previous"] == first["current"]
    back = install.rollback()
    assert back["current"] == first["current"]
    (install.RUNTIME / "current").write_text("missing-release", encoding="utf-8")
    r = subprocess.run([sys.executable, "-I", "-B", str(install.LAUNCHER), "--client", "claude", "--event", "pre"],
                       input=b"{}", capture_output=True, env=env, timeout=60, check=False)
    assert r.returncode == 0 and r.stdout == b""  # broken deployment fails open


def test_managed_runtime_shares_pause_and_protects_recovery_files(tmp_path, monkeypatch, isolated_state):
    import os
    import subprocess
    import sys
    from contextlib import closing

    from aiefficiency import runtime_state, store

    monkeypatch.setenv("AIEFF_HOME", str(tmp_path))
    with closing(store.connect()):
        pass
    first = install.deploy()["current"]
    release = install.RUNTIME / "releases" / first / "aiefficiency" / "hook.py"
    with release.open("a", encoding="utf-8") as file:
        file.write("\n# Local change to cause a new release.\n")
    install.deploy()
    backup, recovered = tmp_path / "backup", tmp_path / "recovered"
    runtime_state.snapshot(isolated_state, backup)
    install.restore_state(backup, recovered)

    def cli(*args, state=isolated_state):
        env = {**os.environ, "AIEFF_STATE_DIR": str(state)}
        return subprocess.run([sys.executable, "-I", "-B", str(install.CLI_LAUNCHER), *args],
                              env=env, capture_output=True, check=False, timeout=30)

    assert cli("disable").returncode == 0
    # The sealed copy predates the owner's pause. Switching data must keep the current control.
    assert install.rollback(recovered)["active_state"] == str(recovered)
    assert json.loads(cli("status").stdout)["disabled"] is True
    assert cli("enable").returncode == 0
    install.rollback()
    assert json.loads(cli("status").stdout)["disabled"] is False
    for protected in (recovered, backup):
        database = protected / runtime_state.DATABASE
        before = database.read_bytes()
        rejected = cli("report", "--json", state=protected)
        assert rejected.returncode == 2 and b"reserved for rollback" in rejected.stderr
        assert database.read_bytes() == before
    fresh = tmp_path / "independent"
    assert cli("report", "--json", state=fresh).returncode == 0
    assert (fresh / runtime_state.DATABASE).is_file()


def test_state_restore_requires_complete_backup_and_unchanged_recovery(tmp_path, isolated_state):
    from contextlib import closing

    from aiefficiency import runtime_state, store

    out = isolated_state / "out" / "project" / "run-1.log"
    out.parent.mkdir(parents=True)
    out.write_bytes(b"saved check output")
    with closing(store.connect()) as con:
        con.execute("INSERT INTO runs (id,outcome,out_file) VALUES (1,'pass',?)", (str(out),))
    backup, recovered = tmp_path / "backup", tmp_path / "recovered"
    runtime_state.snapshot(isolated_state, backup)
    assert install.restore_state(backup, recovered)["schema"] == store.SCHEMA_VERSION
    runtime_state.validate_recovered(recovered, store.SCHEMA_VERSION)
    copied = recovered / out.relative_to(isolated_state)
    with closing(store.connect(recovered / "aieff.sqlite3")) as con:
        assert con.execute("SELECT out_file FROM runs WHERE id=1").fetchone()[0] == str(copied)
    copied.write_bytes(b"changed after restore")
    with pytest.raises(RuntimeError, match="changed since restore-state"):
        runtime_state.validate_recovered(recovered, store.SCHEMA_VERSION)
    (backup / out.relative_to(isolated_state)).write_bytes(b"changed before restore")
    failed = tmp_path / "failed"
    with pytest.raises(RuntimeError, match="file manifest"):
        install.restore_state(backup, failed)
    assert not failed.exists()


def test_cli_reports_unusable_state_path(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    state_file = tmp_path / "not-a-directory"
    state_file.write_bytes(b"fixture")
    monkeypatch.setenv("AIEFF_STATE_DIR", str(state_file))
    monkeypatch.setenv("AIEFF_HOME", str(tmp_path))
    repo = Path(__file__).resolve().parents[1]
    cli = subprocess.run([sys.executable, "-I", "-B", str(repo / "bin" / "aieff.py"), "result", "--list"],
                         capture_output=True, text=True, env=os.environ, check=False, timeout=15)
    assert cli.returncode == 2 and cli.stderr.startswith("error: ") and "Traceback" not in cli.stderr
    assert state_file.read_bytes() == b"fixture"


def test_hook_commands_point_to_launcher(homes):
    ch, xh = homes
    install.install(["claude", "codex"])
    s = json.loads((ch / "settings.json").read_text(encoding="utf-8"))
    args = s["hooks"]["PreToolUse"][-1]["hooks"][0]["args"]
    assert args[2].endswith("aieff_hook.py") and args[3:] == ["--client", "claude", "--event", "pre"]
    h = json.loads((xh / "hooks.json").read_text(encoding="utf-8"))
    assert "aieff_hook.py" in h["hooks"]["PreToolUse"][-1]["hooks"][0]["command"]


def test_claude_tool_events_have_one_handler_without_if(homes):
    # 1.2.10: Claude ran every `if` handler of a command it could not split (`$(...)`, `for`): 16 launches per call.
    ch, _ = homes
    install.install(["claude"], rules=False)
    s = json.loads((ch / "settings.json").read_text(encoding="utf-8"))
    for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "SessionStart"):
        hs = s["hooks"][event][-1]["hooks"]
        assert len(hs) == 1 and "if" not in hs[0]
    # 1.5.0: a second group of ours for the agent-launch tool; each tool call still starts exactly one handler of ours
    ours = [g for g in s["hooks"]["PreToolUse"] if install._ours_only(g)]
    assert [g["matcher"] for g in ours] == ["Bash|PowerShell", "Agent|Task"]
    assert all(len(g["hooks"]) == 1 and "if" not in g["hooks"][0] for g in ours)
    assert not any(r["changed"] for r in install.install(["claude"], rules=False) if "file" in r)


def test_claude_reinstall_replaces_old_if_handlers_in_place(homes):
    ch, _ = homes
    old = {"type": "command", "command": install.PYTHONW,
           "args": ["-I", "-B", str(install.LAUNCHER), "--client", "claude", "--event", "pre"], "timeout": 15}
    foreign = {"matcher": "Bash", "hooks": [{"type": "command", "command": "other.exe"}]}
    ch.mkdir(parents=True, exist_ok=True)
    (ch / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash|PowerShell", "hooks": [dict(old, **{"if": f"Bash(*{w}*)"}) for w in ("test", "check")]},
        foreign]}}), encoding="utf-8")
    install.install(["claude"], rules=False)
    pre = json.loads((ch / "settings.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert pre[1] == foreign  # the foreign group keeps its place
    assert pre[0]["matcher"] == "Bash|PowerShell" and len(pre[0]["hooks"]) == 1 and "if" not in pre[0]["hooks"][0]

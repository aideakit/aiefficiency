"""Lead's 1.4.6 changes from the audit of 02.12.2026: precompiled releases (F-09) and a trace of a hook that cannot
start (F-22)."""

import json
import os
import subprocess
import sys


def test_deploy_precompiles_release_and_launcher(tmp_path):
    from aiefficiency import install

    res = install.deploy()
    assert res["deployed"] and res["precompiled"] is True
    release = install.RUNTIME / "releases" / res["current"] / "aiefficiency"
    cached = {p.name.split(".")[0] for p in (release / "__pycache__").glob("*.pyc")}
    assert {"hook", "events", "detectors", "store"} <= cached
    assert any((install.RUNTIME / "__pycache__").glob("aieff_runtime.*.pyc"))
    # Byte code is not part of the release identity: the release still matches the repository source.
    assert install.runtime_info()["current_matches_repo"] is True


def test_git_bash_finds_aieff_by_name(tmp_path):
    """Git Bash does not run aieff.cmd by name; the extensionless launcher makes `aieff` work there (F-07)."""
    import shutil

    from aiefficiency import __version__, install

    bash = shutil.which("bash")
    if os.name != "nt" or not bash:
        import pytest

        pytest.skip("Git Bash launcher is Windows-only")
    install.deploy()
    script = install.CLI_LAUNCHER.with_suffix("")
    assert script.read_bytes().startswith(b"#!/bin/sh\n") and b"\r" not in script.read_bytes()
    runtime = str(install.RUNTIME).replace("\\", "/")
    runtime = "/" + runtime[0].lower() + runtime[2:]
    env = {**os.environ, "AIEFF_HOME": str(tmp_path)}
    r = subprocess.run([bash, "-c", f"PATH='{runtime}':\"$PATH\"; aieff --version"], capture_output=True, text=True,
                       env=env, timeout=60, check=False)
    assert (r.returncode, r.stdout.strip()) == (0, __version__), r.stderr


def test_advice_command_runs_without_path_in_bash_and_powershell(tmp_path, monkeypatch):
    """Hook advice prints a launcher that works where the runtime folder is not on PATH (F-07)."""
    import shutil

    import pytest

    from aiefficiency import __version__, install, messages, paths

    if os.name != "nt" or not shutil.which("bash"):
        pytest.skip("Windows shells only")
    install.deploy()
    monkeypatch.setattr(paths, "CLI_LAUNCHER", install.CLI_LAUNCHER)
    line = messages.unrecorded_check("pytest -q", safe_to_copy=True).splitlines()[-1].strip()
    prefix, _, check = line.partition(" run -- ")
    assert check == "pytest -q" and prefix != "aieff"
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if "aiefficiency" not in p.lower())
    env = {**os.environ, "AIEFF_HOME": str(tmp_path), "PATH": path}
    shells = [[shutil.which("bash"), "-c"], ["powershell", "-NoProfile", "-Command"], ["cmd", "/d", "/c"]]
    for shell in shells:
        r = subprocess.run([*shell, f"{prefix} --version"], capture_output=True, text=True, env=env, timeout=60,
                           check=False)
        assert (r.returncode, r.stdout.strip()) == (0, __version__), (shell[0], r.stdout, r.stderr)


def test_bash_launcher_quotes_the_interpreter_path():
    from aiefficiency import install

    text = install.bash_launcher(r"C:\Py thon\it's\python.exe")
    assert "exec '/c/Py thon/it'\\''s/python.exe' -I -B -X utf8" in text


def _broken_runtime(tmp_path):
    from aiefficiency import install

    install.deploy()
    (install.RUNTIME / "current").write_text("{not json", encoding="utf-8")
    return install.LAUNCHER


def _hook(launcher, tmp_path):
    env = {**os.environ, "AIEFF_HOME": str(tmp_path)}
    env.pop("AIEFF_STATE_DIR", None)
    return subprocess.run([sys.executable, "-I", "-B", str(launcher), "--client", "claude", "--event", "pre"],
                          input=json.dumps({"hook_event_name": "PreToolUse"}), capture_output=True, text=True,
                          env=env, timeout=60, check=False)


def test_hook_that_cannot_start_leaves_one_line_a_minute(tmp_path, monkeypatch):
    from aiefficiency import install

    launcher = _broken_runtime(tmp_path)
    log = tmp_path / "state" / "launcher-errors.log"
    first = _hook(launcher, tmp_path)
    assert (first.returncode, first.stdout) == (0, "")  # still fails open
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "hook launch failed" in lines[0] and "runtime publication" in lines[0]
    second = _hook(launcher, tmp_path)
    assert (second.returncode, second.stdout) == (0, "")
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1  # at most one line a minute
    monkeypatch.setattr(install, "HOME", tmp_path)
    info = install.status()  # status still answers on a broken publication and shows why hooks are silent
    assert info["runtime"] == {"error": "invalid runtime publication"}
    assert info["launcher_errors"] == lines


def test_cli_launch_failure_is_still_reported_not_logged(tmp_path):
    from aiefficiency import install

    _broken_runtime(tmp_path)
    env = {**os.environ, "AIEFF_HOME": str(tmp_path)}
    env.pop("AIEFF_STATE_DIR", None)
    r = subprocess.run([sys.executable, "-I", "-B", str(install.CLI_LAUNCHER), "--version"], capture_output=True,
                       text=True, env=env, timeout=60, check=False)
    assert r.returncode == 2 and "error:" in r.stderr
    assert not (tmp_path / "state" / "launcher-errors.log").exists()

import os
import subprocess
import sys
import time
from contextlib import closing

from aiefficiency import __version__, install, store
from aiefficiency.paths import project_id


def test_deployed_cli_preserves_unicode_in_redirected_receipt_list(tmp_path, project, monkeypatch, isolated_state):
    monkeypatch.setenv("AIEFF_HOME", str(tmp_path))
    command = "regression check ✓ → ✗"  # non-ASCII text that no legacy code page can encode
    root = str(project)
    with closing(store.connect()) as con:
        con.execute(
            "INSERT INTO runs (project,root,kind,cwd,cmd_key,t_start,outcome) VALUES (?,?,?,?,?,?,?)",
            (project_id(root), root, "files", root, command, time.time(), "unknown"),
        )
    install.deploy()
    env = {**os.environ, "PYTHONIOENCODING": "ascii", "AIEFF_STATE_DIR": str(isolated_state)}
    launchers = [[sys.executable, "-B", str(install.CLI_LAUNCHER)]]
    if os.name == "nt":
        launchers.append([os.environ["COMSPEC"], "/d", "/c", "call", str(install.CLI_LAUNCHER.with_suffix(".cmd"))])
    for launcher in launchers:
        result = subprocess.run(
            [*launcher, "result", "--list", "--project", root], capture_output=True, env=env, timeout=30, check=False,
        )
        assert result.returncode == 0, result.stderr
        assert command in result.stdout.decode("utf-8")
        version = subprocess.run([*launcher, "--version"], capture_output=True, env=env, timeout=30, check=True)
        assert version.stdout.decode("utf-8").strip() == __version__

    if os.name == "nt":
        bad = subprocess.run([*launchers[-1], "result", "9000"], capture_output=True, env=env, timeout=30, check=False)
        assert bad.returncode == 2  # The wrapper preserves the active launcher's exit status.

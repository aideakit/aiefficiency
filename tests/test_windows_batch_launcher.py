"""A .cmd launcher must not let cmd.exe silently change what a check executes."""

import os
import shutil
import subprocess
import sys

import pytest

from aiefficiency import install


@pytest.mark.skipif(os.name != "nt", reason="Windows batch and PowerShell launchers only")
@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_batch_rejects_a_multiline_argument_before_the_check(shell, newline, project, tmp_path, isolated_state):
    powershell = shutil.which(shell)
    if powershell is None:
        pytest.skip(f"{shell} is unavailable")
    install.deploy()
    entry = install.CLI_LAUNCHER.with_suffix(".cmd")
    script = "$code = $env:BATCH_TEST_CODE; & $env:BATCH_TEST_LAUNCHER run --force -- $env:BATCH_TEST_PYTHON -c $code; exit $LASTEXITCODE"
    env = {
        **os.environ,
        "AIEFF_HOME": str(tmp_path),
        "BATCH_TEST_LAUNCHER": str(entry),
        "BATCH_TEST_PYTHON": sys.executable,
        "BATCH_TEST_CODE": f"print('first-line-ok'){newline}print('second-line-ok')",
    }
    args = [powershell, "-NoProfile", "-NonInteractive", "-Command", script]
    result = subprocess.run(args, cwd=project, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "aieff.cmd cannot forward arguments containing a line break" in result.stderr
    assert "first-line-ok" not in result.stdout
    assert not (isolated_state / "aieff.sqlite3").exists()

    env["BATCH_TEST_CODE"] = "print('first-line-ok')"
    control = subprocess.run(args, cwd=project, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert control.returncode == 0, (control.stdout, control.stderr)
    assert "first-line-ok" in control.stdout

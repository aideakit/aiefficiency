"""Every character that matters must reach the checked program unchanged through the installed Windows launchers.

The yardstick is what the same shell hands to python.exe directly: PowerShell 5.1 itself drops a double quote
before any launcher runs, so only a difference against the direct call is the launcher's fault.

Measured on Windows 11 (see docs/usage.md, Windows launchers): aieff.exe forwards every case unchanged. aieff.cmd
refuses line breaks (exit 2, before any run) but cmd.exe re-parses `| & ^ < >`, `%VAR%` and `"` in an argument that
the shell did not wrap in quotes (a space inside the argument makes PowerShell quote it, which hides most of them),
so those cases are listed as known corruption: the batch launcher cannot refuse them, it never sees them.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

from aiefficiency import install

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows launchers and PowerShell only")

CHARACTERS = {
    "LF": "\n", "CRLF": "\r\n", "CR": "\r", "pipe": "|", "amp": "&", "caret": "^", "percent": "%", "env": "%AIEFF_TEST_VAR%",
    "dquote": '"', "lt": "<", "gt": ">", "space": " ", "bang": "!", "paren": "()", "semicolon": ";", "comma": ",", "equals": "=",
}
FORMS = {"bare": "x{c}y", "spaced": "x{c}y z"}
LINE_BREAKS = {"LF", "CRLF", "CR"}
# aieff.cmd only: (character, form) pairs that cmd.exe corrupts and that no batch code can refuse.
BATCH_CORRUPTS = {(name, "bare") for name in ("pipe", "amp", "caret", "env", "dquote", "lt", "gt")} | {
    ("env", "spaced"), ("dquote", "spaced")}
PROBE = "import json, sys\nsys.stdout.write('ARGV=' + json.dumps(sys.argv[1:]) + '\\n')\n"
SCRIPT = ("$a = $env:LT_ARG; "
          "if ($env:LT_LAUNCHER) { & $env:LT_LAUNCHER run --force -- $env:LT_PYTHON $env:LT_PROBE $a } "
          "else { & $env:LT_PYTHON $env:LT_PROBE $a }; exit $LASTEXITCODE")


def _argv(stdout: str):
    for line in stdout.splitlines():
        if line.startswith("ARGV="):
            return json.loads(line[5:])
    return None


def _call(shell, launcher, probe, argument, project, home):
    env = {**os.environ, "AIEFF_HOME": str(home), "AIEFF_TEST_VAR": "EXPANDED", "LT_ARG": argument,
           "LT_LAUNCHER": launcher, "LT_PYTHON": sys.executable, "LT_PROBE": str(probe)}
    args = [shell, "-NoProfile", "-NonInteractive", "-Command", SCRIPT]
    return subprocess.run(args, cwd=project, env=env, capture_output=True, text=True, timeout=60, check=False)


@pytest.mark.parametrize("launcher_suffix", [".exe", ".cmd"])
@pytest.mark.parametrize("shell_name", ["powershell", "pwsh"])
def test_launcher_forwards_each_character_or_refuses(shell_name, launcher_suffix, project, tmp_path, isolated_state):
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is unavailable")
    install.deploy()
    launcher = install.CLI_LAUNCHER.with_suffix(launcher_suffix)
    if not launcher.exists():
        pytest.skip(f"{launcher.name} is not installed (bin/launcher/aieff_launcher.exe missing)")
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE, encoding="utf-8")
    corrupt, unexpected = [], []
    for name, char in CHARACTERS.items():
        for form, pattern in FORMS.items():
            argument = pattern.format(c=char)
            direct = _argv(_call(shell, "", probe, argument, project, tmp_path).stdout)
            result = _call(shell, str(launcher), probe, argument, project, tmp_path)
            got = _argv(result.stdout)
            if got == direct:
                continue
            if result.returncode == 2 and got is None:
                continue  # refused before the check ran
            corrupt.append((name, form))
            if launcher_suffix == ".exe" or name in LINE_BREAKS or (name, form) not in BATCH_CORRUPTS:
                unexpected.append((name, form, direct, got, result.returncode))
    assert not unexpected, unexpected
    if launcher_suffix == ".cmd":
        assert set(corrupt) <= BATCH_CORRUPTS

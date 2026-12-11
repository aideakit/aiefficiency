"""`aieff run -- python scripts/run_checks.py --full --root <worktree>`
always said "result validity unknown" (the wrapper has no input declaration for the project's own runner) and never
pointed at the receipt the runner wrote itself. A finished run now names the project receipt it is proven to have
written; the validity line is unchanged."""

import json
import os
import re
import subprocess
import sys

import pytest
from conftest import ENTRY
from test_worktree_check_hooks import check_worktree  # noqa: F401 - fixture

RUNNER = '''import json, os, pathlib, sys
from datetime import UTC, datetime

mode = os.environ["FAKE_RUNNER_MODE"]
root = pathlib.Path(next(a for a in sys.argv if a.startswith("--root=")).split("=", 1)[1])
tree = "a" * 40
folder = pathlib.Path(__file__).resolve().parent.parent / "Artifacts" / "receipts"
folder.mkdir(parents=True, exist_ok=True)
now = datetime.now(UTC).isoformat()
path = folder / f"full_{tree}_20261203T010623_000001.json"
if mode != "none":
    data = {"schema": 1, "tree": tree, "copy": str(root if mode != "other" else folder), "mode": "full",
            "verdict": "red" if mode == "red" else "green", "partial": False, "started": now, "finished": now,
            "duration_s": 0, "workers": "off", "options": {"ui": False, "slow_recovery": False},
            "pytest": {"tests": 3, "passed": 3, "failed": 0, "errors": 0, "skipped": 0}}
    path.write_text(json.dumps(data), encoding="utf-8")
print(("RED" if mode == "red" else "GREEN") + f" tree={tree[:7]} full: 3 passed, 0.1s; receipt={path}")
sys.exit(1 if mode == "red" else 0)
'''


def _run(main, target, isolated_state, mode):
    (main / "scripts" / "run_checks.py").write_text(RUNNER, encoding="utf-8")
    # Since the built-in run_checks declaration a project without declarations knows this receipt's validity; the
    # note is tested where it stays unknown (opted out here; also --changed, --python, other declarations).
    for folder in (main, target):
        with (folder / ".aiefficiency.toml").open("a", encoding="utf-8") as f:
            f.write("default_inputs = false\n")  # the last table of the fixture's file is [checks]
    env = {**os.environ, "AIEFF_HOME": str(isolated_state.parent), "FAKE_RUNNER_MODE": mode}
    cmd = [sys.executable, "-I", "-B", str(ENTRY), "run", "--force", "--",
           "python", "scripts/run_checks.py", "--full", f"--root={target}"]
    result = subprocess.run(cmd, cwd=main, env=env, capture_output=True, encoding="utf-8", timeout=60, check=False)
    run_id = re.search(r"check #(\d+)", result.stdout).group(1)
    shown = subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "result", run_id, "--json"], cwd=main, env=env,
                           capture_output=True, encoding="utf-8", timeout=60, check=False)
    return json.loads(shown.stdout), result.stdout


@pytest.mark.parametrize("mode, expected", [
    ("green", "project receipt of this run: GREEN full tree=aaaaaaa; "),
    ("red", "project receipt of this run: RED full tree=aaaaaaa; "),
    ("none", ""),    # the summary line names a receipt the runner never wrote
    ("other", ""),   # a receipt for another worktree than the one the run was pointed at
])
def test_a_run_names_the_project_receipt_it_is_proven_to_have_written(check_worktree, isolated_state, mode, expected):  # noqa: F811
    main, target, _ = check_worktree
    receipt, text = _run(main, target, isolated_state, mode)
    note = receipt["note"]
    if expected:
        assert note.startswith(expected) and note.endswith(".json"), note
        assert "Artifacts" in note and "full_" + "a" * 40 in note
        assert "project receipt of this run" in text
        # "result validity unknown" beside a confirmed GREEN
        # or RED read as if the run's own result were unknown. Only reuse for the current files is unverified.
        assert "result validity unknown" not in text, text
        assert "result confirmed by the project receipt of this run (note below); whether it holds for the current " \
               "files is unverified: complete command inputs were unavailable" in text, text
    else:
        assert "project receipt of this run" not in note
        assert "result validity unknown: complete command inputs were unavailable" in text, text
    assert receipt["validity"]["state"] == "unknown"  # the wrapper's own validity is not changed by the note

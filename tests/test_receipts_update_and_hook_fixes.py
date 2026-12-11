"""Defect audit: receipts that vouched for more than the run saw.

`--input` lifted the refusals of the built-in declaration, pytest configuration above the project root was outside the
snapshot, a wrapper that exits 0 over failed tests was a PASS, and a Git-ignored file the check itself created moved
the receipt to the end state. Each case was reproduced before the fix."""

import os
import subprocess
import sys

from conftest import ENTRY

from aiefficiency import checkrun, config, fingerprint, store
from aiefficiency.verdict import judge

PY = sys.executable


def aieff(*args, cwd):
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE")}
    return subprocess.run([PY, "-I", "-B", str(ENTRY), *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=120, check=False)


def _git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *args], cwd=cwd, check=True, env=env, capture_output=True)


def _snapshot(root, argv, named=()):
    cfg = config.load(str(root))
    return checkrun.snapshot_inputs(str(root), "git", cfg, str(root), checkrun.display_command(list(argv)), tuple(argv),
                                    named=named)[0]


def test_input_flag_keeps_the_refusals_of_the_built_in_declaration(git_project):
    (git_project / "data.txt").write_text("x\n", encoding="utf-8")
    assert checkrun.runner_mode((PY, "-m", "pytest", "-q", "--lf"))[1]
    assert checkrun.runner_mode(("python", "scripts/run_checks.py", "--full", "--force"))[1]
    assert checkrun.runner_mode(("npm", "test", "--", "--watch"))[1]
    assert checkrun.runner_mode((PY, "-m", "pytest", "-q")) == ("pytest", "")
    lf = _snapshot(git_project, (PY, "-m", "pytest", "-q", "--lf"), named=("data.txt",))
    assert lf.value is None and ".pytest_cache" in lf.note
    plain = _snapshot(git_project, (PY, "-m", "pytest", "-q"), named=("data.txt",))
    assert plain.value is not None, "the named input itself still works"


def test_pytest_configuration_above_the_project_root_gives_no_reuse(tmp_path):
    outer = tmp_path / "outer"
    repo = outer / "repo"
    repo.mkdir(parents=True)
    (repo / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "a")
    (outer / "pytest.ini").write_text("[pytest]\naddopts = -k test_a\n", encoding="utf-8")
    fp = _snapshot(repo, (PY, "-m", "pytest", "-q"))
    assert fp.value is None and "outside the project" in fp.note and "pytest.ini" in fp.note
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-q'\n", encoding="utf-8")
    assert _snapshot(repo, (PY, "-m", "pytest", "-q")).value is not None, "its own configuration is found first"
    (repo / "pyproject.toml").write_text("[project]\nname = 'a'\n", encoding="utf-8")
    assert _snapshot(repo, (PY, "-m", "pytest", "-q")).value is None, "own pyproject.toml without a pytest section"
    # An outer pyproject.toml without a pytest section has no options; only a conftest.py beside it counts.
    (repo / "pyproject.toml").unlink()
    (outer / "pytest.ini").unlink()
    (outer / "pyproject.toml").write_text("[project]\nname = 'outer'\n", encoding="utf-8")
    assert _snapshot(repo, (PY, "-m", "pytest", "-q")).value is not None
    (outer / "conftest.py").write_text("\n", encoding="utf-8")
    fp = _snapshot(repo, (PY, "-m", "pytest", "-q"))
    assert fp.value is None and "conftest.py" in fp.note


def test_a_wrapper_exit_zero_over_failed_tests_is_not_a_pass():
    log = "tests/test_a.py .F\nFAILED tests/test_a.py::test_b - assert 1 == 2\n1 failed, 1 passed in 0.08s\n"
    for cmd in ("bash run_tests.sh", "python run.py", "pwsh -File run.ps1"):
        assert judge(cmd, log, 0) == ("unknown", "exit 0, but the output reports failed tests"), cmd
    assert judge("bash run_tests.sh", "FAILED (failures=2)\n", 0)[0] == "unknown"
    assert judge("bash run_tests.sh", "done\n", 0) == ("pass", "exit 0")
    assert judge("bash run_tests.sh", "2 passed in 0.10s\n", 0) == ("pass", "exit 0")


def test_a_new_ignored_file_the_check_created_keeps_the_receipt_on_its_start_state(git_project):
    (git_project / ".gitignore").write_text("gen/\n__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    (git_project / ".aiefficiency.toml").write_text("[gate]\nmin_seconds = 0\n", encoding="utf-8")
    (git_project / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (git_project / "test_gen.py").write_text(
        "import os\n\n\ndef test_writes_its_cache():\n    os.makedirs('gen', exist_ok=True)\n"
        "    open('gen/cache.txt', 'w').write('v1')\n", encoding="utf-8")
    _git(git_project, "add", ".")
    _git(git_project, "commit", "-q", "-m", "ignore gen")
    first = aieff("run", "--", PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", cwd=git_project)
    assert "check #1: PASSED" in first.stdout, first.stdout + first.stderr
    con = store.connect()
    try:
        row = con.execute("SELECT fp_pre, fp_post, note FROM runs WHERE id=1").fetchone()
    finally:
        con.close()
    assert row["fp_pre"] != row["fp_post"] and "files the check itself created: gen/cache.txt" in row["note"]
    second = aieff("run", "--", PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", cwd=git_project)
    assert "not run again" not in second.stdout and "check #2: PASSED" in second.stdout, second.stdout
    assert fingerprint.BUILD_OUTPUT_DIRS, "build output keeps its own rule (test_p1_inputs_measure_own_writes)"


def test_ignored_inputs_get_their_budget_after_a_slow_git_status(git_project, monkeypatch):
    """The budget of the Git-ignored walk began before `git status` and ran out in slow copies."""
    import time

    (git_project / ".gitignore").write_text("local.cfg\n", encoding="utf-8")
    (git_project / "local.cfg").write_text("x = 1\n", encoding="utf-8")
    real = fingerprint._git
    monkeypatch.setattr(fingerprint, "IGNORED_BUDGET_S", 0.3)  # the release value (the suite raises it to 30 s)

    def slow_status(root, *args, **kw):
        if args[:1] == ("status",):
            time.sleep(0.4)  # slow copies of a large project: 0.43-0.54 s
        return real(root, *args, **kw)

    monkeypatch.setattr(fingerprint, "_git", slow_status)
    fp = fingerprint.compute(str(git_project), "git", ())
    assert fp.value is not None and fp.git_ignored_complete and "local.cfg" in fp.git_ignored


def test_a_named_input_over_the_content_limit_is_compared_by_size_and_times(tmp_path, monkeypatch):
    """A named file over MAX_BYTES was never hashed, so its receipts stayed unknown."""
    monkeypatch.setattr(fingerprint, "MAX_BYTES", 64)
    big = tmp_path / "pinned.exe"
    big.write_bytes(b"x" * 100)
    first, why = fingerprint.named_digest((str(big),))
    assert first and not why
    assert fingerprint.named_digest((str(big),))[0] == first
    big.write_bytes(b"y" * 101)
    assert fingerprint.named_digest((str(big),))[0] not in ("", first)


def test_an_agent_worktree_inside_the_project_is_not_an_input(git_project):
    r"""Two untracked worktrees in the project's .worktrees folder made every snapshot of the main checkout
    unknown ("nested repository contents are not covered"), so no receipt there held. An agent's worktree under an
    agent folder is never an input of the enclosing project; any other nested repository still is."""
    before = fingerprint.compute(str(git_project), "git", ())
    for folder in (".worktrees/fix-a", ".claude/worktrees/agent-1"):
        nested = git_project / folder
        nested.mkdir(parents=True)
        (nested / "mod.py").write_text("X = 2\n", encoding="utf-8")
        _git(nested, "init", "-q")
        _git(nested, "add", ".")
        _git(nested, "commit", "-q", "-m", "nested")
    fp = fingerprint.compute(str(git_project), "git", ())
    assert fp.value is not None, fp.note
    assert fp.value == before.value, "the agent worktrees change nothing in the snapshot"
    vendor = git_project / "vendor" / "lib"
    vendor.mkdir(parents=True)
    (vendor / "a.py").write_text("A = 1\n", encoding="utf-8")
    _git(vendor, "init", "-q")
    _git(vendor, "add", ".")
    _git(vendor, "commit", "-q", "-m", "vendored")
    other = fingerprint.compute(str(git_project), "git", ())
    assert other.value is None and "nested repository" in other.note

"""Independent reviews of release 1.5.2 (02.12.2026, Claude and Codex), stream A of release 1.5.3.
V-3 (Claude P0-1..P0-3, P0-7; Codex P0.3, P0.4): a Git-ignored input deleted, copied in with an old time, changed while the
     check ran or changed below the first level of an ignored folder left the hold in place.
V-2 (Claude P0-4; Codex P0.2, P3.1): pytest's ini in the folder of a path argument, above the project root or named by
     an attached -cFILE was not read; a --lf in a comment turned route (a) off.
V-4 (Claude P0-5, P0-6; Codex P0.5, P0.6): a base interpreter's .pth, UV_PROJECT_ENVIRONMENT, an executed .pth line,
     Cargo [patch] and workspace members, UV_WORKING_DIR.
P1 (Claude P1, Codex P1.1, P1.2): the ignored and external walks ran past their limits.
Each test failed on 1.5.2 (e9f4ec2) except the marked controls."""

import os
import shutil
import subprocess
import sys
import time

import pytest
from conftest import Agent, denied

from aiefficiency import checkrun, fingerprint, store

CMD = "python -m pytest -q"
PASS = "....\n============================== 3 passed in 20.01s ==============================\n"
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}


def git(p, *args):
    return subprocess.run(["git", *args], cwd=p, check=True, env=GIT_ENV, capture_output=True)


def _ignore(project, *patterns):
    (project / ".gitignore").write_text("".join(p + "\n" for p in patterns), encoding="utf-8")
    git(project, "add", ".gitignore")
    git(project, "commit", "-q", "-m", "ignore")


def _commit(project, *names):
    git(project, "add", *names)
    git(project, "commit", "-q", "-m", "c")


def _passed(project, cmd=CMD):
    Agent(project).run(cmd, stdout=PASS, duration_ms=20000)


def _held(project, cmd=CMD):
    return denied(Agent(project).pre(cmd)[0])


def _validity(run_id=1):
    con = store.connect()
    try:
        return checkrun.validity(con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    finally:
        con.close()


def _old(path, seconds=3600):
    t = time.time() - seconds
    os.utime(path, (t, t))


def _later(path, text):
    time.sleep(0.02)
    path.write_text(text, encoding="utf-8")
    t = time.time() + 1
    os.utime(path, (t, t))


# --- V-3: Git-ignored inputs -------------------------------------------------------------------------------------------

def test_deleted_ignored_file_lifts_the_hold(git_project):
    _ignore(git_project, "local.cfg")
    cfg = git_project / "local.cfg"
    cfg.write_text("mode=a\n", encoding="utf-8")
    _passed(git_project)
    assert _held(git_project)  # control
    cfg.unlink()
    assert not _held(git_project), _validity()
    v = _validity()
    assert v["state"] == "changed_since" and "Git-ignored" in v["detail"], v


def test_deleted_ignored_file_in_a_tracked_folder_lifts_the_hold(git_project):
    (git_project / "tests").mkdir()
    (git_project / "tests" / "keep.txt").write_text("k\n", encoding="utf-8")
    _ignore(git_project, "tests/local_fixture.json")
    _commit(git_project, "tests/keep.txt")
    fx = git_project / "tests" / "local_fixture.json"
    fx.write_text('{"a": 1}', encoding="utf-8")
    _passed(git_project)
    fx.unlink()
    assert not _held(git_project), _validity()


def test_ignored_file_replaced_by_an_older_copy_lifts_the_hold(git_project, tmp_path):
    _ignore(git_project, "local.cfg")
    cfg = git_project / "local.cfg"
    cfg.write_text("mode=a\n", encoding="utf-8")
    backup = tmp_path / "backup.cfg"
    backup.write_text("mode=bbbbbbbb\n", encoding="utf-8")
    _old(backup)
    _passed(git_project)
    shutil.copy2(backup, cfg)  # Copy-Item and cp -p keep the source time
    assert not _held(git_project), _validity()


def test_ignored_file_copied_in_with_an_old_time_lifts_the_hold(git_project, tmp_path):
    _ignore(git_project, "local.cfg")
    src = tmp_path / "template.cfg"
    src.write_text("mode=b\n", encoding="utf-8")
    _old(src)
    _passed(git_project)
    shutil.copy2(src, git_project / "local.cfg")
    assert not _held(git_project), _validity()


def test_file_deep_in_an_ignored_folder_changed_in_place_lifts_the_hold(git_project):
    _ignore(git_project, "data/")
    sample = git_project / "data" / "golden" / "expected.json"
    sample.parent.mkdir(parents=True)
    sample.write_text('{"v": 1}', encoding="utf-8")
    _passed(git_project)
    _later(sample, '{"v": 2}')
    assert not _held(git_project), _validity()


def test_ignored_input_changed_during_the_run_is_not_held(git_project):
    _ignore(git_project, "local.cfg")
    cfg = git_project / "local.cfg"
    cfg.write_text("mode=a\n", encoding="utf-8")
    a = Agent(git_project)
    a.pre(CMD)
    cfg.write_text("mode=bb\n", encoding="utf-8")
    a.post(CMD, stdout=PASS, duration_ms=20000)
    assert not _held(git_project), _validity()


def test_known_run_outputs_written_during_the_run_keep_the_receipt(git_project):
    """Control: coverage data and test reports the run writes into ignored places are no inputs."""
    _ignore(git_project, ".coverage", "reports/", ".hypothesis/")
    (git_project / "reports").mkdir()
    a = Agent(git_project)
    a.pre(CMD)
    (git_project / ".coverage").write_text("x", encoding="utf-8")
    (git_project / "reports" / "junit-1.xml").write_text("<x/>", encoding="utf-8")
    (git_project / ".hypothesis" / "examples").mkdir(parents=True)
    a.post(CMD, stdout=PASS, duration_ms=20000)
    assert _held(git_project), _validity()


def test_ignored_changes_names_the_files_of_one_run():
    before, after = fingerprint.Fingerprint("r", "git", "v"), fingerprint.Fingerprint("r", "git", "v")
    before.git_ignored = {"out": (-1, 0), "out/a.txt": (1, 5), "local.cfg": (3, 7)}
    after.git_ignored = {"out": (-1, 0), "out/a.txt": (2, 9), "out/b.txt": (1, 9), "local.cfg": (3, 7)}
    assert checkrun.ignored_changes(before, after) == ["out/a.txt", "out/b.txt"]


def test_ignored_scan_stops_at_its_entry_limit(git_project, monkeypatch):
    """P1: the walk stops at the limit instead of listing the whole folder; the value of route (a) is then unknown."""
    monkeypatch.setattr(fingerprint, "MAX_GIT_IGNORED", 50)
    _ignore(git_project, "big/")
    (git_project / "big").mkdir()
    for i in range(400):
        (git_project / "big" / f"f{i}.bin").write_bytes(b"x")
    fp = fingerprint.compute(str(git_project), "git")
    assert not fp.git_ignored_complete and len(fp.git_ignored) <= 50
    _passed(git_project)
    assert not _held(git_project)
    assert "too many Git-ignored entries" in _validity()["detail"]


def test_ignored_scan_stops_at_its_time_budget(git_project, monkeypatch):
    monkeypatch.setattr(fingerprint, "IGNORED_BUDGET_S", -1.0)
    _ignore(git_project, "local.cfg")
    (git_project / "local.cfg").write_text("a", encoding="utf-8")
    assert not fingerprint.compute(str(git_project), "git").git_ignored_complete


def test_project_without_ignored_inputs_keeps_the_plain_value(git_project):
    """Control: a value without ignored inputs is the snapshot itself, so 1.5.2 receipts of such projects still hold."""
    fp = fingerprint.compute(str(git_project), "git")
    cfg = checkrun.config.load(str(git_project))
    got, _ = checkrun.snapshot_inputs(str(git_project), "git", cfg, str(git_project), CMD)
    assert got.value == fp.value


# --- V-2: where pytest takes addopts from -----------------------------------------------------------------------------

def test_ini_in_the_folder_of_a_path_argument_is_read(git_project):
    sub = git_project / "tests" / "integration"
    sub.mkdir(parents=True)
    (sub / "pytest.ini").write_text("[pytest]\naddopts = --lf\n", encoding="utf-8")
    (sub / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    _commit(git_project, "tests")
    cmd = CMD + " tests/integration/test_x.py::test_x"
    _passed(git_project, cmd)
    assert not _held(git_project, cmd), _validity()


def test_ini_above_the_project_root_is_read(git_project):
    parent_ini = git_project.parent / "pytest.ini"
    parent_ini.write_text("[pytest]\naddopts = --lf\n", encoding="utf-8")
    _passed(git_project)
    assert not _held(git_project), _validity()


def test_attached_c_option_names_the_ini(git_project):
    (git_project / "ci").mkdir()
    (git_project / "ci" / "lf.ini").write_text("[pytest]\naddopts = --lf\n", encoding="utf-8")
    root = str(git_project)
    assert checkrun._pytest_reads_cache(("python", "-m", "pytest", "-c", "ci/lf.ini"), "pytest", root, root)  # control
    assert checkrun._pytest_reads_cache(("python", "-m", "pytest", "-cci/lf.ini"), "pytest", root, root)


def test_option_in_a_comment_keeps_route_a(git_project):
    (git_project / "pytest.ini").write_text("[pytest]\n# --lf selects failures; this project runs all.\naddopts = -q\n",
                                            encoding="utf-8")
    _commit(git_project, "pytest.ini")
    root = str(git_project)
    assert checkrun._pytest_reads_cache(("python", "-m", "pytest"), "pytest", root, root) == ""
    _passed(git_project)
    assert _held(git_project), _validity()


# --- V-4: sources outside the project ---------------------------------------------------------------------------------

def _signature(argv, root):
    return fingerprint.env_signature(" ".join(argv), str(root), str(root), argv)


def _sibling(tmp_path):
    ext = tmp_path / "sibling"
    ext.mkdir()
    (ext / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
    return ext


def test_pth_of_a_base_interpreter_is_followed(tmp_path):
    base = tmp_path / "pybase"
    site = base / "Lib" / "site-packages"
    site.mkdir(parents=True)
    py = base / "python.exe"
    py.write_bytes(b"MZ fake interpreter")
    ext = _sibling(tmp_path)
    (site / "_sib.pth").write_text(str(ext) + "\n", encoding="utf-8")
    root = tmp_path / "proj"
    root.mkdir()
    argv = (str(py), "-m", "pytest", "-q")
    first = _signature(argv, root)
    _later(ext / "lib.py", "VALUE = 2\n")
    assert first and first != _signature(argv, root)


@pytest.mark.skipif(not shutil.which("uv"), reason="uv is absent")
def test_uv_project_environment_is_the_environment_of_uv(tmp_path, monkeypatch):
    venv = tmp_path / "venvs" / "proj"
    site = venv / "Lib" / "site-packages"
    site.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    ext = _sibling(tmp_path)
    (site / "_sib.pth").write_text(str(ext) + "\n", encoding="utf-8")
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(venv))
    argv = ("uv", "run", "pytest", "-q")
    first = _signature(argv, root)
    _later(ext / "lib.py", "VALUE = 2\n")
    assert first and first != _signature(argv, root)


def test_executed_pth_line_with_a_literal_folder_is_followed(tmp_path):
    root = tmp_path / "proj"
    venv = root / ".venv"
    site = venv / "Lib" / "site-packages"
    site.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    ext = _sibling(tmp_path)
    (site / "review_editable.pth").write_text(f"import sys; sys.path.append({str(ext)!r})\n", encoding="utf-8")
    (site / "distutils-precedence.pth").write_text("import os; var = 'X'; enabled = os.environ.get(var, 'local')\n",
                                                   encoding="utf-8")
    assert fingerprint._python_external_dirs(str(site), str(root), str(venv)) == {os.path.realpath(ext)}


def test_cargo_workspace_member_path_dependency(tmp_path):
    root = tmp_path / "proj"
    member = root / "crates" / "a"
    member.mkdir(parents=True)
    ext = tmp_path / "extlib"
    ext.mkdir()
    (root / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/*"]\n', encoding="utf-8")
    (member / "Cargo.toml").write_text('[package]\nname = "a"\n\n[dependencies]\nextlib = { path = "../../../extlib" }\n',
                                       encoding="utf-8")
    assert [os.path.normcase(p) for p in fingerprint._cargo_external_dirs(str(root))] == [os.path.normcase(str(ext))]


def test_cargo_patch_path_outside_the_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    ext = tmp_path / "serde_fork"
    ext.mkdir()
    (root / "Cargo.toml").write_text('[package]\nname = "p"\n\n[dependencies]\nserde = "1"\n\n'
                                     '[patch.crates-io]\nserde = { path = "../serde_fork" }\n', encoding="utf-8")
    assert [os.path.normcase(p) for p in fingerprint._cargo_external_dirs(str(root))] == [os.path.normcase(str(ext))]


@pytest.mark.parametrize("name", ["UV_WORKING_DIR", "UV_PROJECT"])
def test_uv_run_for_another_folder_gets_no_builtin_declaration(git_project, monkeypatch, name):
    cfg = checkrun.config.load(str(git_project))
    argv = ("uv", "run", "pytest", "-q")
    assert checkrun._default_inputs(cfg, argv) is not None  # control
    monkeypatch.setenv(name, str(git_project.parent))
    assert checkrun._default_inputs(cfg, argv) is None


def test_external_walk_counts_folders_and_shares_one_budget(tmp_path, monkeypatch):
    """P1: empty folders count against the limit, and the deadline is checked per folder."""
    ext = tmp_path / "many"
    for i in range(30):
        (ext / f"d{i}").mkdir(parents=True)
    monkeypatch.setattr(fingerprint, "EXTERNAL_MAX_FILES", 10)
    assert fingerprint._tree_stat_digest(str(ext)) is None
    monkeypatch.setattr(fingerprint, "EXTERNAL_MAX_FILES", 5000)
    assert fingerprint._tree_stat_digest(str(ext), time.perf_counter() - 1) is None
    assert fingerprint._tree_stat_digest(str(ext)) is not None  # control


def test_large_ignored_folder_counts_by_its_first_level(git_project, monkeypatch):
    """A folder past IGNORED_FOLDER_WALK entries is compared by its first level: a file there or a sub-folder change
    is seen, the route stays on (cost: 3 of 7 real projects passed the limit with a full walk)."""
    monkeypatch.setattr(fingerprint, "IGNORED_FOLDER_WALK", 5)
    _ignore(git_project, "big/")
    deep = git_project / "big" / "sub"
    deep.mkdir(parents=True)
    for i in range(10):
        (deep / f"f{i}.bin").write_bytes(b"x")
    top = git_project / "big" / "settings.json"
    top.write_text("{}", encoding="utf-8")
    fp = fingerprint.compute(str(git_project), "git")
    assert fp.git_ignored_complete and "big/settings.json" in fp.git_ignored and "big/sub/f1.bin" not in fp.git_ignored
    _passed(git_project)
    assert _held(git_project)  # control
    _later(top, '{"a": 1}')
    assert not _held(git_project), _validity()


def test_aiefficiency_state_inside_the_project_is_no_input(git_project, monkeypatch):
    """AIEFFICIENCY's own database (C:/Tools/AIEFFICIENCY/state) changes at every hook: never an input of a check there."""
    monkeypatch.setenv("AIEFF_STATE_DIR", str(git_project / "state"))
    _ignore(git_project, "state/")
    _passed(git_project)
    assert _held(git_project), _validity()


# --- Codex P3.2: a windowed receipt of a Claude shell is checked again by aieff result --------------------------------

@pytest.mark.parametrize("tool,window", [("PowerShell", " | Select-Object -Last 5"), ("Bash", " 2>&1 | tail -5")])
def test_fresh_windowed_receipt_of_a_claude_shell_has_a_known_validity(git_project, tool, window):
    a = Agent(git_project)
    a.pre(CMD + window, tool=tool)
    a.post(CMD + window, stdout=PASS, duration_ms=20000, tool=tool)
    assert _validity()["state"] == "holds", _validity()
    assert _held(git_project)


def test_window_of_the_other_shell_family_stays_unknown(git_project):
    """Control: Select-Object in Git Bash failed (exit 127); its identity keeps the window, so no family gives it back."""
    a = Agent(git_project)
    a.pre(CMD + " | Select-Object -Last 5", tool="Bash")
    a.post(CMD + " | Select-Object -Last 5", stdout="bash: Select-Object: command not found", exit_code=127,
           duration_ms=20000, tool="Bash")
    assert _validity()["state"] != "holds", _validity()
    assert not _held(git_project)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))

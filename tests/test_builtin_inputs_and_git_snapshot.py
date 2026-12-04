"""Independent review of 1.5.0-1.5.1 (02.12.2026), stream A of release 1.5.2: built-in inputs and the Git snapshot.
V-1: aieff result in an agent shell disagreed with the hook (PYTHONIOENCODING, added by the Claude Code PowerShell tool,
     was a built-in input the hook process never has); a changed input is now named.
V-2: pytest modes that read .pytest_cache (--lf through PYTEST_ADDOPTS, -o addopts or ini addopts, --sw-reset) were held.
V-3: a Git-ignored file the tests read (local.cfg) or an unignored node_modules file was outside the snapshot.
V-4: a sibling package installed editable, the uv env file, PYTHONINTMAXSTRDIGITS were outside the inputs.
V-5: GIT_WORK_TREE pointing elsewhere let Git status of another tree certify this one.
Each test failed on 1.5.1 (d9a88b6) except the marked controls."""

import os
import subprocess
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


def _passed(project, cmd=CMD):
    a = Agent(project)
    a.run(cmd, stdout=PASS, duration_ms=20000)
    return a


def _later(path, text):
    """Write after the receipt ended, with a visibly newer time."""
    time.sleep(0.02)
    path.write_text(text, encoding="utf-8")
    t = time.time() + 1
    os.utime(path, (t, t))


def _validity(run_id=1):
    con = store.connect()
    try:
        return checkrun.validity(con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    finally:
        con.close()


# --- V-1 -------------------------------------------------------------------------------------------------------------

def test_pythonioencoding_of_an_agent_shell_does_not_void_a_hook_receipt(git_project, monkeypatch):
    monkeypatch.setenv("PYTHONUTF8", "1")  # the user setting on this machine; the PowerShell value is its default (1.5.4)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    _passed(git_project)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8:surrogateescape")  # the Claude Code PowerShell tool sets it
    assert _validity()["state"] == "holds", _validity()
    assert denied(Agent(git_project).pre(CMD)[0])


def test_result_names_the_variable_that_changed(git_project, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    _passed(git_project)
    monkeypatch.setenv("PYTHONPATH", "x")
    v = _validity()
    assert v["state"] == "env_changed" and "PYTHONPATH" in v["detail"], v


# --- V-2 -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("opt", ["--sw-reset", "--stepwise-reset"])
def test_stepwise_reset_is_stateful(opt):
    assert checkrun.default_runner(("python", "-m", "pytest", "-q", opt)) is None


@pytest.mark.parametrize("words", [("-o", "addopts=--lf"), ("-oaddopts=--sw",), ("--override-ini=addopts=-x --ff",)])
def test_stateful_option_inside_an_override_value_is_stateful(words):
    assert checkrun.default_runner(("python", "-m", "pytest", "-q", *words)) is None
    assert checkrun.default_runner(("uv", "run", "pytest", *words)) is None


def test_stateful_option_in_pytest_addopts_is_not_held(git_project, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "--lf")
    _passed(git_project)
    out, _ = Agent(git_project).pre(CMD)
    assert not denied(out), out
    v = _validity()
    assert v["state"] == "unknown" and "PYTEST_ADDOPTS" in v["detail"], v


@pytest.mark.parametrize("name,text", [("pytest.ini", "[pytest]\naddopts = --lf\n"),
                                       ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = [\"-q\", \"--sw\"]\n")])
def test_stateful_option_in_ini_addopts_is_not_held(git_project, name, text):
    (git_project / name).write_text(text, encoding="utf-8")
    git(git_project, "add", name)
    git(git_project, "commit", "-q", "-m", "ini")
    _passed(git_project)
    assert not denied(Agent(git_project).pre(CMD)[0])
    root = str(git_project)
    assert checkrun._pytest_reads_cache(("uv", "run", "pytest", "-q"), "uv", root, root)
    assert not checkrun._pytest_reads_cache(("uv", "run", "python", "-m", "unittest"), "uv", root, root)


def test_cache_rewritten_by_a_plain_run_keeps_the_receipt(git_project):
    """Control: without a cache-reading mode, a pass after a failure rewrites lastfailed and still holds."""
    lf = git_project / ".pytest_cache" / "v" / "cache" / "lastfailed"
    lf.parent.mkdir(parents=True)
    lf.write_text('{"test_x.py::test_a": true}', encoding="utf-8")
    a = Agent(git_project)
    a.pre(CMD)
    lf.write_text("{}", encoding="utf-8")
    a.post(CMD, stdout=PASS, duration_ms=20000)
    assert denied(Agent(git_project).pre(CMD)[0])


# --- V-3 -------------------------------------------------------------------------------------------------------------

def _ignore(project, *patterns):
    (project / ".gitignore").write_text("".join(p + "\n" for p in patterns), encoding="utf-8")
    git(project, "add", ".gitignore")
    git(project, "commit", "-q", "-m", "ignore")


def test_git_ignored_file_changed_after_the_run_lifts_the_hold(git_project):
    _ignore(git_project, "local.cfg")
    cfg = git_project / "local.cfg"
    cfg.write_text("mode=a\n", encoding="utf-8")
    _passed(git_project)
    assert denied(Agent(git_project).pre(CMD)[0])  # control
    _later(cfg, "mode=b\n")
    out, _ = Agent(git_project).pre(CMD)
    assert not denied(out), out
    v = _validity()
    assert v["state"] == "changed_since" and "local.cfg" in v["detail"], v


def test_file_in_a_git_ignored_folder_changed_after_the_run_lifts_the_hold(git_project):
    _ignore(git_project, "data/")
    (git_project / "data").mkdir()
    sample = git_project / "data" / "sample.csv"
    sample.write_text("a\n", encoding="utf-8")
    _passed(git_project)
    _later(sample, "b\n")
    assert not denied(Agent(git_project).pre(CMD)[0])


def test_git_ignored_file_written_during_the_run_keeps_the_receipt(git_project):
    """Control: a report the run itself writes (coverage, junit) is older than the receipt's end."""
    _ignore(git_project, ".coverage")
    a = Agent(git_project)
    a.pre(CMD)
    (git_project / ".coverage").write_text("x", encoding="utf-8")
    a.post(CMD, stdout=PASS, duration_ms=20000)
    assert denied(Agent(git_project).pre(CMD)[0])


@pytest.mark.parametrize("rel", ["app.log", ".venv/lib/x.py", "build/__pycache__/m.pyc", ".claude/settings.local.json"])
def test_ignored_journals_caches_and_agent_folders_keep_the_hold(git_project, rel):
    """Control: logs, dependency and cache folders, agent settings are not inputs of a test run."""
    _ignore(git_project, "*.log", ".venv/", "build/", ".claude/")
    path = git_project / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("a\n", encoding="utf-8")
    _passed(git_project)
    _later(path, "b\n")
    assert denied(Agent(git_project).pre(CMD)[0])


def test_ignored_check_output_listed_in_fingerprint_ignore_keeps_the_hold(git_project):
    """Control: a project names the outputs of its checks in [fingerprint] ignore; a later write there is no input."""
    (git_project / ".aiefficiency.toml").write_text('[fingerprint]\nignore = ["receipts/*.json"]\n', encoding="utf-8")
    git(git_project, "add", ".aiefficiency.toml")
    _ignore(git_project, "receipts/")
    (git_project / "receipts").mkdir()
    out = git_project / "receipts" / "r1.json"
    out.write_text("{}", encoding="utf-8")
    _passed(git_project)
    _later(out, '{"x": 1}')
    assert denied(Agent(git_project).pre(CMD)[0])


def test_declared_inputs_do_not_check_ignored_files(git_project):
    """Control: an explicit [[checks.inputs]] declaration names its inputs; the ignored-file check is route (a) only."""
    from conftest import declare_inputs

    declare_inputs(git_project, ["python", "-m", "pytest", "-q"])
    git(git_project, "add", "-A")
    git(git_project, "commit", "-q", "-m", "declare")
    _ignore(git_project, "local.cfg")
    cfg = git_project / "local.cfg"
    cfg.write_text("mode=a\n", encoding="utf-8")
    _passed(git_project)
    _later(cfg, "mode=b\n")
    assert denied(Agent(git_project).pre(CMD)[0])


def test_unignored_node_modules_file_is_in_the_snapshot(git_project):
    dep = git_project / "node_modules" / "local-mod" / "index.js"
    dep.parent.mkdir(parents=True)
    dep.write_text("module.exports = 1;\n", encoding="utf-8")
    before = fingerprint.compute(str(git_project), "git")
    dep.write_text("module.exports = 2;\n", encoding="utf-8")
    after = fingerprint.compute(str(git_project), "git")
    assert before.value and after.value != before.value


def test_untracked_bytecode_stays_outside_the_snapshot(git_project):
    """Control for N-3: a first run that writes __pycache__ keeps its receipt."""
    before = fingerprint.compute(str(git_project), "git")
    pyc = git_project / "__pycache__" / "mod.cpython-313.pyc"
    pyc.parent.mkdir()
    pyc.write_bytes(b"\0")
    assert fingerprint.compute(str(git_project), "git").value == before.value


# --- V-4 -------------------------------------------------------------------------------------------------------------

def _venv(root):
    venv = root / ".venv"
    scripts, site = venv / "Scripts", venv / "Lib" / "site-packages"
    scripts.mkdir(parents=True)
    site.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    (scripts / "python.exe").write_bytes(b"MZ fake interpreter")
    return scripts / "python.exe", site


def _sig(py, root):
    argv = (str(py), "-m", "pytest", "-q")
    return fingerprint.env_signature(" ".join(argv), str(root), str(root), argv)


def test_pth_path_outside_the_project_is_part_of_the_environment(tmp_path):
    root = tmp_path / "proj"
    py, site = _venv(root)
    ext = tmp_path / "sibling_lib"
    ext.mkdir()
    (ext / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
    (site / "_sibling.pth").write_text("# comment\nimport os\n" + str(ext) + "\n", encoding="utf-8")
    first = _sig(py, root)
    _later(ext / "lib.py", "VALUE = 2\n")
    assert first and first != _sig(py, root)


def test_editable_finder_mapping_outside_the_project_is_part_of_the_environment(tmp_path):
    root = tmp_path / "proj"
    py, site = _venv(root)
    pkg = tmp_path / "sibling" / "src" / "sib"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (site / "__editable__.sib-0.1.pth").write_text("import __editable___sib_0_1_finder; "
                                                    "__editable___sib_0_1_finder.install()\n", encoding="utf-8")
    (site / "__editable___sib_0_1_finder.py").write_text(
        f"import sys\nMAPPING: dict[str, str] = {{'sib': {str(pkg)!r}}}\nNAMESPACES = {{}}\n", encoding="utf-8")
    first = _sig(py, root)
    _later(pkg / "__init__.py", "VALUE = 2\n")
    assert first and first != _sig(py, root)


def test_pth_path_inside_the_project_adds_nothing(tmp_path):
    """Control: uv installs the project itself editable; its sources are in the snapshot already."""
    root = tmp_path / "proj"
    py, site = _venv(root)
    (root / "src").mkdir()
    (root / "src" / "m.py").write_text("X = 1\n", encoding="utf-8")
    (site / "_proj.pth").write_text(str(root / "src") + "\n", encoding="utf-8")
    first = _sig(py, root)
    _later(root / "src" / "m.py", "X = 2\n")
    assert first == _sig(py, root)


@pytest.mark.skipif(os.name != "nt", reason="directory junction")
def test_node_modules_link_outside_the_project_is_part_of_the_environment(tmp_path):
    if not __import__("shutil").which("node"):
        pytest.skip("node is absent")
    root = tmp_path / "proj"
    (root / "node_modules").mkdir(parents=True)
    ext = tmp_path / "local-lib"
    ext.mkdir()
    (ext / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "node_modules" / "local-lib"), str(ext)],
                   check=True, capture_output=True)
    argv = ("node", "--test")
    first = fingerprint.env_signature("node --test", str(root), str(root), argv)
    _later(ext / "index.js", "module.exports = 2;\n")
    assert first and first != fingerprint.env_signature("node --test", str(root), str(root), argv)


def test_cargo_path_dependency_outside_the_project_is_found(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    lib = tmp_path / "lib"
    lib.mkdir()
    (root / "Cargo.toml").write_text('[package]\nname = "p"\n\n[dependencies]\nlib = { path = "../lib" }\n'
                                     'inner = { path = "inner" }\n', encoding="utf-8")
    (root / "inner").mkdir()
    found = fingerprint._cargo_external_dirs(str(root))
    assert [os.path.normcase(p) for p in found] == [os.path.normcase(str(lib))]


def test_python_int_digit_limit_is_a_builtin_input(git_project, monkeypatch):
    monkeypatch.setenv("PYTHONINTMAXSTRDIGITS", "0")
    _passed(git_project)
    monkeypatch.setenv("PYTHONINTMAXSTRDIGITS", "640")
    assert not denied(Agent(git_project).pre(CMD)[0])


def test_uv_env_file_contents_are_a_builtin_input(git_project, monkeypatch):
    if not __import__("shutil").which("uv"):
        pytest.skip("uv is absent")
    cmd = "uv run --no-sync pytest -q"
    _ignore(git_project, "runner.env")
    env_file = git_project / "runner.env"
    env_file.write_text("FIXTURE_MODE=pass\n", encoding="utf-8")
    monkeypatch.setenv("UV_ENV_FILE", "runner.env")
    _passed(git_project, cmd)
    assert denied(Agent(git_project).pre(cmd)[0])  # control
    _later(env_file, "FIXTURE_MODE=fail\n")
    assert not denied(Agent(git_project).pre(cmd)[0])


# --- V-5 -------------------------------------------------------------------------------------------------------------

def test_git_work_tree_elsewhere_gives_no_snapshot(git_project, monkeypatch, tmp_path):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    monkeypatch.setenv("GIT_WORK_TREE", str(mirror))
    fp = fingerprint.compute(str(git_project), "git")
    assert fp.value is None and "GIT_WORK_TREE" in fp.note


def test_git_work_tree_naming_the_root_keeps_the_snapshot(git_project, monkeypatch):
    """Control."""
    monkeypatch.setenv("GIT_WORK_TREE", str(git_project))
    assert fingerprint.compute(str(git_project), "git").value

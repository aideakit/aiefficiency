"""`aieff run --input`, the scan budget, outcome beside validity, the measurement result line, and paths written
by the check itself (they are not a change during the run)."""

import json
import os
import subprocess
import sys

import pytest
from conftest import ENTRY, declare_inputs

PY = sys.executable
PROBE = [PY, "-c", "print('probe done')"]


def aieff(*args, cwd, timeout=120):
    env = {**os.environ}
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CLAUDECODE", None)
    return subprocess.run([PY, "-I", "-B", str(ENTRY), *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=timeout, check=False)


def rows():
    from aiefficiency import store

    con = store.connect()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY id")]
    finally:
        con.close()


def no_min_seconds(project):
    with (project / ".aiefficiency.toml").open("a", encoding="utf-8") as f:
        f.write("[gate]\nmin_seconds = 0\n")


@pytest.fixture
def probe_project(git_project):
    (git_project / ".gitignore").write_text("Artifacts/\nTemp/\n", encoding="utf-8")
    (git_project / "Artifacts").mkdir()
    (git_project / "Artifacts" / "window.json").write_text('{"a": 1}', encoding="utf-8")
    return git_project


# --- B7: aieff run --input ---------------------------------------------------------------------------------------

def test_input_in_an_ignored_folder_makes_validity_known(probe_project):
    without = aieff("run", "--", *PROBE, cwd=probe_project)
    assert "validity unknown" in without.stdout or "unverified" in without.stdout
    res = aieff("run", "--input", "Artifacts/window.json", "--", *PROBE, cwd=probe_project)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "HOLDS for the current files" in res.stdout, res.stdout


def test_input_outside_the_project_is_hashed_too(probe_project, tmp_path):
    stand = tmp_path / "stand"
    stand.mkdir()
    (stand / "data.txt").write_text("v1", encoding="utf-8")
    res = aieff("run", "--input", str(stand / "data.txt"), "--", *PROBE, cwd=probe_project)
    assert "HOLDS for the current files" in res.stdout, res.stdout
    (stand / "data.txt").write_text("v2", encoding="utf-8")
    after = aieff("result", "1", "--json", cwd=probe_project)
    state = json.loads(after.stdout)["validity"]
    assert state["state"] == "env_changed" and "named input" in state["detail"], state


def test_input_folder_is_hashed_over_its_files(probe_project):
    res = aieff("run", "--input", "Artifacts", "--", *PROBE, cwd=probe_project)
    assert "HOLDS for the current files" in res.stdout, res.stdout
    (probe_project / "Artifacts" / "more.json").write_text("{}", encoding="utf-8")
    state = json.loads(aieff("result", "1", "--json", cwd=probe_project).stdout)["validity"]
    assert state["state"] == "env_changed", state


def test_repeat_with_the_same_inputs_is_reused_and_a_changed_input_runs_again(probe_project):
    no_min_seconds(probe_project)
    args = ("--input", "Artifacts/window.json", "--", *PROBE)
    aieff("run", *args, cwd=probe_project)
    again = aieff("run", *args, cwd=probe_project)
    assert "not run again: check #1" in again.stdout, again.stdout
    (probe_project / "Artifacts" / "window.json").write_text('{"a": 2}', encoding="utf-8")
    third = aieff("run", *args, cwd=probe_project)
    assert "check #2: PASSED" in third.stdout, third.stdout


def test_missing_input_is_named_exactly(probe_project):
    res = aieff("run", "--input", "Artifacts/gone.json", "--", *PROBE, cwd=probe_project)
    assert res.returncode == 0
    assert "validity unknown" in res.stdout and "gone.json" in res.stdout, res.stdout
    assert "named input" in res.stdout


def test_input_removed_after_the_run_is_named_in_the_result(probe_project):
    aieff("run", "--input", "Artifacts/window.json", "--", *PROBE, cwd=probe_project)
    (probe_project / "Artifacts" / "window.json").unlink()
    res = aieff("result", "1", cwd=probe_project)
    assert "window.json" in res.stdout and "missing" in res.stdout, res.stdout


def test_background_run_keeps_its_inputs(probe_project):
    res = aieff("run", "--background", "--input", "Artifacts/window.json", "--", *PROBE, cwd=probe_project)
    assert res.returncode == 0, res.stdout + res.stderr
    done = aieff("wait", "1", cwd=probe_project)
    assert "HOLDS for the current files" in done.stdout, done.stdout


def test_declared_check_with_input_keeps_its_declaration(probe_project):
    declare_inputs(probe_project, PROBE)
    res = aieff("run", "--input", "Artifacts/window.json", "--", *PROBE, cwd=probe_project)
    assert "HOLDS for the current files" in res.stdout, res.stdout


def test_run_outcome_with_junit_counts_is_separate_from_validity(probe_project):
    xml = ('<testsuite tests="4"><testcase classname="a" name="t1"/><testcase classname="a" name="t2"/>'
           '<testcase classname="a" name="t3"><failure message="x"/></testcase>'
           '<testcase classname="a" name="t4"><skipped/></testcase></testsuite>')
    script = f"open('Artifacts/r.xml','w').write({xml!r}); print('generated xml file: Artifacts/r.xml')"
    res = aieff("run", "--", PY, "-c", script, cwd=probe_project)
    assert "run outcome: PASSED; JUnit: 2 passed, 1 failed, 1 skipped" in res.stdout, res.stdout
    assert "validity unknown" in res.stdout or "unverified" in res.stdout


# --- B7: content scan budget -------------------------------------------------------------------------------------

def _untracked(project, rel, size):
    path = project / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


@pytest.mark.parametrize("rel", ["ui/dist/app.js", "node_modules/pkg/index.js", "tools/bin/tool.dll", "obj/a.o"])
def test_untracked_build_directories_do_not_use_the_content_budget(git_project, monkeypatch, rel):
    from aiefficiency import fingerprint

    monkeypatch.setattr(fingerprint, "MAX_BYTES", 1000)
    _untracked(git_project, rel, 50_000)
    fp = fingerprint.compute(str(git_project), "git")
    assert fp.value, fp.note


def test_build_directory_change_is_still_seen_by_the_snapshot(git_project):
    from aiefficiency import fingerprint

    _untracked(git_project, "ui/dist/app.js", 10)
    before = fingerprint.compute(str(git_project), "git")
    _untracked(git_project, "ui/dist/app.js", 11)
    assert fingerprint.compute(str(git_project), "git").value != before.value


def test_exhausted_budget_names_the_directory(git_project, monkeypatch):
    from aiefficiency import fingerprint

    monkeypatch.setattr(fingerprint, "MAX_BYTES", 1000)
    _untracked(git_project, "stand/frames/big.bin", 50_000)
    fp = fingerprint.compute(str(git_project), "git")
    assert fp.value is None
    assert "content scan budget exceeded" in fp.note and "stand/frames" in fp.note, fp.note


# --- B8: measurement result line ---------------------------------------------------------------------------------

def _measure(project, line):
    return aieff("run", "--", PY, "-c", f"print({line!r})", cwd=project)


def test_measurement_with_unmet_criteria_is_not_plain_passed(probe_project):
    res = _measure(probe_project, "AIEFF-RESULT: pass=2 fail=2")
    assert res.returncode == 0
    assert "finished (measurement): 2 of 4 criteria not met" in res.stdout, res.stdout
    assert "PASSED" not in res.stdout.splitlines()[1] if len(res.stdout.splitlines()) > 1 else True
    data = json.loads(aieff("result", "1", "--json", cwd=probe_project).stdout)
    assert data["measurement"] == {"pass": 2, "fail": 2}
    assert data["outcome"] == "pass"


def test_measurement_json_field_is_accepted(probe_project):
    res = _measure(probe_project, 'AIEFF-RESULT: {"pass": 1, "fail": 3}')
    assert "finished (measurement): 3 of 4 criteria not met" in res.stdout, res.stdout


def test_measurement_all_met_stays_passed_and_says_so(probe_project):
    res = _measure(probe_project, "AIEFF-RESULT: pass=4 fail=0")
    assert "check #1: PASSED" in res.stdout and "measurement: 4 of 4 criteria met" in res.stdout, res.stdout


def test_result_line_is_read_again_from_the_receipt(probe_project):
    _measure(probe_project, "AIEFF-RESULT: pass=2 fail=2")
    res = aieff("result", "1", cwd=probe_project)
    assert "finished (measurement): 2 of 4 criteria not met" in res.stdout, res.stdout


def test_failed_exit_stays_failed_with_a_measurement_line(probe_project):
    res = aieff("run", "--", PY, "-c", "print('AIEFF-RESULT: pass=1 fail=1'); raise SystemExit(2)", cwd=probe_project)
    assert "FAILED" in res.stdout and res.returncode == 2


def test_without_the_line_nothing_changes(probe_project):
    res = aieff("run", "--", *PROBE, cwd=probe_project)
    assert "check #1: PASSED" in res.stdout and "measurement" not in res.stdout
    assert "measurement" not in json.loads(aieff("result", "1", "--json", cwd=probe_project).stdout) or \
        json.loads(aieff("result", "1", "--json", cwd=probe_project).stdout)["measurement"] is None


# --- B9: files written by the check itself -----------------------------------------------------------------------

def test_build_output_written_by_the_check_is_not_a_change_during_the_run(git_project):
    script = ("import os; os.makedirs('bin', exist_ok=True); open('bin/app.dll','w').write('built'); "
              "os.makedirs('ui/dist', exist_ok=True); open('ui/dist/app.js','w').write('js'); print('ok')")
    res = aieff("run", "--", PY, "-c", script, cwd=git_project)
    assert "does not describe a single state" not in res.stdout, res.stdout
    assert "HOLDS for the current files" in res.stdout or "validity unknown" in res.stdout
    row = rows()[0]
    assert row["fp_post"] is not None and row["fp_post"] == row["fp_pre"]
    assert "written by the check itself" in row["note"], row["note"]


def test_own_writes_rule_for_ignored_files():
    from aiefficiency import checkrun, fingerprint

    def snap(value, ignored, out=()):
        fp = fingerprint.Fingerprint("r", "git", value)
        fp.parts = {"a.py": "1"}
        fp.git_ignored = dict(ignored)
        fp.build_output = set(out)
        return fp

    start = snap("g4:x;i=1", {"Artifacts/old.json": (1, 5)})
    new_file = snap("g4:x;i=2", {"Artifacts/old.json": (1, 5), "Artifacts/out.json": (2, 6)})
    assert checkrun.own_writes(start, new_file) == ["Artifacts/out.json"]
    edited = snap("g4:x;i=3", {"Artifacts/old.json": (1, 9)})
    assert checkrun.own_writes(start, edited) is None  # an ignored file that already existed was changed


def test_foreign_looking_change_still_counts(git_project):
    script = "open('mod.py','w').write('X = 9'); open('bin_ok.txt','w').write('1'); print('ok')"
    res = aieff("run", "--", PY, "-c", script, cwd=git_project)
    assert "does not describe a single state" in res.stdout, res.stdout
    assert rows()[0]["fp_post"] is None


def test_tracked_file_in_a_build_named_folder_still_counts(git_project):
    (git_project / "bin").mkdir()
    (git_project / "bin" / "tool.py").write_text("A = 1\n", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for args in (["add", "."], ["commit", "-q", "-m", "tool"]):
        subprocess.run(["git", *args], cwd=git_project, check=True, env=env, capture_output=True)
    res = aieff("run", "--", PY, "-c", "open('bin/tool.py','w').write('A = 2\\n'); print('ok')", cwd=git_project)
    assert "does not describe a single state" in res.stdout, res.stdout

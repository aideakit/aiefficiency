"""Long-check signals (1.3.0): common cause, unstable test, outdated-before-it-ends advice, durations report.
Cases follow real runs of 28.11: the same failures on five branches from .codex\\config.toml above the pytest temp
folder, two --changed runs on the same state failing one different test each, a group of tests flipping when the
environment was fixed, a full run started while the branch was being reviewed."""

import json
import os
import subprocess
import sys
import time

from conftest import Agent, context
from test_checkrun import PY, aieff

GENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
V38 = "AssertionError: RoomError('FAILED_PRECONDITION/invalid_state: level 2 needs the V-38 room binding')"


def git(p, *args):
    return subprocess.run(["git", *args], cwd=p, check=True, env=GENV, capture_output=True, text=True).stdout.strip()


def repo(tmp_path):
    p = tmp_path / "room"
    (p / "tests").mkdir(parents=True)
    (p / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (p / "other.py").write_text("Y = 1\n", encoding="utf-8")
    (p / "tests" / "test_api.py").write_text("import mod\n\ndef test_a(): pass\n", encoding="utf-8")
    (p / "tests" / "test_b.py").write_text("from mod import X\n\ndef test_b(): pass\n", encoding="utf-8")
    git(p, "init", "-q", "-b", "master")
    git(p, "add", ".")
    git(p, "commit", "-q", "-m", "init")
    return p


def commit(p, name, text):
    (p / name).write_text(text, encoding="utf-8")
    git(p, "add", ".")
    git(p, "commit", "-q", "-m", name)
    return git(p, "rev-parse", "HEAD^{tree}")


def junit(path, cases):
    """cases: [(classname, name, outcome, seconds, message)]"""
    rows = []
    for cls, name, out, sec, msg in cases:
        inner = {"fail": f'<failure message="{msg}">{msg}</failure>', "skip": "<skipped/>"}.get(out, "")
        rows.append(f'<testcase classname="{cls}" name="{name}" time="{sec}">{inner}</testcase>')
    path.write_text('<?xml version="1.0"?><testsuites><testsuite>' + "".join(rows) + "</testsuite></testsuites>",
                    encoding="utf-8")


def record(p, tmp_path, n, branch, tree, cases, t_end, dirty=None, changed=False, workers=8, steps=None, kind="git",
           packages="pk", session="s", wall=610):
    """A finished `aieff run` receipt whose log names a project receipt (the project runner format) with junit; `wall` seconds."""
    from aiefficiency import checkrun, config, store

    j = tmp_path / f"r{n}.junit.xml"
    junit(j, cases)
    rec = tmp_path / f"r{n}.json"
    rec.write_text(json.dumps({"tree": tree, "branch": branch, "clean": dirty is None, "dirty_sha256": dirty,
                               "tree_changed_during_run": changed, "pytest": {"junit": [str(j)]}, "workers": workers,
                               "steps": steps or [{"name": "pytest", "duration_s": wall - 10}], "duration_s": wall,
                               "python": {"packages_sha256": packages}}), encoding="utf-8")
    log = tmp_path / f"r{n}.log"
    log.write_text(f"RED tree={tree[:7]}; receipt={rec}\n", encoding="utf-8")
    con = store.connect()
    rid = con.execute(
        "INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, agent, fp_pre, "
        "fp_post, t_start, t_end, duration_ms, outcome, source, out_file) VALUES('p', ?, ?, ?, 'run_checks --changed', "
        "'run_checks --changed', 'run_checks --changed', 0, 'claude', ?, '', 'g:x', 'g:x', ?, ?, ?, ?, 'run', ?)",
        (str(p), kind, str(p), session, t_end - wall, t_end, wall * 1000,
         "fail" if any(c[2] == "fail" for c in cases) else "pass", str(log))).lastrowid
    lines = checkrun.analyse(con, rid, config.load(str(p)))
    con.close()
    return rid, lines


def env_cases(fail=True):
    return [("tests.test_api", "test_a", "fail" if fail else "pass", 0.4, V38),
            ("tests.test_b", "test_b", "fail" if fail else "pass", 0.3, V38)]


# 1. common cause ------------------------------------------------------------------------------------------

def test_same_failures_on_another_branch_point_to_the_first_receipt(tmp_path):
    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    t2 = commit(p, "other.py", "Y = 2\n")  # another branch's change, the tests' code is the same
    now = time.time()
    first, _ = record(p, tmp_path, 1, "core3/t513", t1, env_cases(), now - 3600)
    _, lines = record(p, tmp_path, 2, "core3/t52", t2, env_cases(), now)
    text = "\n".join(lines)
    assert "Likely a shared cause" in text and f"check #{first}" in text and "2 of 2" in text, text


def test_no_common_cause_when_the_tested_code_changed(tmp_path):
    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    t2 = commit(p, "mod.py", "X = 2\n")  # the module both tests import changed: a real regression is possible
    now = time.time()
    record(p, tmp_path, 1, "core3/t513", t1, env_cases(), now - 3600)
    _, lines = record(p, tmp_path, 2, "core3/t52", t2, env_cases(), now)
    assert not any("shared cause" in ln for ln in lines), lines


def test_no_common_cause_for_another_message_or_a_single_test(tmp_path):
    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    t2 = commit(p, "other.py", "Y = 2\n")
    now = time.time()
    record(p, tmp_path, 1, "a", t1, env_cases(), now - 3600)
    other = [("tests.test_api", "test_a", "fail", 0.4, "AssertionError: 1 != 2"),
             ("tests.test_b", "test_b", "fail", 0.3, "KeyError: 'x'")]
    _, lines = record(p, tmp_path, 2, "b", t2, other, now)
    assert not any("shared cause" in ln for ln in lines), lines
    single = [env_cases()[0], ("tests.test_b", "test_b", "pass", 0.3, "")]
    _, lines = record(p, tmp_path, 3, "c", t2, single, now + 10)
    assert not any("shared cause" in ln for ln in lines), "one test on one other branch is not enough"


def test_signature_masks_paths_numbers_and_addresses():
    from aiefficiency.results import signature

    a = signature(r"AssertionError: C:\work\project\Temp\t52\wt\x.py line 12 at 0x0000029324DF7450 abcdef1234567890")
    b = signature("AssertionError: /tmp/other/copy/x.py line 99 at 0x00000293AAAA0000 0123456789abcdef")
    assert a == b


def test_card_names_open_shared_failures_until_they_pass(tmp_path):
    from aiefficiency import signals, store

    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    t2 = commit(p, "other.py", "Y = 2\n")
    now = time.time()
    record(p, tmp_path, 1, "a", t1, env_cases(), now - 60)
    record(p, tmp_path, 2, "b", t2, env_cases(), now - 30)
    con = store.connect()
    line = signals.card_line(con, str(p))
    assert line and "known shared failures" in line and "2 branches" in line, line
    con.close()
    record(p, tmp_path, 3, "c", t2, env_cases(fail=False), now)  # fixed: a later check passed them
    con = store.connect()
    assert signals.card_line(con, str(p)) is None
    con.close()


# 4. unstable tests ------------------------------------------------------------------------------------------

def test_one_test_flipping_on_the_same_state_is_unstable(tmp_path):
    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    a = [("tests.test_api", "test_a", "fail", 0.5, "AssertionError: lost rows"), ("tests.test_b", "test_b", "pass", 1.1, "")]
    b = [("tests.test_api", "test_a", "pass", 0.6, ""), ("tests.test_b", "test_b", "fail", 17.8, "TimeoutError: silence")]
    first, _ = record(p, tmp_path, 1, "t53", t1, a, now - 900, dirty="4f7f1e85")
    _, lines = record(p, tmp_path, 2, "t53", t1, b, now, dirty="4f7f1e85")
    text = "\n".join(lines)
    assert text.count("Unstable test") == 2 and f"check #{first}" in text, text
    assert "17.8 s" in text


def test_a_group_flip_reports_the_group_and_package_comparison(tmp_path):
    p = repo(tmp_path)
    (p / "tests" / "test_c.py").write_text("import mod\n\ndef test_c(): pass\n", encoding="utf-8")
    t1 = commit(p, "tests/test_c.py", "import mod\n\ndef test_c(): pass\n")
    now = time.time()
    bad = env_cases() + [("tests.test_c", "test_c", "fail", 0.2, V38)]
    good = env_cases(False) + [("tests.test_c", "test_c", "pass", 0.2, "")]
    record(p, tmp_path, 1, "t513", t1, bad, now - 600)
    _, lines = record(p, tmp_path, 2, "t513", t1, good, now)
    text = "\n".join(lines)
    assert "Recorded package signatures match" in text and "Unstable test" not in text, text
    _, lines = record(p, tmp_path, 3, "t513", t1, good, now + 10, packages="pk2")
    assert any("Recorded package signatures differ" in ln for ln in lines), lines


def test_no_strict_comparison_with_a_run_during_which_files_changed(tmp_path):
    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    record(p, tmp_path, 1, "t513", t1, [env_cases()[0]], now - 600)
    _, lines = record(p, tmp_path, 2, "t513", t1, [env_cases(False)[0]], now, changed=True)
    assert not any("Unstable test" in ln for ln in lines), lines


def test_probably_unstable_when_the_same_test_code_passed_elsewhere(tmp_path):
    p = repo(tmp_path)
    trees = [git(p, "rev-parse", "HEAD^{tree}")]
    for i in range(3):
        trees.append(commit(p, "other.py", f"Y = {i + 5}\n"))
    now = time.time()
    ok = [("tests.test_api", "test_a", "pass", 0.3, "")]
    record(p, tmp_path, 1, "a", trees[0], ok, now - 300)
    record(p, tmp_path, 2, "b", trees[1], ok, now - 200)
    _, lines = record(p, tmp_path, 3, "c", trees[2], [("tests.test_api", "test_a", "fail", 0.3, "raw git status")], now)
    assert any("Probably unstable" in ln and "2 other" in ln for ln in lines), lines


def test_not_probably_unstable_when_an_indirect_import_changed_or_many_failed(tmp_path):
    p = repo(tmp_path)
    (p / "mod.py").write_text("import deep\nX = 1\n", encoding="utf-8")
    trees = [commit(p, "deep.py", "Z = 1\n")]
    trees.append(commit(p, "other.py", "Y = 5\n"))
    trees.append(commit(p, "deep.py", "Z = 2\n"))  # reached only through mod.py: a regression is possible
    now = time.time()
    ok = [("tests.test_api", "test_a", "pass", 0.3, "")]
    record(p, tmp_path, 1, "a", trees[0], ok, now - 300)
    record(p, tmp_path, 2, "b", trees[1], ok, now - 200)
    _, lines = record(p, tmp_path, 3, "c", trees[2], [("tests.test_api", "test_a", "fail", 0.3, "assert 0 == 1")], now)
    assert not any("Probably unstable" in ln for ln in lines), lines
    many = [("tests.test_api", "test_a", "fail", 0.3, "assert 0 == 1")] + [
        ("tests.test_b", f"test_x{i}", "fail", 0.1, f"KeyError: k{i}") for i in range(4)]
    _, lines = record(p, tmp_path, 4, "d", trees[1], many, now + 10)
    assert not any("Probably unstable" in ln for ln in lines), "five failures in one run are a breakage"


# 3. outdated before it ends ---------------------------------------------------------------------------------

def _long_history(con, project, loose, minutes=22):
    for i in range(3):
        con.execute("INSERT INTO runs(project, loose_key, duration_ms, outcome, t_start, t_end) VALUES(?,?,?,?,?,?)",
                    (project, loose, int(minutes * 60000), "pass", time.time() - 9000 + i, time.time() - 8000 + i))


def test_stale_advice_reasons(tmp_path):
    from aiefficiency import config, signals, store

    p = repo(tmp_path)
    cfg = config.load(str(p))
    con = store.connect()
    _long_history(con, "proj", "run_checks --full")
    exp, reasons = signals.stale_reasons(con, str(p), "proj", "run_checks --full", 0, cfg)
    assert exp == 22 * 60 and reasons == [], "clean copy, no commits, nothing running: no advice"
    # Uncommitted files alone are the normal state during work, not branch activity (audit F-16).
    assert signals.stale_reasons(con, str(p), "proj", "run_checks --full", 3, cfg)[1] == []
    commit(p, "other.py", "Y = 7\n")
    commit(p, "other.py", "Y = 8\n")
    assert any("commits" in r for r in signals.stale_reasons(con, str(p), "proj", "run_checks --full", 0, cfg)[1])
    assert signals.stale_reasons(con, str(p), "proj", "run_checks --full", 3, cfg)[1][0].startswith("the copy has 3")
    assert signals.stale_reasons(con, str(p), "proj", "short", 3, cfg) == (None, [])  # no history: not long
    con.close()


def test_stale_advice_for_a_branch_under_review(tmp_path):
    from aiefficiency import config, signals, store

    p = repo(tmp_path)
    git(p, "checkout", "-q", "-b", "core3/carryover2")
    con = store.connect()
    _long_history(con, "proj", "full")
    signals.add_mark(con, str(p), None, "review", 60, "claude s")
    reasons = signals.stale_reasons(con, str(p), "proj", "full", 0, config.load(str(p)))[1]
    assert any("review of this branch is marked" in r for r in reasons), reasons
    signals.add_mark(con, str(p), None, "review", 60, "claude s", done=True)
    assert signals.stale_reasons(con, str(p), "proj", "full", 0, config.load(str(p)))[1] == []
    (p / ".aiefficiency.toml").write_text('[signals]\nreview_dirs = ["Artifacts/reviews/*"]\n', encoding="utf-8")
    rev = p / "Artifacts" / "reviews" / "core3-carryover2" / "scratch"
    rev.mkdir(parents=True)
    (rev / "probe.json").write_text("{}", encoding="utf-8")
    reasons = signals.stale_reasons(con, str(p), "proj", "full", 0, config.load(str(p)))[1]
    assert any("review folder core3-carryover2" in r for r in reasons), reasons
    old = time.time() - 3600
    os.utime(rev / "probe.json", (old, old))
    assert signals.stale_reasons(con, str(p), "proj", "full", 0, config.load(str(p)))[1] == []
    con.close()


def test_hook_gives_the_advice_before_a_long_check_and_never_holds(tmp_path):
    from aiefficiency import paths, store

    p = repo(tmp_path)
    commit(p, "other.py", "Y = 7\n")
    commit(p, "other.py", "Y = 8\n")  # branch activity: uncommitted files count only with it (audit F-16)
    (p / "scratch.py").write_text("dirty = 1\n", encoding="utf-8")
    con = store.connect()
    _long_history(con, paths.project_id(str(p)), "uv run pytest")
    con.close()
    out, _ = Agent(p).pre("uv run pytest -q")
    assert "may be outdated before it ends" in context(out) and "uncommitted" in context(out)
    assert out["hookSpecificOutput"].get("permissionDecision") != "deny"
    out, _ = Agent(p).pre("uv run pytest -q")
    assert "may be outdated" not in context(out), "shown once per check, branch and file state"
    (p / "scratch.py").write_text("dirty = 2\n", encoding="utf-8")  # a new state: the advice comes again
    out, action = Agent(p).pre(f'& "{PY}" -I -B C:\\Tools\\AIEFFICIENCY\\runtime\\aieff.py run -- uv run pytest -q')
    assert "may be outdated" in context(out), action


def test_the_full_check_of_the_project_counts_as_long_without_history(tmp_path):
    from aiefficiency import config, signals, store

    p = repo(tmp_path)
    (p / ".aiefficiency.toml").write_text('[checks]\nfull = "python scripts/run_checks.py --full"\n', encoding="utf-8")
    commit(p, "other.py", "Y = 7\n")
    commit(p, "other.py", "Y = 8\n")
    con = store.connect()
    exp, reasons = signals.stale_reasons(con, str(p), "proj", "python scripts/run_checks.py --full", 2, config.load(str(p)))
    assert exp is None and reasons and "is the project's full check" in signals.stale_text(exp, reasons)
    con.close()


# 2. durations -----------------------------------------------------------------------------------------------

def test_durations_report_shows_slow_tests_and_their_share(tmp_path):
    from aiefficiency import report, store

    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    cases = [("tests.test_api", f"test_slow{i}", "pass", 100.0, "") for i in range(3)]
    cases += [("tests.test_b", f"test_fast{i}", "pass", 1.0, "") for i in range(100)]
    rid, _ = record(p, tmp_path, 1, "a", t1, cases, time.time(), workers=4,
                    steps=[{"name": "ruff", "duration_s": 1}, {"name": "pytest", "duration_s": 99}])
    con = store.connect()
    d = report.durations(con, rid)
    con.close()
    assert d["tests"] == 103 and d["slowest_tests"][0]["seconds"] == 100.0
    assert d["slow"]["tests"] == 3 and d["slow"]["share_of_time"] == 75.0 and d["slow"]["saved_wall_s_estimate"] == 75
    assert d["slowest_files"][0]["file"] == "tests/test_api.py"
    text = report.render_durations(d)
    assert "75.0% of the test time" in text and "pytest 99 s (16.2%)" in text, text  # share of the receipt's 610 s


# whole path -------------------------------------------------------------------------------------------------

def test_aieff_run_reads_junit_from_its_log_and_prints_the_signal(tmp_path):
    p = repo(tmp_path)
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    record(p, tmp_path, 1, "other-branch", t1, env_cases(), now - 600)
    commit(p, "other.py", "Y = 3\n")
    j = tmp_path / "live.junit.xml"
    junit(j, env_cases())
    script = p / "check.py"
    script.write_text(f"import sys\nfrom pathlib import Path\nPath({str(j)!r}).touch()\n"
                      f"print('generated xml file: {j.as_posix()}')\nprint('2 failed in 1.0s')\nsys.exit(1)\n",
                      encoding="utf-8")
    git(p, "add", ".")
    git(p, "commit", "-q", "-m", "check")
    res = aieff("run", "--", PY, "check.py", cwd=p)
    assert "Likely a shared cause" in res.stdout, res.stdout + res.stderr
    shown = aieff("result", cwd=p)
    assert "Likely a shared cause" in shown.stdout, shown.stdout


def test_mark_and_ingest_commands(tmp_path):
    p = repo(tmp_path)
    res = aieff("mark", "review", "--branch", "core3/x", cwd=p)
    assert '"branch": "core3/x"' in res.stdout, res.stdout + res.stderr
    assert '"closed": 1' in aieff("mark", "review", "--branch", "core3/x", "--done", cwd=p).stdout
    assert '"read": []' in aieff("ingest", cwd=p).stdout


def test_python_version():
    assert sys.version_info >= (3, 11)

"""Isolated acceptance for result evidence and lesson presentation (R1-11–15)."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

from conftest import Agent
from test_checkrun import PY, aieff
from test_long_checks import commit, env_cases, git, junit, record, repo


def result_state(con, run_id):
    meta = dict(con.execute("SELECT * FROM run_meta WHERE run_id=?", (run_id,)).fetchone())
    tests = [r[0] for r in con.execute("SELECT test FROM tests WHERE run_id=? ORDER BY test", (run_id,))]
    return meta, tests


def run_xml(project, xml, refresh=False):
    counter = project.parent / "calls.txt"
    script = project / "check.py"
    touch = f"Path({str(xml)!r}).touch()\n" if refresh else ""
    script.write_text(
        "from pathlib import Path\n"
        f"with Path({str(counter)!r}).open('a') as counter: counter.write('executed\\n')\n"
        f"{touch}"
        f"print('generated xml file: ' + {str(xml)!r})\n"
        "print('2 passed in 0.01s')\n",
        encoding="utf-8",
    )
    result = aieff("run", "--force", "--", PY, str(script), cwd=project)
    assert result.returncode == 0 and counter.read_text().splitlines() == ["executed"]
    return result


def test_late_named_junit_recovered_by_ingest_without_ids(project):
    from aiefficiency import store

    xml = project / "late report.xml"
    run_xml(project, xml)
    con = store.connect()
    before, original = result_state(con, 1)
    junit(xml, env_cases(False))
    response = aieff("ingest", cwd=project)
    after, tests = result_state(con, 1)
    assert len(tests) == 2, (response.stdout, after, tests)
    assert not original and before["ingest_status"] == "pending" and after["ingest_status"] == "complete"
    assert json.loads(response.stdout.splitlines()[-1])["read"] == [1]
    assert (project.parent / "calls.txt").read_text().splitlines() == ["executed"]
    con.close()


def test_late_junit_from_direct_argv_keeps_the_original_branch(git_project):
    from aiefficiency import store

    project = git_project
    original = git(project, "branch", "--show-current")
    assert original
    xml = project / "late argv report.xml"
    commit(project, "check.py", "print('1 passed in 0.01s')\n")
    outcome = aieff("run", "--force", "--", PY, "check.py", "--junit-xml", str(xml), cwd=project)
    assert outcome.returncode == 0
    con = store.connect()
    before, _ = result_state(con, 1)
    assert before["ingest_status"] == "pending"
    git(project, "checkout", "-q", "-b", "same-tree-different-branch")
    junit(xml, [env_cases(False)[0]])
    imported = aieff("ingest", "1", cwd=project)
    meta, tests = result_state(con, 1)
    assert imported.returncode == 0 and meta["ingest_status"] == "complete" and len(tests) == 1
    assert meta["branch"] == original and git(project, "branch", "--show-current") != original
    con.close()


def test_second_insert_rolls_back_and_two_importers_recover_once(project):
    from aiefficiency import store

    xml = project / "results.xml"
    junit(xml, env_cases(False))
    con = store.connect()
    con.execute("CREATE TRIGGER reject_second BEFORE INSERT ON tests WHEN NEW.test LIKE '%test_b' "
                "BEGIN SELECT RAISE(ABORT, 'controlled write failure'); END")
    run_xml(project, xml, refresh=True)
    before, original = result_state(con, 1)
    assert not original, (before, original)
    assert before["ingest_status"] == "error" and "controlled write failure" in before["ingest_detail"]
    con.execute("DROP TRIGGER reject_second")
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: aieff("ingest", "1", cwd=project), range(2)))
    after, tests = result_state(con, 1)
    assert all(r.returncode == 0 for r in responses), [r.stderr for r in responses]
    assert after["ingest_status"] == "complete" and len(tests) == len(set(tests)) == 2
    assert (project.parent / "calls.txt").read_text().splitlines() == ["executed"]
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    con.close()


def test_two_recent_glob_reports_are_ambiguous(project):
    from aiefficiency import store

    (project / ".aiefficiency.toml").write_text('[results]\njunit = ["*.xml"]\n', encoding="utf-8")
    script = project / "check.py"
    script.write_text(
        "from pathlib import Path\n"
        "for name in ('one.xml', 'two.xml'):\n"
        "    Path(name).write_text('<testsuite><testcase classname=\"cls\" name=\"same\"/></testsuite>')\n"
        "print('1 passed in 0.01s')\n",
        encoding="utf-8",
    )
    result = aieff("run", "--force", "--", PY, script.name, cwd=project)
    assert result.returncode == 0 and len(list(project.glob("*.xml"))) == 2
    con = store.connect()
    meta, tests = result_state(con, 1)
    assert not tests, (meta, tests)
    assert meta["ingest_status"] == "error" and "ambiguous" in meta["ingest_detail"]
    con.close()


def test_one_fresh_glob_is_used_and_preexisting_artifact_is_skipped(project):
    from aiefficiency import store

    (project / ".aiefficiency.toml").write_text('[results]\njunit = ["*.xml"]\n', encoding="utf-8")
    junit(project / "old.xml", [env_cases(False)[0]])
    script = project / "check.py"
    script.write_text(
        "from pathlib import Path\n"
        "Path('current.xml').write_text('<testsuite tests=\"1\"><testcase classname=\"cls\" name=\"fresh\"/></testsuite>')\n"
        "print('1 passed in 0.01s')\n",
        encoding="utf-8",
    )
    outcome = aieff("run", "--force", "--", PY, script.name, cwd=project)
    assert outcome.returncode == 0
    con = store.connect()
    meta, tests = result_state(con, 1)
    assert meta["ingest_status"] == "complete" and tests == ["cls::fresh"]
    con.close()


def test_a_named_set_waits_for_all_files_and_recovers_from_invalid_xml(project):
    from aiefficiency import store

    script = project / "check.py"
    script.write_text(
        "from pathlib import Path\n"
        "Path('one report.xml').write_text('<testsuite tests=\"1\"><testcase name=\"first\"/></testsuite>')\n"
        "print('generated xml file: \"one report.xml\"')\n"
        "print('generated xml file: \"second report.xml\"')\n"
        "print('2 passed in 0.01s')\n",
        encoding="utf-8",
    )
    assert aieff("run", "--force", "--", PY, script.name, cwd=project).returncode == 0
    con = store.connect()
    meta, tests = result_state(con, 1)
    assert meta["ingest_status"] == "pending" and not tests
    late = project / "second report.xml"
    late.write_text('<testsuite tests="1">', encoding="utf-8")
    failure = aieff("ingest", "1", cwd=project)
    assert failure.returncode == 1
    assert json.loads(failure.stdout.splitlines()[-1])["read"] == []
    meta, tests = result_state(con, 1)
    assert meta["ingest_status"] == "error" and "invalid" in meta["ingest_detail"] and not tests
    late.write_text('<testsuite tests="1"><testcase name="second"/></testsuite>', encoding="utf-8")
    assert aieff("ingest", cwd=project).returncode == 0
    meta, tests = result_state(con, 1)
    assert meta["ingest_status"] == "complete" and tests == ["first", "second"]
    con.close()


def test_overlapping_runs_with_same_explicit_report_are_not_imported(project):
    from aiefficiency import store

    script = project / "check.py"
    script.write_text(
        "from pathlib import Path\n"
        "import sys, time\n"
        "here, other = (Path(p) for p in sys.argv[1:3])\n"
        "report = Path(sys.argv[3].partition('=')[2])\n"
        "here.write_text('executed')\n"
        "end = time.monotonic() + 15\n"
        "while not other.is_file():\n"
        "    if time.monotonic() >= end: sys.exit(2)\n"
        "    time.sleep(0.05)\n"
        "report.write_text('<testsuite><testcase name=\"one\"/></testsuite>')\n"
        "print('1 passed in 0.01s')\n",
        encoding="utf-8",
    )
    a, b = (project.parent / (name + ".txt") for name in ("first", "second"))
    xml = project / "shared report.xml"
    con = store.connect()

    def run(here, other):
        return aieff("run", "--force", "--", PY, str(script), str(here), str(other), f"--junitxml={xml}", cwd=project)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1, f2 = pool.submit(run, a, b), pool.submit(run, b, a)
        responses = [f1.result(), f2.result()]
    assert all(r.returncode == 0 for r in responses), [(r.stdout, r.stderr) for r in responses]
    assert a.read_text() == b.read_text() == "executed" and xml.is_file()
    # Both runs rewrite the shared report at about the same time: an import that reads it during the other run's write
    # stops at the change check before the ownership check. Either way nothing is imported.
    for rid in (1, 2):
        meta, tests = result_state(con, rid)
        assert meta["ingest_status"] == "error" and not tests, meta
        assert ("ambiguous" in meta["ingest_detail"] or meta["ingest_detail"] == "JUnit report changed while it was read"), meta
    con.close()


def test_same_branch_history_and_cross_branch_evidence(tmp_path):
    p = repo(tmp_path)
    git(p, "branch", "-m", "main")
    t1 = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    first, _ = record(p, tmp_path, 1, "main", t1, env_cases(), now - 60)
    t2 = commit(p, "other.py", "Y = 10\n")
    second, lines = record(p, tmp_path, 2, "main", t2, env_cases(), now - 30)
    assert all("Likely a shared cause" not in ln for ln in lines), lines
    assert any("repeated on main" in ln and f"#{first}" in ln for ln in lines), lines
    git(p, "checkout", "-q", "-b", "other-real-branch")
    t3 = commit(p, "other.py", "Y = 20\n")
    _, lines = record(p, tmp_path, 3, "other-real-branch", t3, env_cases(), now)
    assert any("Likely a shared cause" in ln and f"#{second}" in ln for ln in lines), lines


def test_src_layout_deep_change_and_unreadable_graph(tmp_path, monkeypatch):
    from aiefficiency import results

    p = repo(tmp_path)
    (p / "src" / "app").mkdir(parents=True)
    (p / "src" / "app" / "meter.py").write_text("from .calibration import read\n", encoding="utf-8")
    (p / "tests" / "test_api.py").write_text("from app.meter import read\n", encoding="utf-8")
    first = commit(p, "src/app/calibration.py", "def read(): return 1\n")
    middle = commit(p, "other.py", "Y = 5\n")
    last = commit(p, "src/app/calibration.py", "def read(): return 2\n")
    now = time.time()
    ok = [env_cases(False)[0]]
    record(p, tmp_path, 1, "main", first, ok, now - 60)
    record(p, tmp_path, 2, "main", middle, ok, now - 30)
    _, lines = record(p, tmp_path, 3, "main", last, [env_cases()[0]], now)
    assert all("Probably unstable" not in ln for ln in lines), lines
    blobs = results.tree_blobs(str(p), last)
    monkeypatch.setattr(results, "_contents", lambda *_: {})
    # Unreadable and never read before: the import requests kept from the earlier imports would answer otherwise
    # (test_hook_deadline.py covers the kept answers).
    monkeypatch.setattr(results, "_load_import_cache", lambda *_: {})
    direct, deep = results.code_keys(str(p), blobs, ["tests/test_api.py"])
    assert not direct.get("tests/test_api.py") and not deep.get("tests/test_api.py"), (direct, deep)
    _, lines = record(p, tmp_path, 4, "main", last, [env_cases()[0]], now + 30)
    assert any("dependency comparison is incomplete" in ln for ln in lines), lines


def test_grouped_flips_explain_observation_without_assuming_cause(tmp_path):
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    bad = env_cases() + [("tests.test_b", "test_c", "fail", 0.2, "fixture")]
    good = env_cases(False) + [("tests.test_b", "test_c", "pass", 0.2, "")]
    record(p, tmp_path, 1, "main", tree, bad, now - 60)
    _, lines = record(p, tmp_path, 2, "main", tree, good, now)
    assert any("3 tests changed outcome together" in ln for ln in lines), lines
    assert all("the environment changed" not in ln and "Unstable test" not in ln for ln in lines), lines


def test_global_add_cli_and_promote_require_separate_confirmation(git_project, tmp_path, monkeypatch):
    from aiefficiency import lessons

    private_home = tmp_path / "aieff-home"
    project = git_project
    monkeypatch.setenv("AIEFF_HOME", str(private_home))
    monkeypatch.setattr(lessons, "GLOBAL_FILE", private_home / "knowledge" / "lessons.jsonl")
    create = aieff("lesson", "add", "--scope", "global", "--status", "confirmed", "--text", "Global direct",
                   "--evidence", "initial evidence", cwd=project)
    assert create.returncode == 0, create.stdout + create.stderr
    direct = json.loads(create.stdout)
    assert direct["status"] == "candidate" and not lessons.for_session(str(project))
    direct_api = lessons.add("global", "Global direct API", "", "", status="confirmed")
    assert direct_api["status"] == "candidate"
    local = lessons.add("project", "Project lesson", "always", "evidence", str(project), status="confirmed")
    promotion = aieff("lesson", "promote", local["id"], "--project", str(project), "--evidence", "initial evidence", cwd=project)
    assert promotion.returncode == 0, promotion.stdout + promotion.stderr
    promoted = json.loads(promotion.stdout)
    assert promoted["status"] == "candidate"
    assert [p["id"] for p in lessons.for_session(str(project))] == [local["id"]]
    agent = Agent(project)
    payload = {**agent._base("SessionStart"), "source": "startup"}
    before = agent.call(payload)[0]["hookSpecificOutput"]["additionalContext"]
    assert "Project lesson" in before and "Global direct" not in before
    no_evidence = aieff("lesson", "confirm", direct["id"], cwd=project)
    assert no_evidence.returncode != 0 and all(p["id"] != direct["id"] for p in lessons.for_session(str(project)))
    for lesson in (direct, promoted):
        confirm = aieff("lesson", "confirm", lesson["id"], "--note", "owner reviewed", cwd=project)
        assert confirm.returncode == 0, confirm.stdout + confirm.stderr
    assert {p["id"] for p in lessons.for_session(str(project))} == {local["id"], direct["id"], promoted["id"]}
    after = agent.call(payload)[0]["hookSpecificOutput"]["additionalContext"]
    assert "Global direct" in after and "Global direct API" not in after


def test_long_lesson_does_not_block_short_lesson(project):
    from aiefficiency import lessons

    lessons.add("project", "x" * lessons.MAX_CHARS, "always", "evidence", str(project), status="confirmed")
    short = lessons.add("project", "Short lesson", "always", "evidence", str(project), status="confirmed")
    assert [it["id"] for it in lessons.for_session(str(project))] == [short["id"]]


def test_legacy_junit_measurement_stays_visible_without_becoming_evidence(project):
    from contextlib import closing

    from aiefficiency import report, signals, store
    from aiefficiency.paths import project_id

    with closing(store.connect()) as con:
        for run_id, receipt_version in ((1, 0), (2, 3)):
            con.execute("INSERT INTO runs (id,root,project,t_start,receipt_version) VALUES (?,?,?,?,?)",
                        (run_id, str(project), project_id(str(project)), time.time(), receipt_version))
            con.execute("INSERT INTO run_meta (run_id,ingest_status) VALUES (?,'pending')", (run_id,))
            con.execute("INSERT INTO tests (run_id,test,outcome,seconds) VALUES (?,'Test::case','pass',2.0)", (run_id,))
        historical = report.durations(con, run_id=1)
        assert historical["runs"] == [1] and historical["legacy_junit_runs"] == [1]
        assert "unverified completeness" in report.render_durations(historical)
        assert report.durations(con, run_id=2)["runs"] == []
        assert report.durations(con, root=str(project))["runs"] == [1]
        assert signals.note_lines(signals.evaluate(con, 1, 48)) == []

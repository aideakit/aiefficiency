"""Audit 02.12.2026, finding F-13: one hook receipt stuck in 'running' (its completion event never came) must not
keep the JUnit import of every later check in the project pending (review-receipts probe p2, real case #1416)."""

import time

from test_checkrun import PY, aieff


def _writer(project):
    (project / "writer.py").write_text(
        "import sys\n"
        "path = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--junitxml='))\n"
        "open(path, 'w', encoding='utf-8').write('<testsuite tests=\"1\"><testcase classname=\"t\" name=\"a\" time=\"0.1\"/>"
        "</testsuite>')\n"
        "print('1 passed in 0.10s')\n", encoding="utf-8")


def _run(project, name):
    res = aieff("run", "--force", "--", PY, "writer.py", f"--junitxml={name}", cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    return int(res.stdout.split("check #", 1)[1].split(":", 1)[0].split(" ", 1)[0])


def _ingest(rid):
    from aiefficiency import store

    con = store.connect()
    try:
        row = con.execute("SELECT ingest_status, ingest_detail FROM run_meta WHERE run_id=?", (rid,)).fetchone()
        tests = con.execute("SELECT COUNT(*) FROM tests WHERE run_id=?", (rid,)).fetchone()[0]
        return (row["ingest_status"] if row else None), tests
    finally:
        con.close()


def _hook_row_running_since(project, rid, seconds_ago):
    from aiefficiency import store

    con = store.connect()
    project_id, root = con.execute("SELECT project, root FROM runs WHERE id=?", (rid,)).fetchone()
    con.execute("INSERT INTO runs(project, root, kind, cwd, cmd_key, t_start, outcome, source, receipt_version) "
                "VALUES(?,?,?,?,?,?,'running','hook',3)", (project_id, root, "walk", root, "pytest -q", time.time() - seconds_ago))
    con.close()


def test_stale_hook_receipt_does_not_block_junit_import(project):
    _writer(project)
    first = _run(project, "r1.xml")
    assert _ingest(first) == ("complete", 1)
    _hook_row_running_since(project, first, 3600)
    second = _run(project, "r2.xml")
    assert _ingest(second) == ("complete", 1)


def test_recent_hook_receipt_still_defers_junit_import(project):
    _writer(project)
    first = _run(project, "r1.xml")
    _hook_row_running_since(project, first, 60)
    second = _run(project, "r2.xml")
    assert _ingest(second) == ("pending", 0)

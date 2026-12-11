"""Machine load of every `aieff run` (1.9.4): the whole machine's average busy CPUs over the check and the check's own
CPU time from its kill-on-close job, for any project; the rest is the load of other work."""

import json
import os
import sqlite3
import sys

import pytest
from test_machine_slot import PY, aieff, receipt

from aiefficiency import checkrun, speed, store

# The check's CPU is spent in a grandchild that has ended before the check does: a process snapshot never sees it.
BURN = ("import subprocess, sys; subprocess.run([sys.executable, '-c', "
        "'import time\\nt = time.process_time()\\nwhile time.process_time() - t < 1.5: pass']); "
        "print('Ran 1 test in 1.5s'); print(); print('OK')")


def test_run_load_from_two_samples():
    start = (0.0, (100, 200), 1_000, 10)
    end = (10.0, (150, 400), 1_000 + 60_000_000, 10 + 10_000_000)  # the runner itself used 1 s of the job's 6 s
    load = checkrun.run_load(start, end, cpus=4)
    assert load == {"machine_busy_cores": 3.0, "own_cpu_s": 5.0, "logical_cpus": 4}
    shown = checkrun.load_of({**load, "duration_ms": 10_000})
    assert shown["own_cores"] == 0.5 and shown["others_cores"] == 2.5
    assert checkrun.load_text(shown) == ("machine load: this check used 5 CPU s (~0.5 cores on average); "
                                         "other work ~2.5 of 4 logical CPUs (ran under load)")
    assert checkrun.load_text(shown, 0.7).endswith("other work ~2.5 of 4 logical CPUs")
    assert checkrun.run_load((0.0, None, None, None), (1.0, None, None, None), cpus=4) == {
        "machine_busy_cores": None, "own_cpu_s": None, "logical_cpus": 4}
    assert checkrun.load_of({"duration_ms": 5}) is None


@pytest.mark.skipif(sys.platform != "win32", reason="GetSystemTimes and job accounting are Windows only")
def test_a_check_records_its_own_cpu_and_the_machine_load(project):
    res = aieff("run", "--", PY, "-c", BURN, cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    r = receipt(1)
    assert r["outcome"] == "pass" and r["logical_cpus"] == os.cpu_count()
    assert 1.2 <= r["own_cpu_s"] <= r["duration_ms"] / 1000 * os.cpu_count(), r
    assert r["machine_busy_cores"] is not None and 0 <= r["machine_busy_cores"] <= os.cpu_count()
    shown = json.loads(aieff("result", "1", "--json", cwd=project).stdout)["load"]
    assert shown["own_cpu_s"] == r["own_cpu_s"] and shown["others_cores"] is not None, shown
    assert "machine load: this check used" in aieff("result", "1", cwd=project).stdout


def test_speed_uses_the_runner_load_without_a_project_receipt():
    row = {"machine_busy_cores": 13.0, "own_cpu_s": 40.0, "logical_cpus": 16, "duration_ms": 20_000}
    facts = speed.load_facts(None, row)
    assert (facts["busy_cores"], facts["cpus"], facts["load_source"]) == (11.0, 16.0, "runner")
    assert speed.is_loaded(facts, 0.5) and not speed.is_loaded(speed.load_facts(None, {**row, "machine_busy_cores": 4.0}))
    assert speed.load_facts(None, {"duration_ms": 1}) == {}


def test_the_v10_database_gets_the_load_columns_and_keeps_its_rows(tmp_path):
    path = tmp_path / "old.sqlite3"
    con = store.connect(path)
    con.execute("INSERT INTO runs(id, project, outcome) VALUES(5, 'old', 'pass')")
    for col in ("machine_busy_cores", "own_cpu_s", "logical_cpus"):
        con.execute(f"ALTER TABLE runs DROP COLUMN {col}")
    con.execute("PRAGMA user_version=10")
    con.close()
    con = store.connect(path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION == 11
        row = con.execute("SELECT project, outcome, machine_busy_cores, own_cpu_s, logical_cpus FROM runs "
                          "WHERE id=5").fetchone()
        assert tuple(row) == ("old", "pass", None, None, None)
    finally:
        con.close()
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 11

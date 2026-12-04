"""Daily backup of the state database and project lessons (1.7.3). Case: review 04.12 — the only copy of the live
database (receipts, signals, per-test rows) was the 1.4.0 generation backup of 30.11, and owner-confirmed project
lessons lived only in the active state folder."""

import json
import sqlite3
import time

from conftest import Agent
from test_checkrun import aieff


def _seed(state):
    from aiefficiency import store

    con = store.connect()
    con.execute("INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, "
                "agent, t_start, t_end, outcome, source) VALUES('p', 'r', 'git', 'r', 'k', 'k', 'k', 0, 'claude', 's', "
                "'', 1, 2, 'pass', 'run')")
    con.close()
    lessons = state / "projects" / "abc123" / "lessons.jsonl"
    lessons.parent.mkdir(parents=True, exist_ok=True)
    lessons.write_text('{"id": "P-1"}\n', encoding="utf-8")


def test_a_backup_copies_the_database_and_project_lessons_and_checks_the_copy(isolated_state):
    from aiefficiency import backup

    _seed(isolated_state)
    res = backup.run()
    assert res["ok"] and res["integrity"] == "ok" and res["lessons"] == 1, res
    folder = isolated_state / "db-backups" / res["name"]
    copy = sqlite3.connect(folder / "aieff.sqlite3")
    assert copy.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    copy.close()
    assert (folder / "projects" / "abc123" / "lessons.jsonl").read_text(encoding="utf-8") == '{"id": "P-1"}\n'
    assert not list((isolated_state / "db-backups").glob("*.partial")), "a finished backup leaves no partial folder"


def test_if_due_skips_a_fresh_backup_and_keep_retains_the_newest(isolated_state):
    from aiefficiency import backup

    _seed(isolated_state)
    first = backup.run()
    assert backup.run(if_due=True) == {"ok": True, "skipped": "a backup younger than 20 h exists",
                                       "latest": first["name"]}
    root = isolated_state / "db-backups"
    for name in ["20261101-000000", "20261102-000000", "20261103-000000"]:
        (root / name).mkdir()
        (root / name / "aieff.sqlite3").write_bytes(b"x")
    (root / "20261104-000000.partial").mkdir()  # a crashed run: never counted as a backup
    res = backup.run(keep=2)
    names = sorted(p.name for p in root.iterdir() if not p.name.endswith(".partial"))
    assert names == sorted([first["name"], res["name"]]), names
    assert backup.latest()["name"] == res["name"]


def test_session_start_starts_the_backup_once_a_day_and_never_when_switched_off(project, monkeypatch, isolated_state):
    from aiefficiency import backup

    started = []
    monkeypatch.setattr(backup, "spawn", lambda: started.append(1))
    monkeypatch.setattr(backup, "MIN_BYTES", 0)
    monkeypatch.delenv("AIEFF_BACKUP", raising=False)
    Agent(project).call({"hook_event_name": "SessionStart", "source": "startup"})
    Agent(project, session="s2").call({"hook_event_name": "SessionStart", "source": "startup"})
    assert started == [1], "one start a day: it rides on the daily cleanup"
    from aiefficiency import store

    con = store.connect()
    con.execute("DELETE FROM meta WHERE k='last_gc'")
    con.close()
    monkeypatch.setenv("AIEFF_BACKUP", "0")
    Agent(project, session="s3").call({"hook_event_name": "SessionStart", "source": "startup"})
    assert started == [1], "AIEFF_BACKUP=0 switches it off"


def test_a_small_database_gets_no_background_process(project, monkeypatch, isolated_state):
    from aiefficiency import backup

    started = []
    monkeypatch.setattr(backup, "spawn", lambda: started.append(1))
    monkeypatch.delenv("AIEFF_BACKUP", raising=False)
    Agent(project).call({"hook_event_name": "SessionStart", "source": "startup"})
    assert started == [], "a fresh database under MIN_BYTES holds too little to be worth a process"


def test_cli_backup_and_status_show_the_latest_copy(isolated_state, tmp_path):
    _seed(isolated_state)
    res = aieff("backup", cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["ok"] and out["integrity"] == "ok"
    status = json.loads(aieff("status", cwd=tmp_path).stdout)
    assert status["database_backup"]["name"] == out["name"]
    assert status["database_backup"]["age_h"] < 1


def test_spawn_runs_the_backup_detached_with_the_same_state(isolated_state, monkeypatch):
    from aiefficiency import backup

    _seed(isolated_state)
    monkeypatch.delenv("AIEFF_BACKUP", raising=False)
    backup.spawn()
    deadline = time.time() + 60
    while time.time() < deadline and backup.latest() is None:
        time.sleep(0.5)
    assert backup.latest() is not None, "the detached process wrote a backup into the same state folder"

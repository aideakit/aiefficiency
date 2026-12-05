"""1.8.3: a check whose project files change while it runs names the changed paths (receipt note), and the runner
polls the project snapshot during the run ([watch]): the first change is reported early; `[watch] stop = true` stops
the check, releases the machine slot and leaves a receipt that never vouches for a state."""

import os
import subprocess
import sys
import time

from conftest import ENTRY

from aiefficiency import checkrun, fingerprint, machine_slot

PY = sys.executable
OK = "print('Ran 1 test in 0.0s'); print(); print('OK')"


def aieff(*args, cwd, timeout=120):
    env = {**os.environ, "AIEFF_MACHINE_SLOT_POLL": "0.2"}
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CLAUDECODE", None)
    return subprocess.run([PY, "-I", "-B", str(ENTRY), *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=timeout, check=False)


def receipt(run_id=1):
    from aiefficiency import store

    con = store.connect()
    try:
        return dict(con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    finally:
        con.close()


def watch_config(project, interval="0.3", stop=False, extra=""):
    (project / ".aiefficiency.toml").write_text(
        f"[watch]\ninterval_seconds = {interval}\nstop = {'true' if stop else 'false'}\n{extra}", encoding="utf-8")


def writes_then_waits(path, wait_s, before_s=0.0):
    """A check that changes `path` (another writer, in real life) and then works on for wait_s seconds."""
    return [PY, "-c", (f"import time; time.sleep({before_s}); open({path!r}, 'a').write('# edit\\n'); "
                      f"time.sleep({wait_s}); {OK}")]


# --- A: the changed paths are named ---------------------------------------------------------------------------------

def test_note_names_the_paths_that_changed_during_the_run(git_project):
    watch_config(git_project, interval="0")  # end comparison only
    cmd = [PY, "-c", ("import os; open('mod.py','a').write('Y=2\\n'); os.makedirs('pkg', exist_ok=True); "
                     f"open('pkg/new.py','w').write('Z=1'); {OK}")]
    res = aieff("run", "--", *cmd, cwd=git_project)
    r = receipt()
    assert r["fp_post"] is None and "does not describe a single state" in res.stdout
    assert "project files changed while it ran: mod.py, pkg/new.py" in r["note"], r["note"]
    assert "note: " in res.stdout and "pkg/new.py" in res.stdout  # the agent-facing line names them too


def test_many_changed_paths_are_capped_with_a_count(project):
    watch_config(project, interval="0")
    cmd = [PY, "-c", f"[open(f'gen{{i}}.py','w').write('x') for i in range(8)]; {OK}"]
    aieff("run", "--", *cmd, cwd=project)
    note = receipt()["note"]
    assert "gen0.py, gen1.py, gen2.py, gen3.py, gen4.py (+3 more)" in note, note


def test_journal_and_ignored_paths_are_not_named_and_keep_the_receipt(project):
    watch_config(project, interval="0", extra='[fingerprint]\nignore = ["*.md", "out/"]\n')
    cmd = [PY, "-c", ("import os; open('WORKLOG.md','a').write('entry'); os.makedirs('out', exist_ok=True); "
                     f"open('out/r.txt','w').write('x'); {OK}")]
    res = aieff("run", "--", *cmd, cwd=project)
    r = receipt()
    assert r["fp_post"] == r["fp_pre"] and not r["note"], r["note"]
    assert "does not describe a single state" not in res.stdout


def test_changed_paths_names_a_moved_head_first(git_project):
    before = fingerprint.compute(str(git_project), "git")
    (git_project / "mod.py").write_text("X = 3\n", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "commit", "-qam", "edit"], cwd=git_project, check=True, env=env, capture_output=True)
    after = fingerprint.compute(str(git_project), "git")
    assert fingerprint.changed_paths(before, after) == [fingerprint.HEAD_SHOWN, "mod.py"]
    assert fingerprint.changed_paths(after, fingerprint.compute(str(git_project), "git")) == []


def test_changed_paths_is_empty_for_an_incomplete_snapshot(git_project):
    before = fingerprint.compute(str(git_project), "git")
    broken = fingerprint.Fingerprint(str(git_project), "git", None, note="incomplete Git snapshot")
    assert fingerprint.changed_paths(before, broken) == [] and fingerprint.changed_paths(broken, before) == []


# --- B: the watch during the run ------------------------------------------------------------------------------------

def test_watch_reports_the_change_early_and_the_check_runs_on(project):
    watch_config(project)
    res = aieff("run", "--", *writes_then_waits("mod.py", 2.5, before_s=0.1), cwd=project)
    r = receipt()
    assert r["outcome"] == "pass" and r["fp_post"] is None, r
    assert "[AIEFFICIENCY] check #1: project files changed while it runs" in res.stdout, res.stdout
    assert "mod.py" in r["note"] and "first seen" in r["note"], r["note"]
    seen = float(r["note"].split("first seen ")[1].split(" s")[0])
    assert seen < 2.0  # seen during the run, not at its end (2.6 s)


def test_running_receipt_shows_the_change_before_the_end(project):
    watch_config(project)
    res = aieff("run", "--background", "--", *writes_then_waits("mod.py", 60, before_s=0.1), cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and "changed while it runs" not in (receipt()["note"] or ""):
        time.sleep(0.1)
    r = receipt()
    assert r["outcome"] == "running" and "mod.py" in r["note"], r
    shown = aieff("result", "1", cwd=project)
    assert "project files changed while it runs" in shown.stdout and "mod.py" in shown.stdout
    aieff("cancel", "1", cwd=project)
    assert receipt()["outcome"] == "interrupted"


def test_watch_stop_ends_the_check_frees_the_slot_and_leaves_no_reusable_receipt(project):
    watch_config(project, stop=True, extra="[gate]\nmin_seconds = 0\n")
    started = time.monotonic()
    res = aieff("run", "--heavy", "--", *writes_then_waits("mod.py", 60, before_s=0.1), cwd=project)
    took = time.monotonic() - started
    r = receipt()
    assert (r["outcome"], r["verdict"]) == ("interrupted", checkrun.INPUTS_CHANGED), res.stdout + res.stderr
    assert took < 30 and r["duration_ms"] < 15000
    assert res.returncode == checkrun.EXIT["other"]
    assert r["fp_post"] is None and "[watch] stop = true" in r["note"] and "mod.py" in r["note"], r["note"]
    assert "stopped because its project files changed" in res.stdout
    assert machine_slot.holder() is None  # the slot is released at once


def test_watch_stop_ignores_journal_edits(project):
    watch_config(project, stop=True)
    res = aieff("run", "--", *writes_then_waits("WORKLOG.md", 1.5, before_s=0.1), cwd=project)
    r = receipt()
    assert r["outcome"] == "pass" and r["fp_post"] == r["fp_pre"] and not r["note"], (r, res.stdout)
    assert "while it runs" not in res.stdout


def test_watch_off_by_interval_zero_polls_nothing(project):
    watch_config(project, interval="0", stop=True)
    res = aieff("run", "--", *writes_then_waits("mod.py", 1.0, before_s=0.1), cwd=project)
    r = receipt()
    assert r["outcome"] == "pass" and "while it runs" not in res.stdout
    assert "project files changed while it ran: mod.py" in r["note"] and "first seen" not in r["note"]


class _Spec:
    background = True


def _start_fp(root, kind):
    return fingerprint.compute(str(root), kind)


def _watch(root, kind, monkeypatch, cfg_text="[watch]\ninterval_seconds = 1\n"):
    from aiefficiency import config

    (root / ".aiefficiency.toml").write_text(cfg_text, encoding="utf-8")
    cfg = config.load(str(root))
    start = _start_fp(root, kind)
    writes = []
    monkeypatch.setattr(checkrun.store, "write_retry", lambda con, sql, args: writes.append(args))
    row = {"root": str(root), "kind": kind, "fp_pre": start.value}
    return checkrun._InputWatch.start(None, 1, _Spec(), row, cfg, start, time.perf_counter()), writes


def test_unreadable_snapshot_mid_run_is_no_change(git_project, monkeypatch):
    watch, writes = _watch(git_project, "git", monkeypatch)
    real = fingerprint.compute
    monkeypatch.setattr(fingerprint, "compute", lambda *a, **k: fingerprint.Fingerprint(
        str(git_project), "git", None, note="incomplete Git snapshot (ValueError): input changed while reading"))
    assert watch.poll() is False and watch.active and not writes
    monkeypatch.setattr(fingerprint, "compute", real)
    assert watch.poll() is False and watch.active  # nothing changed in fact


def test_nested_repository_mid_run_is_no_change(git_project, monkeypatch):
    watch, writes = _watch(git_project, "git", monkeypatch)
    nested = git_project / "vendor" / "lib"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=nested, check=True, capture_output=True)
    (nested / "a.py").write_text("x", encoding="utf-8")
    assert fingerprint.compute(str(git_project), "git").value is None  # the snapshot cannot cover it
    assert watch.poll() is False and watch.active and not writes


def test_poll_names_the_change_once(git_project, monkeypatch):
    watch, writes = _watch(git_project, "git", monkeypatch)
    (git_project / "mod.py").write_text("X = 9\n", encoding="utf-8")
    assert watch.poll() is True and watch.seen == ["mod.py"] and not watch.active
    assert len(writes) == 1 and "mod.py" in writes[0][0]


def test_watch_is_off_without_a_start_snapshot(project):
    from aiefficiency import config

    cfg = config.load(str(project))
    unknown = fingerprint.Fingerprint(str(project), "walk", None, note="x")
    row = {"root": str(project), "kind": "walk", "fp_pre": None}
    assert checkrun._InputWatch.start(None, 1, _Spec(), row, cfg, unknown, 0.0) is None


def test_polling_does_not_rewrite_the_git_index(git_project):
    """Review trap: `git diff` rewrites .git/index even with --no-optional-locks; the poll
    uses status and ls-files only, so a commit by another session never meets our index.lock."""
    (git_project / "mod.py").write_text("X = 5\n", encoding="utf-8")  # dirty and inside the racy window
    index = git_project / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    for _ in range(3):
        assert fingerprint.compute(str(git_project), "git").value
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_watch_config_rejects_wrong_values(project):
    from aiefficiency import config

    for text in ("[watch]\ninterval_seconds = -1\n", "[watch]\nstop = 'yes'\n", "[watch]\ninterval_seconds = 'a'\n"):
        (project / ".aiefficiency.toml").write_text(text, encoding="utf-8")
        assert "[watch]" in config.load(str(project)).error
    (project / ".aiefficiency.toml").write_text("", encoding="utf-8")
    cfg = config.load(str(project))
    assert (cfg.watch_interval_s, cfg.watch_stop, cfg.error) == (30.0, False, "")


def test_lost_receipt_keeps_the_watch_note_apart_from_its_reason(project):
    from aiefficiency import store

    p = subprocess.Popen([PY, "-c", "pass"])
    p.wait()
    con = store.connect()
    con.execute("INSERT INTO runs(project, root, kind, cwd, cmd_key, loose_key, t_start, outcome, source, pid, note) "
                "VALUES('x', ?, 'walk', ?, 'c', 'c', ?, 'running', 'run', ?, 'project files changed while it runs')",
                (str(project), str(project), time.time(), p.pid))
    d = checkrun.describe(con, con.execute("SELECT * FROM runs").fetchone())
    con.close()
    assert d["outcome"] == "lost" and d["outcome_reason"] == "runner_lost", d
    assert d["note"] == "project files changed while it runs; runner process ended without recording a result"

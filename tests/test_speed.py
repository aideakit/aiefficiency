"""Speed report of a lead's long checks and the background advisor (1.7.6). Case: a multi-agent test series: the advisor ran
once, by the lead's choice, on one green receipt with a narrow question; the red full runs after it (54.5 of 116 min)
were never analysed, and no file with the ideas existed at the end of the stage."""

import json
import os
import subprocess
import sys
import time

from conftest import Agent, context
from test_long_checks import git, record
from test_long_checks import repo as make_repo

BG = '[speed]\nagent = true\nadvisor = "background"\n'  # AIEFFICIENCY runs the Advisor itself (default: the lead)


def repo(tmp_path, speed=BG):
    p = make_repo(tmp_path)
    (p / ".aiefficiency.toml").write_text(speed, encoding="utf-8")
    return p


def cases(fail=()):
    heavy = [("tests.test_copies", f"test_copy{i}", "fail" if f"test_copy{i}" in fail else "pass", 30.0, "timing")
             for i in range(4)]
    return heavy + [("tests.test_b", f"test_fast{i}", "pass", 2.0, "") for i in range(40)]


def test_replay_hands_tests_to_the_first_free_worker():
    from aiefficiency import speed

    assert speed.replay([3, 3, 3, 3], 2) == 6
    assert speed.replay([5, 1, 1, 1], 2) == 5
    assert speed.replay([], 8) == 0


def test_the_series_of_a_session_with_its_proven_unstable_red_check(tmp_path):
    from aiefficiency import speed, store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    first, _ = record(p, tmp_path, 1, "a", tree, cases(), now - 3000, workers=4, session="lead")
    record(p, tmp_path, 2, "a", tree, cases(), now - 2900, workers=4, session="someone-else")
    red, _ = record(p, tmp_path, 3, "a", tree, cases(fail=("test_copy1",)), now - 2000, workers=4, session="lead")
    last, _ = record(p, tmp_path, 4, "a", tree, cases(), now - 1000, workers=4, session="lead")
    con = store.connect()
    a = speed.analyse(con, last, 420)
    text = speed.render_markdown(a, "t")
    con.close()
    assert [r["id"] for r in a["runs"]] == [first, red, last], a["runs"]  # another session's check is not the lead's
    assert len(a["red"]) == 1 and a["red"][0]["id"] == red and a["red"][0]["wall_s"] == 610.0, a["red"]
    assert a["red"][0]["failed"][0].endswith("test_copy1") and a["red"][0]["unstable_proven_by"] == first, a["red"]
    assert a["unstable_red_wall_s"] == 610.0
    base = a["base"]
    assert base["id"] == last and base["replay_s"] == 50.0, base  # 4 x 30 s + 40 x 2 s on 4 workers
    # The receipt's pytest step took 600 of 610 s. The 560 s gap is from the 50 s replay.
    assert "Gap to model, min" in text and "Outside pytest step, s" in text, text
    assert "gap between observed time and the model: 9.3 min" in text, text
    assert base["outside_pytest_s"] == 10.0 and base["pytest_step_s"] == 600.0, base  # wall 610 - the pytest step
    assert base["replay_gap_s"] == base["outside_s"] == 560.0, base
    assert a["replay_gaps"][-1] == {"id": last, "replay_gap_s": 560.0}
    assert a["outside"][-1] == {"id": last, "outside_s": 560.0}  # legacy JSON key
    cut = {w["change"]: w for w in a["what_if"]}
    assert cut["heavy_files_minus_50"]["saved_s"] > 0 and "unstable_tests_serial_step" in cut, cut
    assert a["noise"] is None, a["noise"]  # two green checks are too few for an estimate
    assert "## Check series" in text and "evidence of flakiness" in text and "Replaying recorded test times" in text, text
    assert "Compare worker counts by running the same tree" in text, text
    assert "The first failure appears after ~" in text and "lack first-failure timing for the pytest step" in text, text  # estimate only


def test_no_proof_when_files_changed_or_many_tests_flipped_and_a_short_check_is_no_base(tmp_path):
    """Review 1.7.6: _proof was looser than signals.unstable; a quick targeted check after the long one became the
    base of the report."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    record(p, tmp_path, 1, "a", tree, cases(), now - 4000, workers=4, session="lead")
    moved, _ = record(p, tmp_path, 2, "a", tree, cases(fail=("test_copy1",)), now - 3000, workers=4, session="lead",
                      changed=True)
    env, _ = record(p, tmp_path, 3, "a", tree, cases(fail=("test_copy0", "test_copy1", "test_copy2")), now - 2000,
                    workers=4, session="lead")
    short, _ = record(p, tmp_path, 4, "a", tree, cases()[:2], now - 1000, workers=4, session="lead")
    con = store.connect()
    con.execute("UPDATE run_meta SET wall_s=5 WHERE run_id=?", (short,))
    a = speed.analyse(con, short, 420)
    proof = {x["id"]: x["unstable_proven_by"] for x in a["red"]}
    assert proof.get(env) is None, a["red"]  # three tests flipping together: a changed environment
    assert moved not in proof or proof[moved] is None, a["red"]  # files changed while it ran
    assert a["base"]["id"] != short and a["base"]["tests"] == 44, a["base"]
    base = {"workers": 4, "tests": 10, "test_s": 0.0, "repo": "r", "tree": "t"}  # JUnit without times
    assert speed._pairs(con, base, time.time()) == []
    con.close()


def test_speed_settings_are_read_and_checked(tmp_path):
    from aiefficiency import config

    p = tmp_path / "p"
    p.mkdir()
    assert config.load(str(p)).speed_min_gap_minutes == 60.0
    assert config.load(str(p)).speed_agent is True  # 1.8.5: on by default
    assert config.load(str(p)).speed_advisor == "lead"  # 1.8.4: when enabled, the session's own agent starts it
    (p / ".aiefficiency.toml").write_text('[speed]\nagent = false\nminutes = 12\ndaily_agent_runs = 1\n'
                                          'report_dir = "out/speed"\nmodel = "opus"\neffort = "high"\n'
                                          'min_gap_minutes = 0\n', encoding="utf-8")
    cfg = config.load(str(p))
    assert (cfg.error, cfg.speed_agent, cfg.speed_minutes, cfg.speed_daily, cfg.speed_report_dir, cfg.speed_model,
            cfg.speed_effort, cfg.speed_min_gap_minutes) == ("", False, 12.0, 1, "out/speed", "opus", "high", 0.0)
    for bad in ('agent = "yes"', 'report_dir = "../x"', 'report_dir = "/abs"', "daily_agent_runs = 99",
                "min_gap_minutes = -1", "min_gap_minutes = 2000", "slowdown_factor = 1.0", "slowdown_factor = 11",
                'model = "fable"', 'model = "gpt-6"', 'effort = "max"',  # the cost limits for automatic agents
                'advisor = "codex"', "advisor = true"):
        (p / ".aiefficiency.toml").write_text(f"[speed]\n{bad}\n", encoding="utf-8")
        cfg = config.load(str(p))
        # Only the speed report and its advisor turn off; reuse, holds and plans keep working.
        assert "[speed]" in cfg.speed_error and not cfg.speed_report and not cfg.speed_agent and cfg.error == "", bad


def test_the_notice_quotes_the_first_sentence_of_substance():
    """1.7.7: an advisor began with "### Answer", and the notice said "First point: Answer"."""
    from aiefficiency import speed_agent

    text = "### Answer\n\n**Failed runs** took a third of the time. Second sentence.\n\n| Change | Evidence |\n|---|---|"
    assert speed_agent.first_point(text) == "Failed runs took a third of the time."
    assert speed_agent.first_point("### Answer\n\n| Change |\n|---|") == ""


def test_the_advisor_uses_only_reading_tools_and_cli_json_shapes_are_read(tmp_path):
    from aiefficiency import config, speed_agent

    argv = speed_agent._argv(config.load(str(tmp_path)))
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert argv[argv.index("--allowedTools") + 1:] == ["Read", "Grep", "Glob"]
    assert "--strict-mcp-config" in argv and "--agent" not in argv
    result = {"type": "result", "result": "ok", "usage": {"input_tokens": 1}}
    assert speed_agent._result(json.dumps(result)) == result
    assert speed_agent._result(json.dumps([{"type": "system"}, result])) == result  # verbose output is an array
    assert speed_agent._result("null") == {} and speed_agent._result("not json") == {}


def test_a_long_check_starts_the_job_and_a_short_old_or_inner_one_does_not(tmp_path, monkeypatch):
    from aiefficiency import procwin, speed_agent

    started = []
    monkeypatch.delenv("AIEFF_SPEED_AGENT")
    monkeypatch.setattr(speed_agent, "spawn", started.append)
    monkeypatch.setattr(procwin, "OWN_JOB_ACTIVE", False)
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    rid, _ = record(p, tmp_path, 1, "a", tree, cases(), time.time(), workers=4, session="lead")
    assert started == [rid]
    record(p, tmp_path, 2, "a", tree, cases(), time.time() - 7 * 3600, workers=4, session="lead")  # an old check
    monkeypatch.setenv("AIEFF_ANALYSIS", "1")
    record(p, tmp_path, 3, "a", tree, cases(), time.time(), workers=4, session="lead")  # inside an analysis
    monkeypatch.delenv("AIEFF_ANALYSIS")
    (p / ".aiefficiency.toml").write_text("[speed]\nminutes = 20\n", encoding="utf-8")  # 610 s is short now
    record(p, tmp_path, 4, "a", tree, cases(), time.time(), workers=4, session="lead")
    assert started == [rid], started


def test_inside_the_runner_the_job_waits_for_the_next_hook_of_any_session(tmp_path, monkeypatch, project):
    """The `aieff run` runner is in a kill-on-close job that forbids breakaway, so a job it
    started ended with it. The runner leaves a mark; the next hook starts the job once."""
    from aiefficiency import paths, procwin, speed_agent

    started = []
    monkeypatch.delenv("AIEFF_SPEED_AGENT")
    monkeypatch.setattr(speed_agent, "spawn", started.append)
    monkeypatch.setattr(procwin, "OWN_JOB_ACTIVE", True)
    p = repo(tmp_path)
    rid, _ = record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time(), workers=4,
                    session="lead")
    assert started == [] and (paths.state_dir() / "speed" / "pending" / f"{rid}.json").is_file()
    monkeypatch.setattr(procwin, "OWN_JOB_ACTIVE", False)
    Agent(project, session="someone", agent_id="helper").run("git status")  # any agent's next shell call
    assert started == [rid]
    Agent(project, session="someone").run("git status")
    assert started == [rid]  # once
    old = paths.state_dir() / "speed" / "pending" / "999.json"
    old.write_text(json.dumps({"run": 999, "t": time.time() - 7 * 3600}), encoding="utf-8")
    assert speed_agent.start_pending() == 0 and started == [rid] and not old.exists()


FAKE = r'''
import json, os, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
assert os.environ.get("AIEFF_ANALYSIS") == "1" and "CLAUDECODE" not in os.environ
case = next(w for w in prompt.split() if w.endswith(".case.json"))
data = json.load(open(case, encoding="utf-8"))
answer = "**Main finding:** failed repeats cost the most, " + str(len(data["runs"])) + " checks.\n\n| Change | ... |"
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": answer, "num_turns": 3,
                  "usage": {"input_tokens": 1200, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 9000,
                            "output_tokens": 450}}))
'''


def _fake(tmp_path, monkeypatch, body=FAKE):
    script = tmp_path / "fake_advisor.py"
    script.write_text(body, encoding="utf-8")
    monkeypatch.setenv("AIEFF_SPEED_AGENT_ARGV", json.dumps([sys.executable, "-I", "-B", str(script)]))


def test_the_job_writes_the_report_runs_the_advisor_once_and_leaves_one_notice(tmp_path, monkeypatch):
    from aiefficiency import paths, speed_agent

    _fake(tmp_path, monkeypatch)
    p = repo(tmp_path)
    (p / ".gitignore").write_text("/Artifacts/\n", encoding="utf-8")
    tree = git(p, "rev-parse", "HEAD^{tree}")
    # 1.8.0: the advisor runs only on a problem — here an unseen red check.
    first, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time() - 700, workers=4,
                      session="lead-session")
    assert speed_agent.job(first) == 0
    reports = list((p / "Artifacts" / "AIEFFICIENCY").glob("speed_*_lead-ses.md"))
    assert len(reports) == 1, reports
    text = reports[0].read_text(encoding="utf-8")
    assert "**Main finding:** failed repeats cost the most, 1 checks." in text, text
    assert f"for checks #{first}" in text and "Read-only Advisor" in text, text
    assert text.index("## Advisor") < text.index("## Check series"), text  # the advice first (a lead read only 24 lines)
    ledger = [json.loads(x) for x in (paths.state_dir() / "speed" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["phase"] for r in ledger] == ["start", "end"] and ledger[0]["agent"] and not ledger[1]["agent"], ledger
    assert ledger[1]["ok"] and ledger[1]["tokens"] == {"input": 1200, "cache_write": 300, "cache_read": 9000,
                                                       "output": 450}, ledger
    # A green check later: the numbers refresh, the advisor (nothing new for it) is not run again.
    second, _ = record(p, tmp_path, 2, "a", tree, cases(), time.time(), workers=4, session="lead-session")
    assert speed_agent.job(second) == 0
    assert len((paths.state_dir() / "speed" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert f"| {second} |" in reports[0].read_text(encoding="utf-8")
    note = speed_agent.take_notice("lead-session")
    assert note and str(reports[0]) in note and "failed repeats" in note, note
    assert speed_agent.take_notice("lead-session") is None


def test_the_daily_limit_and_an_unignored_folder(tmp_path, monkeypatch):
    from aiefficiency import paths, speed_agent

    _fake(tmp_path, monkeypatch)
    p = repo(tmp_path)  # Artifacts is not ignored here: the report goes to the state folder
    (p / ".aiefficiency.toml").write_text(BG + "daily_agent_runs = 1\n", encoding="utf-8")
    tree = git(p, "rev-parse", "HEAD^{tree}")
    first, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time() - 2000, workers=4,
                      session="lead")
    speed_agent.job(first)
    # Another lead session of the same repository: its first look would be due, but the repository's run is used.
    red, _ = record(p, tmp_path, 2, "a", tree, cases(fail=("test_copy2",)), time.time(), workers=4, session="other")
    speed_agent.job(red)
    assert not (p / "Artifacts").exists()
    reports = sorted((paths.state_dir() / "speed" / "reports").rglob("speed_*.md"))
    assert len(reports) == 2, reports
    other = next(r for r in reports if r.name.endswith("_other.md")).read_text(encoding="utf-8")
    assert "Advisor reached the limit of 1 runs per repository in 24 hours." in other, other
    assert len((paths.state_dir() / "speed" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_at_most_one_advisor_run_an_hour_and_the_next_covers_the_checks_in_between(tmp_path, monkeypatch):
    """A red check inside the gap only refreshes the numbers and says when the
    next analysis may run; after the gap the next job runs the advisor over the whole series, that red check included."""
    from aiefficiency import paths, speed_agent

    _fake(tmp_path, monkeypatch)
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    first, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time() - 600, workers=4,
                      session="lead")
    speed_agent.job(first)
    red, _ = record(p, tmp_path, 2, "a", tree, cases(fail=("test_copy2",)), time.time(), workers=4, session="lead")
    speed_agent.job(red)
    ledger = paths.state_dir() / "speed" / "ledger.jsonl"
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert [r["phase"] for r in rows] == ["start", "end"], rows  # no second run inside the gap
    report = next((paths.state_dir() / "speed" / "reports").rglob("speed_*.md")).read_text(encoding="utf-8")
    assert "Advisor can run again after " in report and "minimum gap 60 min" in report, report
    assert f"| {red} |" in report, report  # the numbers include the red check already
    # The hour has passed: the next job runs the advisor, and the red check is part of what it is given.
    rows[0]["t"] -= 3700
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    speed_agent.job(red)
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert [r["phase"] for r in rows] == ["start", "end", "start", "end"], rows
    assert red in rows[3]["runs"] and rows[3]["ok"], rows[3]
    report = next((paths.state_dir() / "speed" / "reports").rglob("speed_*.md")).read_text(encoding="utf-8")
    assert "Advisor can run again after" not in report and f"for checks #{first}, #{red}" in report, report


def test_the_advisor_runs_on_a_slowdown_and_not_on_a_normal_green_check(tmp_path, monkeypatch):
    """1.8.0: the advisor only when there is a problem — an unseen red check or a slowdown of at least
    [speed] slowdown_factor (1.3) against the median of the last green comparable checks; no first-series run."""
    from aiefficiency import paths, speed_agent

    _fake(tmp_path, monkeypatch)
    p = repo(tmp_path)
    (p / ".aiefficiency.toml").write_text('[checks]\nfull = "run_checks --changed"\n' + BG + 'min_gap_minutes = 0\n',
                                          encoding="utf-8")  # the recorded command is the project's full check
    tree = git(p, "rev-parse", "HEAD^{tree}")
    ledger = paths.state_dir() / "speed" / "ledger.jsonl"
    now = time.time()
    for n in range(1, 4):  # three comparable green checks of 10 min (another session: the baseline is repository-wide)
        record(p, tmp_path, n, "a", tree, cases(), now - 9000 + n * 700, workers=4, session="earlier", wall=600)
    normal, _ = record(p, tmp_path, 4, "a", tree, cases(), now - 3000, workers=4, session="lead", wall=660)
    speed_agent.job(normal)  # ×1.1: a green check of normal length
    assert not ledger.exists(), ledger.read_text(encoding="utf-8")
    report = next((paths.state_dir() / "speed" / "reports").rglob("speed_*_lead.md")).read_text(encoding="utf-8")
    assert "Advisor skipped this update because the series has no new unexpected failures" in report and "×1.10 (10.0)" in report, report
    slow, _ = record(p, tmp_path, 5, "a", tree, cases(), now, workers=4, session="lead", wall=840)
    speed_agent.job(slow)  # 14 min against the median of 10, 10, 10, 11 min (green checks before it): ×1.4
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert [r["phase"] for r in rows] == ["start", "end"], rows
    report = next((paths.state_dir() / "speed" / "reports").rglob("speed_*_lead.md")).read_text(encoding="utf-8")
    assert f"Triggered by slowdown in #{slow}, 14.0 min, ×1.40 the median of 10.0 min (4 prior passing checks)" in report, report
    assert f"Slowdown in #{slow}" in report, report


def test_an_intended_red_marked_even_minutes_after_the_check_gets_no_advisor(tmp_path, monkeypatch):
    """A red the lead marks `aieff mark expected-red N`
    (a test turned red on purpose, a TDD red step) is no reason to run the advisor; the mark often comes a minute after
    the check ends, so the job waits RED_GRACE_S for a fresh red and reads the marks again."""
    from aiefficiency import checkrun, paths, speed_agent, store

    _fake(tmp_path, monkeypatch)
    monkeypatch.setenv("AIEFF_SPEED_RED_GRACE_S", "300")
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    red, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time(), workers=4, session="lead")
    waited = []

    def lead_marks_it_meanwhile(seconds):  # the lead marks the red while the job waits
        waited.append(seconds)
        con = store.connect()
        checkrun.mark_expected_red(con, red, "TDD red step: new rule test")
        con.close()

    monkeypatch.setattr(speed_agent, "_grace_sleep", lead_marks_it_meanwhile)
    speed_agent.job(red)
    assert waited and 200 < waited[0] <= 300, waited
    assert not (paths.state_dir() / "speed" / "ledger.jsonl").exists()  # no advisor run
    report = next((paths.state_dir() / "speed" / "reports").rglob("speed_*.md")).read_text(encoding="utf-8")
    assert "Expected failure marked with `aieff mark expected-red` (TDD red step: new rule test)." in report
    assert "failed (expected)" in report and "Advisor skipped this update because the series has no new unexpected failures" in report, report
    # An unmarked fresh red still gets its analysis after the wait.
    other, _ = record(p, tmp_path, 2, "a", tree, cases(fail=("test_copy1",)), time.time(), workers=4, session="lead2")
    monkeypatch.setattr(speed_agent, "_grace_sleep", waited.append)
    speed_agent.job(other)
    rows = [json.loads(x) for x in (paths.state_dir() / "speed" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["phase"] for r in rows] == ["start", "end"] and other in rows[1]["runs"], rows


def test_a_full_check_shorter_than_seven_minutes_starts_no_job(tmp_path, monkeypatch):
    """1.8.0: FULL_MIN_S 120 -> 420 s, so a short full check does not even refresh the report."""
    from aiefficiency import procwin, speed_agent

    started = []
    monkeypatch.delenv("AIEFF_SPEED_AGENT")
    monkeypatch.setattr(speed_agent, "spawn", started.append)
    monkeypatch.setattr(procwin, "OWN_JOB_ACTIVE", False)
    p = repo(tmp_path)
    (p / ".aiefficiency.toml").write_text('[checks]\nfull = "run_checks --changed"\n[speed]\nminutes = 20\n',
                                          encoding="utf-8")
    tree = git(p, "rev-parse", "HEAD^{tree}")
    record(p, tmp_path, 1, "a", tree, cases(), time.time(), workers=4, session="lead", wall=300)
    assert started == []
    long_full, _ = record(p, tmp_path, 2, "a", tree, cases(), time.time(), workers=4, session="lead", wall=450)
    assert started == [long_full]  # the full check from 7 min, below the project's 20-min threshold


def test_the_report_prices_an_early_stop_from_the_receipt_timing(tmp_path):
    """1.8.1: the project runner run_checks records per step when the first failure arrived and how long the step ran on
    (`first_failure_s`, `after_first_failure_s`; a red --changed run: 33.4 s and 63.0 s of 96.3 s).
    The report prices an early stop with them; a receipt without them keeps the share estimate."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    timed = [{"name": "ruff", "duration_s": 1}, {"name": "pytest", "duration_s": 600, "first_failure_s": 120.0,
                                                  "after_first_failure_s": 480.0}]
    red, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time() - 1000, workers=4,
                    session="lead", steps=timed)
    plain, _ = record(p, tmp_path, 2, "a", tree, cases(fail=("test_copy1",)), time.time(), workers=4, session="lead")
    con = store.connect()
    a = speed.analyse(con, plain, 420)
    text = speed.render_markdown(a)
    con.close()
    e = a["early_stop"]
    assert (e["runs"], e["saved_s"], e["without_timing"], e["gates"]) == ([red], 480.0, 1, []), e
    assert "2.0 min into pytest. The step ran for another 8.0 min (receipt timing)." in text, text
    assert f"Up to 8.0 min across failed runs #{red} from receipt timings" in text, text
    assert "Failed working runs without first-failure timestamps: 1." in text, text


def test_short_early_stop_times_read_in_seconds():
    """1.8.2: a red run stopped 1.766 s after its first failure, and the report said "Up to 0.0 min"."""
    from aiefficiency import speed

    assert (speed._dur(1.766), speed._dur(2.332), speed._dur(42.4), speed._dur(480.0)) == ("1.8 s", "2.3 s", "42 s",
                                                                                           "8.0 min")
    text = speed._early_stop_text({"runs": [7], "saved_s": 1.8, "without_timing": 0})
    assert "Up to 1.8 s across failed runs #7 from receipt timings" in text, text


def test_a_failed_advisor_is_reported_and_a_running_job_leaves_a_mark(tmp_path, monkeypatch):
    from aiefficiency import paths, speed_agent

    _fake(tmp_path, monkeypatch, "import sys\nsys.stdin.read()\nprint('not json')\nsys.exit(3)\n")
    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    rid, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time(), workers=4, session="lead")
    speed_agent.job(rid)
    report = next((paths.state_dir() / "speed" / "reports").rglob("speed_*.md")).read_text(encoding="utf-8")
    assert "The latest Advisor attempt returned no answer (exit 3: no output)." in report, report
    assert speed_agent.take_notice("lead") is None
    cases_dir = paths.state_dir() / "speed" / "cases"
    lock = next(f for f in cases_dir.glob("*.json") if not f.name.endswith(".case.json")).with_suffix(".lock")
    lock.write_text(json.dumps({"pid": os.getpid(), "t": time.time()}), encoding="utf-8")  # a live job holds it
    assert speed_agent.job(rid) == 0 and lock.with_suffix(".more").exists()


def _phases():
    from aiefficiency import paths

    ledger = paths.state_dir() / "speed" / "ledger.jsonl"
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()] if ledger.exists() else []
    return [r["phase"] for r in rows], rows


def _client(rid, client):
    from aiefficiency import store

    con = store.connect()
    con.execute("UPDATE runs SET client=? WHERE id=?", (client, rid))
    con.commit()
    con.close()


def test_by_default_the_sessions_own_agent_starts_the_advisor_and_records_the_answer(tmp_path, monkeypatch):
    """1.8.4: with the Advisor enabled, a Codex session's long check no longer starts Claude Code in the background.
    AIEFFICIENCY writes the task and asks the session's own agent, which chooses the model and effort, starts a
    read-only subagent of its client and records the answer."""
    import re
    from pathlib import Path

    from aiefficiency import speed_agent

    marker = tmp_path / "claude_started"
    _fake(tmp_path, monkeypatch, f"open({str(marker)!r}, 'w').close()\n")
    p = repo(tmp_path, "")  # 1.8.5: no [speed] settings at all, the Advisor is on by default
    (p / ".gitignore").write_text("/Artifacts/\n", encoding="utf-8")
    tree = git(p, "rev-parse", "HEAD^{tree}")
    red, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time() - 700, workers=4,
                    session="codex-lead")
    _client(red, "codex")
    assert speed_agent.job(red) == 0
    assert not marker.exists()  # AIEFFICIENCY started no Claude Code process
    report = next((p / "Artifacts" / "AIEFFICIENCY").glob("speed_*.md"))
    assert "The Advisor review is waiting for the session's lead agent" in report.read_text(encoding="utf-8")
    phases, rows = _phases()
    assert phases == ["request"] and rows[0]["by"] == "lead" and "model" not in rows[0], rows
    note = speed_agent.take_notice("codex-lead")
    assert note and "Start a read-only subagent of your own client" in note and str(report) in note, note
    assert "advisor-record --case " in note, note
    case = re.search(r"--case ([0-9a-f]{16})", note).group(1)
    task = Path(re.search(r"the task in (\S+) as it is", note).group(1)).read_text(encoding="utf-8")
    assert "started by the lead agent" in task and "Only read: edit no file" in task and f"#{red}" in task, task
    assert "started in the background" not in task and "Nobody can answer" not in task, task
    # A passing check meanwhile refreshes the waiting request: no second count against the limits, no second notice.
    green, _ = record(p, tmp_path, 2, "a", tree, cases(), time.time(), workers=4, session="codex-lead")
    _client(green, "codex")
    speed_agent.job(green)
    assert _phases()[0] == ["request"] and speed_agent.take_notice("codex-lead") is None
    answer = "**Main point:** the unstable test_copy0 took a third of the series.\n\n| Change | ... |"
    assert speed_agent.record(case, answer=answer, model="gpt-5.5", effort="medium")[0] == 0
    text = report.read_text(encoding="utf-8")
    assert "the unstable test_copy0 took a third" in text and "waiting for the session's lead" not in text, text
    assert ("Advisor review started by the lead agent (codex; model gpt-5.5, effort medium, as reported by the lead)"
            " at ") in text and f"for checks #{red}, #{green}." in text, text
    phases, rows = _phases()
    assert phases == ["request", "end"] and rows[1]["source"] == "lead" and rows[1]["model"] == "gpt-5.5", rows
    assert (rows[1]["client"], rows[1]["effort"], rows[1]["reported_by"]) == ("codex", "medium", "lead"), rows
    assert speed_agent.record(case, answer="again")[0] == 2  # nothing is waiting any more
    speed_agent.job(green)  # the failed check is reviewed now: nothing to ask
    assert _phases()[0] == ["request", "end"]


def test_a_declined_request_frees_the_limit_and_its_checks_are_not_asked_again(tmp_path):
    from aiefficiency import cli, speed_agent

    p = repo(tmp_path, "[speed]\nagent = true\ndaily_agent_runs = 1\nmin_gap_minutes = 0\n")
    tree = git(p, "rev-parse", "HEAD^{tree}")
    red, _ = record(p, tmp_path, 1, "a", tree, cases(fail=("test_copy0",)), time.time() - 700, workers=4,
                    session="lead")
    speed_agent.job(red)
    note = speed_agent.take_notice("lead")
    case = note.split("--case ")[1].split()[0]
    assert speed_agent.record("not-a-case", answer="x")[0] == 2
    assert speed_agent.record(case, answer="x", model="a;b")[0] == 2  # only short plain names
    assert cli.main(["advisor-record", "--case", case, "--declined", "red step of test-first work"]) == 0
    phases, rows = _phases()
    assert phases == ["request", "declined"] and speed_agent.agent_runs_today(rows[0]["scope"]) == 0, rows
    report = next((speed_agent._dir() / "reports").rglob("speed_*.md")).read_text(encoding="utf-8")
    assert "The lead declined the review on" in report and "red step of test-first work" in report, report
    speed_agent.job(red)  # the declined failed check is not asked about again
    assert _phases()[0] == ["request", "declined"] and speed_agent.take_notice("lead") is None
    other, _ = record(p, tmp_path, 2, "a", tree, cases(fail=("test_copy2",)), time.time() - 600, workers=4,
                      session="lead")
    speed_agent.job(other)  # a new failed check: asked, and the declined request left the daily run free
    assert _phases()[0] == ["request", "declined", "request"]
    assert "Your long checks need a read-only speed review" in speed_agent.take_notice("lead")


def test_the_lead_sees_the_notice_on_its_next_shell_call_and_a_subagent_does_not(project):
    from aiefficiency import paths, speed_agent

    d = paths.state_dir() / "speed" / "notices"
    d.mkdir(parents=True)
    lead = Agent(project, session="lead-1")
    sub = Agent(project, session="lead-1", agent_id="helper")
    speed_agent._notice("lead-1", "case-a", project / "r.md", "**Main finding:** stabilize the flaky test first.")
    speed_agent._notice("lead-1", "case-b", project / "other.md", "Another repository.")  # one per repository
    _, post = sub.run("git status")
    assert "speed report" not in context(post[0])
    _, post = lead.run("git status")
    text = context(post[0])
    assert "speed report of this session's long checks is ready" in text and "Main finding: stabilize the flaky test" in text
    assert "other.md" in text, text
    _, post = lead.run("git log -1")
    assert "speed report" not in context(post[0])


def test_aieff_report_speed_prints_the_report(tmp_path):
    from aiefficiency import paths

    p = repo(tmp_path)
    rid, _ = record(p, tmp_path, 1, "a", git(p, "rev-parse", "HEAD^{tree}"), cases(), time.time(), workers=4)
    env = {**os.environ, "AIEFF_STATE_DIR": str(paths.state_dir()), "PYTHONIOENCODING": "utf-8"}
    out = subprocess.run([sys.executable, "-I", "-B", "bin/aieff.py", "report", "--speed", "--run", str(rid)],
                         capture_output=True, text=True, encoding="utf-8", env=env,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), check=False)
    assert out.returncode == 0 and "## Check series" in out.stdout and f"| {rid} |" in out.stdout, out.stdout + out.stderr


# --- 1.8.7: corrections from a real multi-agent speed report --------------------------------------------------------

LOOSE = "run_checks --changed"  # the fixture's own command stands for the project's [checks] full


def receipt_check(p, tmp_path, n, t_end, *, wall=610, busy=1.0, junit=0.5, scale=1.0, fail=(), tree=None, workers=4,
                  wait=0.0):
    """A check with a full project receipt: steps[pytest].duration_s and after_junit_s, machine_load (busy_cores of
    cpus 16) and lock.waited_s."""
    heavy = [("tests.test_copies", f"test_copy{i}", "fail" if f"test_copy{i}" in fail else "pass", 30.0 * scale, "x")
             for i in range(4)]
    tests = heavy + [("tests.test_b", f"test_fast{i}", "pass", 2.0 * scale, "") for i in range(40)]
    tree = tree or git(p, "rev-parse", "HEAD^{tree}")
    steps = [{"name": "ruff", "duration_s": 0.1}, {"name": "pytest", "duration_s": wall - 7.2, "after_junit_s": junit}]
    rid, _ = record(p, tmp_path, n, "a", tree, tests, t_end, workers=workers, session="lead", steps=steps, wall=wall)
    path = tmp_path / f"r{n}.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    d.update({"machine_load": {"sample_s": 1.0, "busy_cores": busy, "cpus": 16, "top": []},
              "lock": {"door": "main", "waited_s": wait}})
    path.write_text(json.dumps(d), encoding="utf-8")
    return rid


def series_of(p, tmp_path, now, specs):
    ids = [receipt_check(p, tmp_path, 10 + i, now - 20000 + 2000 * i, **kw) for i, kw in enumerate(specs)]
    return ids


def test_three_numbers_outside_pytest_inside_after_junit_and_the_models_gap(tmp_path):
    """A real check had 7.2 s outside the pytest step and 178.4 s of pytest after JUnit; the report showed one number,
    3.3 min "outside pytest"."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    now = time.time()
    ids = series_of(p, tmp_path, now, [{}, {"junit": 178.4}, {}])
    con = store.connect()
    a = speed.analyse(con, ids[-1], 420, full_loose=LOOSE)
    text = speed.render_markdown(a)
    con.close()
    mid = next(r for r in a["runs"] if r["id"] == ids[1])
    assert mid["outside_pytest_s"] == 7.2 and mid["after_junit_s"] == 178.4, mid
    assert mid["replay_gap_s"] == mid["outside_s"] == 560.0, mid  # the legacy key stays
    assert a["after_junit"] == [{"id": ids[1], "after_junit_s": 178.4, "saves_s": 177.9}], a["after_junit"]
    assert f"#{ids[1]}: pytest ran on for 3.0 min after writing JUnit (accumulated pytest temp folders)" in text, text
    assert "a fresh `--basetemp` root saves about 3.0 min" in text, text
    assert a["base"]["outside_pytest_s"] == 7.2 and a["base"]["after_junit_s"] == 0.5, a["base"]
    assert "pytest ran on for 0" not in text  # 0.5 s is no signal


def test_a_missing_receipt_file_shows_dashes_not_an_error(tmp_path):
    from aiefficiency import speed, store

    p = repo(tmp_path)
    now = time.time()
    ids = series_of(p, tmp_path, now, [{}, {}])
    (tmp_path / f"r{10 + 1}.json").unlink()
    con = store.connect()
    a = speed.analyse(con, ids[-1], 420)
    text = speed.render_markdown(a)
    con.close()
    last = a["runs"][-1]
    assert last["outside_pytest_s"] is None and last["after_junit_s"] is None and not a["after_junit"], last
    assert "## Check series" in text


def test_a_check_started_under_load_is_marked_and_stays_out_of_medians_and_slowdowns(tmp_path):
    """A real check started with 13.97 of 16 CPUs busy and was reported as a x1.71 slowdown against the median."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    now = time.time()
    specs = [{"wall": 610}] * 4 + [{"wall": 1050, "busy": 13.97, "wait": 3481.5}, {"wall": 1000}, {"wall": 620}]
    ids = series_of(p, tmp_path, now, specs)
    loaded, after = ids[4], ids[5]
    con = store.connect()
    a = speed.analyse(con, ids[-1], 420, full_loose=LOOSE)
    s_loaded = speed.slowdown(con, loaded, LOOSE)
    s_after = speed.slowdown(con, after, LOOSE)
    text = speed.render_markdown(a)
    con.close()
    assert s_loaded["loaded"] and s_loaded["ratio"] == 1.72 and s_loaded["load_share"] == 0.873, s_loaded
    assert loaded not in [x["id"] for x in a["slowdowns"]], a["slowdowns"]  # not a reason for the advisor
    assert after in [x["id"] for x in a["slowdowns"]], a["slowdowns"]  # the same wall, a quiet start: a real slowdown
    assert s_after["median_s"] == 610.0 and s_after["n"] == 4 and s_after["excluded_loaded"] == 1, s_after
    assert f"#{loaded}: ×1.72 the median, but the check started under load (13.97 of 16 logical CPUs busy" in text, text
    assert "slot wait 58.0 min" in text and "not counted as a slowdown" in text, text


def test_noise_counts_only_comparable_green_quiet_checks_with_a_robust_measure(tmp_path):
    """(max - min) / min over red, loaded and other-tree checks once gave a meaningless 109.5 %."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    now = time.time()
    specs = [{"scale": 1.0}, {"scale": 1.02}, {"scale": 0.98}, {"scale": 2.0, "busy": 12.0},
             {"scale": 1.0, "fail": ("test_copy1",)}, {"scale": 1.01}]
    ids = series_of(p, tmp_path, now, specs)
    con = store.connect()
    a = speed.analyse(con, ids[-1], 420)
    few = speed.analyse(con, ids[1], 420)
    text = speed.render_markdown(a)
    con.close()
    n = a["noise"]
    assert n["runs"] == [ids[0], ids[1], ids[2], ids[5]] and n["measure"] == "MAD", n
    assert n["spread_pct"] < 3.0, n  # the loaded x2 and the red check are out
    assert "differed in mean test time by" in text and "variation not estimated" not in text, text
    assert few["noise"] is None  # only two checks existed then


def test_noise_is_not_estimated_from_fewer_than_three_comparable_checks(tmp_path):
    from aiefficiency import speed, store

    p = repo(tmp_path)
    ids = series_of(p, tmp_path, time.time(), [{"scale": 1.0}, {"scale": 1.5, "busy": 12.0}, {"scale": 1.02}])
    con = store.connect()
    a = speed.analyse(con, ids[-1], 420)
    text = speed.render_markdown(a)
    con.close()
    assert a["noise"] is None and "variation not estimated" in text, a["noise"]


def test_the_early_stop_is_priced_for_working_runs_only_not_for_the_gate(tmp_path):
    """In a real series all three red checks were merge gates, where `--fail-fast` is forbidden, yet the report
    promised 51.5 min from stopping early."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    timed = [{"name": "pytest", "duration_s": 600, "first_failure_s": 120.0, "after_first_failure_s": 480.0}]
    tree = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    reds = [record(p, tmp_path, 30 + i, "a", tree, cases(fail=("test_copy0",)), now - 3000 + 500 * i, workers=4,
                   session="lead", steps=timed)[0] for i in range(3)]
    con = store.connect()
    gate = speed.analyse(con, reds[-1], 420, full_loose=LOOSE, full_cmd=LOOSE)
    work = speed.analyse(con, reds[-1], 420)
    text = speed.render_markdown(gate)
    con.close()
    e = gate["early_stop"]
    assert e["runs"] == [] and e["saved_s"] == 0 and e["gates"] == reds and e["working"] == 0, e
    assert "No failed working runs, so nothing to save." in text and "Failed checks before a merge: 3" in text, text
    assert "[checks] full" in e["gate_rule"], e
    assert work["early_stop"]["runs"] == reds and work["early_stop"]["saved_s"] == 1440.0, work["early_stop"]
    assert work["early_stop"]["gates"] == []


def test_is_gate_rules():
    from aiefficiency import speed

    ui = {"flags": ["--full", "--ui"], "loose_key": "k1"}
    plain = {"flags": ["--full"], "loose_key": "k1"}
    assert speed.is_gate(ui)[0] and not speed.is_gate(plain)[0]  # no declaration: --full --ui is the gate
    declared = "scripts/run_checks.py --full"
    assert speed.is_gate(ui, declared, "k0")[0] and speed.is_gate(plain, declared, "k0")[0]
    assert speed.is_gate({"flags": [], "loose_key": "k9"}, "make check", "k9")[0]
    assert not speed.is_gate({"flags": [], "loose_key": "k8"}, "make check", "k9")[0]


def test_workers_above_the_physical_cores_are_marked_unreliable(tmp_path):
    """16 workers on 16 logical (8 physical) CPUs read as an attainable 6.6 min."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    ids = series_of(p, tmp_path, time.time(), [{}])
    con = store.connect()
    a = speed.analyse(con, ids[-1], 420, physical=6)
    text = speed.render_markdown(a)
    con.close()
    rows = {r["workers"]: r["reliable"] for r in a["workers"]["replay"]}
    assert rows == {4: True, 6: True, 8: False, 12: False, 16: False}, rows
    assert a["workers"]["physical_cores"] == 6
    assert "8 workers — " in text and "(unreliable)" in text and "physical cores (6" in text, text
    assert speed.physical_cores()[0] >= 1


def test_a_physical_copy_joins_the_series_of_its_repository_by_the_root_commit(tmp_path):
    """A final check ran in a physical copy of the repository and got a report of one check: the key was the `.git`
    path."""
    from aiefficiency import speed, store

    p = repo(tmp_path)
    copy = tmp_path / "stand"
    git(tmp_path, "clone", "-q", str(p), str(copy))
    tree = git(p, "rev-parse", "HEAD^{tree}")
    now = time.time()
    steps = [{"name": "pytest", "duration_s": 600}]
    a1, _ = record(p, tmp_path, 51, "a", tree, cases(), now - 5000, workers=4, session="lead", steps=steps)
    a2, _ = record(p, tmp_path, 52, "a", tree, cases(), now - 3000, workers=4, session="lead", steps=steps)
    last, _ = record(copy, tmp_path, 53, "a", tree, cases(), now - 1000, workers=4, session="lead", steps=steps)
    con = store.connect()
    repos = [con.execute("SELECT repo FROM run_meta WHERE run_id=?", (i,)).fetchone()[0] for i in (a1, a2, last)]
    a = speed.analyse(con, last, 420)
    keys = speed.repo_keys(con, repos[2], str(copy), now - 86400)
    con.close()
    assert repos[0] == repos[1] != repos[2], repos  # old rows keep their path key, nothing is migrated
    assert set(keys) == {repos[0], repos[2]}, keys
    assert [r["id"] for r in a["runs"]] == [a1, a2, last], [r["id"] for r in a["runs"]]


def test_the_project_id_of_the_toml_names_the_repository_before_the_root_commit(tmp_path):
    from aiefficiency import speed

    one, two = tmp_path / "one", tmp_path / "two"
    for d in (one, two):
        d.mkdir()
        (d / ".aiefficiency.toml").write_text('[project]\nid = "demo-project"\n', encoding="utf-8")
    assert speed.repo_identity(str(one)) == speed.repo_identity(str(two)) == "id:demo-project"
    assert speed.repo_identity(str(tmp_path / "missing")) is None
    git(tmp_path, "init", "-q", "-b", "master", "three")
    assert speed.repo_identity(str(tmp_path / "three")) is None  # no commit yet: nothing to name it by


def test_the_busy_load_threshold_is_read_from_the_speed_table(tmp_path):
    from aiefficiency import config

    (tmp_path / ".aiefficiency.toml").write_text("[speed]\nbusy_load_pct = 70\n", encoding="utf-8")
    assert config.load(str(tmp_path)).speed_busy_load_pct == 70.0
    (tmp_path / ".aiefficiency.toml").write_text("[speed]\nbusy_load_pct = 0\n", encoding="utf-8")
    assert "busy_load_pct" in config.load(str(tmp_path)).speed_error

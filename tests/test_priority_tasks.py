"""1.9.7: the speed advisor's top remedy becomes a task of the repository.

Cases: in one series the same three ideas were recorded twice in other words (2 = 5, 3 = 6); the 1.9.4 state generation
started without the speed folder; the PRIORITY block, the task's life (take, lapse, resolve, expire, supersede), its line
at the end of `aieff run|result|wait`, after the start card, before a check command, never to a subagent, and
OPEN_TASKS.md for the owner."""

import json
import os
import subprocess
import sys
import time

import pytest
from conftest import Agent
from test_advisor_requests import GOOD, _request
from test_compare_verdict import REAL_AFTER, REAL_BEFORE, check
from test_speed import _phases

from aiefficiency import cli, speed_agent, startup, store, tasks
from aiefficiency.attribution import Actor

LEAD, OTHER = Actor("claude", "lead-session"), Actor("codex", "other-session")
BLOCK = {"id": "fresh-pytest-tmp", "action": "Give each pytest run a fresh temporary root",
         "decider": "lead", "verify": "the next full check", "metric": "step:pytest"}
CASE = "0123456789abcdef"


def _task(root, now=None, **kw):
    scope = tasks.scope_of(str(root), "git")
    task, what = tasks.from_answer({**BLOCK, **kw}, scope=scope, main=str(root), project="p", case=CASE, rid="r1",
                                   proposal=kw.pop("proposal", None), by={"client": "codex"}, now=now)
    return scope, task, what


def _as(monkeypatch, session, client="claude"):
    for k in list(os.environ):
        if k.startswith("CODEX_") or k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID"):
            monkeypatch.delenv(k)
    if client == "claude":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    else:
        monkeypatch.setenv("CODEX_THREAD_ID", session)


# --- one idea, one proposal -----------------------------------------------------------------------------------------

REAL = [  # a series as recorded by 1.9.4 (statuses as the lead marked them)
    ("done", "1. Request the stop only after the fake Desktop reports ready in the tray-close scenarios"),
    ("measured", "2. Fresh pytest temporary root for the copy with a long cleanup. repeat, not done since 01.01 16:26"),
    ("not-done", ("3. Measure copying prepared repositories for test_manager.py and test_copies.py. "
                  "repeat, not done since 01.01 16:26")),
    ("done", "1. When the fixture catalog changes, check its contract together with the new scenarios"),
    ("measured", "2. For a long pytest cleanup use a fresh temporary root for a targeted rerun"),
    ("not-done", ("3. Measure the copying of prepared Git repositories for test_manager.py and test_copies.py. "
                  "repeat, not done since 01.01 16:26")),
]


def test_the_recorded_rewordings_are_one_idea_and_different_ideas_stay_apart():
    assert speed_agent.same_idea(REAL[1][1], REAL[4][1])
    assert speed_agent.same_idea(REAL[2][1], REAL[5][1])
    assert not speed_agent.same_idea(REAL[0][1], REAL[3][1])
    assert not speed_agent.same_idea(REAL[1][1], REAL[2][1])
    assert not speed_agent.same_idea("8 workers and the slot", "Rerun the failed IDs before a full check")


def test_recorded_duplicates_fold_into_the_first_and_a_new_answer_adds_none(tmp_path):
    props = [{"n": i + 1, "idea": idea, "t": 1000.0 + i, "status": status} for i, (status, idea) in enumerate(REAL)]
    table = speed_agent.earlier_table(props)
    rows = [x for x in table.splitlines() if x.startswith("| ") and not x.startswith("| #")]
    assert [x.split("|")[1].strip() for x in rows] == ["1", "2", "3", "4"], table
    assert "proposed again 1 time" in rows[2], rows[2]
    st = {"proposals": props}
    answer = ("Answer.\n\n| Change | Evidence | Estimated gain | Coverage and assumptions | Decision owner | "
              "First measurement |\n|---|---|---|---|---|---|\n"
              "| [fresh-pytest-tmp] Fresh pytest temporary root for a long cleanup | a | b | c | d | e |\n"
              "| [git-fixture-copy] Measure copying prepared repositories for test_manager.py and "
              "test_copies.py | a | b | c | d | e |\n")
    speed_agent._merge_proposals(st, answer, 2000.0, "r2")
    firsts = [p for p in st["proposals"] if not p.get("dup_of")]
    assert [p["n"] for p in firsts] == [1, 2, 3, 4], firsts
    assert firsts[1]["remedy"] == "fresh-pytest-tmp" and firsts[2]["remedy"] == "git-fixture-copy", firsts
    assert [p.get("dup_of") for p in st["proposals"]][4:] == [2, 3], st["proposals"]


def test_remedy_ids_decide_before_wording_and_a_number_column_is_not_the_idea():
    text = ("| # | Change | Evidence | Estimated gain | Coverage | Decision owner | First measurement |\n"
            "|---|---|---|---|---|---|---|\n"
            "| 1 | [slot-eight] Eight workers | a | b | c | d | e |\n"
            "| 2 | [slot-six] Eight workers | a | b | c | d | e |\n")
    assert speed_agent.proposal_rows(text) == [("slot-eight", "Eight workers"), ("slot-six", "Eight workers")]
    st = {}
    speed_agent._merge_proposals(st, text, 1.0, "r1")
    assert [p["n"] for p in st["proposals"]] == [1, 2]  # same words, two remedies
    speed_agent._merge_proposals(st, "| Idea |\n|---|\n| [slot-eight] Entirely different words about the slot |\n",
                                 2.0, "r2")
    assert len(st["proposals"]) == 2 and st["proposals"][0]["repeats"] == 1, st["proposals"]
    no_header = "| 1 | Rerun failed IDs |\n|---|---|\n| 1 | Rerun failed IDs |\n"
    assert speed_agent.proposals_of(no_header) == ["Rerun failed IDs"]


# --- the PRIORITY block -----------------------------------------------------------------------------------------

def test_priority_block_is_read_with_emphasis_and_its_errors_create_no_task():
    good = ("**PRIORITY:** `fresh-pytest-tmp`\n**Action:** give pytest a fresh root\nDecider: Lead (this session)\n"
            "Verify: `run_checks --full`\nMetric: step:pytest\nExpected: 60 s per run\nSupersedes: old-remedy\n")
    block, problems = speed_agent.priority_of("Answer.\n\n" + good)
    assert problems == [] and block == {"id": "fresh-pytest-tmp", "action": "give pytest a fresh root",
                                        "decider": "lead", "verify": "run_checks --full", "metric": "step:pytest",
                                        "expected": "60 s per run", "supersedes": "old-remedy"}, block
    assert speed_agent.priority_of("PRIORITY: none — the owner decides all of it")[0]["id"] is None
    assert speed_agent.priority_of("An answer without a block")[0] is None
    for bad, word in (("PRIORITY: Fresh Tmp\nAction: a\nDecider: lead\nVerify: v\nMetric: wall", "remedy id"),
                      ("PRIORITY: fresh-tmp\nAction: a\nDecider: lead\nMetric: wall", "Verify"),
                      ("PRIORITY: fresh-tmp\nAction: a\nDecider: someone\nVerify: v\nMetric: wall", "Decider"),
                      ("PRIORITY: fresh-tmp\nAction: a\nDecider: lead\nVerify: v\nMetric: minutes", "Metric"),
                      ("PRIORITY: a-b-c\nAction: a\nDecider: lead\nVerify: v\nMetric: wall\n\nPRIORITY: d-e-f",
                       "more than one")):
        block, problems = speed_agent.priority_of(bad)
        assert block is None and any(word in p for p in problems), (bad, problems)
        assert any(word in p and "no task" in p for p in speed_agent.form_problems(bad)), bad


def test_a_recorded_answer_makes_one_task_per_remedy_and_a_bad_block_is_fixed_with_priority_file(tmp_path, capsys):
    p, red, case, _, _ = _request(tmp_path)
    code, text = speed_agent.record(case, answer=GOOD.format(red=red))
    assert code == 0 and "task rerun-failed-first created" in text, text
    items = tasks.listing(tasks.scope_of(str(p), "git"))
    assert [(t["id"], t["effective"], t["proposal"], t["decider"]) for t in items] == [
        ("rerun-failed-first", "open", 1, "lead")], items
    # The same remedy in the next answer is the same task.
    _, red2, case2, _, _ = _request(tmp_path, n=2, fail=("test_copy2",), p=p)
    assert "task rerun-failed-first repeated" in speed_agent.record(case2, answer=GOOD.format(red=red2))[1]
    assert [(t["id"], t["repeats"]) for t in tasks.load()] == [("rerun-failed-first", 1)]
    # A block with an error: recorded, no task, and the lead records the corrected block.
    _, red3, case3, _, _ = _request(tmp_path, n=3, fail=("test_copy3",), p=p)
    bad = GOOD.format(red=red3).replace("rerun-failed-first\nAction", "slot-eight\nAction").replace(
        "Decider: lead", "Decider: someone")
    ans = tmp_path / "bad.md"
    ans.write_text(bad, encoding="utf-8")
    assert cli.main(["advisor-record", "--case", case3, "--file", str(ans)]) == 0
    out = capsys.readouterr()
    assert "no task was created" in out.out and "--priority-file" in out.out and "Decider" in out.err, out
    assert len(tasks.load()) == 1
    fixed = tmp_path / "fixed.md"
    fixed.write_text("PRIORITY: slot-eight\nAction: eight workers\nDecider: lead\nVerify: v\nMetric: wall\n",
                     encoding="utf-8")
    assert cli.main(["advisor-record", "--case", case3, "--priority-file", str(fixed)]) == 0
    assert "task slot-eight created" in capsys.readouterr().out
    assert {t["id"] for t in tasks.load()} == {"rerun-failed-first", "slot-eight"}


def test_owner_decided_remedy_starts_escalated_and_supersedes_replaces_a_live_task(git_project):
    _task(git_project)
    _, owner, _ = _task(git_project, id="gate-fewer-checks", decider="owner")
    assert owner["status"] == "escalated" and owner["resolution"]["reason"] == "decider: owner", owner
    _, _, what = _task(git_project, id="fresh-tmp-v2", supersedes="fresh-pytest-tmp")
    assert what == "created"
    by_id = {t["id"]: t for t in tasks.load()}
    assert by_id["fresh-pytest-tmp"]["status"] == "superseded", by_id["fresh-pytest-tmp"]
    assert tasks.repo_task(str(git_project), "git")["id"] == "fresh-tmp-v2"


# --- taking and resolving ---------------------------------------------------------------------------------------

def test_take_lapse_decline_and_applied_evidence(git_project, monkeypatch, capsys):
    scope, _, _ = _task(git_project)
    proj = ["--project", str(git_project)]
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--declined", "not needed", *proj]) == 2  # not taken
    _as(monkeypatch, "lead-session")
    assert cli.main(["tasks", "take", "fresh-pytest-tmp", *proj]) == 0
    _as(monkeypatch, "other-session", "codex")
    assert cli.main(["tasks", "take", "fresh-pytest-tmp", *proj]) == 2
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--declined", "not mine", *proj]) == 2
    assert "only the session that took" in capsys.readouterr().err
    # 30 min of the taker's silence: the claim lapses and another session takes it.
    data = json.loads(tasks._path().read_text(encoding="utf-8"))
    data["tasks"][0]["taken"].update(t=time.time() - 3600, seen=time.time() - 1900)
    tasks._path().write_text(json.dumps(data), encoding="utf-8")
    assert tasks.listing(scope)[0]["effective"] == "open"
    assert "claim lapsed" in tasks.repo_line(str(git_project), "git")
    assert cli.main(["tasks", "take", "fresh-pytest-tmp", *proj]) == 0
    # applied needs evidence that exists.
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--applied", *proj]) == 2
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--applied", "--evidence", "deadbeef1", *proj]) == 2
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--applied", "--evidence", "#999999", *proj]) == 2
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_project, capture_output=True, text=True,
                          check=True).stdout.strip()
    capsys.readouterr()
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--applied", "--evidence", head[:10], *proj]) == 0
    assert "pending" not in capsys.readouterr().out
    t = tasks.load()[0]
    assert t["status"] == "applied" and t["resolution"]["client"] == "codex" and \
        t["resolution"]["verdict"]["verdict"] == "insufficient data", t
    # A later receipt pair gives AIEFFICIENCY's verdict (the pair of test_compare_verdict).
    con = store.connect()
    n = check(con, repo=scope, steps=REAL_BEFORE, wall=71.0, t_end=1000.0)
    m = check(con, repo=scope, steps=REAL_AFTER, wall=2.3, t_end=2000.0)
    con.close()
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--applied", "--evidence", f"#{n},#{m}", *proj]) == 0
    assert "verdict: helped" in capsys.readouterr().out
    assert tasks.load()[0]["resolution"]["verdict"]["metric"] == "step:pytest"
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--escalated", "x", *proj]) == 2  # closed already
    assert [e["event"] for e in tasks.load()[0]["history"]] == ["created", "taken", "taken", "applied", "evidence added"]


def test_a_flaky_test_remedy_is_judged_by_its_failures_after_the_fix(git_project, monkeypatch):
    scope, _, _ = _task(git_project, id="tray-close-order", metric="failures:tests.test_a::test_x")
    now = time.time()
    con = store.connect()
    for i in range(6):
        check(con, repo=scope, outcome="fail" if i % 2 else "pass", t_end=now - 1000 + i,
              tests=(("tests.test_a::test_x", "fail" if i % 2 else "pass", 0.1),))
    code, _, task = tasks.resolve(scope, "tray-close-order", "applied", LEAD, evidence="#1", con=con, now=now)
    assert code == 0 and task["resolution"]["verdict"]["verdict"] == "insufficient data", task
    for i in range(5):
        check(con, repo=scope, t_end=now + 10 + i)
    tasks.refresh(con, scope)
    v = tasks.load()[0]["resolution"]["verdict"]
    assert v["verdict"] == "helped" and v["before"] == {"checks": 6, "failed": 3} and v["after"]["failed"] == 0, v
    con.close()


def test_a_task_expires_after_72_hours_is_shown_and_reopens_when_proposed_again(git_project, capsys):
    _task(git_project, now=time.time() - 73 * 3600)
    assert tasks.repo_line(str(git_project), "git") is None
    assert cli.main(["tasks", "--project", str(git_project)]) == 0
    assert "fresh-pytest-tmp  expired" in capsys.readouterr().out
    assert tasks.load()[0]["status"] == "expired"  # persisted by the listing, never dropped
    _, task, what = _task(git_project)
    assert what == "reopened" and task["status"] == "open"
    assert tasks.repo_line(str(git_project), "git").startswith("[AIEFFICIENCY] PRIORITY TASK fresh-pytest-tmp")


# --- delivery ------------------------------------------------------------------------------------------------------

def test_the_task_is_the_last_line_of_run_result_and_wait_and_a_json_field(git_project, monkeypatch, capsys):
    monkeypatch.chdir(git_project)
    assert cli.main(["run", "--", sys.executable, "-c", "print('ok')"]) == 0
    run_out = capsys.readouterr().out
    con = store.connect()
    rid = con.execute("SELECT MAX(id) FROM runs").fetchone()[0]
    con.close()
    assert cli.main(["result", str(rid)]) == 0
    before = capsys.readouterr().out.rstrip().splitlines()
    _task(git_project)
    assert cli.main(["result", str(rid)]) == 0
    after = capsys.readouterr().out.rstrip().splitlines()
    assert after[:-1] == before and after[-1].startswith("[AIEFFICIENCY] PRIORITY TASK fresh-pytest-tmp"), after
    assert "tasks take fresh-pytest-tmp" in after[-1] and "for this repository's lead" in after[-1]
    assert cli.main(["result", str(rid), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["priority_task"]["id"] == "fresh-pytest-tmp"
    assert cli.main(["wait", str(rid)]) == 0
    assert capsys.readouterr().out.rstrip().splitlines()[-1].startswith("[AIEFFICIENCY] PRIORITY TASK")
    assert cli.main(["wait", str(rid), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["priority_task"]["id"] == "fresh-pytest-tmp"
    assert cli.main(["run", "--force", "--", sys.executable, "-c", "print('ok')"]) == 0
    assert capsys.readouterr().out.rstrip().splitlines()[-1].startswith("[AIEFFICIENCY] PRIORITY TASK")
    assert "PRIORITY TASK" not in run_out
    # A subagent the pre-hook handoff named gets no line.
    assert cli._priority_task(None, str(git_project), "git", Actor("claude", "s", "agent-1")) is None


def test_the_line_follows_the_card_and_precedes_a_check_of_the_main_agent_only(git_project):
    _task(git_project)
    con = store.connect()
    for source in ("startup", "compact"):
        card = startup.card(con, str(git_project), "claude", source)
        assert card.splitlines()[-1].startswith("[AIEFFICIENCY] PRIORITY TASK fresh-pytest-tmp"), card
    con.close()
    main = Agent(git_project)
    out, _ = main.pre("pytest -q")
    assert "PRIORITY TASK fresh-pytest-tmp" in out["hookSpecificOutput"]["additionalContext"], out
    sub, _ = Agent(git_project, session=main.session, agent_id="helper").pre("pytest -q")
    assert "PRIORITY TASK" not in json.dumps(sub or {}, ensure_ascii=False), sub
    plain, _ = main.pre("git log -1")
    assert plain is None or "PRIORITY TASK" not in json.dumps(plain, ensure_ascii=False), plain


def test_open_tasks_md_goes_next_to_the_speed_reports_only_where_git_ignores_them(git_project):
    from aiefficiency.paths import state_dir

    scope, _, _ = _task(git_project)
    fallback = state_dir() / "speed" / "reports" / "p" / "OPEN_TASKS.md"
    assert tasks.owner_file(scope) == fallback and "`fresh-pytest-tmp`" in fallback.read_text(encoding="utf-8")
    (git_project / ".gitignore").write_text("/Artifacts/\n", encoding="utf-8")
    tasks.resolve(scope, "fresh-pytest-tmp", "escalated", LEAD, reason="the owner decides")
    own = git_project / "Artifacts" / "AIEFFICIENCY" / "OPEN_TASKS.md"
    text = own.read_text(encoding="utf-8")
    assert "## Closed" in text and "escalated to the owner" in text and "the owner decides" in text, text


# --- advisor-record (1.9.7) -------------------------------------------------------------------------------------

def test_advisor_record_tokens_unknown_and_the_new_marks(tmp_path, capsys):
    p, red, case, _, _ = _request(tmp_path)
    ans = tmp_path / "a.md"
    ans.write_text(GOOD.format(red=red), encoding="utf-8")
    assert cli.main(["advisor-record", "--case", case, "--file", str(ans), "--tokens", "unknown"]) == 0
    end = _phases()[1][-1]
    assert end["tokens"] is None and end["cost"] == "unknown" and end["tokens_given"] == "unknown", end
    report = next((p / "Artifacts" / "AIEFFICIENCY").glob("speed_*.md")).read_text(encoding="utf-8")
    assert "from the request to the recording" in report and "rerun-failed-first" in report, report
    base = ["advisor-record", "--case", case, "--proposal", "2", "--status"]
    assert cli.main([*base, "measured"]) == 2
    assert cli.main([*base, "applied"]) == 2
    assert cli.main([*base, "declined"]) == 2
    assert "measured is written by AIEFFICIENCY only" in capsys.readouterr().err
    assert cli.main([*base, "done"]) == 0
    st = json.loads((speed_agent._dir() / "cases" / f"{case}.json").read_text(encoding="utf-8"))
    assert st["proposals"][1]["status"] == "applied" and st["proposals"][1]["legacy"] is True, st["proposals"]
    assert cli.main([*base, "escalated", "--reason", "the owner decides"]) == 0
    # Proposal 1 is the task rerun-failed-first: its mark resolves the task.
    assert cli.main(["advisor-record", "--case", case, "--proposal", "1", "--status", "escalated", "--reason",
                     "needs the owner"]) == 0
    assert "is task rerun-failed-first" in capsys.readouterr().out
    assert tasks.load()[0]["status"] == "escalated"
    st = json.loads((speed_agent._dir() / "cases" / f"{case}.json").read_text(encoding="utf-8"))
    assert st["proposals"][0]["status"] == "escalated" and st["proposals"][0]["reason"] == "needs the owner"


def test_tasks_cli_refuses_mixed_input_and_lists_json(git_project, capsys):
    _task(git_project)
    proj = ["--project", str(git_project)]
    assert cli.main(["tasks", "resolve", *proj]) == 2
    assert cli.main(["tasks", "resolve", "fresh-pytest-tmp", "--declined", "a", "--escalated", "b", *proj]) == 2
    assert cli.main(["tasks", "take", "fresh-pytest-tmp", "--applied", *proj]) == 2
    with pytest.raises(SystemExit) as exc:  # an id without take or resolve: argparse refuses it
        cli.main(["tasks", "fresh-pytest-tmp", *proj])
    assert exc.value.code == 2
    assert cli.main(["tasks", "take", "no-such-task", *proj]) == 2
    capsys.readouterr()
    assert cli.main(["tasks", "--json", *proj]) == 0
    items = json.loads(capsys.readouterr().out)
    assert [(t["id"], t["effective"]) for t in items] == [("fresh-pytest-tmp", "open")]


# --- the speed folder moves to a new state generation ---------------------------------------------------------------

def test_a_new_generation_carries_the_speed_folder_without_locks_or_half_writes(tmp_path, monkeypatch):
    from aiefficiency import runtime_state

    src = tmp_path / "old"
    for rel, text in (("speed/ledger.jsonl", "{}\n"), ("speed/tasks.json", '{"tasks": []}'),
                      ("speed/cases/abc.json", "{}"), ("speed/cases/abc.lock", "{}"),
                      ("speed/tasks.json.partial", "x"), ("speed/notices/n.json.7.taken", "x"),
                      ("speed/notices/gone.json", "{}"), ("speed/reports/p/OPEN_TASKS.md", "# x\n")):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text, encoding="utf-8")
    real = runtime_state.shutil.copy2

    def vanishing(a, b, *args, **kw):  # a hook takes a notice during the copy
        if str(a).endswith("gone.json"):
            raise FileNotFoundError(a)
        return real(a, b, *args, **kw)

    monkeypatch.setattr(runtime_state.shutil, "copy2", vanishing)
    active = runtime_state.upgrade(src, tmp_path / "gen")
    kept = sorted(p.relative_to(active / "speed").as_posix() for p in (active / "speed").rglob("*") if p.is_file())
    assert kept == ["cases/abc.json", "ledger.jsonl", "reports/p/OPEN_TASKS.md", "tasks.json"], kept


@pytest.mark.parametrize("client", ["claude", "codex", "antigravity"])
def test_the_line_and_the_task_do_not_depend_on_the_client(git_project, client):
    scope = tasks.scope_of(str(git_project), "git")
    tasks.from_answer(BLOCK, scope=scope, main=str(git_project), project="p", case=CASE, rid="r", proposal=None,
                      by={"client": client, "model": "unknown"})
    assert tasks.take(scope, "fresh-pytest-tmp", Actor(client, None))[0] == 0
    assert tasks.resolve(scope, "fresh-pytest-tmp", "declined", Actor(client, None), reason="not applicable")[0] == 0

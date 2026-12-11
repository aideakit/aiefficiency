"""Advisor requests (1.8.7). Case: a lead kept one advisor for six requests over four hours (5.58 M input tokens);
three ledger answers had no tokens or duration; one answer was recorded as a retold list under a top-level heading,
another was lost under the same case, and the files of the first two requests were overwritten; one proposal was
repeated in three answers and never done; the advisor wrote its own script to compare the JUnit of two runs."""

import json
import re
import sqlite3
import time
from pathlib import Path

from test_long_checks import git, record, repo
from test_speed import _phases, cases

GOOD = """Red check #{red} is the unstable test_copy0: the same test passed on the same tree.

| Change | Evidence | Estimated gain | Coverage and assumptions | Decision owner | First measurement |
|---|---|---|---|---|---|
| [rerun-failed-first] **Rerun the failed IDs** before a full check | #{red} | 8 min | same coverage | lead | `run_checks --tests x` |
| [eight-workers-slot] 8 workers and the slot | load 60% | 2 min | variation | owner | `aieff slot` |

Not verified: variation between runs.

PRIORITY: rerun-failed-first
Action: Rerun the failed IDs on the same tree before a full check.
Decider: lead
Verify: `run_checks --tests <failed IDs>` before the full check
Metric: failures:test_copy0
"""


def _request(tmp_path, session="lead", n=1, fail=("test_copy0",), p=None):
    from aiefficiency import speed_agent

    p = p or repo(tmp_path)
    if not (p / ".gitignore").exists():
        (p / ".gitignore").write_text("/Artifacts/\n", encoding="utf-8")
        (p / ".aiefficiency.toml").write_text("[speed]\nmin_gap_minutes = 0\ndaily_agent_runs = 9\n", encoding="utf-8")
    tree = git(p, "rev-parse", "HEAD^{tree}")
    red, _ = record(p, tmp_path, n, "a", tree, cases(fail=fail), time.time() - 700 + n, workers=4, session=session)
    speed_agent.job(red)
    note = speed_agent.take_notice(session)
    case = re.search(r"--case ([0-9a-f]{16})", note).group(1)
    task = Path(re.search(r"the task in (\S+) as it is", note).group(1))
    return p, red, case, task, note


def test_each_request_gets_a_fresh_advisor_that_reads_earlier_answers_in_the_report(tmp_path):
    _, _, _, task, note = _request(tmp_path)
    text = task.read_text(encoding="utf-8")
    assert "fresh advisor" in text and "no history" in text and "speed report" in text, text
    assert "new `aiefficiency-advisor`" in note and "never continue" in note, note
    # An advisor review the lead already has answers this request instead of a second advisor.
    assert "already reviewed" in note, note
    role = (Path(__file__).parents[1] / "agents" / "AIEFFICIENCY_ADVISOR.md").read_text(encoding="utf-8")
    assert "fresh advisor" in role and "no history" in role, role


def test_request_files_are_kept_per_request_not_overwritten_per_case(tmp_path):
    from aiefficiency import speed_agent

    p, red, case, task1, _ = _request(tmp_path)
    assert speed_agent.record(case, answer=GOOD.format(red=red))[0] == 0
    _, red2, case2, task2, _ = _request(tmp_path, n=2, fail=("test_copy2",), p=p)
    assert case2 == case and task2 != task1 and task1.exists() and task2.exists(), (task1, task2)
    assert task1.with_name(task1.name.replace(".request.md", ".case.json")).exists()
    assert f"#{red2}" in task2.read_text(encoding="utf-8")


def test_tokens_by_kind_and_duration_go_to_the_ledger_and_without_them_cost_is_unknown(tmp_path):
    from aiefficiency import cli

    p, red, case, _, _ = _request(tmp_path)
    ans = tmp_path / "a.md"
    ans.write_text(GOOD.format(red=red), encoding="utf-8")
    assert cli.main(["advisor-record", "--case", case, "--file", str(ans), "--tokens", "1200,50000,3000,800",
                     "--duration", "95.5"]) == 0
    _, rows = _phases()
    end = rows[-1]
    assert end["tokens"] == {"input": 1200, "cache_read": 50000, "cache_write": 3000, "output": 800}, end
    assert end["duration_s"] == 95.5 and "cost" not in end, end
    report = next((p / "Artifacts" / "AIEFFICIENCY").glob("speed_*.md")).read_text(encoding="utf-8")
    assert "input 1200, cache read 50000, cache write 3000, output 800" in report and "95 s" in report, report
    # Without them: the entry says the cost is unknown; a malformed value is refused.
    _, _, case2, _, _ = _request(tmp_path, n=2, fail=("test_copy2",), p=p)
    assert cli.main(["advisor-record", "--case", case2, "--file", str(ans), "--tokens", "1,2,3"]) == 2
    assert cli.main(["advisor-record", "--case", case2, "--file", str(ans), "--duration", "-1"]) == 2
    assert cli.main(["advisor-record", "--case", case2, "--file", str(ans)]) == 0
    _, rows = _phases()
    assert rows[-1]["cost"] == "unknown" and rows[-1].get("tokens") is None, rows[-1]
    report = next((p / "Artifacts" / "AIEFFICIENCY").glob("speed_*.md")).read_text(encoding="utf-8")
    assert "the cost is unknown" in report, report


def test_the_answer_is_kept_verbatim_its_form_checked_and_its_headings_demoted(tmp_path, capsys):
    from aiefficiency import cli

    p, red, case, _, _ = _request(tmp_path)
    retold = f"# Review · #{red}\n\n- 8 workers\n- measure GitRunner\n"
    ans = tmp_path / "a.md"
    ans.write_text(retold, encoding="utf-8")
    assert cli.main(["advisor-record", "--case", case, "--file", str(ans)]) == 0  # recorded, with a warning
    err = capsys.readouterr().err
    assert "first line" in err and "six-column table" in err and "Not verified" in err, err
    rid = _phases()[1][-1]["rid"]
    kept = p / "Artifacts" / "AIEFFICIENCY" / f"advisor_{rid}.md"
    assert kept.read_text(encoding="utf-8") == retold  # verbatim
    report = next((p / "Artifacts" / "AIEFFICIENCY").glob("speed_*.md")).read_text(encoding="utf-8")
    assert f"### Review · #{red}" in report and "\n# Review" not in report, report
    assert str(kept) in report or kept.name in report, report
    # A well-formed answer passes without a warning.
    _, red2, case2, _, _ = _request(tmp_path, n=2, fail=("test_copy2",), p=p)
    ans.write_text(GOOD.format(red=red2), encoding="utf-8")
    assert cli.main(["advisor-record", "--case", case2, "--file", str(ans)]) == 0
    captured = capsys.readouterr()
    assert "warning" not in captured.err.lower() and "recorded" in captured.out, captured


def test_earlier_proposals_are_listed_in_the_next_task_with_their_status(tmp_path):
    from aiefficiency import cli, speed_agent

    p, red, case, _, _ = _request(tmp_path)
    assert speed_agent.record(case, answer=GOOD.format(red=red))[0] == 0
    # The lead marks the first proposal done; the second stays not done.
    assert cli.main(["advisor-record", "--case", case, "--proposal", "1", "--status", "done"]) == 0
    assert cli.main(["advisor-record", "--case", case, "--proposal", "9", "--status", "done"]) == 2
    _, red2, _, task2, _ = _request(tmp_path, n=2, fail=("test_copy2",), p=p)
    text = task2.read_text(encoding="utf-8")
    assert "Earlier proposals of this series" in text, text
    # 1.9.7: the remedy id column; `done` is read as applied without evidence.
    assert re.search(r"\| 1 \| rerun-failed-first \| \d\d\.\d\d \d\d:\d\d \| Rerun the failed IDs before a full check \| "
                     r"applied \(without evidence\)", text), text
    assert re.search(r"\| 2 \| eight-workers-slot \| \d\d\.\d\d \d\d:\d\d \| 8 workers and the slot \| not done", text), text
    assert "repeat, not done since" in text and "owner or the maintainer" in text, text
    # A repeated idea keeps its first time and number.
    speed_agent.record(case, answer=GOOD.format(red=red2))
    st = json.loads((speed_agent._dir() / "cases" / f"{case}.json").read_text(encoding="utf-8"))
    assert [x["n"] for x in st["proposals"]] == [1, 2], st["proposals"]
    role = (Path(__file__).parents[1] / "agents" / "AIEFFICIENCY_ADVISOR.md").read_text(encoding="utf-8")
    assert "repeat, not done since" in role and "owner or the maintainer" in role, role


def test_report_compare_lists_new_vanished_and_changed_tests_per_file(tmp_path, capsys):
    from aiefficiency import cli, store

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    a = [("tests.test_a", "test_same", "pass", 2.0, ""), ("tests.test_a", "test_slower", "pass", 1.0, ""),
         ("tests.test_a", "test_gone", "pass", 3.0, ""), ("tests.test_b", "test_flat", "pass", 5.0, "")]
    b = [("tests.test_a", "test_same", "pass", 2.1, ""), ("tests.test_a", "test_slower", "fail", 9.0, "x"),
         ("tests.test_c", "test_new", "pass", 4.0, ""), ("tests.test_b", "test_flat", "pass", 5.0, "")]
    n, _ = record(p, tmp_path, 1, "a", tree, a, time.time() - 900)
    m, _ = record(p, tmp_path, 2, "a", tree, b, time.time())
    con = store.connect()
    before = con.total_changes
    con.close()
    assert cli.main(["report", "--compare", str(n), str(m), "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["runs"] == [n, m] and d["totals"]["new"] == 1 and d["totals"]["vanished"] == 1, d["totals"]
    by_file = {f["file"]: f for f in d["files"]}
    assert [t["test"] for t in by_file["tests.test_c"]["new"]] == ["tests.test_c::test_new"], by_file
    assert by_file["tests.test_c"]["new"][0]["seconds"] == 4.0
    assert by_file["tests.test_a"]["vanished"][0]["seconds"] == 3.0
    changed = by_file["tests.test_a"]["changed"]
    assert [c["test"] for c in changed] == ["tests.test_a::test_slower"], changed  # 2.0 -> 2.1 is no change
    assert (changed[0]["before_s"], changed[0]["after_s"], changed[0]["before"], changed[0]["after"]) == (
        1.0, 9.0, "pass", "fail"), changed
    assert "tests.test_b" not in by_file or not (by_file["tests.test_b"]["changed"] or by_file["tests.test_b"]["new"])
    assert cli.main(["report", "--compare", str(n), str(m)]) == 0
    text = capsys.readouterr().out
    assert "tests.test_c" in text and "test_new" in text and "test_gone" in text and "+8.0" in text, text
    con = store.connect()
    assert con.total_changes == before  # read only
    con.close()
    assert cli.main(["report", "--compare", str(n), "999999"]) == 2
    assert cli.main(["report", "--compare", str(n)]) == 2  # one value is a session id: needs --session/--current
    role = (Path(__file__).parents[1] / "agents" / "AIEFFICIENCY_ADVISOR.md").read_text(encoding="utf-8")
    assert "aieff report --compare" in role and "aieff slot" in role, role
    assert "machine_load" in role and "lock.waited_s" in role, role


def test_report_compare_recovers_missing_file_metadata_in_either_run():
    from aiefficiency import run_compare

    with sqlite3.connect(":memory:") as con:
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE runs (id INTEGER)")
        con.execute("INSERT INTO runs VALUES (1), (2)")
        con.execute("CREATE TABLE tests (run_id INTEGER, test TEXT, outcome TEXT, seconds REAL, file TEXT)")
        con.executemany("INSERT INTO tests VALUES (?, ?, 'pass', ?, ?)", [
            (1, "suite.test_a.TestClass::test_slower", 2.0, "suite/test_a.py"),
            (1, "suite.test_a.TestClass::test_flat", 3.0, "suite/test_a.py"),
            (2, "suite.test_a.TestClass::test_slower", 6.0, ""),
            (2, "suite.test_a.TestClass::test_flat", 3.0, ""),
            (2, "suite.test_a.TestClass::test_added", 1.0, ""),
            (2, "suite.test_new::test_added", 4.0, ""),
        ])

        for before, after, before_s, after_s, event in ((1, 2, 5.0, 10.0, "new"), (2, 1, 10.0, 5.0, "vanished")):
            report = run_compare.build(con, before, after)
            files = {f["file"]: f for f in report["files"]}
            assert files.keys() == {"suite/test_a.py", "suite.test_new"}
            group = files["suite/test_a.py"]
            assert (group["before_s"], group["after_s"]) == (before_s, after_s)
            assert [test["test"] for test in group[event]] == ["suite.test_a.TestClass::test_added"]
            assert [test["test"] for test in group["changed"]] == ["suite.test_a.TestClass::test_slower"]

"""Found while writing the examples: the on-demand speed report ignored a recorded advisor answer, proposal ideas lost
the underscores of file names, a fresh run was called "not a new run", and the advice named a runtime launcher that was
never deployed."""

import os

import pytest
from conftest import declare_inputs
from test_advisor_requests import GOOD, _request
from test_checkrun import PASS_CMD, aieff


def test_report_speed_run_shows_the_recorded_advisor_answer(tmp_path, capsys):
    from aiefficiency import cli, speed_agent

    _, red, case, _, _ = _request(tmp_path)
    assert speed_agent.record(case, answer=GOOD.format(red=red))[0] == 0
    capsys.readouterr()
    assert cli.main(["report", "--speed", "--run", str(red)]) == 0
    out = capsys.readouterr().out
    assert "Rerun the failed IDs" in out and "Advisor has not run." not in out, out


def test_proposal_ideas_keep_underscores_of_names_and_drop_only_emphasis():
    from aiefficiency import speed_agent

    text = ("Answer.\n\n| Change | b | c | d | e | f |\n|---|---|---|---|---|---|\n"
            "| Run `tests/test_calc.py` alone | x | x | x | x | x |\n"
            "| **Keep** `pkg/__init__.py` _light_ | x | x | x | x | x |\n")
    assert speed_agent.proposals_of(text) == ["Run tests/test_calc.py alone", "Keep pkg/__init__.py light"]


def test_a_fresh_run_is_not_called_an_earlier_one(project):
    declare_inputs(project, PASS_CMD)
    res = aieff("run", "--", *PASS_CMD, cwd=project)
    assert "PASSED" in res.stdout and "HOLDS" in res.stdout, res.stdout + res.stderr
    assert "not a new run" not in res.stdout, res.stdout
    # Read back later, the same receipt is an earlier run and says so.
    assert "This is the receipt of that run, not a new run" in aieff("result", "1", cwd=project).stdout


@pytest.mark.skipif(os.name != "nt", reason="the launcher path is used on Windows only")
def test_advice_names_the_runtime_launcher_only_when_it_exists(tmp_path, monkeypatch):
    from aiefficiency import messages, paths

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(paths, "CLI_LAUNCHER", runtime / "aieff.py")
    assert messages.aieff() == "aieff"
    (runtime / "aieff.cmd").write_text("@echo off\n", encoding="utf-8")
    expected = (runtime / "aieff.cmd").as_posix()
    assert messages.aieff() == (expected if expected[1] == ":" and " " not in expected else "aieff")

'''Verification evidence when Node, the optional parser, or Ruff cannot establish a verdict.'''

import json
import os
import shutil
import subprocess

import pytest
from test_checkrun import aieff, rows

from aiefficiency import plan, results, verdict

PYTEST_PASS = "1 passed in 0.01s\n"
TAP = (
    "TAP version 13\nok 1 - fixture\n1..1\n# tests 1\n# suites 0\n# pass 1\n"
    "# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n# duration_ms 10.1\n"
)


@pytest.mark.parametrize("which_missing", ["script", "node"])
def test_complete_terminal_reports_without_the_optional_parser(tmp_path, monkeypatch, which_missing):
    parser = tmp_path / "test-verdict-cli.cjs"
    if which_missing == "node":
        parser.touch()
    monkeypatch.setattr(verdict, "TEST_VERDICT", str(parser))
    monkeypatch.setattr(verdict.shutil, "which", lambda _: "node" if which_missing == "script" else None)

    assert verdict.judge("pytest -q | tail -1", PYTEST_PASS, 0)[0] == "pass"
    assert verdict.judge("python -m unittest | tail -5", "Ran 1 test in 0.01s\n\nOK\n", 0) == (
        "pass", "unittest summary: 1 passed, 0 failed, 0 skipped"
    )
    assert verdict.judge("python -m unittest | tail -5", "Ran 2 tests in 0.01s\n\nOK (skipped=1)\n", 0) == (
        "pass", "unittest summary: 1 passed, 0 failed, 1 skipped"
    )
    assert verdict.judge("node --test | tail -12", TAP, 0)[0] == "pass"
    spec = "✔ fixture (1ms)\n" + TAP[TAP.index("# tests"):].replace("# ", "ℹ ")
    assert verdict.judge("node --test | Select-Object -Last 12", spec, None)[0] == "pass"
    assert verdict.judge("node --test | tail -12", TAP.replace("# tests 1", "# tests 2"), 0)[0] == "unknown"
    assert verdict.judge("node --test | tail -8", TAP[TAP.index("# tests"):], 0)[0] == "unknown"
    assert verdict.judge("node --test | tail -12", TAP.replace("1..1", "1..2"), 0)[0] == "unknown"
    contradicts_points = TAP.replace("# tests 1", "# tests 2").replace("# pass 1", "# pass 2")
    assert verdict.judge("node --test | tail -12", contradicts_points, 0)[0] == "unknown"
    assert verdict.judge("node --test | tail -12", TAP.replace("# fail 0", "# cancelled 1"), 0)[0] == "fail"
    assert verdict.judge("node --test | tail -12", TAP.replace("# todo 0\n", ""), 0)[0] == "unknown"
    assert verdict.judge("node --test | tail -12", TAP, None, output_complete=False)[0] == "unknown"
    assert verdict.judge("node --test", "", 0) == ("pass", "exit 0")
    assert verdict.judge("node --test", "", 17) == ("fail", "exit 17")


def test_prefix_and_contradictory_terminal_reports_are_not_passes(monkeypatch):
    monkeypatch.setattr(verdict, "TEST_VERDICT", "")
    for window in ("head -1", "Select-Object -First 1", "head -30 | tail -1"):
        assert verdict.judge(f"pytest -q | {window}", PYTEST_PASS, 0)[0] == "unknown"
    contradiction = "1 failed in 0.01s\n" + "noise\n" * 61 + PYTEST_PASS
    assert verdict.judge("pytest -q | tail -100", contradiction, 0)[0] == "fail"
    assert verdict.judge("pytest -q", "1 failed in 0.01s\n", 0)[0] == "fail"
    assert verdict.judge("pytest -q", "", 0) == ("pass", "exit 0")
    assert verdict.judge("pytest -q | tail -1", "1 passed\n", 0)[0] == "unknown"


@pytest.mark.parametrize("failure", ["bad-exit", "json-shape", "timeout", "spool"])
def test_optional_judge_execution_errors_keep_only_independent_evidence(tmp_path, monkeypatch, failure):
    parser = tmp_path / "test-verdict-cli.cjs"
    parser.touch()
    monkeypatch.setattr(verdict, "TEST_VERDICT", str(parser))
    monkeypatch.setattr(verdict.shutil, "which", lambda _: "node")
    fake_pass = {
        "schema": "agent.test-verdict/1", "format": "pytest", "status": "PASS", "ok": True,
        "summary": {"passed": 1, "failed": 0}, "problems": [], "truncated": False,
    }

    def parser_execution(*args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("node", 8)
        payload = [] if failure == "json-shape" else fake_pass
        return subprocess.CompletedProcess("node", 3 if failure == "bad-exit" else 0, json.dumps(payload).encode())

    def no_spool(*args, **kwargs):
        raise PermissionError("fixture cannot create a temporary file")

    monkeypatch.setattr(verdict.subprocess, "run", parser_execution)
    if failure == "spool":
        monkeypatch.setattr(verdict.tempfile, "mkstemp", no_spool)
    assert verdict.judge("pytest -q | tail -1", PYTEST_PASS, 0) == ("pass", "pytest summary: 1 passed in 0.01s")
    assert verdict.judge("pytest -q | tail -1", "1 passed\n", 0)[0] == "unknown"


def test_inconsistent_parser_status_cannot_mask_failure(tmp_path, monkeypatch):
    parser = tmp_path / "test-verdict-cli.cjs"
    parser.touch()
    monkeypatch.setattr(verdict, "TEST_VERDICT", str(parser))
    monkeypatch.setattr(verdict.shutil, "which", lambda _: "node")
    response = {
        "schema": "agent.test-verdict/1", "format": "pytest", "status": "PASS", "ok": True,
        "summary": {"passed": 1, "failed": 1}, "problems": [], "truncated": False,
    }
    monkeypatch.setattr(verdict.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        "node", 0, json.dumps(response).encode()
    ))
    assert verdict.judge("pytest -q | tail -1", PYTEST_PASS, 0)[0] == "fail"


def test_missing_runner_is_a_failed_start_in_the_cli(project):
    for executable in ("node.exe", "ruff.exe"):
        command = str(project / "missing" / executable)
        response = aieff("run", "--force", "--", command, cwd=project)
        assert response.returncode != 0 and "FAILED (could not start)" in response.stdout, response
    assert [(row["outcome"], row["verdict"]) for row in rows()] == [("fail", "could not start")] * 2


def test_real_ruff_process_exit_and_verdict_are_separate(project, monkeypatch):
    ruff = shutil.which("ruff")
    if not ruff:
        pytest.skip("Ruff fixture runner unavailable")
    monkeypatch.setenv("RUFF_OUTPUT_FORMAT", "full")
    monkeypatch.delenv("RUFF_OUTPUT_FILE", raising=False)
    fixture = project / "lint_fixture.py"
    fixture.write_text("print(unknown_name)\n", encoding="utf-8")
    cfg = project / "ruff.toml"
    cfg.write_text("fix-only = true\n", encoding="utf-8")

    def run(*args, global_options=()):
        result = aieff("run", "--force", "--", ruff, *global_options, "check", "--no-cache", *args, fixture.name, cwd=project)
        return result, rows()[-1]

    for options, meaning, ruff_exit in (
        (("--isolated",), "fail", 1),
        (("--isolated", "--exit-zero"), "fail", 0),
        (("--isolated", "-es"), "unknown", 0),
        (("--isolated", "--fix-only"), "unknown", 0),
        (("--config", str(cfg)), "unknown", 0),
        ((), "unknown", 0),  # the project-local ruff.toml is discovered
    ):
        result, row = run(*options)
        assert (row["outcome"], row["exit_code"]) == (meaning, ruff_exit), (options, result, row)
    result, row = run("--exit-zero", global_options=("--isolated",))
    assert (row["outcome"], row["exit_code"]) == ("fail", 0), (result, row)
    fixture.write_text("print('clean')\n", encoding="utf-8")
    result, row = run("--isolated")
    assert (result.returncode, row["outcome"], row["exit_code"]) == (0, "pass", 0), (result, row)


def test_changecheck_suggestion_requires_node_and_quotes_paths(project, tmp_path, monkeypatch):
    root = project / "nested project"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "coverage-profile.json").write_text("{}", encoding="utf-8")
    cli = tmp_path / "tools with spaces" / "cli.cjs"
    cli.parent.mkdir()
    cli.touch()
    monkeypatch.setattr(plan, "CHANGECHECK", str(cli))
    monkeypatch.setattr(plan.shutil, "which", lambda _: None)
    assert not any("ChangeCheck profile" in x for x in plan.build(str(root), "walk")["notes"])
    monkeypatch.setattr(plan.shutil, "which", lambda _: "node")
    assert any(f"node '{cli}' change check --root '{root}'" in x for x in plan.build(str(root), "walk")["notes"])


def test_result_paths_and_signatures_preserve_native_provenance(tmp_path):
    report = tmp_path / "result with spaces.xml"
    assert results.junit_hint(("pytest", "--junit-xml", report.name), str(tmp_path)) == os.path.normcase(str(report))
    assert results.junit_hint(("pytest", f"--junitxml={report}"), str(tmp_path)) == os.path.normcase(str(report))
    assert results.junit_hint(("pytest", "--junit-xml", r"C:result.xml"), str(tmp_path)) is None
    foreign = "/tmp/linux report.xml" if os.name == "nt" else r"C:\tmp\windows report.xml"
    assert results.junit_hint(("pytest", "--junit-xml", foreign), str(tmp_path)) is None
    assert results.signature(r'Error: "C:\work tree\repo\x.py" line 7') == results.signature(
        'Error: "/tmp/work tree/repo/x.py" line 9'
    )

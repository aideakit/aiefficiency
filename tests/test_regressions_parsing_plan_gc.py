"""Codex's review of 1.2.8 (28.11.2026): 11 defects, each confirmed by a probe before the fix.
Each test failed on the code before its fix, except the controls marked as such."""

import sqlite3
import sys
import time

from conftest import Agent, context, declare_inputs, denied
from test_checkrun import PY, aieff, rows

PYTEST_PASS = "........                                                                 [100%]\n19 passed in 30.10s\n"
OK = "print('Ran 1 test in 0.0s'); print(); print('OK')"


def _cfg(p, text):
    (p / ".aiefficiency.toml").write_text(text, encoding="utf-8")


# 1. Different checks got one key.
def test_1_race_flag_is_not_an_output_flag():
    from aiefficiency import classify

    assert classify.loose_key("go test -race ./...") != classify.loose_key("go test ./...")
    assert classify.loose_key("pytest -rA -q") == classify.loose_key("pytest")  # control: pytest report chars


def test_1_spaces_inside_quotes_stay():
    from aiefficiency import classify

    assert classify.command_key('pytest "a  b.py"') != classify.command_key('pytest "a b.py"')
    assert classify.command_key("pytest   -q") == classify.command_key("pytest -q")  # control


def test_1_shell_receipt_follows_the_leading_cd(project):
    _cfg(project, "[gate]\nmin_seconds = 0\n")
    (project / "a").mkdir()
    (project / "b").mkdir()
    line = f'"{PY}" -c "{OK}"'
    first = aieff("run", "--shell", "--", f"cd a && {line}", cwd=project)
    assert "PASSED" in first.stdout, first.stdout + first.stderr
    second = aieff("run", "--shell", "--", f"cd b && {line}", cwd=project)
    assert "not run again" not in second.stdout, second.stdout
    again = aieff("run", "--shell", "--", f"cd a && {line}", cwd=project)
    assert "not run again" not in again.stdout, again.stdout
    assert [row["cwd"] for row in rows()] == [str(project / "a"), str(project / "b"), str(project / "a")]


# 2. A second check on a new line disappeared from the key.
def test_2_newline_ends_an_output_window(git_project):
    from aiefficiency import classify

    assert "ruff check ." in classify.command_key("uv run pytest -q | tail -5\nruff check .")
    Agent(git_project).run("uv run pytest -q", stdout=PYTEST_PASS)
    pre, _ = Agent(git_project).pre("uv run pytest -q | tail -5\nruff check .")
    assert not denied(pre), pre


def test_2_line_continuation_is_one_command():
    from aiefficiency import classify

    assert classify.command_key("uv run pytest \\\n  -q") == "uv run pytest -q"
    assert classify.command_key("uv run pytest `\n  -q") == "uv run pytest -q"


# 3. A failure of the first line was hidden by the last line's exit 0.
def test_3_lines_are_parts_for_the_exit_code():
    from aiefficiency.verdict import exit_reliable, judge

    cmd = "python tests/test_x.py\nruff check ."
    assert not exit_reliable(cmd)
    out = "Traceback (most recent call last):\nValueError: boom\nAll checks passed!\n"
    assert judge(cmd, out, 0)[0] != "pass"
    # Two checks after `;`: a passing summary of one says nothing about the other.
    assert judge("python tests/test_x.py; ruff check .", out, 0)[0] != "pass"
    # A following echo breaks terminal provenance. A read-only window alone retains it.
    assert judge("ruff check . | tail -5; echo EXIT=$?", "All checks passed!\nEXIT=0", 0)[0] == "unknown"
    assert judge("ruff check . | tail -5", "All checks passed!", 0)[0] == "pass"
    assert judge("uv run pytest -q && ruff check src", PYTEST_PASS + "All checks passed!\n", 0)[0] == "pass"


# 4. A changed test outside the project did not cancel the old result.
def test_4_aieff_run_never_reuses_a_check_of_outside_files(tmp_path, project):
    _cfg(project, "[gate]\nmin_seconds = 0\n")
    other = tmp_path / "other"
    other.mkdir()
    (other / "test_api.py").write_text("def test_api(): pass\n", encoding="utf-8")
    ext = str(other / "test_api.py")
    aieff("run", "--", PY, "-c", OK, ext, cwd=project)
    (other / "test_api.py").write_text("def test_api(): assert False\n", encoding="utf-8")
    second = aieff("run", "--", PY, "-c", OK, ext, cwd=project)
    assert "not run again" not in second.stdout, second.stdout
    assert rows()[-1]["fp_pre"] is None


def test_4_pytest_node_id_outside_is_a_foreign_path(tmp_path, project):
    from aiefficiency import classify

    other = tmp_path / "other"
    other.mkdir()
    (other / "test_api.py").write_text("", encoding="utf-8")
    assert classify.foreign_paths(r"pytest ..\other\test_api.py::test_api", str(project), str(project))
    assert not classify.foreign_paths("cargo test mod::test_x", str(project), str(project))  # control


# 5. aieff plan said "no run needed" for a stale PASS.
def _plan(p):
    from aiefficiency import fingerprint, plan, store

    root, kind = fingerprint.resolve_root(str(p))
    con = store.connect()
    try:
        return plan.build(root, kind, None, con)
    finally:
        con.close()


def test_5_plan_drops_a_pass_after_a_newer_failure(git_project):
    _cfg(git_project, '[checks]\nfull = "uv run pytest -q"\n')
    declare_inputs(git_project, "uv run pytest -q")
    a = Agent(git_project)
    a.run("uv run pytest -q", stdout=PYTEST_PASS)
    assert _plan(git_project)["full_receipt_holds"] is True  # control
    assert denied(a.pre("uv run pytest -q")[0])
    a.run("uv run pytest -q", stdout="F\n1 failed in 30.0s\n", exit_code=1)  # the deliberate repeat failed
    assert _plan(git_project)["full_receipt_holds"] is False


def test_5_plan_drops_a_pass_after_a_doc_change(git_project):
    _cfg(git_project, '[checks]\nfull = "uv run pytest -q"\n')
    declare_inputs(git_project, "uv run pytest -q")
    Agent(git_project).run("uv run pytest -q", stdout=PYTEST_PASS)
    time.sleep(0.05)
    (git_project / "README.md").write_text("changed\n", encoding="utf-8")
    assert _plan(git_project)["full_receipt_holds"] is False


def test_5_plan_drops_a_pass_from_another_folder(git_project):
    _cfg(git_project, '[checks]\nfull = "uv run pytest -q"\n')
    (git_project / "sub").mkdir()
    declare_inputs(git_project, "uv run pytest -q", cwd="sub")
    Agent(git_project / "sub").run("uv run pytest -q", stdout=PYTEST_PASS)
    assert _plan(git_project)["full_receipt_holds"] is False


# 6. The installer took a foreign hook that names aieff.py for its own.
def test_6_foreign_hook_naming_aieff_is_not_ours():
    from aiefficiency import install

    assert not install._is_ours({"type": "command", "command": "node", "args": ["lint.js", "E:/proj/tools/aieff.py"]})
    assert install._is_ours(install._hook_cmd_claude("PreToolUse"))  # controls
    assert install._is_ours(install._hook_cmd_codex("PreToolUse"))
    assert install._is_ours({"type": "command", "command": r"python C:\Tools\AIEFFICIENCY\bin\aieff.py hook --client claude --event pre"})


# 7. A check that writes its output into a file was held, and the file was not written.
def test_7_a_check_that_writes_a_file_is_not_a_check():
    from aiefficiency import classify

    for cmd in ("pytest -q > check.log", "pytest -q 2>&1 >> out/check.txt", "pytest -q | Tee-Object check.log",
                "pytest -q | tee check.log", "pytest -q 2> err.txt"):
        assert not classify.is_verification(cmd), cmd
    for cmd in ("pytest -q 2>&1 | tail -5", "pytest -q > /dev/null", "pytest -q > $null", "pytest -q 2>&1"):
        assert classify.is_verification(cmd), cmd  # controls


# 8. Two agents could start the same check at once.
def test_8_a_receipt_starting_without_a_runner_counts_as_running(project):
    from aiefficiency import checkrun, store

    declare_inputs(project, [PY, "-c", OK])
    con = store.connect()
    spec = checkrun.RunSpec([PY, "-c", OK], str(project))
    _, _, info = checkrun.reusable(con, spec)
    rid = checkrun.start_record(con, spec, info)
    args = (con, info["project"], info["identity"], info["eff"], info["fp"].value)
    env = info["env"]
    assert checkrun.running_same(*args, env=env)["id"] == rid
    assert checkrun.running_same(*args, env="") is None
    con.execute("UPDATE runs SET receipt_version=0 WHERE id=?", (rid,))
    assert checkrun.running_same(*args, env=env) is None
    con.execute("UPDATE runs SET receipt_version=?, t_start=? WHERE id=?",
                (checkrun.RECEIPT_VERSION, time.time() - 600, rid))
    assert checkrun.running_same(*args, env=env) is None
    row = checkrun.mark_lost_if_dead(con, con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
    assert row["outcome"] == "lost"
    con.close()


def test_8_start_is_rechecked_under_a_write_lock(project, monkeypatch):
    """A second start that lost the race between the lookup and the insert waits for the first instead."""
    from aiefficiency import checkrun

    calls = []
    declare_inputs(project, [PY, "-c", OK])
    real = checkrun.running_same

    def spy(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(checkrun, "running_same", spy)
    from aiefficiency import cli

    assert cli.main(["run", "--cwd", str(project), "--", PY, "-c", OK]) == 0
    assert len(calls) >= 2, "looked up once before and once under the lock"


# 9. A deleted receipt's number went to a new check.
def test_9_gc_keeps_the_newest_receipt_number():
    from aiefficiency import store

    con = store.connect()
    old = time.time() - 400 * 86400
    for _ in range(3):
        con.execute("INSERT INTO runs(project, t_start, outcome) VALUES('p', ?, 'pass')", (old,))
    top = con.execute("SELECT MAX(id) FROM runs").fetchone()[0]
    store.gc(con, force=True)
    new = con.execute("INSERT INTO runs(project, t_start, outcome) VALUES('p', ?, 'pass')", (time.time(),)).lastrowid
    assert new > top


# 10. enabled = false switched a project off only partly.
def test_10_disabled_project_gets_no_advice_and_no_lessons(project):
    from aiefficiency import lessons

    _cfg(project, "enabled = false\n")
    lessons.add("project", "Use the cached e2e result", "suite unchanged", "measured", str(project), status="confirmed")
    a = Agent(project)
    out = None
    for _ in range(4):
        out, _ = a.read(project / "mod.py", "X = 1\n" * 1200)
    assert not context(out)
    start, _ = a.call({**a._base("SessionStart"), "source": "startup"})
    assert "cached e2e" not in context(start)


# 11. aieff plan --base with an unknown revision said nothing.
def test_11_plan_says_when_the_base_is_unknown(git_project):
    from aiefficiency import plan

    _files, ref = plan.changed_files(str(git_project), "git", "no-such-rev", None, "")
    assert "no-such-rev" in ref and "not" in ref.lower(), ref


def test_sqlite_available():
    assert sqlite3.sqlite_version and sys.version_info >= (3, 11)

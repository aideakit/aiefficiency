"""`aieff run -- <check> 2>&1 | tail -N` and a quoted program path keep the caller (the project runner 02.12.2026 evening).

All 11 `aieff run` receipts of the STABILIZATION session had no agent, role or tool call: the pre hook took the handoff
argv from the inner text, which still held the outer `2>&1 | tail -25` (or a quoted program), and skipped the
`aieff_run_call` signal."""

from contextlib import closing

import pytest
from conftest import Agent
from test_checkrun import PY
from test_run_caller import _no_codex
from test_worktree_check_hooks import check_worktree  # noqa: F401 - fixture

from aiefficiency import checkrun, classify, store
from aiefficiency.paths import cwd_key, project_id

PLAIN = PY.replace("\\", "/")  # the interpreter as a Bash command line may write it


@pytest.mark.parametrize("text, argv", [
    (".venv/Scripts/python.exe scripts/run_checks.py --tests tests/unit/x.py 2>&1 | tail -25",
     (".venv/Scripts/python.exe", "scripts/run_checks.py", "--tests", "tests/unit/x.py")),
    ('"C:/example/Project_X/.venv/Scripts/python.exe" scripts/run_checks.py --changed',
     ("C:/example/Project_X/.venv/Scripts/python.exe", "scripts/run_checks.py", "--changed")),
    ('"C:\\Program Files\\Python\\python.exe" -m pytest -q > out.log',
     ("C:\\Program Files\\Python\\python.exe", "-m", "pytest", "-q")),
    ("pytest -q 2> /dev/null; echo done", ("pytest", "-q")),
    ("pytest -q >> log.txt 2>&1 && echo ok", ("pytest", "-q")),
    ("pytest --root='a b' -k 'x and y'", ("pytest", "--root=a b", "-k", "x and y")),
])
def test_literal_argv_drops_outer_plumbing_and_quotes(text, argv):
    assert classify.literal_argv(text) == argv


@pytest.mark.parametrize("text", [
    "", "pytest $ARGS", "pytest *.py", "pytest -q 2>$null", "A=1 pytest", "pytest -q `echo x`", 'pytest "a$b"',
    "pytest foo(bar)", "pytest a\\b", "-q pytest", "pytest -q\npytest", '"pytest\\"x" -q',
])
def test_literal_argv_refuses_what_a_shell_could_expand(text):
    assert classify.literal_argv(text) is None


def _start(con, folder, argv):
    spec = checkrun.RunSpec(list(argv), str(folder))
    _, _, info = checkrun.reusable(con, spec)
    rid = checkrun.start_record(con, spec, info)
    return tuple(con.execute("SELECT agent,agent_role,tool_use_id FROM runs WHERE id=?", (rid,)).fetchone())


@pytest.mark.parametrize("program, suffix", [
    (PLAIN, " 2>&1 | tail -25"),
    (f'"{PLAIN}"', ""),
    (f'"{PLAIN}"', " 2>&1 | tail -5"),
])
def test_aieff_run_with_outer_plumbing_names_its_caller(git_project, monkeypatch, program, suffix):
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-158")
    sub = Agent(git_project, session="sess-158", agent_id="agent-sub-7")
    sub.pre(f"C:/Tools/AIEFFICIENCY/runtime/aieff.cmd run -- {program} -c pass{suffix}")
    with closing(store.connect()) as con:
        assert _start(con, git_project, (PLAIN, "-c", "pass")) == ("agent-sub-7", "subagent", sub.last_id)


RUN = "C:/Tools/AIEFFICIENCY/runtime/aieff.cmd run -- {python} -c pass"


@pytest.mark.parametrize("before, after", [
    ("cd {folder} && ", " > out.log 2>&1; echo exit=$?; tail -c 1800 out.log"),  # receipt 1900 (after the 1.5.8 deploy)
    ("cd {folder} && ", " > out.log 2>&1 && cat out.log"),
    ("cd {folder} && ", " > out.log 2>&1; head -n 40 out.log; printf 'done\\n'"),
    ("", " > F 2>&1; echo exit $? >> F; tail -8 F"),  # receipt 1924 (1.5.9): the exit code appended to the same log
    ("", " > out.log 2>&1; echo $(whoami); tail out.log > copy.log"),  # steps after the call run after it ends
    # receipts 1925, 1926 (1.6.0): commits in another folder first, then `cd <folder> && aieff run ...`
    (('cd "{other}" && git add a.py && git commit -q -m "one\ntwo" 2>&1 | tail -2; git log --oneline -1; '
      "git status --short; cd {folder} && "), " 2>&1 | tail -30"),
    ("git status; cd sub; cd .. && ", ""),  # relative moves from the session folder
])
def test_aieff_run_among_other_steps_names_its_caller(git_project, tmp_path, monkeypatch, before, after):
    """The one `aieff run` call of a command keeps its caller whatever other steps go with it (observer findings 3
    and 10, 02.12): they change none of its argv, and the last `cd` before it gives its folder."""
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-159")
    (git_project / "sub").mkdir(exist_ok=True)
    sub = Agent(git_project, session="sess-159", agent_id="agent-sub-10")
    folder, other = (str(p).replace("\\", "/") for p in (git_project, tmp_path))
    command = before.format(folder=folder, other=other) + RUN.format(python=PLAIN) + after
    _, action = sub.pre(command)
    assert action == "aieff-run"
    with closing(store.connect()) as con:
        assert _start(con, git_project, (PLAIN, "-c", "pass")) == ("agent-sub-10", "subagent", sub.last_id)


@pytest.mark.parametrize("before, after", [
    ("", " > out.log 2>&1; python -m pytest -q"),  # another check keeps its own unrecorded-check handling
    ("python -m pytest -q; ", ""),
    ("", " 2>&1; C:/Tools/AIEFFICIENCY/runtime/aieff.cmd run -- python -c pass"),  # two calls
    ("git status; cd -; ", ""),  # a move the hook cannot follow
    ("git status; popd; ", ""),
    ("git status; cd $WORK; ", ""),
])
def test_aieff_run_with_steps_the_hook_cannot_follow_leaves_the_caller_unknown(git_project, monkeypatch, before, after):
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-159")
    Agent(git_project, session="sess-159", agent_id="agent-sub-11").pre(before + RUN.format(python=PLAIN) + after)
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM signals WHERE type='aieff_run_call'").fetchone()[0] == 0


def test_an_expanding_inner_command_still_leaves_the_caller_unknown(git_project, monkeypatch):
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-158")
    Agent(git_project, session="sess-158", agent_id="agent-sub-8").pre(
        f"C:/Tools/AIEFFICIENCY/runtime/aieff.cmd run -- {PLAIN} -c pass $EXTRA 2>&1 | tail -5")
    with closing(store.connect()) as con:
        assert _start(con, git_project, (PLAIN, "-c", "pass")) == (None, None, None)
        assert con.execute("SELECT COUNT(*) FROM signals WHERE type='aieff_run_call'").fetchone()[0] == 0


@pytest.mark.parametrize("root", ['"--root=Temp/clean candidate"', "--root 'Temp/clean candidate'"])
def test_run_checks_root_with_a_tail_hands_off_to_the_selected_worktree(check_worktree, monkeypatch, root):  # noqa: F811
    """Live after the 1.5.7 deploy (receipts 1823, 1827, 1829): the handoff carried the main folder's project, the run
    the worktree's, so `--root <worktree> 2>&1 | tail -25` still lost the caller."""
    main, target, _ = check_worktree
    _no_codex(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-159")
    sub = Agent(main, session="sess-159", agent_id="agent-sub-9")
    _, action = sub.pre(f"C:/Tools/AIEFFICIENCY/runtime/aieff.cmd run -- python scripts/run_checks.py --full {root} 2>&1 | tail -25")
    assert action == "aieff-run"
    with closing(store.connect()) as con:
        handoff = [tuple(r) for r in con.execute("SELECT project,cwd_key FROM signals WHERE type='aieff_run_call'")]
        assert handoff == [(project_id(target), cwd_key(main))]
        argv = ("python", "scripts/run_checks.py", "--full", *(["--root=Temp/clean candidate"] if "=" in root
                                                              else ["--root", "Temp/clean candidate"]))
        assert _start(con, main, argv) == ("agent-sub-9", "subagent", sub.last_id)

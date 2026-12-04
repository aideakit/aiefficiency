"""Finding 6 of the audit of 1.2.6 (28.11.2026): an output window (`| tail -8`) swallowed the rest of the
line after it (`&& ruff check src`), so the compound command got the key of the tests alone. After a plain
`uv run pytest -q` PASS the hook held `uv run pytest -q 2>&1 | tail -8 && ruff check src` as an equivalent command:
ruff never ran and the agent read PASSED. Each test failed on the code before the fix, except the controls."""

from conftest import Agent

PYTEST_PASS = "........                                                                 [100%]\n19 passed in 30.10s\n"


def test_window_ends_at_the_next_part():
    from aiefficiency import classify

    for cmd in ("uv run pytest -q 2>&1 | tail -8 && ruff check src",
                "uv run pytest -q | Select-Object -Last 5; ruff check src",
                "uv run pytest -q | tail -3 || ruff check src"):
        base, windowed = classify.window_base(cmd)
        assert "ruff check src" in base, (cmd, base)
        assert not windowed, cmd


def test_compound_with_a_window_keeps_its_other_parts_in_the_classification():
    from aiefficiency import classify

    assert classify.is_verification("uv run pytest -q 2>&1 | tail -8 && ruff check src")
    # A side effect after a windowed check: holding the line would also skip the commit.
    assert not classify.is_verification("uv run pytest -q | tail -5 && git commit -m x")


def test_window_controls():
    from aiefficiency import classify

    assert classify.window_base("pytest -q 2>&1 | tail -20") == ("pytest -q", True)
    assert classify.window_base("pytest -q | Select-Object -Last 5") == ("pytest -q", True)
    assert classify.window_base("pytest -q | tail -n 40 | head -20") == ("pytest -q", True)
    # A window on the last part of a compound line is still that part's window.
    assert classify.window_base("ruff check src && pytest -q | tail -5") == ("ruff check src && pytest -q", True)


def test_hook_does_not_hold_a_compound_command_after_the_tests_alone_passed(git_project):
    Agent(git_project).run("uv run pytest -q", stdout=PYTEST_PASS)
    pre, _ = Agent(git_project).pre("uv run pytest -q 2>&1 | tail -8 && ruff check src")
    assert pre is None or pre["hookSpecificOutput"].get("permissionDecision") != "deny", pre

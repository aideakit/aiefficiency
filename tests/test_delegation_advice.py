"""1.5.0 stream I: advice to the lead when a subagent brief names a check that already has a receipt.

Claude Code sends PreToolUse for the agent-launch tool (`Agent`, `Task` in older builds) with tool_input.prompt
before the subagent starts; SubagentStart does not carry the brief (audit 02.12.2026, section 8.1, row "Checking the
helper's brief"). The hook answers with additionalContext only: never a denial, never a question; silence by default."""

import json
import time

from conftest import context, run_hook_process

GP = "general-purpose"


def _receipt(root, command, outcome="pass", duration_ms=35_000, ago_s=300, source="run", cwd=None):
    from aiefficiency import checkrun, store
    from aiefficiency.paths import cwd_key, project_id

    key, base, windowed, loose = checkrun.keys_for(command)
    now = time.time()
    con = store.connect()
    try:
        return con.execute(
            "INSERT INTO runs(project, root, kind, cwd, cmd_key, base_key, loose_key, windowed, client, session, agent, "
            "t_start, t_end, duration_ms, outcome, source, cwd_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (project_id(str(root)), str(root), "walk", str(cwd or root), key, base, loose, int(windowed), "claude",
             "other-session", "", now - ago_s - duration_ms / 1000, None if outcome == "running" else now - ago_s,
             duration_ms, outcome, source, cwd_key(str(cwd or root))),
        ).lastrowid
    finally:
        con.close()


def _brief(cwd, prompt, session="lead-session", tool="Agent", client="claude", **extra):
    from aiefficiency import hook

    payload = {"session_id": session, "cwd": str(cwd), "hook_event_name": "PreToolUse", "tool_name": tool,
               "tool_use_id": "toolu_" + str(time.perf_counter_ns()),
               "tool_input": {"description": "helper", "prompt": prompt, "subagent_type": GP, **extra}}
    out, _ = hook.run(client, "pre", json.dumps(payload))
    return out


def _no_decision(out):
    spec = (out or {}).get("hookSpecificOutput", {})
    return not ({"permissionDecision", "updatedInput", "decision"} & set(spec)) and "decision" not in (out or {})


def test_brief_naming_a_passed_check_gets_its_receipt(project):
    rid = _receipt(project, "uv run pytest -q")
    out = _brief(project, "Settings: inherit - tests\nFix the parser, then run `uv run pytest -q` and report.")
    text = context(out)
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert f"#{rid}" in text and "PASSED" in text and f"result {rid}" in text and "`uv run pytest -q`" in text
    assert text.startswith("[AIEFFICIENCY]") and _no_decision(out)


def test_command_on_its_own_line_and_after_a_label_is_recognised(project):
    rid = _receipt(project, "uv run pytest -q -p no:cacheprovider")
    out = _brief(project, "Steps:\n- Tests: uv run pytest -q -p no:cacheprovider (~35 s)\n- report back")
    assert f"#{rid}" in context(out)


def test_ordinary_brief_gets_nothing(project):
    _receipt(project, "uv run pytest -q")
    assert _brief(project, "Read src/parser.py and explain how tokens are split. Do not run anything.") is None
    assert _brief(project, "Find where pytest fixtures are defined and list them.") is None  # mentions, runs nothing


def test_check_without_a_receipt_gets_nothing(project):
    _receipt(project, "uv run pytest -q")
    assert _brief(project, "Run `ruff check src` and fix what it reports.") is None


def test_second_brief_in_the_same_session_gets_nothing_for_the_same_receipt(project):
    rid = _receipt(project, "uv run pytest -q")
    first = _brief(project, "Run `uv run pytest -q`.", session="s1")
    assert f"#{rid}" in context(first)
    assert _brief(project, "Again: run `uv run pytest -q` after your fix.", session="s1") is None
    assert f"#{rid}" in context(_brief(project, "Run `uv run pytest -q`.", session="s2"))  # another session: shown
    newer = _receipt(project, "uv run pytest -q", ago_s=10)
    assert f"#{newer}" in context(_brief(project, "Run `uv run pytest -q`.", session="s1"))  # a newer receipt is news


def test_failed_receipt_is_named_as_a_failure(project):
    rid = _receipt(project, "uv run pytest -q", outcome="fail")
    text = context(_brief(project, "Run `uv run pytest -q` and fix the failures."))
    assert f"#{rid}" in text and "FAILED" in text and "PASSED" not in text


def test_long_direct_check_gets_one_line_about_aieff_run(project):
    _receipt(project, "uv run pytest -q", duration_ms=95_000)
    text = context(_brief(project, "Run `uv run pytest -q`."))
    assert text.count("run -- uv run pytest -q") == 1
    wrapped = _brief(project, "Run `aieff run -- uv run pytest -q`.", session="other")
    assert "PASSED" in context(wrapped) and "run --" not in context(wrapped).split("result")[0]
    assert "records a receipt" not in context(wrapped)


def test_short_check_gets_no_aieff_run_line(project):
    _receipt(project, "uv run pytest -q", duration_ms=20_000)
    assert "records a receipt" not in context(_brief(project, "Run `uv run pytest -q`."))


def test_task_tool_name_of_older_claude_code(project):
    rid = _receipt(project, "uv run pytest -q")
    assert f"#{rid}" in context(_brief(project, "Run `uv run pytest -q`.", tool="Task"))


def test_other_tools_and_codex_are_untouched(project):
    _receipt(project, "uv run pytest -q")
    assert _brief(project, "Run `uv run pytest -q`.", tool="WebFetch") is None
    assert _brief(project, "Run `uv run pytest -q`.", client="codex") is None


def test_receipt_in_the_folder_the_brief_names(tmp_path, project):
    other = tmp_path / "wt"
    other.mkdir()
    (other / "pyproject.toml").write_text("[project]\nname='wt'\n", encoding="utf-8")
    rid = _receipt(other, "uv run pytest -q")
    text = context(_brief(project, f"Work in {other.as_posix()}/src and run `uv run pytest -q` there."))
    assert f"#{rid}" in text and str(other) in text


def test_old_receipts_and_project_switched_off_stay_silent(project):
    _receipt(project, "uv run pytest -q", ago_s=3 * 86400)
    assert _brief(project, "Run `uv run pytest -q`.") is None
    _receipt(project, "uv run pytest -q")
    (project / ".aiefficiency.toml").write_text("enabled = false\n", encoding="utf-8")
    assert _brief(project, "Run `uv run pytest -q`.") is None


def test_malformed_payloads_fail_open(project, isolated_state):
    import os

    _receipt(project, "uv run pytest -q")
    for ti in ({"prompt": 123}, {"prompt": ["uv run pytest -q"]}, {}, None, "uv run pytest -q"):
        assert _raw(project, ti) is None
    env = {**os.environ, "AIEFF_STATE_DIR": str(isolated_state)}
    for raw in (b"{not json", b"[1, 2]", json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Agent",
                                                    "tool_input": {"prompt": "`uv run pytest -q`"}}).encode()):
        res = run_hook_process(None, env, event="pre", raw=raw)
        assert res.returncode == 0 and res.stdout == b""


def _raw(cwd, tool_input):
    from aiefficiency import hook

    payload = {"session_id": "s", "cwd": str(cwd), "hook_event_name": "PreToolUse", "tool_name": "Agent",
               "tool_input": tool_input}
    return hook.run("claude", "pre", json.dumps(payload))[0]


def test_keys_match_the_receipt_keys():
    from aiefficiency import checkrun, delegation_advice

    for cmd in ("uv run pytest -q", "uv run pytest -q -p no:cacheprovider --basetemp C:/example/test-temp/x",
                "python -m pytest tests/test_a.py -v | tail -n 20", "ruff check src", "npm run build",
                'pytest -k "a and b"', "cd sub && pytest -q; echo $?"):
        key, base, _, loose = checkrun.keys_for(cmd)
        assert delegation_advice.keys_for(cmd) == (key, base, loose), cmd


def test_runner_word_prefilter_covers_every_check_family():
    from aiefficiency import classify, delegation_advice

    samples = ("pytest -q", "py.test", "python -m pytest", "python -m unittest discover", "npm test", "npm t",
               "pnpm run lint", "yarn build", "bun test", "npx tsc", "tsc --noEmit", "jest", "vitest run", "mocha",
               "playwright test", "cargo test", "go vet ./...", "dotnet build", "mvn verify", "gradlew check",
               "ruff check .", "mypy src", "pyright", "eslint .", "ctest", "phpunit", "rspec", "tox", "nox",
               "make test", "node --test", "python scripts/run_checks.py", "cmake --build build", "msbuild app.sln")
    assert len(classify.VERIFY_PATTERNS) == 19  # a new check family: add a sample above and a word to _RUNNER_WORD
    for cmd in samples:
        assert classify.contains_check(cmd), cmd
        assert delegation_advice._RUNNER_WORD.search(f"then run `{cmd}`"), cmd
    assert not delegation_advice._RUNNER_WORD.search("Read src/parser.py and explain how tokens are split.")


def test_install_registers_the_agent_launch_group():
    from aiefficiency import install

    groups = install._specs(install.CLAUDE_EVENTS)["PreToolUse"]
    assert [g[0] for g in groups] == ["Bash|PowerShell", "Agent|Task"]
    handler = install._claude_handlers("PreToolUse", groups[1])[0]
    assert handler["args"][-2:] == ["--event", "pre"] and install._is_ours(handler)

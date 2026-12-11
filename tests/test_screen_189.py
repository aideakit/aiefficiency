"""Release 1.8.9 "quiet path": two-stage screen, fast post, wait-chain marker, speed check and sampled early exits."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from conftest import Agent, declare_inputs

from aiefficiency import classify, events, lessons, paths, report, screen, session_report, signals, store

SRC = Path(__file__).resolve().parents[1] / "src"

NEVER_ON_FAST_PATH = (
    "aiefficiency.detectors",
    "aiefficiency.lessons",
    "aiefficiency.store",
    "aiefficiency.config",
    "aiefficiency.checkrun",
    "sqlite3",
    "pathlib",
)
STAGE2_MODULES = (
    "aiefficiency.classify",
    "aiefficiency.stdin_python",
    "aiefficiency.sleep_hint",
)

_FRESH_PROBE = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
from aiefficiency import hook
out, action = hook.run(sys.argv[2], "", sys.argv[3])
wanted = json.loads(sys.argv[4])
print(json.dumps({
    "action": action,
    "out": out,
    "loaded": [m for m in wanted if m in sys.modules],
}))
"""


def _fresh_hook(client: str, payload: dict, env: dict, check_modules: tuple[str, ...]) -> dict:
    res = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _FRESH_PROBE, str(SRC), client, json.dumps(payload), json.dumps(list(check_modules))],
        capture_output=True, text=True, env=env, timeout=60, check=False,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _fresh_env(tmp_path: Path, sample_every: str = "0") -> dict[str, str]:
    env = {**os.environ, "AIEFF_HOME": str(tmp_path), "AIEFF_STATE_DIR": str(tmp_path / "state"),
           "AIEFF_SAMPLE_EVERY": sample_every, "AIEFF_BACKUP": "0", "AIEFF_SPEED_AGENT": "0"}
    env.pop("AIEFF_MEASURE_EARLY", None)
    env.pop("AIEFF_DISABLE", None)
    return env


def _claude_payload(cwd: Path, event: str, command: str, tool_name: str = "Bash", tuid: str = "t1", **extra) -> dict:
    base = {"session_id": "s-screen", "transcript_path": "", "cwd": str(cwd), "hook_event_name": event,
            "tool_name": tool_name, "tool_use_id": tuid, "tool_input": {"command": command}, **extra}
    if event == "PostToolUse" and "tool_response" not in base:
        base["tool_response"] = {"stdout": "ok\n", "stderr": "", "interrupted": False}
    if event == "PostToolUseFailure" and "error" not in base:
        base["error"] = "Exit code 1"
    return base


def _codex_payload(cwd: Path, event: str, command: str, tuid: str = "c1") -> dict:
    base = {"session_id": "cx-screen", "turn_id": "1", "cwd": str(cwd), "hook_event_name": event,
            "model": "m", "permission_mode": "default", "tool_name": "Bash", "tool_use_id": tuid,
            "tool_input": {"command": command}}
    if event == "PostToolUse":
        base["tool_response"] = "Chunk ID: a\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\nok\n"
    return base


# --- Fresh-process import isolation & zero DB work on fast path -----------------------------------------------------

@pytest.mark.parametrize(
    ("client", "event", "tool_name", "command", "expected_action"),
    [
        ("claude", "PreToolUse", "Bash", "ls -la", "not-verification"),
        ("claude", "PostToolUse", "Bash", "ls -la", "ordinary-post"),
        ("claude", "PostToolUseFailure", "Bash", "false", "ordinary-post"),
        ("claude", "PreToolUse", "PowerShell", "Get-ChildItem", "not-verification"),
        ("claude", "PostToolUse", "PowerShell", "Get-ChildItem", "ordinary-post"),
        ("codex", "PreToolUse", "Bash", "git status", "not-verification"),
        ("codex", "PostToolUse", "Bash", "git status", "ordinary-post"),
    ],
)
def test_stage1_ordinary_command_loads_no_heavy_or_stage2_modules_and_no_db(
    git_project, tmp_path, client, event, tool_name, command, expected_action,
):
    env = _fresh_env(tmp_path)
    payload = _codex_payload(git_project, event, command) if client == "codex" else _claude_payload(git_project, event, command, tool_name)
    got = _fresh_hook(client, payload, env, NEVER_ON_FAST_PATH + STAGE2_MODULES)
    assert got["out"] is None and got["action"] == expected_action
    assert got["loaded"] == []
    assert not (tmp_path / "state" / "aieff.sqlite3").exists()


@pytest.mark.parametrize(
    ("client", "event", "command", "expected_action"),
    [
        ("claude", "PreToolUse", "aieff result 42", "not-verification"),
        ("claude", "PostToolUse", "aieff result 42", "ordinary-post"),
        ("claude", "PreToolUse", "aieff wait 7 --timeout 170", "not-verification"),
        ("claude", "PreToolUse", 'python -c "print(1)"', "not-verification"),
        ("claude", "PostToolUse", 'python -c "print(1)"', "ordinary-post"),
        ("claude", "PreToolUse", "git diff tests/test_hook.py", "not-verification"),
        ("claude", "PostToolUse", "cat WORKLOG.md", "ordinary-post"),
        ("claude", "PreToolUse", "sleep 2", "not-verification"),
        ("codex", "PostToolUse", "aieff slot", "ordinary-post"),
    ],
)
def test_stage2_narrowed_ordinary_command_skips_detectors_store_and_db(
    git_project, tmp_path, client, event, command, expected_action,
):
    env = _fresh_env(tmp_path)
    payload = _codex_payload(git_project, event, command) if client == "codex" else _claude_payload(git_project, event, command)
    got = _fresh_hook(client, payload, env, NEVER_ON_FAST_PATH)
    assert got["out"] is None and got["action"] == expected_action
    assert got["loaded"] == []
    assert not (tmp_path / "state" / "aieff.sqlite3").exists()


# --- Rule 1: coverage of classify.VERIFY_PATTERNS & Stage-2 exactness -----------------------------------------------

def test_screen_words_cover_every_runner_in_classify_verify_patterns():
    """Guardrail: every alternation branch of classify.VERIFY_PATTERNS must hit screen.text_word."""
    def _expand_branch_samples(pattern: str) -> list[str]:
        # Expand (?:a|b|c) groups across each VERIFY_PATTERNS regex to concrete candidate strings.
        cleaned = pattern.replace(r"\b", " ").replace(r"\s+", " ").replace(r"\.?", ".").replace(r"(?:\.cmd)?", "")
        cleaned = cleaned.replace(r"(?<![\w.-])", "").replace(r"(?![\w.-])", "").replace(r"[^|;&]*", " ")
        cleaned = cleaned.replace(r"(?:run )?", "")
        groups = re.findall(r"\(\?:([^()]+)\)", cleaned)
        if not groups:
            return [cleaned.strip()]
        # Substitute each group with its branches (cross-product capped per pattern)
        variants = [cleaned]
        for grp in groups:
            opts = grp.split("|")
            next_v = []
            for v in variants:
                for opt in opts:
                    next_v.append(v.replace(f"(?:{grp})", opt, 1))
            variants = next_v
        return [v.strip() for v in variants]

    for pat in classify.VERIFY_PATTERNS:
        expanded = _expand_branch_samples(pat)
        assert expanded, f"no samples expanded from {pat}"
        for sample in expanded:
            assert screen.text_word(sample.casefold()) is not None, f"screen.text_word missed branch '{sample}' from {pat}"
    for sample in ("python test_sample.py", "python sample_test.py", "py -3 test_a.py"):
        assert classify.is_verification(sample) and screen.text_word(sample.casefold()) is not None


@pytest.mark.parametrize(
    ("kind", "command"),
    [
        ("pre", "aieff run -- pytest -q"),
        ("post", "aieff run -- pytest -q"),
        ("pre", "E:/AIEFFICIENCY/runtime/aieff.cmd run -- python -m unittest"),
        ("pre", "aieff.exe run --heavy -- custom_bench.py"),
        ("pre", "python E:/AIEFFICIENCY/bin/aieff.py run -- custom"),
        ("pre", "aieff result 1 && pytest -q"),
        ("post", "echo start && pytest -q"),
        ("pre", "python scripts/run_checks.py --full"),
        ("pre", "echo '## 2026-12-07 10:00' >> WORKLOG.md"),
        ("pre", "sleep 45"),
        ("pre", "bash -lc 'pytest -q'"),
        ("pre", "bash -lc 'python -m pytest -q'"),
        ("pre", "sh -lc 'pytest -q'"),
        ("pre", "pwsh -Command 'cargo test'"),
        ("pre", "pwsh.exe -Command 'python -m unittest'"),
        ("pre", "powershell.exe -Command 'pytest -q'"),
        ("pre", "cmd /c ruff check src"),
        ("pre", "cmd /c 'python test_a.py'"),
        ("pre", "bash -lc 'aieff result 1; pytest -q'"),
    ],
)
def test_rule1_and_stage2_keep_all_significant_commands_on_full_path(git_project, kind, command):
    ev = events.from_payload(
        _claude_payload(git_project, "PreToolUse" if kind == "pre" else "PostToolUse", command),
        "claude", kind,
    )
    assert screen.full_path_reason(ev) is not None


def test_stage2_handles_structured_argv_and_comment_only_commands_without_typeerror(git_project):
    """P0 regression: _check_parts returning None for structured ev.argv or comment-only commands must cut cleanly."""
    for argv in (["python", "-c", "print(1)"], ["aieff", "result", "42"], ["git", "diff", "tests/test_a.py"]):
        payload = {**_codex_payload(git_project, "PreToolUse", ""), "tool_input": {"command": argv}}
        ev = events.from_payload(payload, "codex", "pre")
        assert ev.argv == tuple(argv)
        assert screen.full_path_reason(ev) is None

    for comment in ("# pytest -q", "<# cargo test #>"):
        ev = events.from_payload(_claude_payload(git_project, "PreToolUse", comment), "claude", "pre")
        assert screen.full_path_reason(ev) is None


def test_rule3_move_targets_handle_line_continuations_and_quoted_special_chars(tmp_path):
    """P0 regression: bash line continuation and quoted folder names with spaces/parens/semicolons/ampersands."""
    outside = tmp_path / "outside"
    outside.mkdir()
    for dirname in ("proj (v2)", "my & proj", "a;b"):
        proj = tmp_path / dirname
        proj.mkdir()
        (proj / ".aiefficiency.toml").write_text('[verify]\nextra = ["my-custom-check"]\n', encoding="utf-8")
        cmd = f"cd '../{dirname}' && my-custom-check"
        ev = events.from_payload(_claude_payload(outside, "PreToolUse", cmd), "claude", "pre")
        assert screen.full_path_reason(ev) in ("verify-config", "unknown:move"), cmd

    cont_proj = tmp_path / "contproj"
    cont_proj.mkdir()
    (cont_proj / ".aiefficiency.toml").write_text('[verify]\nextra = ["my-custom-check"]\n', encoding="utf-8")
    ev_cont = events.from_payload(
        _claude_payload(outside, "PreToolUse", f'cd \\\n"{cont_proj}" && my-custom-check'), "claude", "pre",
    )
    assert screen.full_path_reason(ev_cont) is not None

    # Windows paths like C:\Users\... in .aiefficiency.toml must NOT false-positive as TOML \uXXXX escapes.
    win_proj = tmp_path / "winproj"
    win_proj.mkdir()
    (win_proj / ".aiefficiency.toml").write_text('# C:\\Users\\demo\\project\n[gate]\nhold = false\n', encoding="utf-8")
    ev_win = events.from_payload(_claude_payload(win_proj, "PreToolUse", "ls -la"), "claude", "pre")
    assert screen.full_path_reason(ev_win) is None
    (win_proj / ".aiefficiency.toml").write_text('[\\u0076erify]\nextra = ["x"]\n', encoding="utf-8")
    assert screen.full_path_reason(ev_win) == "verify-config"


def test_relocated_aieff_home_invalidates_copied_lesson_words_and_retire_updates_words(git_project, isolated_state, tmp_path, monkeypatch):
    added = lessons.add(
        "project", "Check migration", "alembic runs", "verified",
        root=str(git_project), status="confirmed", command_contains=("alembic",),
    )
    ev = events.from_payload(_claude_payload(git_project, "PreToolUse", "alembic upgrade head"), "claude", "pre")
    assert (screen.full_path_reason(ev) or "").startswith("lesson-word:")

    # Retiring the lesson removes its word from lesson-words.json.
    lessons.change(added["id"], "retire", "no longer needed", root=str(git_project))
    assert screen.full_path_reason(ev) is None

    # Relocating AIEFF_HOME (copied state dir) marks lesson-words.json stale so new global lessons aren't missed.
    monkeypatch.setattr(screen, "default_global_lessons", lambda: str(tmp_path / "other-home" / "knowledge" / "lessons.jsonl"))
    ev_plain = events.from_payload(_claude_payload(git_project, "PreToolUse", "ls -la"), "claude", "pre")
    assert screen.full_path_reason(ev_plain) == "lesson-stale"


def test_weighted_sampling_and_e2e_speed_notice_delivery_on_ordinary_post(git_project, isolated_state, monkeypatch):
    # Weighted sampling (every=50): force sampled() to return True once, then False once.
    monkeypatch.setenv("AIEFF_SAMPLE_EVERY", "50")
    draws = iter([True, False])
    monkeypatch.setattr(screen, "sampled", lambda _every: next(draws))
    a = Agent(git_project)
    a.pre("ls -la")
    a.post("ls -la", stdout="ok\n")
    rep = report.build(days=1, root=str(git_project))
    assert rep["sampled_fast_exits"]["pre"]["samples"] == 1
    assert rep["sampled_fast_exits"]["pre"]["estimated_calls"] == 50
    assert "post" not in rep["sampled_fast_exits"]

    # End-to-end speed notice delivery through hook.run on an ordinary `ls -la` post.
    notices = isolated_state / "speed" / "notices"
    notices.mkdir(parents=True, exist_ok=True)
    notice_file = notices / f"{screen.notice_key(a.session)}_1.json"
    notice_file.write_text(json.dumps({"t": time.time(), "path": "Artifacts/speed.md", "top": "cut flaky test"}), encoding="utf-8")
    out, act = a.post("ls -la", stdout="ok\n", tool_use_id="spd1")
    assert act == "shell-post"
    assert out is not None and "Artifacts/speed.md" in out["hookSpecificOutput"]["additionalContext"]
    assert not notice_file.exists()


@pytest.mark.skipif(os.name != "nt", reason="stdin_python is Windows-only")
def test_stage2_keeps_stdin_python_hang_on_claude_pre(git_project):
    ev = events.from_payload(_claude_payload(git_project, "PreToolUse", "python3 -"), "claude", "pre")
    assert screen.full_path_reason(ev) == "stdin-python"


# --- Rule 2: unreadable / encoded text ------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "command",
    [
        "pwsh -EncodedCommand SQBFAFgA",
        "powershell -enc SQBFAFgA",
        "pwsh -ec SQBFAFgA",
        "echo aGVsbG8= | base64 -d | sh",
        "cmd /c " + ("AbCdEf0123" * 9),
        "echo ok\x00pytest",
    ],
)
def test_rule2_encoded_commands_take_full_path(git_project, command):
    ev = events.from_payload(_claude_payload(git_project, "PreToolUse", command), "claude", "pre")
    assert screen.full_path_reason(ev) == "encoded"


# --- Rule 3: [verify] config & directory moves ----------------------------------------------------------------------

def test_rule3_verify_config_direct_moved_and_mid_session_change(git_project, tmp_path):
    ev_before = events.from_payload(_claude_payload(git_project, "PreToolUse", "my-custom-check"), "claude", "pre")
    assert screen.full_path_reason(ev_before) is None

    (git_project / ".aiefficiency.toml").write_text('[verify]\nextra = ["my-custom-check"]\n', encoding="utf-8")
    assert screen.full_path_reason(ev_before) == "verify-config"

    outside = tmp_path / "outside"
    outside.mkdir()
    for cmd in (
        f'cd "{git_project}" && my-custom-check',
        f'pushd "{git_project}" && my-custom-check',
        f'Set-Location "{git_project}"; my-custom-check',
        f'git -C "{git_project}" status',
        f'tool --cwd "{git_project}" run',
    ):
        ev = events.from_payload(_claude_payload(outside, "PreToolUse", cmd), "claude", "pre")
        assert screen.full_path_reason(ev) in ("verify-config", "unknown:move"), cmd

    for unreadable in ("cd $TARGET && ls", "cd - && ls", "popd && ls"):
        ev = events.from_payload(_claude_payload(outside, "PreToolUse", unreadable), "claude", "pre")
        assert screen.full_path_reason(ev) == "unknown:move", unreadable


# --- Rule 4: lesson words file, stale detection & self-healing ------------------------------------------------------

def test_rule4_lessons_words_file_and_self_healing(git_project, isolated_state):
    # Add confirmed project lesson with command_contains -> _append updates lesson-words.json automatically.
    lessons.add(
        "project", "Check schema before migrating", "alembic runs", "verified incident",
        root=str(git_project), status="confirmed", command_contains=("alembic",),
    )
    words_path = isolated_state / screen.LESSON_WORDS
    assert words_path.is_file()

    ev_match = events.from_payload(_claude_payload(git_project, "PreToolUse", "alembic upgrade head"), "claude", "pre")
    ev_plain = events.from_payload(_claude_payload(git_project, "PreToolUse", "ls -la"), "claude", "pre")
    assert (screen.full_path_reason(ev_match) or "").startswith("lesson-word:")
    assert screen.full_path_reason(ev_plain) is None

    # Removing lesson-words.json while lesson files exist triggers lesson-stale and self-heals on next hook.run.
    words_path.unlink()
    assert screen.full_path_reason(ev_plain) == "lesson-stale"
    a = Agent(git_project)
    a.pre("ls -la")
    assert words_path.is_file()
    assert screen.full_path_reason(ev_plain) is None

    # Global timed-log-update lesson triggers on NIGHT_DECISIONS.md append with clock time.
    rec = {"op": "add", "id": "G-ee890c", "t": "2026-12-07T00:00:00", "scope": "global",
           "text": "Use clock", "applies": "logs", "evidence": "ev", "status": "confirmed",
           "command_event": "timed-log-update"}
    lessons.GLOBAL_FILE.write_text(json.dumps(rec) + "\n" + json.dumps({
        "op": "confirm", "id": "G-ee890c", "t": "2026-12-07T00:00:01", "status": "confirmed",
        "note": "ok", "evidence": "ev",
    }) + "\n", encoding="utf-8")
    assert screen.full_path_reason(ev_plain) == "lesson-stale"
    lessons.write_screen_words()
    ev_log = events.from_payload(
        _claude_payload(git_project, "PreToolUse", "echo '12:30 note' >> Temp/NIGHT_DECISIONS.md"), "claude", "pre",
    )
    assert (screen.full_path_reason(ev_log) or "").startswith("lesson-word:")
    assert screen.full_path_reason(ev_plain) is None


# --- Rule 5: unknown state fails safe to full path ------------------------------------------------------------------

def test_rule5_unknown_case_and_internal_error_fail_safe(git_project, monkeypatch):
    ev_case = events.from_payload(_claude_payload(git_project, "PreToolUse", "echo \u0130"), "claude", "pre")
    assert screen.full_path_reason(ev_case) == "unknown:case"

    monkeypatch.setattr(screen, "_reason", lambda _ev: (_ for _ in ()).throw(RuntimeError("boom")))
    ev_plain = events.from_payload(_claude_payload(git_project, "PreToolUse", "ls"), "claude", "pre")
    assert screen.full_path_reason(ev_plain) == "unknown:RuntimeError"


@pytest.mark.parametrize(("client", "event", "expected_action"), [
    ("claude", "PreToolUse", "not-verification"), ("codex", "PostToolUse", "shell-post")])
def test_screen_switch_sends_every_shell_event_to_the_full_path(git_project, tmp_path, client, event, expected_action):
    """A mechanism on every command has a switch: AIEFF_SCREEN=0 restores the full path."""
    env = {**_fresh_env(tmp_path), "AIEFF_SCREEN": "0"}
    payload = _codex_payload(git_project, event, "ls -la") if client == "codex" else _claude_payload(git_project, event, "ls -la")
    got = _fresh_hook(client, payload, env, ("aiefficiency.detectors",))
    assert got["out"] is None and got["action"] == expected_action and got["loaded"] == ["aiefficiency.detectors"]


# --- Posts: Codex wait-chain marker and speed job/notice ------------------------------------------------------------

def test_codex_wait_chain_marker_opens_resets_and_expires(git_project, isolated_state):
    cx = Agent(git_project, client="codex")
    # Before any timeout wait, an ordinary Codex post exits fast.
    _, act0 = cx.post("ls -la", stdout="ok\n", tool_use_id="p0")
    assert act0 == "ordinary-post"

    # Timed-out wait_agent opens the marker.
    _, wact = cx.call({**cx._base("PostToolUse"), "tool_name": "wait_agent", "tool_use_id": "w1",
                       "tool_input": {"targets": ["a"], "timeout_ms": 10000}, "tool_response": "Wait timed out."})
    assert wact == "wait-timeout"
    marker = Path(screen.wait_chain_marker("codex", cx.session, ""))
    assert marker.is_file()

    # Next ordinary Codex post takes the full path, records wait_activity, and removes the marker.
    _, act1 = cx.post("ls -la", stdout="ok\n", tool_use_id="p1")
    assert act1 == "shell-post"
    assert not marker.exists()
    with closing(store.connect()) as con:
        rows = con.execute("SELECT detail FROM signals WHERE type='wait_activity' AND session=?", (cx.session,)).fetchall()
        assert [r["detail"] for r in rows] == ["shell-result"]

    # Following ordinary Codex post returns to the fast path.
    _, act2 = cx.post("ls -la", stdout="ok\n", tool_use_id="p2")
    assert act2 == "ordinary-post"

    # Expired marker is ignored.
    screen.mark_wait_chain("codex", cx.session, "", open_=True)
    old = time.time() - screen.WAIT_CHAIN_SPAN_S - 60
    os.utime(marker, (old, old))
    ev_post = events.from_payload(_codex_payload(git_project, "PostToolUse", "ls -la"), "codex", "post")
    ev_post.session = cx.session
    assert screen.full_path_reason(ev_post) is None


def test_speed_pending_and_notice_route_post_to_full_path(git_project, isolated_state):
    ev_main = events.from_payload(_claude_payload(git_project, "PostToolUse", "ls -la"), "claude", "post")
    ev_sub = events.from_payload(_claude_payload(git_project, "PostToolUse", "ls -la", agent_id="sub-1"), "claude", "post")
    assert screen.full_path_reason(ev_main) is None

    pending = isolated_state / "speed" / "pending"
    pending.mkdir(parents=True)
    job = pending / "job1.json"
    job.write_text("{}", encoding="utf-8")
    assert screen.full_path_reason(ev_main) == "speed"
    assert screen.full_path_reason(ev_sub) == "speed"
    job.unlink()
    assert screen.full_path_reason(ev_main) is None

    notices = isolated_state / "speed" / "notices"
    notices.mkdir(parents=True)
    notice = notices / f"{screen.notice_key(ev_main.session)}_1.json"
    notice.write_text("{}", encoding="utf-8")
    assert screen.full_path_reason(ev_main) == "speed"
    assert screen.full_path_reason(ev_sub) is None  # notices go to main agent only


# --- Sampled early exits & report/session/signals isolation ----------------------------------------------

def test_sampled_early_exits_reported_separately_and_excluded_from_session_and_loops(git_project, monkeypatch):
    monkeypatch.setenv("AIEFF_SAMPLE_EVERY", "1")
    a = Agent(git_project)
    _, pre_act = a.pre("ls -la")
    _, post_act = a.post("ls -la", stdout="a\n")
    assert pre_act == "not-verification" and post_act == "ordinary-post"

    with closing(store.connect()) as con:
        rows = con.execute("SELECT event, action, ms FROM measurements ORDER BY rowid").fetchall()
    assert [(r["event"], r["action"]) for r in rows] == [
        ("pre", "sampled/1/not-verification"),
        ("post", "sampled/1/ordinary-post"),
    ]
    assert all(r["ms"] is not None and r["ms"] >= 0 for r in rows)

    rep = report.build(days=1, root=str(git_project))
    assert rep["hook_overhead"] == {}
    assert rep["sampled_fast_exits"]["pre"]["estimated_calls"] == 1
    assert rep["sampled_fast_exits"]["post"]["estimated_calls"] == 1
    assert rep["sampled_fast_exits"]["post"]["estimate"] is True
    rendered = report.render_text(rep)
    assert "(sampled estimate)" in rendered

    # Session report must not count sampled rows in observations, tool counts or hook overhead.
    with closing(store.connect()) as con:
        srep = session_report.build(con, str(git_project), "claude", a.session, 1, 10)
    assert srep["coverage"]["observations"] == 0
    assert srep["observed"]["tool_and_wait_time"] == []
    assert srep["observed"]["hook_overhead"]["samples"] == 0


def test_loop_opportunities_excludes_sampled_rows_and_detects_same_failure_across_ordinary_ls(git_project, monkeypatch):
    """H1 Q5 item 1: sampled rows never clear loop lanes, and ordinary `ls` between identical failed checks on
    unchanged files does not hide a real same-failure loop."""
    monkeypatch.setenv("AIEFF_SAMPLE_EVERY", "1")
    a = Agent(git_project)
    cmd = "python -m pytest -q"
    declare_inputs(git_project, cmd)
    for _ in range(3):
        a.run(cmd, "FAILED tests/test_a.py::test_x", exit_code=1)
        a.pre("ls -la")
        a.post("ls -la", stdout="mod.py\n")

    with closing(store.connect()) as con:
        obs = signals.loop_opportunities(con, paths.project_id(str(git_project)), "claude", a.session, 0, 10)
    assert len(obs) == 1 and obs[0]["type"] == "same_failure" and obs[0]["count"] == 3


# --- Full path invariants: JUnit import & aieff run author attribution unchanged ------------------------------------

def test_full_path_keeps_junit_import_and_aieff_run_author_attribution(git_project):
    a = Agent(git_project)
    cmd = "python -m pytest -q --junitxml=report.xml"
    declare_inputs(git_project, cmd)
    a.pre(cmd)
    time.sleep(0.05)  # stay above Windows 15.6 ms filesystem mtime granularity so t_start <= mtime <= t_end
    xml = git_project / "report.xml"
    xml.write_text(
        '<testsuite tests="1" failures="0"><testcase classname="t" name="test_ok" time="0.2"/></testsuite>\n',
        encoding="utf-8",
    )
    time.sleep(0.05)
    a.post(cmd, stdout=f"generated xml file: {xml}\n1 passed in 1.0s\n", exit_code=0, duration_ms=1000)
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM tests WHERE test LIKE '%test_ok%'").fetchone()[0] == 1

    # `aieff run` pre hook still records aieff_run_call handoff for author attribution.
    _, act = a.pre("aieff run -- python -m pytest -q")
    assert act == "aieff-run"
    with closing(store.connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM signals WHERE type='aieff_run_call' AND session=?", (a.session,)).fetchone()[0] == 1

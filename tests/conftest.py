import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENTRY = REPO / "bin" / "aieff.py"


def declare_inputs(project, *commands, cwd=".", files=(), env=()):
    """Test fixtures assert the scope of explicitly selected direct commands."""
    path = project / ".aiefficiency.toml"
    with path.open("a", encoding="utf-8") as config:
        for command in commands:
            argv = command.split() if isinstance(command, str) else command
            config.write(f"\n[[checks.inputs]]\nargv={json.dumps(argv)}\ncwd={json.dumps(cwd)}\n"
                         f"files={json.dumps(files)}\nenv={json.dumps(env)}\n")


def pytest_configure(config):
    config.addinivalue_line("markers", "hold_default: keep the 1.8.9 default of `[gate] hold` (off) instead of the test-suite default (on)")


def _project_sets_hold(root):
    """True when the project's `.aiefficiency.toml` has its own `[gate] hold` value (the test default never overrides it)."""
    import tomllib

    try:
        with open(os.path.join(root, ".aiefficiency.toml"), encoding="utf-8") as f:
            gate = tomllib.loads(f.read()).get("gate")
    except (OSError, ValueError):
        return False
    return isinstance(gate, dict) and "hold" in gate


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch, request):
    """Every test gets its own state dir and global lessons file; nothing touches the real ones."""
    state = tmp_path / "state"
    monkeypatch.setenv("AIEFF_STATE_DIR", str(state))
    monkeypatch.delenv("AIEFF_RUNTIME_CONTROL_DIR", raising=False)
    monkeypatch.delenv("AIEFF_DISABLE", raising=False)
    monkeypatch.delenv("AIEFF_MODE", raising=False)
    monkeypatch.setenv("AIEFF_BACKUP", "0")  # no detached daily backup from test session starts (tests of it unset it)
    monkeypatch.setenv("AIEFF_UPDATE_DISABLE", "1")  # no detached GitHub check from test session starts (update tests unset it)
    monkeypatch.setenv("AIEFF_SPEED_AGENT", "0")  # no detached speed job or advisor after long test checks (1.7.6)
    monkeypatch.setenv("AIEFF_SPEED_RED_GRACE_S", "0")  # no 5-min wait for an expected-red mark (1.8.0; its test sets one)
    monkeypatch.delenv("AIEFF_ANALYSIS", raising=False)
    monkeypatch.delenv("AIEFF_SPEED_AGENT_ARGV", raising=False)
    # Give each test its own slot instead of inheriting the one that started the test suite.
    monkeypatch.setenv("AIEFF_MACHINE_LOCK", str(tmp_path / "machine.lock"))
    monkeypatch.delenv("AIEFF_MACHINE_SLOT", raising=False)
    monkeypatch.delenv("AIEFF_RUN_CHECKS_OWNS_SLOT", raising=False)
    monkeypatch.setenv("AIEFF_SAMPLE_EVERY", "0")  # deterministic tests (1.8.9); sampling tests set their own rate
    from aiefficiency import fingerprint, install, lessons, screen, verdict

    # Use the built-in summary parser for ordinary tests, including their child processes.
    if request.node.get_closest_marker("real_verdict") is None:
        monkeypatch.setenv("AIEFF_TOOLS_ROOT", "")
        monkeypatch.setattr(verdict, "TEST_VERDICT", "")

    # The 0.3 s budget for listing Git-ignored files ran out on a loaded machine: the listing was marked
    # incomplete and holds lifted, so 1-5 tests about ignored files failed at random. Tests of the budget set their own.
    monkeypatch.setattr(fingerprint, "IGNORED_BUDGET_S", 30.0)
    # Same for the 3 s limit of one git call of the snapshot: with parallel workers and another project's suite running
    # git status ran out of it, the snapshot was incomplete and holds lifted on master and branch alike.
    monkeypatch.setattr(fingerprint, "GIT_TIMEOUT_S", 30.0)
    monkeypatch.setattr(lessons, "GLOBAL_FILE", tmp_path / "global_lessons.jsonl")
    monkeypatch.setattr(screen, "default_global_lessons", lambda: str(tmp_path / "global_lessons.jsonl"))
    # 1.8.9: the hook hold is off by default (`[gate] hold`). Most tests were written for the hold, so in-process they run
    # with it on unless the project's config sets `hold` itself or the test is marked `hold_default`; tests of the
    # default and of the setting do that. `AIEFF_MODE=advise` still turns it off, as in production.
    if request.node.get_closest_marker("hold_default") is None:
        from aiefficiency import config as aieff_config

        real_load = aieff_config.load

        def load_with_hold(root):
            cfg = real_load(root)
            if not _project_sets_hold(root) and os.environ.get("AIEFF_MODE", "").lower() != "advise":
                cfg.gate_hold = True
            return cfg

        monkeypatch.setattr(aieff_config, "load", load_with_hold)
    monkeypatch.setattr(install, "RUNTIME", tmp_path / "runtime")
    monkeypatch.setattr(install, "LAUNCHER", tmp_path / "runtime" / "aieff_hook.py")
    monkeypatch.setattr(install, "CLI_LAUNCHER", tmp_path / "runtime" / "aieff.py")
    return state


@pytest.fixture
def project(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    (p / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (p / "mod.py").write_text("X = 1\n", encoding="utf-8")
    return p


@pytest.fixture(scope="session")
def _git_template(tmp_path_factory):
    p = tmp_path_factory.mktemp("git-template") / "gproj"
    p.mkdir()
    (p / "mod.py").write_text("X = 1\n", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=p, check=True, env=env, capture_output=True)
    return p


@pytest.fixture
def git_project(tmp_path, _git_template):
    """A committed one-file repository, copied from one made per session: three git processes cost ~200 ms, a copy ~20 ms."""
    p = tmp_path / "gproj"
    shutil.copytree(_git_template, p)
    return p


class Agent:
    """Drives the hook in-process with Claude- or Codex-shaped payloads."""

    def __init__(self, cwd, client="claude", session=None, agent_id=None):
        self.cwd, self.client = str(cwd), client
        self.session = session or str(uuid.uuid4())
        self.agent_id = agent_id
        self.n = 0

    def _base(self, event):
        d = {"session_id": self.session, "cwd": self.cwd, "hook_event_name": event}
        if self.agent_id:
            d["agent_id"] = self.agent_id
            d["agent_type"] = "general-purpose"
        if self.client == "codex":
            d.update(turn_id="t", model="m", permission_mode="default")
        return d

    def call(self, payload):
        from aiefficiency import hook

        out, action = hook.run(self.client, "", json.dumps(payload))
        return out, action

    def pre(self, command, tool="Bash"):
        self.n += 1
        self.last_id = f"{self.session[:8]}-{self.agent_id or 'main'}-{self.n}"
        return self.call({**self._base("PreToolUse"), "tool_name": tool, "tool_use_id": self.last_id,
                          "tool_input": {"command": command}})

    def post(self, command, stdout="", exit_code=0, duration_ms=30000, tool="Bash", tool_use_id=None):
        tuid = tool_use_id or self.last_id
        if self.client == "codex":
            # Codex sends no duration: the hook measures it between PreToolUse and PostToolUse.
            from aiefficiency import store

            con = store.connect()
            con.execute("UPDATE runs SET t_start = t_start - ? WHERE tool_use_id=?", (duration_ms / 1000, tuid))
            con.close()
            resp = f"Chunk ID: abc\nWall time: 1.0 seconds\nProcess exited with code {exit_code}\nOutput:\n{stdout}"
            return self.call({**self._base("PostToolUse"), "tool_name": tool, "tool_use_id": tuid,
                              "tool_input": {"command": command}, "tool_response": resp})
        if exit_code == 0:
            return self.call({**self._base("PostToolUse"), "tool_name": tool, "tool_use_id": tuid, "duration_ms": duration_ms,
                              "tool_input": {"command": command},
                              "tool_response": {"stdout": stdout, "stderr": "", "interrupted": False}})
        return self.call({**self._base("PostToolUseFailure"), "tool_name": tool, "tool_use_id": tuid, "duration_ms": duration_ms,
                          "tool_input": {"command": command}, "error": f"Exit code {exit_code}\n{stdout}", "is_interrupt": False})

    def run(self, command, stdout="ok", exit_code=0, duration_ms=30000):
        pre = self.pre(command)
        if pre[0] and pre[0]["hookSpecificOutput"].get("permissionDecision") == "deny":
            return pre, None
        return pre, self.post(command, stdout, exit_code, duration_ms)

    def read(self, path, content, offset=None, limit=None):
        self.n += 1
        ti = {"file_path": str(path)}
        if offset is not None:
            ti["offset"] = offset
        if limit is not None:
            ti["limit"] = limit
        return self.call({**self._base("PostToolUse"), "tool_name": "Read", "tool_use_id": f"r{self.n}", "tool_input": ti,
                          "tool_response": {"type": "text", "file": {"filePath": str(path), "content": content}}})

    def edit(self, path):
        self.n += 1
        return self.call({**self._base("PostToolUse"), "tool_name": "Edit", "tool_use_id": f"e{self.n}",
                          "tool_input": {"file_path": str(path)}, "tool_response": {"ok": True}})

    def compact(self):
        return self.call({**self._base("PreCompact"), "trigger": "auto"})


def denied(out):
    return bool(out) and out["hookSpecificOutput"].get("permissionDecision") == "deny"


def context(out):
    return (out or {}).get("hookSpecificOutput", {}).get("additionalContext", "")


def run_hook_process(payload, env, client="claude", event="", raw=None):
    data = raw if raw is not None else json.dumps(payload).encode()
    res = subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "hook", "--client", client, "--event", event],
                         input=data, capture_output=True, env=env, timeout=60, check=False)
    return res

"""Optional per-project settings in `.aiefficiency.toml` at the project root.

    enabled = true            # false switches AIEFFICIENCY off for this project
    [verify]
    extra = ["node test.cjs"] # substrings that also mark a verification command
    ignore = ["pytest -m slow"]  # substrings never treated as verification
    [gate]
    rerun = true              # false: only advise, never hold a repeated verification run, and `aieff run` never
                              # answers with an earlier receipt or joins a running same check
    hold = false              # true: the hook also holds (denies) a repeated shell check that has a reusable earlier
                              # run or a running same check (needs rerun = true); false (1.8.9 default): the hook
                              # gives advice only and the command runs, receipts and `aieff run` reuse are unchanged
    max_age_minutes = 360     # how old a passing result may be to be offered instead of a rerun
    min_seconds = 15          # hold only runs that took at least this long (a held call costs a model turn, ~5-8 s)
    [fingerprint]
    ignore = ["*.md", "*.markdown", "*.rst", "*.log"]  # changes here do not count as a new state ([] = count everything)
    [startup]
    state_card = true         # session-start card: project-rules gap and still-valid checks; "full" adds git and
                              # the last WORKLOG entry; false: no card
    [wait]
    extend_agent_waits = true # Codex: lengthen wait_agent only after two timed-out short waits in a row
    [watch]                   # while an `aieff run` check runs (1.8.3): poll the project snapshot, name a change early
    interval_seconds = 30     # 0: no polling (the end comparison still decides); a slow snapshot polls less often
    stop = false              # true: stop the check at the first change (receipt interrupted, never reusable)
    [results]                 # per-test results of a check (1.3.0): junit files and the project's own receipt
    junit = ["reports/*.xml"] # junit globs (from the project root) written during the run, if the log names none
    receipts = ["Artifacts/receipts/*.json"]  # project receipt globs written during the run, if the log names none
    [results.receipt]         # field paths in a project receipt (missing fields are unknown)
    tree = "tree"             # git tree hash of the checked files; also branch, clean, dirty, changed_during, junit,
                              # steps, packages, workers (see results.RECEIPT_FIELDS)
    [signals]
    long_check_minutes = 10   # advice before a check that usually runs at least this long
    common_window_hours = 48  # look this far back for the same failures on other branches
    review_dirs = ["Artifacts/reviews/*"]  # folders of running reviews, from the repository's main folder
    review_active_minutes = 15
    durations_notice = true   # a finished check of at least long_check_minutes: one line on where its time went, once a
                              # day per repository (all worktrees) and session (signals.durations_note), and the cost
                              # of a red one an unstable test caused (signals.repeat_note); false: neither line
    [speed]                   # speed report of a lead's long checks (speed.py, speed_agent.py, 1.7.6)
    report = true             # after a check of at least `minutes` (or the full check, from 7 min): refresh the report
    agent = true              # and, on a problem (an unseen red check or slowdown), ask for the read-only advisor
    advisor = "lead"          # who starts it (1.8.4): "lead" — the session's own agent gets a notice, starts a read-only
                              # subagent of its client with a model and effort it chooses and records the answer
                              # (`aieff advisor-record`); "background" — AIEFFICIENCY runs Claude Code itself with
                              # `model` and `effort` below (those keys apply to "background" only)
    slowdown_factor = 1.3     # a full check this many times the median of its last green comparable checks is a slowdown
    minutes = 7
    daily_agent_runs = 2      # advisor runs per repository in 24 h
    min_gap_minutes = 60      # and at least this long after the repository's previous advisor run (0: no gap)
    report_dir = "Artifacts/AIEFFICIENCY"  # in the repository's main folder when Git ignores it, else the state folder
    model = "sonnet"
    effort = "medium"
    timeout_minutes = 20
    [slot]                    # the machine slot's queue (machine_slot.py); medians are of the last
                              # green runs of the same command in this project, counted only from min_runs of them
    light_full_s = 60         # the declared full check with a median under this and no xdist workers skips the slot
    max_wait_min = 20         # a ticket waiting longer is served before later tickets of any mode (0: never)
    side_max_s = 120          # side lane: one check expected up to this (median, else `aieff run --expect`) may start
    side_holder_min = 30      # beside a holder expected to run at least this long (0 in either: no side lane)
    min_runs = 3
    [checks]                  # project policy for `aieff plan` (see plan.py) and the built-in inputs; its own keys go
                              # before its [[checks.rule]] and [[checks.inputs]] tables, or TOML gives them to the rule
    full = "uv run pytest -q"
    full_when = ["pyproject.toml"]
    targeted_first = true     # with a [[checks.rule]]: before the full check, advise its targeted checks first when
                              # none ran on these files (signals.targeted_first); false: no such advice
    default_inputs = true     # a direct call of a known runner (python -m pytest|unittest, pytest, uv run pytest,
                              # cargo test, npm test, node --test) without a declaration below counts as declared with
                              # the project files, its environment signature and the runner's variables;
                              # false: only declared commands are held. Any [[checks.inputs]] entry also turns it off.
    [[checks.rule]]
    paths = ["src/api/**"]
    run = "uv run pytest -q tests/api"
    [[checks.inputs]]          # complete input declaration for one direct command
    argv = ["python", "-m", "pytest", "tests/api"]
    cwd = "."                 # optional, relative to the project root
    files = ["local-settings.txt"]  # extra regular files outside the project snapshot
    env = ["FIXTURE_MODE"]     # non-secret environment variables
"""

from __future__ import annotations

import os
import re

from ._lazy import lazy_pattern
from ._record import frozen_record

PROJECT_CONFIG = ".aiefficiency.toml"

_ENV_NAME = lazy_pattern(r"[A-Za-z_][A-Za-z0-9_]*")
_SENSITIVE_NAME = lazy_pattern(
    r"(?:password|passwd|secret|token|credential|(?:api|private|access)[_-]?key|(?:^|[_-])(?:key|auth)(?:$|[_-]))",
    re.IGNORECASE,
)


@frozen_record
class CheckInputs:
    argv: tuple[str, ...]
    cwd: str
    files: tuple[str, ...]
    env: tuple[str, ...]
    optional_env: tuple[str, ...] = ()  # hashed with their value or as absent
    runner: str = ""  # the known runner of a built-in declaration (route a); "" for a declared one


def _relative(value) -> str:
    if not isinstance(value, str):
        raise TypeError("checks.inputs paths must be project-relative")
    path = value.replace("\\", "/")
    if any(part in ("", ".", "..") or part.rstrip(" .") != part for part in path.split("/")) or any(
            c in path for c in "\0:*?[]<>|\""):
        raise ValueError("checks.inputs paths must name exact project-relative entries")
    return path


def _strings(value) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 64 or not all(isinstance(s, str) and s and "\0" not in s for s in value):
        raise ValueError("checks.inputs requires arrays of up to 64 nonempty strings")
    return tuple(value)


def _check_inputs(entries) -> tuple[CheckInputs, ...]:
    if not isinstance(entries, list) or len(entries) > 64:
        raise ValueError("checks.inputs requires up to 64 declarations")
    declared = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"argv", "cwd", "files", "env"}:
            raise ValueError("checks.inputs accepts only argv, cwd, files and env")
        argv = _strings(entry.get("argv"))
        cwd = entry.get("cwd", ".")
        files = tuple(sorted({_relative(p) for p in _strings(entry.get("files"))}))
        env = _strings(entry.get("env"))
        if not argv or not all(_ENV_NAME.fullmatch(name) and not _SENSITIVE_NAME.search(name) for name in env):
            raise ValueError("checks.inputs requires an argv and non-secret environment variable names")
        declared.append(CheckInputs(argv, "." if cwd == "." else _relative(cwd), files,
                                    tuple(sorted({name.upper() if os.name == "nt" else name for name in env}))))
    return tuple(declared)


class ProjectConfig:
    def __init__(self):
        self.enabled = True
        self.extra: list[str] = []
        self.ignore: list[str] = []
        self.gate_rerun = True
        self.gate_hold = False
        self.max_age_minutes = 360
        self.min_seconds = 15.0
        self.fp_ignore: tuple[str, ...] = ("*.md", "*.markdown", "*.rst", "*.log")
        self.state_card = True
        self.checks: dict = {}
        self.check_inputs: tuple[CheckInputs, ...] = ()
        self.default_inputs = True
        self.targeted_first = True
        self.wait_extend = True
        self.watch_interval_s = 30.0
        self.watch_stop = False
        self.junit_globs: list[str] = []
        self.receipt_globs: list[str] = []
        self.receipt_fields: dict[str, str] = {}
        self.long_check_minutes = 10.0
        self.common_window_hours = 48.0
        self.review_dirs: list[str] = []
        self.review_active_minutes = 15.0
        self.durations_notice = True
        self.speed_report = True
        self.speed_agent = True  # 1.8.5: on by default, as in the lead mode no model starts without the lead
        self.speed_advisor = "lead"  # 1.8.4: the session's own agent starts the advisor in its own client
        self.speed_minutes = 7.0
        self.speed_daily = 2
        self.speed_min_gap_minutes = 60.0
        self.speed_slowdown_factor = 1.3
        self.speed_busy_load_pct = 50.0  # a check that started with this share of the logical CPUs busy ran under load
        self.speed_report_dir = "Artifacts/AIEFFICIENCY"
        self.speed_model = "sonnet"
        self.speed_effort = "medium"
        self.speed_timeout_minutes = 20.0
        self.speed_error = ""  # a wrong [speed] value: the speed report and its advisor are off, nothing else
        # [slot]: a wrong value keeps all the defaults
        self.slot_light_full_s = 60.0
        self.slot_max_wait_min = 20.0
        self.slot_side_max_s = 120.0
        self.slot_side_holder_min = 30.0
        self.slot_min_runs = 3
        self.slot_error = ""
        self.error = ""


def _slot(cfg: ProjectConfig, sl) -> None:
    """[slot]. A wrong value keeps the defaults and is named in cfg.slot_error; the project's other features stay on."""
    defaults = ProjectConfig()
    try:
        if not isinstance(sl, dict):
            raise TypeError("must be a table")
        values = {}
        for key, attr, top in (("light_full_s", "slot_light_full_s", 3600), ("max_wait_min", "slot_max_wait_min", 1440),
                               ("side_max_s", "slot_side_max_s", 3600),
                               ("side_holder_min", "slot_side_holder_min", 1440), ("min_runs", "slot_min_runs", 50)):
            value = sl.get(key, getattr(defaults, attr))
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= top:
                raise ValueError(f"{key} must be a number from 0 to {top}")
            values[attr] = value
        if values["slot_min_runs"] < 1 or values["slot_min_runs"] != int(values["slot_min_runs"]):
            raise ValueError("min_runs must be a whole number from 1 to 50")
        for attr, value in values.items():
            setattr(cfg, attr, int(value) if attr == "slot_min_runs" else float(value))
    except (TypeError, ValueError) as exc:
        cfg.slot_error = f"{PROJECT_CONFIG}: [slot] {str(exc)[:200]}"


def _speed(cfg: ProjectConfig, sp) -> None:
    """[speed] (1.7.6). A wrong value turns off only the speed report and its advisor (cfg.speed_error), not the
    project's other features as cfg.error would."""
    defaults = ProjectConfig()
    try:
        if not isinstance(sp, dict):
            raise TypeError("must be a table")
        for key, attr in (("report", "speed_report"), ("agent", "speed_agent")):
            value = sp.get(key, getattr(defaults, attr))
            if not isinstance(value, bool):
                raise TypeError(f"{key} must be true or false")
            setattr(cfg, attr, value)
        cfg.speed_minutes = float(sp.get("minutes", defaults.speed_minutes))
        cfg.speed_daily = int(sp.get("daily_agent_runs", defaults.speed_daily))
        cfg.speed_min_gap_minutes = float(sp.get("min_gap_minutes", defaults.speed_min_gap_minutes))
        cfg.speed_slowdown_factor = float(sp.get("slowdown_factor", defaults.speed_slowdown_factor))
        cfg.speed_timeout_minutes = float(sp.get("timeout_minutes", defaults.speed_timeout_minutes))
        cfg.speed_busy_load_pct = float(sp.get("busy_load_pct", defaults.speed_busy_load_pct))
        for key, attr in (("report_dir", "speed_report_dir"), ("model", "speed_model"), ("effort", "speed_effort")):
            value = sp.get(key, getattr(defaults, attr))
            if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./ -]{1,120}", value) or ".." in value
                    or value.startswith("/")):
                raise ValueError(f"{key} must be a short plain string")
            setattr(cfg, attr, value)
        if not (0 < cfg.speed_minutes < 1e6 and 0 <= cfg.speed_daily <= 50 and 0 < cfg.speed_timeout_minutes <= 240
                and 0 <= cfg.speed_min_gap_minutes <= 1440 and 1.05 <= cfg.speed_slowdown_factor <= 10
                and 1 <= cfg.speed_busy_load_pct <= 100):
            raise ValueError("minutes, daily_agent_runs (0-50), timeout_minutes (up to 240), min_gap_minutes (0-1440), "
                             "slowdown_factor (1.05-10) or busy_load_pct (1-100) out of range")
        cfg.speed_advisor = sp.get("advisor", defaults.speed_advisor)
        if cfg.speed_advisor not in ("lead", "background"):
            raise ValueError('advisor must be "lead" or "background"')
        # An agent AIEFFICIENCY starts by itself: the owner's cost limits (Haiku, Sonnet or Opus, effort up to xhigh;
        # never max, Fable or an unlisted family) hold whatever a project file says. They are checked in either mode,
        # so a project switching to "background" never meets a model it may not run.
        if not re.fullmatch(r"(?:haiku|sonnet|opus|claude-(?:haiku|sonnet|opus)-[a-z0-9.-]+)", cfg.speed_model):
            raise ValueError("model must be haiku, sonnet, opus or a claude-haiku/sonnet/opus id")
        if cfg.speed_effort not in ("low", "medium", "high", "xhigh"):
            raise ValueError("effort must be low, medium, high or xhigh")
    except (TypeError, ValueError, OverflowError) as exc:
        cfg.speed_report = cfg.speed_agent = False
        cfg.speed_error = f"{PROJECT_CONFIG}: [speed] {str(exc)[:200]}"


def load(root: str) -> ProjectConfig:
    cfg = ProjectConfig()
    env_mode = os.environ.get("AIEFF_MODE", "").lower()
    path = os.path.join(root, PROJECT_CONFIG)
    if os.path.isfile(path):
        section = ""
        try:
            import tomllib

            with open(path, encoding="utf-8") as f:
                data = tomllib.loads(f.read())
            cfg.enabled = bool(data.get("enabled", True))
            section = "verify"
            verify = data.get("verify", {}) or {}
            cfg.extra = [str(x) for x in verify.get("extra", []) or []]
            cfg.ignore = [str(x) for x in verify.get("ignore", []) or []]
            section = "gate"
            gate = data.get("gate", {}) or {}
            cfg.gate_rerun = bool(gate.get("rerun", True))
            gate_hold = gate.get("hold", False)
            if not isinstance(gate_hold, bool):
                raise TypeError("hold must be true or false")
            cfg.gate_hold = gate_hold
            cfg.max_age_minutes = int(gate.get("max_age_minutes", 360))
            cfg.min_seconds = float(gate.get("min_seconds", 15))
            section = "fingerprint"
            fpc = data.get("fingerprint", {}) or {}
            if "ignore" in fpc:
                cfg.fp_ignore = tuple(str(x) for x in fpc.get("ignore") or [])
            section = "startup"
            card = (data.get("startup", {}) or {}).get("state_card", True)
            cfg.state_card = "full" if str(card).lower() == "full" else bool(card)
            section = "wait"
            cfg.wait_extend = bool((data.get("wait", {}) or {}).get("extend_agent_waits", True))
            section = "watch"
            watch = data.get("watch", {}) or {}
            cfg.watch_interval_s = float(watch.get("interval_seconds", 30))
            if not 0 <= cfg.watch_interval_s <= 3600:
                raise ValueError("interval_seconds must be from 0 to 3600")
            cfg.watch_stop = watch.get("stop", False)
            if not isinstance(cfg.watch_stop, bool):
                raise TypeError("stop must be true or false")
            section = "checks"
            checks = data.get("checks", {}) or {}
            cfg.checks = checks if isinstance(checks, dict) else {}
            cfg.check_inputs = _check_inputs(cfg.checks.get("inputs", []))
            default_inputs = cfg.checks.get("default_inputs", True)
            if not isinstance(default_inputs, bool):
                raise TypeError("default_inputs must be true or false")
            cfg.default_inputs = default_inputs
            targeted_first = cfg.checks.get("targeted_first", True)
            if not isinstance(targeted_first, bool):
                raise TypeError("targeted_first must be true or false")
            cfg.targeted_first = targeted_first
            section = "results"
            res = data.get("results", {}) or {}
            cfg.junit_globs = [str(x) for x in res.get("junit", []) or []]
            cfg.receipt_globs = [str(x) for x in res.get("receipts", []) or []]
            cfg.receipt_fields = {str(k): str(v) for k, v in (res.get("receipt", {}) or {}).items()}
            section = "signals"
            sig = data.get("signals", {}) or {}
            cfg.long_check_minutes = float(sig.get("long_check_minutes", 10))
            cfg.common_window_hours = float(sig.get("common_window_hours", 48))
            cfg.review_dirs = [str(x) for x in sig.get("review_dirs", []) or []]
            cfg.review_active_minutes = float(sig.get("review_active_minutes", 15))
            durations_notice = sig.get("durations_notice", True)
            if not isinstance(durations_notice, bool):
                raise TypeError("durations_notice must be true or false")
            cfg.durations_notice = durations_notice
            _speed(cfg, data.get("speed", {}))
            _slot(cfg, data.get("slot", {}))
        except Exception as exc:  # noqa: BLE001 - any malformed value is a configuration error
            # A wrong shape (`verify = "x"`, `gate = 5`) raised AttributeError, `max_age_minutes = inf` OverflowError:
            # uncaught, every hook event logged an error and the project was silently off. cfg.error turns off reuse.
            detail = "wrong value type" if isinstance(exc, AttributeError) else str(exc) or type(exc).__name__
            cfg.error = f"{PROJECT_CONFIG}: " + (f"[{section}] " if section else "") + detail[:200]
    if env_mode == "advise":
        cfg.gate_rerun = False
        cfg.gate_hold = False
    elif env_mode == "off":
        cfg.enabled = False
    return cfg

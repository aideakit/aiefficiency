"""Observe-only watchdog of AI-agent processes (F-33): Claude Code, Codex and the processes they start.

One scan reads the process list (Toolhelp), measures every process it may open twice over a short interval
(CPU time, I/O operation count, working set, private bytes), finds agent processes and their descendants
along *verified* parent edges, and compares the result with earlier scans of the same consumer and scope.
It reports facts and anomalies with their evidence; it never stops, suspends,
restarts or signals a process, makes no network or model calls and does not store command lines.

Design follows the F-33 research done during development (its data is not part of this repository):
- identity is (pid, exact creation FILETIME); a reused PID starts with an empty history;
- a parent edge counts only when the parent was born no later than the child (otherwise the PPID now names
  another process: the real parent has ended), the same check as the external `observe_direct_children`;
- CPU in cores = delta(user+kernel) / delta(wall) per observed interval; a window of "sustained" load resets on
  a gap, a different birth, a decreasing counter or a non-positive time step;
- age plus CPU alone does not mean "hung" (research: 1/4 recall, 2/3 false alarms on the labelled set), so
  sustained load is reported as a fact, and a warning on progress needs an independently expected signal;
  a child that outlives its known parent or owner process is a separate
  signal (3/4 recall, 0/3 false alarms with a verified edge and a 30 s grace);
- attribution (agent, session, project) only from evidence: verified parent chain, exact receipt, exact working
  directory with a repository marker, or for the machine observer an agent's command-line session hint;
  otherwise "unknown".

Windows only (ctypes on kernel32/psapi/ntdll, read-only handles). Other systems get status "unsupported".
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

from .paths import cwd_key, project_id

SCHEMA = "aieff.watchdog/1"
SERIES_STEP_S = 60.0   # memory and idle-descendant counts are kept one per minute ...
SERIES_KEEP = 16       # ... 16 of them: about 15 min of history at any scan period
CHILD_GROWTH_S = 300.0
CHILD_GROWTH_STEPS = 3
STATE_SCHEMA = 2
IS_WIN = sys.platform == "win32"
_EPOCH_DIFF_100NS = 116444736000000000
_TICKS = 10_000_000  # 100 ns ticks per second
ReceiptLookup = Callable[[int, int], dict]


@dataclass
class Rules:
    """Thresholds. Values marked (research) come from the F-33 protocol grid; the rest are documented
    defaults without calibration data."""

    high_cores: float = 0.90          # (research) load is "high" above 0.90 of one logical core in an interval
    min_window_s: float = 300.0       # (research) a sustained window needs at least 300 s ...
    min_intervals: int = 2            # ... made of at least two observed intervals
    max_gap_s: float = 900.0          # an interval longer than this does not continue a window
    no_progress_io_per_min: float = 1.0   # at most this many I/O operations per minute count as "no I/O"
    orphan_grace_s: float = 30.0      # (research) life after a confirmed parent exit before it is reported
    busy_cores: float = 0.5           # a process using this much of a core now is listed as busy
    contested_share: float = 0.80     # machine busy share at which several busy agents "compete"
    mem_high_bytes: int = 4 << 30     # one process using this much private memory or working set
    mem_growth_bytes: int = 1 << 30   # growth over the history window that counts as growth ...
    mem_growth_min_s: float = 600.0   # ... observed for at least this long, never decreasing, at least doubling
    children_many: int = 60           # live descendants of one agent session (real machine max 2026-11-29: see docs)
    children_growth: int = 10         # growth over >= 3 rising observations spanning >= 300 s
    cooldown_s: float = 3600.0        # the same finding (identity + rule + state) is alerted again after this
    max_state_entries: int = 3000


# --- data the analyser works on (filled by the Windows source, or by tests) --------------------------------


@dataclass
class Proc:
    pid: int
    ppid: int
    name: str
    created: int | None = None        # FILETIME ticks (exact); None: no access
    access: str = "ok"                # ok | denied | gone
    cpu0: int | None = None           # user+kernel 100 ns ticks at the first in-scan sample
    cpu1: int | None = None           # ... at the second (the current value)
    io0: int | None = None            # read+write+other I/O operation count
    io1: int | None = None
    rss: int | None = None            # working set, bytes
    private: int | None = None        # private commit (PagefileUsage), bytes
    image: str | None = None          # full image path (agent candidates only)
    cmdline: str | None = None        # filled on demand by Source.details
    cwd: str | None = None
    t0: float | None = None           # Unix time when cpu0/io0 were read (each process has its own moment:
    t1: float | None = None           # a pass over hundreds of processes takes seconds on a loaded machine)
    monotonic0: float | None = None
    monotonic1: float | None = None
    progress: Progress | None = None


@dataclass(frozen=True)
class Progress:
    """Task-specific evidence attached to this exact process by its observer."""

    source: str                   # heartbeat | test_step | worker_result
    last_at: float                # Unix time of the last independently observed event
    expected_interval_s: float


@dataclass
class Snapshot:
    wall: float                       # Unix time of the current sample
    interval_s: float                 # seconds between the in-scan samples (0: one sample)
    cpus: int
    procs: dict[int, Proc]
    busy_cores: float | None = None   # whole machine over the in-scan interval
    boot: float | None = None         # Unix time of the OS start (history is reset when it changes)
    own_pid: int = 0
    status: str = "ok"
    error: str = ""
    sys_times: tuple[int, int] | None = None  # (idle, kernel+user) system ticks at the current sample


class Source:
    """What a scan reads. The Windows implementation holds read-only handles until close()."""

    def snapshot(self, interval_s: float) -> Snapshot:  # pragma: no cover - interface
        raise NotImplementedError

    def details(self, pid: int, want_cwd: bool) -> tuple[str | None, str | None]:
        return None, None

    def close(self) -> None:
        pass


# --- agent recognition --------------------------------------------------------------------------------------

DEV_CHILD_NAMES = {"python.exe", "pythonw.exe", "node.exe", "bun.exe", "pwsh.exe", "powershell.exe", "cmd.exe",
                   "bash.exe", "sh.exe", "git.exe", "uv.exe", "pytest.exe", "ruff.exe", "npm.exe", "npx.exe",
                   "cargo.exe", "rustc.exe", "go.exe", "java.exe", "dotnet.exe", "conhost.exe"}
_CANDIDATES = {"claude.exe", "codex.exe", "node.exe", "bun.exe"}
HOST_ROLES = {"app-server", "exec-server"}
_SESSION_RE = re.compile(r"--(?:resume|session-id)[= ]\"?([0-9a-fA-F-]{36})")
_CODEX_RESUME_RE = re.compile(r"\bresume\s+([0-9a-fA-F-]{36})")
# Claude Code gives each session a scratchpad <TEMP>/claude/<hash>/<session id>/scratchpad; a command line that
# names it was written by that session (for example a watcher script it started).
_SCRATCHPAD_RE = re.compile(r"[\\/]Temp[\\/]claude[\\/][0-9a-f]{8,64}[\\/]([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                            r"[0-9a-f]{4}-[0-9a-f]{12})[\\/]scratchpad[\\/]", re.IGNORECASE)


def scratchpad_session(cmdline: str | None) -> str | None:
    m = _SCRATCHPAD_RE.search(cmdline or "")
    return m.group(1) if m else None


def classify(name: str, image: str | None, cmdline: str | None) -> tuple[str, str] | None:
    """(agent, role) when this process is an agent process, else None. Claude Desktop's own Electron
    processes (also named claude.exe) are hosts, not agent sessions; the Claude Code sessions they start are."""
    n = name.lower()
    img = (image or "").lower()
    cmd = (cmdline or "").lower()
    if n == "claude.exe":
        if "--type=" in cmd or "\\windowsapps\\claude_" in img:
            return None
        if not img and not cmd:
            return ("claude", "unverified")
        return ("claude", "session")
    if n == "codex.exe":
        if not cmd:
            return ("codex", "unverified")
        for marker, role in ((" app-server", "app-server"), (" exec-server", "exec-server"), (" exec ", "exec"),
                             (" mcp-server", "mcp-server")):
            if marker in f"{cmd} ":
                return ("codex", role)
        return ("codex", "cli")
    if n in ("node.exe", "bun.exe") and cmd:
        if "@anthropic-ai/claude-code" in cmd or "\\claude-code\\cli" in cmd:
            return ("claude", "session")
        if "@openai/codex" in cmd or "\\codex\\bin\\codex.js" in cmd:
            return ("codex", "cli")
    return None


def session_of(cmdline: str | None) -> str | None:
    if not cmdline:
        return None
    m = _SESSION_RE.search(cmdline) or _CODEX_RESUME_RE.search(cmdline)
    return m.group(1) if m else None


def project_of(cwd: str | None) -> str | None:
    """Verify the directory itself, without guessing ownership across ignored subdirectories."""
    if not cwd:
        return None
    p = Path(cwd)
    if not p.is_absolute() or p.drive.startswith(("//", "\\\\")):
        return None
    try:
        p = p.resolve(strict=True)
        return str(p) if p.is_dir() and (p / ".git").exists() else None
    except (OSError, RuntimeError, ValueError):
        return None


# --- helpers ------------------------------------------------------------------------------------------------


def key_of(pid: int, created: int | None) -> str | None:
    return f"{pid}:{created}" if created is not None else None


def iso_of_ticks(ticks: int | None) -> str | None:
    if ticks is None:
        return None
    seconds, frac = divmod(ticks - _EPOCH_DIFF_100NS, _TICKS)
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S") + f".{frac:07d}Z"


def unix_of_ticks(ticks: int) -> float:
    return (ticks - _EPOCH_DIFF_100NS) / _TICKS


def iso_now(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_TOKEN_RE = re.compile(r'(?:"[^"]*"?|[^\s"]+)+')  # --header="a b" stays one token
_DRIVE_PATH_RE = re.compile(r'^[A-Za-z]:[\\/]')
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_WIN_OPTION_RE = re.compile(r"^/[A-Za-z?][A-Za-z0-9_?-]*(?:[:=].*)?$", re.DOTALL)
_PYTEST_NODE_RE = re.compile(r"^[\w./\\-]+::[\w\[\]:.,-]+$")
_URL_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]{1,20}://)([^/?#\s]*@)?([^?#\s]*)([?#].*)?$", re.DOTALL)
_OPAQUE_RE = re.compile(r"^[A-Za-z0-9+/=_-]{20,}$")
# options whose next argument (or the rest of the line) is a whole script: cmd /c /k /r, sh -c, bash -lc, sh -ec,
# python -c, node -e/--eval, PowerShell -Command/-EncodedCommand (and their short forms)
_SCRIPT_OPTIONS = {"/c", "/k", "/r", "-c", "-e", "--eval", "-command", "-encodedcommand", "-enc", "-ec", "-cmd"}
_GLUED_SCRIPT_RE = re.compile(r"^-[a-z]{1,3}c$")  # -lc, -ec, -xc, -euc
# options whose value says what runs and cannot be a credential: python -m <module>, pytest -n <workers>,
# PowerShell -File <script>
_SAFE_VALUE_OPTIONS = {"-m", "-n", "--dist", "-file", "--type"}
_HIDDEN = "<value>"
_SCRIPT = "<script>"


def _positional(tok: str) -> str:
    """One argument that is not an option: shown unless it may carry a credential."""
    bare = tok.strip('"')
    url = _URL_RE.match(bare)
    if url:  # user info and query parameters may hold tokens: scheme://<value>@host/path?<value>
        return (url.group(1) + (_HIDDEN + "@" if url.group(2) else "") + url.group(3)
                + (url.group(4)[0] + _HIDDEN if url.group(4) else ""))
    if "=" in bare:
        left = bare.split("=", 1)[0]
        return left + "=" + _HIDDEN if _NAME_RE.match(left) else _HIDDEN
    if ":" in bare and not _DRIVE_PATH_RE.match(bare) and not _PYTEST_NODE_RE.match(bare):
        return _HIDDEN  # user:pass, "Cookie: ...", "X-Api-Key: ..."
    if _OPAQUE_RE.match(bare) and "." not in bare and re.search(r"[\d+=]", bare) and \
            ("/" not in bare or re.search(r"[A-Z]", bare)):
        return _HIDDEN  # a long token (key, base64), not a file path
    if re.search(r"[!@#$%^&*]", bare) and not re.search(r"[\\/.]", bare) and re.search(r"\d", bare):
        return _HIDDEN  # a short password-like word (Pw0rd!x): no path or file name looks like this
    return tok


def safe_command(cmdline: str | None, limit: int = 300, max_args: int = 16) -> str | None:
    """The command line of another process for a report: the program and its arguments with option values
    replaced by <value> (`--pass X`, `--key=X`, `-pX`, `-u user:pass`, `/password X`, `/p:Password=X`), whole
    scripts after cmd /c, sh -c, bash -lc, python -c, node -e, PowerShell -Command replaced by <script>, URL user
    info and query hidden, assignments shown as NAME=<value>, and arguments that look like credentials (user:pass,
    long opaque tokens, password-like words) hidden; then the common secret patterns are masked as well. Only
    option names, paths and plain words stay readable."""
    if not cmdline:
        return None
    from .redact import redact

    tokens = _TOKEN_RE.findall(cmdline[:4000])
    if not tokens:
        return None
    program = tokens[0] if "=" not in tokens[0] else _positional(tokens[0])
    out: list[str] = []
    after_option: str | None = None
    for i, tok in enumerate(tokens[1:], start=1):
        if len(out) >= max_args:
            out.append("...")
            break
        bare = tok.strip('"')
        low = bare.lower()
        is_option = (bare.startswith("-") and len(bare) > 1) or bool(_WIN_OPTION_RE.match(bare) and "/" not in bare[1:])
        if after_option is not None and not is_option:
            out.append(tok if after_option.lower() in _SAFE_VALUE_OPTIONS else _HIDDEN)
            after_option = None
            continue
        after_option = None
        if not is_option:
            out.append(_positional(tok))
            continue
        if low in _SCRIPT_OPTIONS or _GLUED_SCRIPT_RE.match(bare):
            out.append(bare)
            if i + 1 < len(tokens):
                out.append(_SCRIPT)  # the rest of the line is the script: nothing of it is shown
            break
        sep = next((c for c in bare[1:] if c in "=:"), None)
        if sep is not None:
            out.append(bare.split(sep, 1)[0] + sep + _HIDDEN)  # --key=X, -password:X, /p:Password=X, /e:ON
        elif bare.startswith(("--", "/")) or len(bare) == 2 or (bare[1].isupper() and bare[1:].isalpha()):
            out.append(bare)  # --name, -x, /name, PowerShell -NoProfile
            after_option = bare
        else:
            out.append(bare[:2] + _HIDDEN)  # -pSECRET, -uadmin: a value glued to a short option
    text = redact(" ".join([program, *out]))
    return text if len(text) <= limit else text[:limit] + "..."


def _known(value) -> str | None:
    return value if isinstance(value, str) and value and value != "unknown" else None


# --- the analyser (pure: snapshot + previous state -> report + new state) -----------------------------------


@dataclass
class _Member:
    key: str | None
    root: int                 # pid of the agent process that owns it (itself for an agent process)
    owner: str | None         # state key of the nearest *ancestor* agent process (None for a top agent)
    basis: str                # parent_chain | history | self | command_line | receipt
    agent: str = "unknown"
    role: str = "unknown"
    session: str | None = None
    project: str | None = None
    project_key: str | None = None
    receipt: int | None = None
    receipt_details: dict = field(default_factory=dict)
    attribution: list[str] = field(default_factory=list)

    def in_scope(self, project: str | None) -> bool:
        if project is None:
            return True
        return self.project_key == project_id(project) and (
            self.project is None or cwd_key(self.project) == cwd_key(project))


def _matched_receipts(procs: dict[int, Proc], lookup: ReceiptLookup | None) -> dict[int, dict]:
    if lookup is None:
        return {}
    matches = {}
    for p in procs.values():
        if p.access != "ok" or p.created is None:
            continue
        receipt = lookup(p.pid, p.created)
        if receipt.get("status") == "matched" and type(receipt.get("receipt_id")) is int:
            matches[p.pid] = receipt
    return matches


def _attribute_receipt(member: _Member, receipt: dict) -> None:
    # Project and worktree are verified independently of the command's CWD (e.g. aieff run --cwd).
    member.project = _known(receipt.get("worktree")) or _known(receipt.get("root"))
    member.project_key = _known(receipt.get("project"))
    member.receipt = receipt["receipt_id"]
    member.role = _known(receipt.get("process_role")) or "unknown"
    member.agent = _known(receipt.get("client")) or "unknown"
    member.session = _known(receipt.get("session"))
    member.receipt_details = {key: receipt[key] for key in (
        "receipt_id", "process_role", "agent", "agent_role", "surface", "runtime", "session", "client",
    ) if _known(receipt.get(key)) or key == "receipt_id"}
    if type(receipt.get("detached")) is bool:
        member.receipt_details["detached"] = receipt["detached"]
    member.attribution = ["exact PID and creation FILETIME match to aieff receipt"]


def _progress_evidence(p: Proc, now: float) -> dict | None:
    progress = p.progress
    if progress is None or p.created is None or p.access != "ok":
        return None
    if (progress.source not in ("heartbeat", "test_step", "worker_result")
            or not math.isfinite(progress.expected_interval_s) or progress.expected_interval_s <= 0
            or not unix_of_ticks(p.created) <= progress.last_at <= now):
        return None
    return {"source": progress.source, "last_observed_at": iso_now(progress.last_at),
            "expected_interval_s": progress.expected_interval_s,
            "late_s": max(0.0, now - progress.last_at - progress.expected_interval_s)}


def analyze(snap: Snapshot, state: dict | None, rules: Rules | None = None, project: str | None = None,
            source: Source | None = None, receipt_lookup: ReceiptLookup | None = None) -> tuple[dict, dict]:
    """Return (report, new_state). `state` is the previous state dict (or None); it is not modified."""
    rules = rules or Rules()
    now = snap.wall
    procs = snap.procs
    reset = None
    prev = state if isinstance(state, dict) else None
    if prev is not None and prev.get("schema") != STATE_SCHEMA:
        prev, reset = None, "state schema changed"
    problem = state_problem(prev) if prev is not None else None
    if problem:
        prev, reset = None, f"state file had unexpected values ({problem}); history starts again"
    if prev is not None and snap.boot and prev.get("boot") and abs(float(prev["boot"]) - snap.boot) > 120:
        prev, reset = None, "the computer restarted since the last scan"
    hist: dict = dict((prev or {}).get("procs") or {})
    alerts: dict = dict((prev or {}).get("alerts") or {})

    report: dict = {
        "schema": SCHEMA, "status": snap.status, "observe_only": True, "scanned_at": iso_now(now),
        "interval_s": round(snap.interval_s, 3),
        "history": {"previous_scan_at": iso_now(prev["last_scan"]) if prev and prev.get("last_scan") else None,
                    "scans": int((prev or {}).get("scans") or 0) + 1, "reset": reset},
        "machine": {}, "coverage": {}, "agents": [], "busy": [], "findings": [],
    }
    if snap.error:
        report["error"] = snap.error
    if snap.status in ("unsupported", "error"):
        report["coverage"] = {"note": snap.error or "process observation is implemented for Windows only"}
        return report, dict(prev or {})
    receipts = _matched_receipts(procs, receipt_lookup)

    # machine load since the previous scan when this scan took one sample only
    if snap.busy_cores is None and snap.sys_times and prev and isinstance(prev.get("sys"), list)             and 0 < now - float(prev.get("last_scan") or 0) <= rules.max_gap_s:
        d_idle, d_total = snap.sys_times[0] - prev["sys"][0], snap.sys_times[1] - prev["sys"][1]
        if d_total > 0 and d_idle >= 0:
            snap.busy_cores = max(0.0, snap.cpus * (1 - d_idle / d_total))

    enriched: set[int] = set()

    def enrich(p: Proc) -> None:
        """Read the command line and working folder once, through the scan's held handle."""
        if source is None or p.pid in enriched or p.access != "ok":
            return
        enriched.add(p.pid)
        cmd, cwd = source.details(p.pid, want_cwd=True)
        p.cmdline = p.cmdline if p.cmdline is not None else cmd
        p.cwd = p.cwd or cwd

    # 1. which processes are agent processes (command line read only for candidates)
    agents: dict[int, tuple[str, str]] = {}
    for p in procs.values():
        if p.access != "ok" and p.access != "denied":
            continue
        if p.name.lower() in _CANDIDATES:
            if source is not None and p.cmdline is None and p.access == "ok":
                p.cmdline, _ = source.details(p.pid, want_cwd=False)
            kind = classify(p.name, p.image, p.cmdline)
            if kind:
                agents[p.pid] = kind

    def valid_parent(p: Proc) -> tuple[Proc | None, bool]:
        """(parent, verified). verified=False: the edge could not be checked (a birth time is unknown)."""
        parent = procs.get(p.ppid)
        if parent is None or parent.pid == p.pid or parent.access == "gone":
            return None, True
        if parent.access != "ok" or parent.created is None or p.created is None:
            return parent, False
        return (parent, True) if parent.created <= p.created else (None, True)

    # 2. Membership and attribution share one result for every report section.
    order = sorted((p for p in procs.values() if p.access != "gone"),
                   key=lambda p: (p.created if p.created is not None else 1 << 62, p.pid))
    members: dict[int, _Member] = {}
    for p in order:
        k = key_of(p.pid, p.created)
        h = hist.get(k or "", {})
        parent, verified = valid_parent(p)
        pm = members.get(parent.pid) if parent is not None and verified else None
        owner = (pm.key if pm.basis == "self" else pm.owner) if pm is not None else None
        if p.pid in agents:
            agent, role = agents[p.pid]
            m = _Member(k, p.pid, owner, "self", agent, role, session_of(p.cmdline))
        elif p.pid in receipts:
            m = _Member(k, pm.root if pm is not None else -1, owner or h.get("owner"), "receipt")
        elif pm is not None:
            m = _Member(k, pm.root, owner, "parent_chain", pm.agent, "child")
            m.attribution = ["parent chain"]
        elif k and h.get("member"):
            m = _Member(k, -1, h.get("owner"), "history", h.get("agent") or "unknown", "child")
            m.attribution = ["earlier verified process identity"]
        elif k and parent is None and p.ppid not in (0, 4) and p.name.lower() in DEV_CHILD_NAMES - {"conhost.exe"}:
            enrich(p)
            sess = scratchpad_session(p.cmdline)
            if not sess:
                continue
            m = _Member(k, -1, None, "command_line", "claude", "child", sess,
                        attribution=["command line names a Claude Code session scratchpad"])
        else:
            continue
        members[p.pid] = m
        if p.pid in receipts:
            _attribute_receipt(m, receipts[p.pid])
        elif m.role not in HOST_ROLES and p.access == "ok":
            enrich(p)
            own = project_of(p.cwd)
            if own:
                m.project, m.project_key = own, project_id(own)
                m.attribution.append("own working folder at a repository root")
            if project is not None:  # a command-line session hint does not authorize disclosing its ID
                m.session = None
            if m.session:
                m.attribution.append("command line")
            if pm is not None and m.basis == "parent_chain":
                if m.project_key == pm.project_key and (m.project_key or project is None):
                    m.session = pm.session
                    if pm.receipt is not None:
                        m.receipt = pm.receipt
                        m.attribution.append("verified descendant of a receipt process in the same project")
                elif m.project_key and pm.project_key:
                    # The child can be useful to both trees; only its own project receives its details.
                    m.root, m.owner = -1, None
            if m.basis == "history" and (m.project_key is None or m.project_key == h.get("project_key")):
                if project is None:
                    m.session = h.get("session")
                if h.get("via") == "command_line":
                    m.attribution = ["command line names a Claude Code session scratchpad"]
        if pm is not None and m.project_key != pm.project_key:
            m.owner = None
            if m.root != p.pid:
                m.root = -1

    # 4. per-process measurements, windows and history
    new_hist: dict = {}
    findings: list[dict] = []
    alive_keys = {key_of(p.pid, p.created) for p in procs.values() if p.access != "gone" and p.created is not None}
    uncertain_pids = {p.pid for p in procs.values() if p.access == "denied"}

    def identity_gone(key: str | None) -> bool:
        return bool(key and key not in alive_keys and int(key.split(":", 1)[0]) not in uncertain_pids)
    visible_pids = {pid for pid, m in members.items() if m.in_scope(project)}
    children: dict[int, list[str]] = {}
    kids_of: dict[int, list[int]] = {}
    for p in procs.values():
        parent, verified = valid_parent(p)
        k = key_of(p.pid, p.created)
        if (parent is not None and verified and k
                and (project is None or p.pid in visible_pids and parent.pid in visible_pids)):
            children.setdefault(parent.pid, []).append(k)
            kids_of.setdefault(parent.pid, []).append(p.pid)
    cur_of: dict[int, float | None] = {}

    def cores_of(p: Proc, h: dict | None) -> tuple[float | None, list[tuple[str, float, float, int | None]]]:
        """(current cores, intervals as (kind, start_t, cores, io_at_start)). kind 'between' runs from the
        previous scan to this one, 'in_scan' between the two samples of this scan. cores=-1: the interval
        breaks continuity (gap too long, counter went back, no time passed, no earlier value)."""
        ivals: list[tuple[str, float, float, int | None]] = []
        if p.cpu1 is None or p.access != "ok":
            return None, ivals
        in_scan = snap.interval_s > 0 and p.cpu0 is not None
        t_last = p.t1 if p.t1 is not None else now
        if in_scan and p.t0 is not None and p.t1 is not None and p.t1 > p.t0:
            t_first, dt_in = p.t0, p.t1 - p.t0  # this process's own read moments
        else:
            t_first, dt_in = (t_last - snap.interval_s, snap.interval_s) if in_scan else (t_last, 0.0)
        if in_scan and p.monotonic0 is not None and p.monotonic1 is not None:
            dt_in = p.monotonic1 - p.monotonic0
        cpu_first = p.cpu0 if in_scan else p.cpu1
        cap = float(max(1, snap.cpus))  # one process cannot use more than every logical CPU
        if h is not None:
            last, hcpu = float(h.get("last") or 0), h.get("cpu")
            dt = t_first - last
            mono_first = p.monotonic0 if in_scan else p.monotonic1
            if mono_first is not None and h.get("monotonic") is not None:
                dt = mono_first - h["monotonic"]
            ok = isinstance(hcpu, int) and 0 < dt <= rules.max_gap_s and cpu_first >= hcpu
            ivals.append(("between", last, min((cpu_first - hcpu) / _TICKS / dt, cap) if ok else -1.0, h.get("io")))
        if in_scan:
            dcpu = p.cpu1 - p.cpu0
            ivals.append(("in_scan", t_first, min(dcpu / _TICKS / dt_in, cap) if dcpu >= 0 and dt_in > 0
                          else -1.0, p.io0))
        current = ivals[-1][2] if ivals and ivals[-1][2] >= 0 else None
        return current, ivals

    busy: list[dict] = []
    visible_cores: dict[int, float] = {}
    tree_size: dict[int, int] = {}
    no_access: list[dict] = []
    historical_pids = {h.get("pid") for h in hist.values()}
    for p in procs.values():
        if p.access == "gone":
            continue
        k = key_of(p.pid, p.created)
        m = members.get(p.pid)
        h = hist.get(k) if k else None
        cur, ivals = cores_of(p, h)
        cur_of[p.pid] = cur
        if p.access == "denied" and (m is not None or p.ppid in members or p.pid in historical_pids):
            no_access.append({"pid": p.pid, "image": p.name})
        visible = project is None or p.pid in visible_pids
        if cur is not None and cur >= rules.busy_cores and p.pid != snap.own_pid and visible:
            busy.append({"pid": p.pid, "image": p.name, "cores": round(cur, 2),
                         "agent": m.agent if m else "none", "project": (m.project if m else None) or
                         (project if m and visible else None) or "unknown",
                         "age_s": round(now - unix_of_ticks(p.created)) if p.created else None})
        if m is None:
            continue
        root = m.root if m.root in members else None
        if root is not None and root != p.pid and visible:
            tree_size[root] = tree_size.get(root, 0) + 1
        if root is not None and cur is not None and visible:
            visible_cores[root] = visible_cores.get(root, 0.0) + cur
        if not k:
            continue
        if not visible:
            continue
        e = {"member": True, "pid": p.pid, "name": p.name, "owner": m.owner,
             "root": members[m.root].key if m.root in members else (h or {}).get("root"),
             "agent": m.agent, "session": m.session, "project_key": m.project_key,
             "first": (h or {}).get("first", now), "last": p.t1 if p.t1 is not None else now, "cpu": p.cpu1,
             "io": p.io1, "monotonic": p.monotonic1}
        # sustained-load window
        hi_since, hi_n, hi_io, hi_churn = ((h or {}).get("hi_since"), int((h or {}).get("hi_n") or 0),
                                           (h or {}).get("hi_io"), (h or {}).get("hi_churn"))
        kids = sorted(children.get(p.pid, []))[:64]
        prev_churn = int((h or {}).get("churn") or 0)
        churn = prev_churn + (1 if h is not None and kids != (h.get("kids") or []) else 0)
        for kind, start, cores, io_start in ivals:
            if cores > rules.high_cores:
                if hi_since is None:  # a child change seen now happened during the 'between' interval
                    hi_since, hi_n, hi_io, hi_churn = start, 0, io_start, prev_churn if kind == "between" else churn
                hi_n += 1
            else:
                hi_since, hi_n, hi_io, hi_churn = None, 0, None, None
        e.update(hi_since=hi_since, hi_n=hi_n, hi_io=hi_io, hi_churn=hi_churn, kids=kids, churn=churn)
        kept = [x for x in ((h or {}).get("mem") or []) if isinstance(x, list) and len(x) == 2][-SERIES_KEEP:]
        mem = kept + ([[now, p.private]] if p.private is not None else [])
        if p.private is not None and (not kept or now - kept[-1][0] >= SERIES_STEP_S):
            kept = kept + [[now, p.private]]
        e["mem"] = kept[-SERIES_KEEP:]
        if m.root == p.pid:
            desc = [x for x in ((h or {}).get("desc") or []) if isinstance(x, list) and len(x) == 2][-SERIES_KEEP:]
            e["desc"] = desc  # completed below when tree sizes are known
        # parent and owner gone (orphans): only provable with an earlier verified edge
        parent, verified = valid_parent(p)
        parent_key = key_of(parent.pid, parent.created) if parent is not None else None
        parent_visible = parent is not None and parent.pid in visible_pids
        e["parent"] = (parent_key if parent is not None and verified and (project is None or parent_visible)
                       else (h or {}).get("parent") if parent is None or not verified else None)
        # once a parent has ended it stays ended; a process attributed by its command line had no parent already
        parent_gone = m.basis == "command_line" or (h is not None and (
            bool(h.get("pgone")) or identity_gone(h.get("parent"))))
        e["via"] = "command_line" if m.basis == "command_line" else (h or {}).get("via")
        owner_gone = identity_gone(m.owner)
        e["pgone"] = ((h or {}).get("pgone") or now) if parent_gone else None
        e["ogone"] = ((h or {}).get("ogone") or now) if owner_gone else None
        new_hist[k] = e
        ctx = {"p": p, "m": m, "e": e, "cur": cur, "enrich": enrich}
        if p.access != "ok":
            continue

        progress = _progress_evidence(p, now)
        late = progress is not None and progress["late_s"] > 0
        if late:
            findings.append(_finding(ctx, now, "no_observable_progress", "warn", "medium", progress["late_s"],
                                     "the independently observed task progress signal is overdue", progress,
                                     "Check the source of the task progress signal."))

        # rule: sustained high CPU, with or without observable progress
        if hi_since is not None and hi_n >= rules.min_intervals and now - hi_since >= rules.min_window_s:
            window = now - hi_since
            io_delta = (p.io1 - hi_io) if p.io1 is not None and hi_io is not None else None
            if io_delta is not None and io_delta < 0:
                io_delta = None
            kid_changes = churn - int(hi_churn or 0) if hi_churn is not None else None
            evidence = {"window_s": round(window), "intervals": hi_n, "threshold_cores": rules.high_cores,
                        "io_ops_in_window": io_delta, "child_changes_in_window": kid_changes}
            quiet = (io_delta is not None and io_delta <= rules.no_progress_io_per_min * window / 60
                     and kid_changes == 0)
            if quiet and progress is None:
                findings.append(_finding(ctx, now, "no_observable_progress", "info", "low", window,
                                         f"above {rules.high_cores:g} core in every observed interval for "
                                         f"{_dur(window)} with no I/O operations and no child process changes",
                                         evidence, "Look at what it is doing (its log, test output, a stack dump) "
                                         "before deciding: CPU without I/O also fits pure computation. "
                                         "The watchdog never stops processes."))
            elif not quiet or not late:
                observed = (io_delta is not None and io_delta > rules.no_progress_io_per_min * window / 60
                            or kid_changes is not None and kid_changes > 0)
                if progress is not None and not late:
                    evidence["progress"] = progress
                    progress_note = "task progress signal is current"
                else:
                    progress_note = ("I/O or child changes observed" if observed else "progress counters unavailable")
                findings.append(_finding(ctx, now, "sustained_high_cpu", "info", "high", window,
                                         f"above {rules.high_cores:g} core in every observed interval for "
                                         f"{_dur(window)}; {progress_note}",
                                         evidence, "Expected for long builds and tests. Before starting another "
                                         "heavy run, wait for it or use fewer workers."))
        # rule: memory
        big = max(p.private or 0, p.rss or 0)
        if big >= rules.mem_high_bytes:
            findings.append(_finding(ctx, now, "memory_high", "warn", "medium", None,
                                     f"uses {big / (1 << 30):.1f} GiB (threshold {rules.mem_high_bytes / (1 << 30):g} GiB)",
                                     {"rss_bytes": p.rss, "private_bytes": p.private},
                                     "Check whether this size fits the job; end it manually only if it does not."))
        if len(mem) >= 3:
            span = mem[-1][0] - mem[0][0]
            rising = all(b[1] >= a[1] for a, b in pairwise(mem))
            grown = mem[-1][1] - mem[0][1]
            if (span >= rules.mem_growth_min_s and rising and grown >= rules.mem_growth_bytes
                    and mem[-1][1] >= 2 * max(mem[0][1], 1)):
                findings.append(_finding(ctx, now, "memory_growth", "warn", "low", span,
                                         f"private memory grew by {grown / (1 << 30):.1f} GiB over {_dur(span)} "
                                         "without ever decreasing", {"samples": len(mem), "first_bytes": mem[0][1],
                                                                     "last_bytes": mem[-1][1]},
                                         "Growth alone does not prove a leak: compare with what the job loads."))

    # A session can have multiple process lifetimes (Claude Code --resume between turns).
    live_sessions = {(m.session, m.project_key) for pid in agents
                     if (m := members[pid]).session and m.key and procs[pid].access == "ok"}
    # Retain previously confirmed ownership while visibility is lost, without reusing a measurement interval.
    for key, h in hist.items():
        if h.get("pid") in uncertain_pids and key not in new_hist:
            new_hist[key] = {**h, "cpu": None, "io": None, "hi_since": None, "hi_n": 0,
                             "hi_io": None, "hi_churn": None, "mem": [], "desc": []}

    # rule: orphans, reported once per orphaned subtree (its topmost process)
    orphaned = {pid for pid, m in members.items()
                if (new_hist.get(m.key or "") or {}).get("ogone") or (new_hist.get(m.key or "") or {}).get("pgone")}
    for pid in orphaned:
        p, m = procs[pid], members[pid]
        e = new_hist[m.key]
        parent, _ = valid_parent(p)
        if parent is not None and parent.pid in orphaned:
            continue  # inside an orphaned subtree already reported by its top
        since = e.get("ogone") or e.get("pgone")
        if now - since < rules.orphan_grace_s:
            continue
        if p.access != "ok":
            continue
        sub = _subtree(pid, kids_of)
        planned = m.receipt_details.get("detached", False)
        ctx = {"p": p, "m": m, "e": e, "cur": None, "enrich": enrich}
        evidence = {"noticed_parent_gone_at": iso_now(e["pgone"]) if e.get("pgone") else None,
                    "noticed_session_gone_at": iso_now(e["ogone"]) if e.get("ogone") else None,
                    "subtree_processes": len(sub), "receipt": m.receipt, "planned_background": planned}
        if e.get("ogone"):
            findings.append(_finding(ctx, now, "outlived_session", "info", "high", now - since,
                                     f"its earlier verified agent process exited {_dur(now - since)} ago; "
                                     "the same session may have another turn"
                                     + (f"; planned background receipt {m.receipt}" if planned else ""),
                                     evidence, "Check whether the session still needs this process."))
        elif e.get("via") == "command_line":
            head = "its parent process has ended and its command line names a Claude Code session scratchpad"
            if m.session and (m.session, m.project_key) in live_sessions:
                findings.append(_finding(ctx, now, "orphan", "info", "high", now - since,
                                         f"{head}, which is still running: a detached job of that session",
                                         evidence, "Nothing to do unless that session no longer needs it."))
            else:
                findings.append(_finding(ctx, now, "orphan", "info", "low", now - since,
                                         f"{head}; whether that session still runs is not known (most agent processes "
                                         "do not name their session)", evidence,
                                         "If that session has ended, this is a leftover: check its command and end it "
                                         "manually."))
        elif m.basis == "self" or m.owner is None:
            findings.append(_finding(ctx, now, "orphan", "info", "high", now - since,
                                     f"its parent process (the host that started this agent) ended "
                                     f"{_dur(now - since)} ago or more and it keeps running",
                                     evidence, "If the host was closed on purpose, check whether this agent "
                                     "process is still in use; end it manually if not."))
        else:
            findings.append(_finding(ctx, now, "orphan", "info", "high", now - since,
                                     f"its parent process ended {_dur(now - since)} ago or more; "
                                     "it may be a deliberate background job",
                                     evidence, "If the session did not mean to leave it running, check its command "
                                     "and end it manually."))

    # rule: child accumulation per agent process. Busy work (parallel tests of several subagents in one session)
    # is not accumulation: count "idle branches", descendants older than 10 min whose whole subtree used under
    # 0.05 core now (a shell waiting on a busy test run is not idle; a forgotten watcher or server is).
    sub_cores: dict[int, float | None] = {}
    for p in reversed(order):  # children before parents
        if p.pid not in members:
            continue
        c = cur_of.get(p.pid)
        total = c
        for kid in kids_of.get(p.pid, []):
            kc = sub_cores.get(kid)
            total = None if total is None or kc is None else total + kc
        sub_cores[p.pid] = total
    def is_idle(p: Proc) -> bool:
        sc = sub_cores.get(p.pid)
        return (p.created is not None and sc is not None and sc < 0.05 and now - unix_of_ticks(p.created) >= 600
                and p.name.lower() != "conhost.exe")

    # a branch is counted once at its top: a waiting shell with its console host and sleep child is one branch
    idle_branches: dict[int, int] = {}
    for p in procs.values():
        m = members.get(p.pid)
        if m is None or p.pid not in visible_pids or m.root == p.pid or m.root not in visible_pids or not is_idle(p):
            continue
        parent, _ = valid_parent(p)
        if parent is not None and parent.pid != m.root and parent.pid in visible_pids and is_idle(parent):
            continue
        idle_branches[m.root] = idle_branches.get(m.root, 0) + 1
    for pid, (agent, role) in agents.items():
        m = members[pid]
        if not m.key or m.key not in new_hist or not m.in_scope(project) or procs[pid].access != "ok":
            continue
        n, idle = tree_size.get(pid, 0), idle_branches.get(pid, 0)
        stored = new_hist[m.key].get("desc", [])
        # compare with the newest kept count at least CHILD_GROWTH_S old (kept one per SERIES_STEP_S), so the
        # rule works at any scan period; idle branches appear in steps (10 min of age), not one by one
        base = next((x for x in reversed(stored) if now - x[0] >= CHILD_GROWTH_S), None)
        if not stored or now - stored[-1][0] >= SERIES_STEP_S:
            stored = stored + [[now, idle]]
        new_hist[m.key]["desc"] = stored[-SERIES_KEEP:]
        ctx = {"p": procs[pid], "m": m, "e": new_hist[m.key], "cur": visible_cores.get(pid), "enrich": enrich}
        # sustained growth: at least CHILD_GROWTH_STEPS rises among the kept counts since the base, not one jump
        since = [x for x in stored if base is not None and x[0] >= base[0]] + ([] if stored[-1][0] == now else
                                                                               [[now, idle]])
        steps = sum(1 for a, b in pairwise(since) if b[1] > a[1])
        if base is not None and idle - base[1] >= rules.children_growth and steps >= CHILD_GROWTH_STEPS:
            # the session is alive, so these may be its own background waits or servers: a fact, not a leak
            findings.append(_finding(ctx, now, "child_accumulation", "info", "medium", now - base[0],
                                     f"idle branches rose {base[1]} -> {idle} in {_dur(now - base[0])} "
                                     f"({steps} rises)",
                                     {"descendants": n, "idle_branches": idle, "series": [base, [now, idle]],
                                      "rises": steps},
                                     "If the session no longer needs these helpers (shells, servers, watchers), "
                                     "end them; a live session may also be waiting on them on purpose."))
        elif idle >= rules.children_many:
            findings.append(_finding(ctx, now, "child_accumulation", "info", "low", None,
                                     f"{idle} idle branches older than 10 min (threshold {rules.children_many}); "
                                     f"{n} descendants in all", {"descendants": n, "idle_branches": idle},
                                     "Check for helper processes the session no longer needs."))

    # rule: several agents competing for cores
    cpus = max(1, snap.cpus)
    groups: dict[tuple, float] = {}
    for pid, m in members.items():
        cores = cur_of.get(pid)
        if cores is None or pid == snap.own_pid:
            continue
        root = members.get(m.root, m)
        if root.session:
            group = (root.agent, root.project_key, root.session)
        elif m.root in members:
            group = (root.key,)
        elif m.receipt is not None:
            group = ("receipt", m.receipt)
        else:
            continue
        groups[group] = groups.get(group, 0.0) + cores
    busy_groups = sum(cores >= rules.busy_cores for cores in groups.values())
    if snap.busy_cores is not None and snap.busy_cores >= rules.contested_share * cpus and busy_groups >= 2:
        findings.append({
            "id": "machine:cores_contested", "rule": "cores_contested", "severity": "warn",
            "confidence": "medium", "pid": None, "image": None, "agent": "several", "session": "unknown",
            "project": "several",
            "reason": f"{snap.busy_cores:.1f} of {cpus} logical CPUs busy while {busy_groups} agent groups "
                      f"each use at least {rules.busy_cores:g} core",
            "evidence": {"busy_agent_groups": busy_groups, "busy_cores": round(snap.busy_cores, 2),
                         "logical_cpus": cpus, "window_s": round(snap.interval_s, 3),
                         "pressure_threshold_share": rules.contested_share},
            "action": "Run heavy checks with fewer workers or one at a time; their timings are not comparable.",
        })

    # dedup: a finding is new unless the same identity+rule+state was alerted within the cooldown
    new_alerts: dict = {}
    for f in findings:
        sig = f"{f['severity']}|{f['confidence']}"
        old = alerts.get(f["id"])
        fresh = old is None or old.get("sig") != sig or now - float(old.get("at") or 0) >= rules.cooldown_s
        f["new"] = fresh
        new_alerts[f["id"]] = {"sig": sig, "at": now if fresh else old["at"], "first": (old or {}).get("first", now)}
        if project is not None:
            pid = f.get("pid")
            f["in_project"] = True if pid is not None else None
            if pid is not None:
                parent = members.get(f["ppid"])
                if parent is None or not parent.in_scope(project):
                    f["ppid"] = None
                f["project"] = project
                f["command"] = f["image"] if f["image"].lower() in _CANDIDATES | DEV_CHILD_NAMES else None
    for f in findings:
        if f.get("pid") is not None and f["id"] in new_alerts:
            f["first_alerted_at"] = iso_now(new_alerts[f["id"]]["first"])

    # report sections
    busy.sort(key=lambda x: -x["cores"])
    agent_busy = sum(cur_of.get(pid) or 0.0 for pid in members if pid != snap.own_pid)
    measured = sum(c for c in (cores_of(p, None)[0] for p in procs.values() if p.access == "ok") if c)
    report["machine"] = {"logical_cpus": cpus,
                         "busy_cores": round(snap.busy_cores, 2) if snap.busy_cores is not None else None,
                         "free_cores": round(max(cpus - snap.busy_cores, 0.0), 2) if snap.busy_cores is not None else None,
                         "agent_busy_cores": round(agent_busy, 2),
                         # load no live process explains: the kernel, or processes that started and ended
                         # between the two samples (a loop spawning short git/shell processes shows up here)
                         "unattributed_cores": round(max(snap.busy_cores - measured, 0.0), 2)
                         if snap.busy_cores is not None and snap.interval_s > 0 else None}
    denied = sum(1 for p in procs.values() if p.access == "denied")
    unattributed = [p for p in procs.values() if p.access != "gone" and p.pid not in members
                    and p.name.lower() in DEV_CHILD_NAMES - {"conhost.exe"} and valid_parent(p)[0] is None
                    and p.ppid not in (0, 4)]
    report["coverage"] = {
        "processes": sum(1 for p in procs.values() if p.access != "gone"), "no_access": denied,
        "agent_processes": len(agents), "agent_tree": len(members),
        "agent_tree_no_access": len(no_access),
        "agent_tree_no_access_sample": no_access[:10] if project is None else [],
        "parent_ended_unattributed": len(unattributed),
        "parent_ended_unattributed_sample": [{"pid": p.pid, "image": p.name,
                                              "age_s": round(now - unix_of_ticks(p.created)) if p.created else None}
                                             for p in sorted(unattributed, key=lambda p: p.created or 0)[:10]]
        if project is None else [],
        "note": "Processes the watchdog may not open are 'no access', not healthy. A parent-ended process is "
                "attributed only when an earlier scan verified its parent edge.",
    }
    if no_access and report["status"] == "ok":
        report["status"] = "partial"
    report["agents"] = [{"pid": pid, "created": iso_of_ticks(procs[pid].created), "agent": a, "role": r,
                         "session": members[pid].session or "unknown",
                         "project": members[pid].project or project or "unknown",
                         "descendants": tree_size.get(pid, 0), "tree_cores": round(visible_cores.get(pid, 0.0), 2),
                         "age_s": round(now - unix_of_ticks(procs[pid].created)) if procs[pid].created else None}
                        for pid, (a, r) in sorted(agents.items(), key=lambda x: procs[x[0]].created or 0)
                        if members[pid].in_scope(project)]
    report["receipt_matches"] = [{"pid": pid, "created": iso_of_ticks(procs[pid].created),
                                  "project": m.project or project or "unknown", **m.receipt_details}
                                 for pid, m in members.items() if m.receipt_details and m.in_scope(project)]
    report["busy"] = busy[:10]
    order_rank = {"warn": 0, "info": 1}
    findings.sort(key=lambda f: (order_rank.get(f["severity"], 2), not f["new"], f["rule"]))
    report["findings"] = findings

    # bounded state: only live members are kept (a gone process ends its history)
    if len(new_hist) > rules.max_state_entries:
        keep = sorted(new_hist.items(), key=lambda kv: -float(kv[1].get("last") or 0))[:rules.max_state_entries]
        new_hist = dict(keep)
    live_ids = {f["id"] for f in findings}
    new_alerts = {k: v for k, v in new_alerts.items() if k in live_ids}
    for k, v in alerts.items():  # keep cooled-down records of findings that paused, while their process lives
        if k not in new_alerts and now - float(v.get("at") or 0) < rules.cooldown_s and \
                (k.startswith("machine:") or ":".join(k.split(":")[:2]) in new_hist):
            new_alerts[k] = v
    new_state = {"schema": STATE_SCHEMA, "boot": snap.boot, "last_scan": now,
                 "sys": list(snap.sys_times) if snap.sys_times else None,
                 "scans": report["history"]["scans"], "procs": new_hist, "alerts": new_alerts}
    return report, new_state


def _subtree(pid: int, kids: dict[int, list[int]]) -> list[int]:
    out, todo = [], [pid]
    while todo and len(out) < 10000:
        cur = todo.pop()
        out.append(cur)
        todo.extend(kids.get(cur, []))
    return out


def _dur(seconds: float) -> str:
    s = int(seconds)
    if s < 120:
        return f"{s} s"
    if s < 7200:
        return f"{s // 60} min"
    return f"{s / 3600:.1f} h"


def _finding(ctx: dict, now: float, rule: str, severity: str, confidence: str, anomalous_s: float | None,
             reason: str, evidence: dict, action: str) -> dict:
    p: Proc = ctx["p"]
    m: _Member = ctx["m"]
    if ctx.get("enrich"):
        ctx["enrich"](p)
    return {
        "id": f"{p.pid}:{p.created}:{rule}", "rule": rule, "severity": severity, "confidence": confidence,
        "pid": p.pid, "ppid": p.ppid, "created": iso_of_ticks(p.created), "image": p.name,
        "command": safe_command(p.cmdline), "agent": m.agent, "role": m.role,
        "session": m.session or "unknown", "project": m.project or "unknown",
        "attribution": m.attribution or ["none"],
        "age_s": round(now - unix_of_ticks(p.created)) if p.created else None,
        "cores": round(ctx["cur"], 2) if ctx.get("cur") is not None else None,
        "rss_bytes": p.rss, "private_bytes": p.private,
        "anomalous_for_s": round(anomalous_s) if anomalous_s is not None else None,
        "reason": reason, "evidence": evidence, "action": action,
    }


# --- Windows source ---------------------------------------------------------------------------------------

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_QUERY_INFORMATION = 0x0400
    _PROCESS_VM_READ = 0x0010

    class _FT(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class _Mem(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (n, ctypes.c_size_t) for n in ("peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
                                           "pagefile", "peak_pagefile")]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class _UStr(ctypes.Structure):
        _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort), ("Buffer", ctypes.c_void_p)]

    class _Pbi(ctypes.Structure):
        _fields_ = [("ExitStatus", ctypes.c_long), ("PebBaseAddress", ctypes.c_void_p),
                    ("AffinityMask", ctypes.c_size_t), ("BasePriority", ctypes.c_long),
                    ("UniqueProcessId", ctypes.c_size_t), ("InheritedFromUniqueProcessId", ctypes.c_size_t)]


class WinSource(Source):
    """Read-only handles (PROCESS_QUERY_LIMITED_INFORMATION) held from the first sample to close(), so a PID
    cannot be reused under a held handle during the scan."""

    def __init__(self):
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        ps = ctypes.WinDLL("psapi", use_last_error=True)
        nt = ctypes.WinDLL("ntdll")
        self._k = k
        k.OpenProcess.restype, k.OpenProcess.argtypes = wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_FT)] * 4
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Io)]
        k.GetSystemTimes.argtypes = [ctypes.POINTER(_FT)] * 3
        k.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(_FT)]
        k.GetSystemTimeAsFileTime.restype = None
        k.GetTickCount64.restype = ctypes.c_uint64
        k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]
        k.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                        ctypes.POINTER(ctypes.c_size_t)]
        ps.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Mem), wintypes.DWORD]
        nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                                 ctypes.POINTER(wintypes.ULONG)]
        nt.NtQueryInformationProcess.restype = ctypes.c_long
        self._ps, self._nt = ps, nt
        self._handles: dict[int, int] = {}
        self._created: dict[int, int] = {}

    def _times(self, h) -> tuple[int, int] | None:
        c, e, kk, u = _FT(), _FT(), _FT(), _FT()
        if not self._k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kk), ctypes.byref(u)):
            return None
        return (c.hi << 32) | c.lo, ((kk.hi << 32) | kk.lo) + ((u.hi << 32) | u.lo)

    def _io(self, h) -> int | None:
        io = _Io()
        return int(io.r + io.w + io.o) if self._k.GetProcessIoCounters(h, ctypes.byref(io)) else None

    def _mem(self, h) -> tuple[int | None, int | None]:
        m = _Mem()
        m.cb = ctypes.sizeof(m)
        if self._ps.GetProcessMemoryInfo(h, ctypes.byref(m), m.cb):
            return int(m.ws), int(m.pagefile)
        return None, None

    def _system(self) -> tuple[int, int] | None:
        idle, kern, user = _FT(), _FT(), _FT()
        if not self._k.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return None
        i = (idle.hi << 32) | idle.lo
        return i, ((kern.hi << 32) | kern.lo) + ((user.hi << 32) | user.lo)

    def _now_ticks(self) -> int:
        ft = _FT()
        self._k.GetSystemTimeAsFileTime(ctypes.byref(ft))
        return (ft.hi << 32) | ft.lo

    def _alive(self, h) -> bool | None:
        code = wintypes.DWORD()
        if not self._k.GetExitCodeProcess(h, ctypes.byref(code)):
            return None
        return code.value == 259

    def snapshot(self, interval_s: float) -> Snapshot:
        from .procwin import _toolhelp_table

        listed_at = self._now_ticks()
        table = _toolhelp_table()
        boot = round(time.time() - self._k.GetTickCount64() / 1000.0)
        if not table:
            return Snapshot(time.time(), 0.0, os.cpu_count() or 1, {}, status="error", own_pid=os.getpid(),
                            error="the process list (Toolhelp snapshot) is not available", boot=boot)
        procs: dict[int, Proc] = {}
        sys0 = self._system()
        t0 = time.monotonic()
        for pid, (ppid, name) in table.items():
            p = Proc(pid, ppid, name)
            procs[pid] = p
            if pid in (0, 4):
                p.access = "denied"
                continue
            h = self._k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                # ERROR_INVALID_PARAMETER confirms this PID no longer denotes a process.
                p.access = "gone" if ctypes.get_last_error() == 87 else "denied"
                continue
            t = self._times(h)
            if t is None or t[0] > listed_at:  # born after the list was taken: not the listed process
                self._k.CloseHandle(h)
                p.access = "gone" if t is not None else "denied"
                continue
            self._handles[pid] = h
            self._created[pid] = t[0]
            p.created, p.cpu1, p.t1, p.io1 = t[0], t[1], time.time(), self._io(h)
            p.monotonic1 = time.monotonic()
            p.rss, p.private = self._mem(h)
            if name.lower() in _CANDIDATES:
                p.image = self._image(h)
        busy = None
        interval = 0.0
        if interval_s > 0:
            time.sleep(interval_s)
            sys1 = self._system()
            interval = max(time.monotonic() - t0, 1e-3)
            for pid, h in self._handles.items():
                p = procs[pid]
                alive = self._alive(h)
                if alive is not True:
                    p.access = "gone" if alive is False else "denied"
                    p.cpu1 = p.io1 = None
                    p.rss = p.private = None
                    continue
                t = self._times(h)
                p.cpu0, p.io0, p.t0, p.monotonic0 = p.cpu1, p.io1, p.t1, p.monotonic1
                if t is not None:
                    p.cpu1, p.t1 = t[1], time.time()
                    p.monotonic1 = time.monotonic()
                else:
                    p.access = "denied"
                    p.cpu0 = p.cpu1 = p.io1 = None
                    p.rss = p.private = None
                    continue
                p.io1 = self._io(h)
                p.rss, p.private = self._mem(h)
            if sys0 and sys1 and sys1[1] > sys0[1]:
                busy = (os.cpu_count() or 1) * (1 - (sys1[0] - sys0[0]) / (sys1[1] - sys0[1]))
            sys0 = sys1
        return Snapshot(time.time(), interval, os.cpu_count() or 1, procs,
                        busy_cores=max(busy, 0.0) if busy is not None else None, boot=boot, own_pid=os.getpid(),
                        sys_times=sys0)

    def _image(self, h) -> str | None:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        return buf.value if self._k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else None

    def _cmdline(self, h) -> str | None:
        size = 1 << 16
        buf = ctypes.create_string_buffer(size)
        need = wintypes.ULONG()
        if self._nt.NtQueryInformationProcess(h, 60, buf, size, ctypes.byref(need)) != 0:  # ProcessCommandLineInformation
            return None
        us = _UStr.from_buffer(buf)
        return ctypes.wstring_at(us.Buffer, us.Length // 2) if us.Buffer and us.Length else ""

    def _cwd(self, pid: int) -> str | None:
        """Current folder from the process parameters block (x64 layout); None when not readable."""
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            return None
        h = self._k.OpenProcess(_PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ, False, pid)
        if not h:
            return None
        try:
            t = self._times(h)
            if t is None or t[0] != self._created.get(pid):  # the PID must still name the scanned process
                return None
            pbi = _Pbi()
            if self._nt.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None) != 0 or \
                    not pbi.PebBaseAddress:
                return None
            ptr = ctypes.c_void_p()
            got = ctypes.c_size_t()
            if not self._k.ReadProcessMemory(h, pbi.PebBaseAddress + 0x20, ctypes.byref(ptr), 8, ctypes.byref(got)):
                return None
            us = _UStr()
            if not ptr.value or not self._k.ReadProcessMemory(h, ptr.value + 0x38, ctypes.byref(us),
                                                               ctypes.sizeof(us), ctypes.byref(got)):
                return None
            if not us.Buffer or not us.Length or us.Length > 4096:
                return None
            raw = ctypes.create_string_buffer(us.Length)
            if not self._k.ReadProcessMemory(h, us.Buffer, raw, us.Length, ctypes.byref(got)):
                return None
            return raw.raw[:us.Length].decode("utf-16-le", errors="replace")
        finally:
            self._k.CloseHandle(h)

    def details(self, pid: int, want_cwd: bool) -> tuple[str | None, str | None]:
        h = self._handles.get(pid)
        if not h:
            return None, None
        return self._cmdline(h), (self._cwd(pid) if want_cwd else None)

    def close(self) -> None:
        for h in self._handles.values():
            self._k.CloseHandle(h)
        self._handles.clear()


# --- state, receipts, scan ----------------------------------------------------------------------------------


def watchdog_dir() -> Path:
    from .paths import state_dir

    return state_dir() / "watchdog"


def _history_dir(project: str | None, consumer: str) -> Path:
    if consumer not in ("scan", "watch"):
        raise ValueError("watchdog consumer must be scan or watch")
    scope = f"project-{project_id(project)}" if project is not None else "machine"
    return watchdog_dir() / consumer / scope


def findings_path(project: str | None = None, consumer: str = "watch") -> Path:
    return _history_dir(project, consumer) / "findings.jsonl"


@contextmanager
def _history_lock(path: Path):
    """Serialize each history transaction; the OS releases the lock after a process exits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        lock.seek(0)
        deadline = time.monotonic() + 0.25
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        yield


def state_problem(state: dict) -> str | None:
    """The first field of a parsed history with an unexpected type, or None. Checked before analysis so that a
    damaged or older file restarts the history while real defects in the rules are reported (analysis_error)."""
    def num(x) -> bool:
        return isinstance(x, (int, float)) and not isinstance(x, bool) and abs(x) < 1e30

    for name in ("last_scan", "boot", "scans"):
        if state.get(name) is not None and not num(state[name]):
            return name
    sys_times = state.get("sys")
    if sys_times is not None and not (isinstance(sys_times, list) and len(sys_times) == 2 and all(map(num, sys_times))):
        return "sys"
    for name in ("procs", "alerts"):
        value = state.get(name)
        if value is not None and not (isinstance(value, dict)
                                      and all(isinstance(k, str) and isinstance(v, dict) for k, v in value.items())):
            return name
    for e in (state.get("procs") or {}).values():
        for f in ("first", "last", "monotonic", "hi_since", "pgone", "ogone"):
            if e.get(f) is not None and not num(e[f]):
                return f"procs.{f}"
        for f in ("pid", "cpu", "io", "hi_io", "hi_n", "churn", "hi_churn"):
            if e.get(f) is not None and not (isinstance(e[f], int) and not isinstance(e[f], bool)):
                return f"procs.{f}"
        for f in ("parent", "owner"):
            if e.get(f) is not None and not (isinstance(e[f], str) and re.fullmatch(r"\d+:\d+", e[f])):
                return f"procs.{f}"
        for f in ("mem", "desc"):
            if e.get(f) is not None and not (isinstance(e[f], list) and all(
                    isinstance(x, list) and len(x) == 2 and all(map(num, x)) for x in e[f])):
                return f"procs.{f}"
        if e.get("kids") is not None and not isinstance(e["kids"], list):
            return "procs.kids"
    for e in (state.get("alerts") or {}).values():
        if not num(e.get("at", 0)) or not num(e.get("first", 0)):
            return "alerts"
    return None


def load_state(path: Path) -> tuple[dict | None, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:
        return None, f"state file unreadable ({type(exc).__name__}); history starts again"
    return (data, None) if isinstance(data, dict) else (None, "state file malformed; history starts again")


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=f"{path.name}.", suffix=".tmp", delete=False) as file:
        tmp = Path(file.name)
        try:
            json.dump(state, file, separators=(",", ":"))
            file.close()
            for attempt in range(3):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.025)
        finally:
            file.close()
            tmp.unlink(missing_ok=True)


def scan(interval_s: float = 1.0, project: str | None = None, rules: Rules | None = None,
         use_state: bool = True, source: Source | None = None, state_path: Path | None = None, *,
         receipt_lookup: ReceiptLookup | None = None, consumer: str = "scan") -> dict:
    """One observe-only scan with a history transaction scoped to the consumer and project."""
    from . import __version__

    cpu_start, wall_start = time.process_time(), time.perf_counter()
    state_path = state_path or _history_dir(project, consumer) / "state.json"
    src = source or (WinSource() if IS_WIN else None)
    try:
        if src is None:
            snap = Snapshot(time.time(), 0.0, os.cpu_count() or 1, {}, status="unsupported",
                            error="process observation is implemented for Windows only")
        else:
            snap = src.snapshot(max(0.0, interval_s))
        if use_state and snap.status not in ("unsupported", "error"):
            stack = ExitStack()
            try:
                stack.enter_context(_history_lock(state_path))
            except OSError as exc:
                report, _ = analyze(snap, None, rules, project, src, receipt_lookup)
                report["history"]["save_error"] = f"history lock unavailable ({type(exc).__name__})"
            else:
                with stack:
                    report = _scan_with_history(snap, state_path, rules, project, src, receipt_lookup)
        else:
            report, _ = analyze(snap, None, rules, project, src, receipt_lookup)
    finally:
        if src is not None:
            src.close()
    report["tool_version"] = __version__
    if project:
        report["project"] = project
    report["cost"] = {"cpu_s": round(time.process_time() - cpu_start, 3),
                      "wall_s": round(time.perf_counter() - wall_start, 3)}
    return report


def _scan_with_history(snap, path, rules, project, source, receipt_lookup) -> dict:
    state, state_note = load_state(path)
    if (state and state.get("schema") == STATE_SCHEMA and state_problem(state) is None
            and state.get("last_scan") is not None and snap.wall <= state["last_scan"]
            and (not snap.boot or not state.get("boot") or abs(snap.boot - state["boot"]) <= 120)):
        report, _ = analyze(snap, None, rules, project, source, receipt_lookup)
        for finding in report["findings"]:
            old = (state.get("alerts") or {}).get(finding["id"])
            if old and old.get("sig") == f"{finding['severity']}|{finding['confidence']}":
                finding["new"] = False
        report["history"]["save_error"] = "a newer scan was already stored"
        return report
    try:
        report, new_state = analyze(snap, state, rules, project, source, receipt_lookup)
    except Exception as exc:  # a defect must be visible, and must not cost the history
        if state is None:
            raise
        report, _ = analyze(snap, None, rules, project, source, receipt_lookup)
        tb = exc.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        where = f" (watchdog.py:{tb.tb_lineno})" if tb is not None else ""
        error = f": {exc}" if project is None else ""
        report["analysis_error"] = f"{type(exc).__name__}{error}{where}"[:300]
        report["status"] = "partial"
        return report
    if state_note and not report["history"].get("reset"):
        report["history"]["reset"] = state_note
    try:
        save_state(path, new_state)
    except OSError as exc:
        report["history"]["save_error"] = f"history write failed ({type(exc).__name__})"
    return report


def append_log(path: Path, records: list[dict], limit_bytes: int = 1 << 20) -> None:
    """Append JSON lines; past the limit the file is rotated to one `.1` copy, so the log stays bounded."""
    if not records:
        return
    with _history_lock(path):
        try:
            if path.stat().st_size > limit_bytes:
                os.replace(path, path.with_name(path.name + ".1"))
        except FileNotFoundError:
            pass
        with path.open("a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def format_text(report: dict, show_all: bool = False) -> str:
    lines = []
    m = report.get("machine") or {}
    cov = report.get("coverage") or {}
    head = f"watchdog {report['status']} at {report['scanned_at']}"
    if m.get("busy_cores") is not None:
        head += f": {m['busy_cores']:g} of {m['logical_cpus']} logical CPUs busy (agents {m['agent_busy_cores']:g})"
    lines.append(head)
    if report["status"] == "unsupported":
        lines.append(f"  {cov.get('note')}")
        return "\n".join(lines)
    lines.append(f"  {cov.get('agent_processes', 0)} agent processes, {cov.get('agent_tree', 0)} in their trees, "
                 f"{cov.get('processes', 0)} processes seen, {cov.get('no_access', 0)} without access"
                 + (f" ({cov['agent_tree_no_access']} in agent trees)" if cov.get("agent_tree_no_access") else ""))
    hist = report.get("history") or {}
    lines.append(f"  history: scan {hist.get('scans')}, previous {hist.get('previous_scan_at') or 'none'}"
                 + (f"; reset: {hist['reset']}" if hist.get("reset") else ""))
    findings = report.get("findings") or []
    shown = [f for f in findings if show_all or f.get("new")]
    for f in shown:
        who = f"pid {f['pid']} {f['image']}" if f.get("pid") is not None else "machine"
        lines.append(f"- [{f['severity']}/{f['confidence']}] {f['rule']}: {who}; agent {f['agent']}, "
                     f"project {f['project']}: {f['reason']}")
        if f.get("command"):
            lines.append(f"    command: {f['command']}")
        lines.append(f"    action: {f['action']}")
    hidden = len(findings) - len(shown)
    if not findings:
        lines.append("  no findings")
    elif hidden:
        lines.append(f"  {hidden} finding(s) already reported within the cooldown (--all shows them)")
    if report.get("busy"):
        top = ", ".join(f"{b['image']} {b['pid']} {b['cores']:g}" + (f" ({b['agent']})" if b["agent"] != "none" else "")
                        for b in report["busy"][:5])
        lines.append(f"  busy now: {top}")
    if report.get("cost"):
        lines.append(f"  cost: {report['cost']['cpu_s']:g} s CPU, {report['cost']['wall_s']:g} s wall. "
                     "Observe only: nothing was stopped or changed.")
    return "\n".join(lines)

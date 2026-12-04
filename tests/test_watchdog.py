"""F-33 watchdog: synthetic process snapshots for every rule, state across scans, and one real-process check.

The synthetic scenarios feed `watchdog.analyze` the same structures the Windows source fills, so they run on any
system and decide exactly which observations make a finding. Nothing here stops a process it did not start.
"""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from aiefficiency import watchdog as w

EPOCH = 116444736000000000
NOW = 1_796_000_000.0  # a Unix time on 2026-11-29


def tk(unix: float) -> int:
    """FILETIME ticks of a Unix time."""
    return EPOCH + int(unix * 10_000_000)


class Fake(w.Source):
    def __init__(self, snap):
        self.snap = snap

    def snapshot(self, interval_s):
        return self.snap


def proc(pid, ppid, name, born, cpu_s=1.0, rate=0.0, io=100, interval=1.0, rss=50 << 20, private=40 << 20,
         cmdline=None, cwd=None, access="ok", image=None, io_rate=0):
    """A process born at Unix time `born`, with `cpu_s` CPU seconds now and `rate` cores during the scan."""
    if access == "denied":
        return w.Proc(pid, ppid, name, access="denied")
    cpu1 = int(cpu_s * 1e7)
    return w.Proc(pid, ppid, name, created=tk(born), cpu0=cpu1 - int(rate * interval * 1e7), cpu1=cpu1,
                  io0=io - io_rate, io1=io, rss=rss, private=private, cmdline=cmdline, cwd=cwd, image=image)


def snap(t, procs, interval=1.0, busy=2.0, cpus=16, boot=NOW - 86400):
    return w.Snapshot(wall=t, interval_s=interval, cpus=cpus, procs={p.pid: p for p in procs}, busy_cores=busy,
                      boot=boot, own_pid=999_999)


CLAUDE = "C:\\Users\\u\\AppData\\Local\\Claude-Data\\claude-code\\2.1\\claude.exe"


def session(pid=100, born=NOW - 7200, cpu_s=30.0, rate=0.01, cmdline=None, cwd="E:\\proj"):
    return proc(pid, 10, "claude.exe", born, cpu_s, rate, image=CLAUDE,
                cmdline=cmdline or f"{CLAUDE} --output-format stream-json --resume=11111111-2222-3333-4444-555555555555",
                cwd=cwd)


def host():
    return proc(10, 1, "explorer.exe", NOW - 864000, 500.0)


def run(scans, rules=None, project=None, state=None):
    """Analyse snapshots in order, carrying the state; return the list of reports and the last state."""
    reports = []
    for s in scans:
        r, state = w.analyze(s, state, rules or w.Rules(), project, receipt_lookup=getattr(s, "receipt_lookup", None))
        reports.append(r)
    return reports, state


def rules_of(report, pid=None):
    return [f["rule"] for f in report["findings"] if pid is None or f.get("pid") == pid]


def busy_child_scans(io_grows: bool, minutes=7, step=100.0):
    """An agent's python child at ~1 core for `minutes`, observed every `step` s."""
    out = []
    n = int(minutes * 60 / step) + 1
    for i in range(n):
        t = NOW + i * step
        cpu = 10.0 + 0.98 * (i * step)
        io = 1000 + (i * 50 if io_grows else 0)
        out.append(snap(t, [host(), session(), proc(200, 100, "python.exe", NOW - 60, cpu, 0.98, io=io,
                                                   io_rate=1 if io_grows else 0,
                                                   cmdline="python -m pytest tests", cwd="E:\\proj")]))
    return out


# --- recognition and attribution -----------------------------------------------------------------------------


def test_agent_recognition_skips_desktop_hosts_and_attributes_only_from_evidence(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    electron = "C:\\Program Files\\WindowsApps\\Claude_6.2_x64__x\\app\\Claude.exe"
    procs = [host(),
             proc(20, 10, "claude.exe", NOW - 9000, image=electron, cmdline=f'"{electron}"'),
             proc(21, 20, "claude.exe", NOW - 9000, image=electron, cmdline=f'"{electron}" --type=renderer'),
             session(100, cwd=str(tmp_path / "repo")),
             proc(101, 100, "node.exe", NOW - 7000, cmdline="node mcp.js", cwd=str(tmp_path / "repo")),
             proc(300, 10, "codex.exe", NOW - 5000, cmdline="codex.exe app-server --x", cwd="C:\\Program Files\\x"),
             proc(301, 300, "pwsh.exe", NOW - 100, cwd="E:\\other"),
             proc(400, 10, "python.exe", NOW - 100)]  # not an agent's child
    [r], _ = run([snap(NOW, procs)])
    agents = {a["pid"]: a for a in r["agents"]}
    assert set(agents) == {100, 300}  # Electron processes named claude.exe are not agents
    assert agents[100]["session"] == "11111111-2222-3333-4444-555555555555"
    assert agents[100]["project"] == str(tmp_path / "repo")
    assert agents[300]["role"] == "app-server" and agents[300]["project"] == "unknown"  # a host of many threads
    assert agents[100]["descendants"] == 1 and agents[300]["descendants"] == 1
    assert r["coverage"]["agent_tree"] == 4


def test_classify_table():
    assert w.classify("claude.exe", None, None) == ("claude", "unverified")
    assert w.classify("codex.exe", None, "codex.exe exec --json") == ("codex", "exec")
    assert w.classify("codex.exe", None, "codex.exe") == ("codex", "cli")
    assert w.classify("node.exe", None, "node C:\\npm\\node_modules\\@anthropic-ai\\claude-code\\cli.js") == \
        ("claude", "session")
    assert w.classify("node.exe", None, "node server.js") is None
    assert w.classify("python.exe", None, "claude") is None


# --- rules ---------------------------------------------------------------------------------------------------


def test_normal_long_operation_is_not_flagged():
    # A session idle for two hours and a two-hour test run with progress below the high-load line: no finding.
    scans = []
    for i in range(8):
        t = NOW + i * 900
        scans.append(snap(t, [host(), session(rate=0.0),
                              proc(200, 100, "python.exe", NOW - 7200, 100 + 0.4 * i * 900, 0.4, io=10 + i * 30,
                                   io_rate=2)]))
    reports, _ = run(scans)
    assert all(r["findings"] == [] for r in reports)


def test_busy_process_with_progress_is_a_fact_not_a_hang():
    reports, _ = run(busy_child_scans(io_grows=True))
    assert rules_of(reports[2], 200) == []  # 200 s observed: below the 300 s window
    last = [f for f in reports[-1]["findings"] if f["pid"] == 200]
    assert [f["rule"] for f in last] == ["sustained_high_cpu"]
    assert last[0]["severity"] == "info" and last[0]["evidence"]["io_ops_in_window"] > 0
    assert last[0]["agent"] == "claude" and last[0]["project"] == "unknown"


def test_cpu_without_io_or_children_is_informational_without_expected_progress():
    reports, _ = run(busy_child_scans(io_grows=False))
    [f] = [f for f in reports[-1]["findings"] if f["pid"] == 200]
    assert f["rule"] == "no_observable_progress" and f["severity"] == "info" and f["confidence"] == "low"
    assert f["anomalous_for_s"] >= 300 and f["evidence"]["io_ops_in_window"] == 0
    assert f["session"] == "11111111-2222-3333-4444-555555555555"
    assert "never stops" in f["action"]


def test_child_process_changes_count_as_progress():
    scans = busy_child_scans(io_grows=False)
    for i, s in enumerate(scans):  # a new short child every scan: the process is starting work
        s.procs[500 + i] = proc(500 + i, 200, "git.exe", s.wall - 1)
    reports, _ = run(scans)
    assert rules_of(reports[-1], 200) == ["sustained_high_cpu"]


def test_window_resets_on_gap_counter_decrease_and_dip():
    scans = busy_child_scans(io_grows=False)
    gap = [s for s in scans]
    # a 20-minute hole in the observations: the window starts again after it
    late = snap(scans[-1].wall + 1200, [host(), session(), proc(200, 100, "python.exe", NOW - 60, 9999.0, 0.98)])
    reports, state = run(gap + [late])
    assert rules_of(reports[-1], 200) == []
    assert state["procs"][f"200:{tk(NOW - 60)}"]["hi_n"] == 1
    # a CPU counter that goes back breaks continuity too
    back = snap(late.wall + 100, [host(), session(), proc(200, 100, "python.exe", NOW - 60, 10.0, 0.98)])
    _, state = w.analyze(back, state)
    assert state["procs"][f"200:{tk(NOW - 60)}"]["hi_n"] == 1  # only the in-scan interval counts


def test_pid_reuse_is_never_merged():
    reports, state = run(busy_child_scans(io_grows=False))
    assert rules_of(reports[-1], 200) == ["no_observable_progress"]
    t = reports[-1]["scanned_at"]
    assert t
    # The same PID 200 now names a younger process (and PID 100 a younger, unrelated one): no history, no chain.
    later = NOW + 800
    s = snap(later, [host(), session(),
                     proc(200, 100, "python.exe", later - 5, 5.0, 0.99)])
    [r], state = run([s], state=state)
    assert rules_of(r, 200) == []
    entry = state["procs"][f"200:{tk(later - 5)}"]
    assert entry["hi_n"] == 1 and entry["first"] == later
    assert f"200:{tk(NOW - 60)}" not in state["procs"]
    # A child whose PPID now names a process born after it: its real parent has ended; it is not that one's child.
    s2 = snap(later + 10, [host(), proc(100, 10, "claude.exe", later + 5, image=CLAUDE, cmdline=CLAUDE),
                           proc(600, 100, "python.exe", NOW - 100, cwd="E:\\x")])
    [r2], _ = run([s2])
    assert {a["pid"]: a["descendants"] for a in r2["agents"]} == {100: 0}
    assert r2["coverage"]["parent_ended_unattributed"] == 1


def test_orphan_after_parent_exit_with_grace_and_session_still_running():
    pwsh = proc(150, 100, "pwsh.exe", NOW - 600)
    child = proc(200, 150, "python.exe", NOW - 500, cwd="E:\\proj\\svc")
    reports, _ = run([snap(NOW, [host(), session(), pwsh, child]),
                          snap(NOW + 60, [host(), session(), child]),          # parent gone: noticed
                          snap(NOW + 75, [host(), session(), child]),          # 15 s: inside the grace
                          snap(NOW + 100, [host(), session(), child])])        # 40 s: reported
    assert rules_of(reports[1]) == [] and rules_of(reports[2]) == []
    [f] = reports[3]["findings"]
    assert (f["rule"], f["severity"], f["confidence"], f["pid"]) == ("orphan", "info", "high", 200)
    assert f["agent"] == "claude" and f["project"] == "unknown"


def test_outlived_session_reported_once_per_subtree():
    pwsh = proc(150, 100, "pwsh.exe", NOW - 600)
    py = proc(200, 150, "python.exe", NOW - 500)
    grandchild = proc(201, 200, "node.exe", NOW - 400)
    reports, _ = run([snap(NOW, [host(), session(), pwsh, py, grandchild]),
                      snap(NOW + 30, [host(), pwsh, py, grandchild]),   # the agent session ended
                      snap(NOW + 70, [host(), pwsh, py, grandchild])])
    [f] = reports[-1]["findings"]
    assert (f["rule"], f["severity"], f["pid"]) == ("outlived_session", "info", 150)
    assert "session may have another turn" in f["reason"]
    assert f["evidence"]["subtree_processes"] == 3
    assert f["session"] == "11111111-2222-3333-4444-555555555555"


def test_leftover_named_by_a_claude_scratchpad_in_its_command_line():
    # Real case 2026-11-29: bash watchers started by an ended Claude Code session, parents gone, no history.
    sid = "abcdef01-2345-4678-9abc-def012345678"
    script = f"C:/Users/u/AppData/Local/Temp/claude/162efbd3ad4adf32/{sid}/scratchpad/watch.sh"
    left = proc(700, 4242, "bash.exe", NOW - 18000, cmdline=f'"C:\\Git\\bash.exe" {script}')
    other = proc(701, 4243, "bash.exe", NOW - 18000, cmdline='"C:\\Git\\bash.exe" C:/tools/backup.sh')
    reports, state = run([snap(NOW, [host(), left, other]), snap(NOW + 40, [host(), left, other])])
    assert reports[0]["findings"] == []  # first sight: inside the grace
    [f] = reports[1]["findings"]
    # whether that session still runs is unknown: information, not a call to end it
    assert (f["rule"], f["severity"], f["confidence"], f["pid"], f["session"]) == ("orphan", "info", "low", 700, sid)
    assert f["agent"] == "claude" and "scratchpad" in f["attribution"][0] and "not known" in f["reason"]
    assert reports[1]["coverage"]["parent_ended_unattributed"] == 1  # the other one: no evidence, no claim
    [r3], _ = run([snap(NOW + 100, [host(), left, other])], state=state)
    assert [x["new"] for x in r3["findings"]] == [False]


def test_scratchpad_leftover_level_follows_the_session_state():
    sid = "11111111-2222-3333-4444-555555555555"  # the session() helper names it with --resume
    script = f"C:/Users/u/AppData/Local/Temp/claude/162efbd3ad4adf32/{sid}/scratchpad/job.sh"
    job = proc(700, 4242, "bash.exe", NOW - 600, cmdline=f"bash {script}")
    # the session is alive: a detached job of it, nothing to end
    reports, state = run([snap(NOW, [host(), session(), job]), snap(NOW + 40, [host(), session(), job])])
    [f] = [x for x in reports[1]["findings"] if x["pid"] == 700]
    assert (f["severity"], f["confidence"]) == ("info", "high") and "still running" in f["reason"]
    # Between turns, the process exit leaves the resumed session's lifetime unknown.
    [r], _ = run([snap(NOW + 80, [host(), job])], state=state)
    [f2] = [x for x in r["findings"] if x["pid"] == 700]
    assert (f2["severity"], f2["confidence"], f2["new"]) == ("info", "low", True)
    assert "whether that session still runs is not known" in f2["reason"]


def test_background_aieff_run_that_outlives_its_session_is_info():
    runner = proc(150, 100, "python.exe", NOW - 600)
    s1 = snap(NOW, [host(), session(), runner])
    s2 = snap(NOW + 30, [host(), runner])
    s3 = snap(NOW + 70, [host(), runner])
    rec = {"status": "matched", "receipt_id": 42, "client": "claude", "session": "s-1", "detached": True}
    for s in (s1, s2, s3):
        s.receipt_lookup = lambda pid, created: rec if (pid, created) == (150, tk(NOW - 600)) else {}
    reports, _ = run([s1, s2, s3])
    [f] = reports[-1]["findings"]
    assert f["rule"] == "outlived_session" and f["severity"] == "info" and "receipt 42" in f["reason"]
    # a receipt with another birth time is another process: no attribution from it
    for s in (s1, s2, s3):
        s.receipt_lookup = lambda pid, created: rec if (pid, created) == (150, tk(NOW - 600) + 1) else {}
    reports, _ = run([s1, s2, s3])
    [f] = reports[-1]["findings"]
    assert f["severity"] == "info" and "receipt" not in f["reason"]
    assert not any("receipt" in a for a in f["attribution"])


def test_several_agents_competing_for_cores():
    a = session(100, cwd="E:\\a")
    b = session(110, cwd="E:\\b", cmdline=CLAUDE)
    procs = [host(), a, b, proc(200, 100, "python.exe", NOW - 50, 50, 3.0), proc(210, 110, "node.exe", NOW - 50, 50, 2.0)]
    [r], _ = run([snap(NOW, procs, busy=14.0)])
    [f] = [f for f in r["findings"] if f["rule"] == "cores_contested"]
    assert f["severity"] == "warn" and f["evidence"]["busy_agent_groups"] == 2
    assert f["evidence"]["window_s"] == 1.0 and "sessions" not in f["evidence"]
    assert r["machine"]["free_cores"] == 2.0
    # enough free capacity: the same two busy agents are not "competing"
    [r2], _ = run([snap(NOW, procs, busy=6.0)])
    assert "cores_contested" not in rules_of(r2)
    assert [b["pid"] for b in r2["busy"]] == [200, 210]


def test_no_access_is_reported_as_such_not_healthy():
    procs = [host(), session(), proc(200, 100, "elevated.exe", NOW, access="denied")]
    procs[2].ppid = 100
    [r], _ = run([snap(NOW, procs)])
    # without a birth time the edge cannot be verified, so the process stays out of the agent tree, but coverage
    # names what the watchdog could not see
    assert r["coverage"]["no_access"] == 1
    [r2], _ = run([snap(NOW, [host(), session(), proc(200, 100, "x.exe", NOW - 5)])])
    assert r2["status"] == "ok"
    # an agent process itself without access: recognised by name, counted as no access, status partial
    denied_agent = w.Proc(120, 10, "claude.exe", access="denied")
    [r3], _ = run([snap(NOW, [host(), denied_agent])])
    assert r3["status"] == "partial" and r3["coverage"]["agent_tree_no_access"] == 1
    assert r3["agents"][0]["role"] == "unverified" and r3["findings"] == []


def test_memory_high_and_growth():
    big = proc(200, 100, "node.exe", NOW - 900, private=5 << 30)
    [r], _ = run([snap(NOW, [host(), session(), big])])
    assert rules_of(r, 200) == ["memory_high"]
    scans = [snap(NOW + i * 300, [host(), session(), proc(200, 100, "node.exe", NOW - 900,
                                                         private=(1 << 30) + i * (600 << 20))]) for i in range(4)]
    reports, _ = run(scans)
    assert "memory_growth" in rules_of(reports[-1], 200)
    assert "memory_growth" not in rules_of(reports[1], 200)  # 300 s of history only


def test_memory_growth_is_seen_at_the_default_watch_period():
    # 1 -> 3.3 GiB over 30 min without a dip, observed every 30 s (review W-P1)
    scans = [snap(NOW + i * 30, [host(), session(), proc(200, 100, "node.exe", NOW - 900,
                                                        private=(1 << 30) + i * (40 << 20))]) for i in range(61)]
    reports, state = run(scans)
    first = next(i for i, r in enumerate(reports) if "memory_growth" in rules_of(r, 200))
    assert 25 <= first <= 28  # 1 GiB of growth at 80 MiB/min: about 13 min after the start
    assert len(state["procs"][f"200:{tk(NOW - 900)}"]["mem"]) <= 16
    # a dip resets it: never decreasing is part of the rule
    dip = [snap(NOW + i * 30, [host(), session(), proc(200, 100, "node.exe", NOW - 900,
                                                      private=(1 << 30) + i * (40 << 20) - (900 << 20) * (i == 30))])
           for i in range(31)]
    assert "memory_growth" not in rules_of(run(dip)[0][-1], 200)


def test_child_accumulation_counts_idle_branches_not_busy_work():
    # Idle helpers older than 10 min pile up in steady steps: information (the session is alive, it may be
    # waiting on them on purpose). A shell waiting on a busy test run is not idle.
    scans = []
    for i in range(6):
        kids = [proc(1000 + j, 100, "node.exe", NOW - 3600) for j in range(5 + i * 6)]
        scans.append(snap(NOW + i * 120, [host(), session(), *kids]))
    reports, _ = run(scans)
    [f] = [f for f in reports[-1]["findings"] if f["rule"] == "child_accumulation"]
    assert (f["pid"], f["severity"], f["confidence"]) == (100, "info", "medium")
    assert f["evidence"]["series"][-1][1] == 35 and f["evidence"]["rises"] >= 3
    many = [proc(1000 + j, 100, "node.exe", NOW - 3600) for j in range(70)]
    [r], _ = run([snap(NOW, [host(), session(), *many])])
    assert [x["severity"] for x in r["findings"] if x["rule"] == "child_accumulation"] == ["info"]
    consoles = [proc(1000 + j, 100, "conhost.exe", NOW - 3600) for j in range(70)]  # console hosts: not branches
    [r], _ = run([snap(NOW, [host(), session(), *consoles])])
    assert "child_accumulation" not in rules_of(r)
    # 70 shells each waiting on a busy test worker, plus 70 young idle helpers: no accumulation
    busy = []
    for j in range(70):
        busy.append(proc(2000 + j, 100, "bash.exe", NOW - 3600))
        busy.append(proc(3000 + j, 2000 + j, "python.exe", NOW - 3500, 100.0, 0.9))
        busy.append(proc(4000 + j, 100, "conhost.exe", NOW - 60))
    [r2], _ = run([snap(NOW, [host(), session(), *busy])])
    assert "child_accumulation" not in rules_of(r2)
    assert r2["agents"][0]["descendants"] == 210


def test_idle_descendant_growth_is_seen_at_the_default_watch_period():
    # 5 -> 49 idle helpers over 5.5 min, scans every 30 s (review W-P2): growth vs the count >= 300 s old
    scans = []
    for i in range(12):
        kids = [proc(1000 + j, 100, "node.exe", NOW - 3600) for j in range(5 + 4 * i)]
        scans.append(snap(NOW + i * 30, [host(), session(), *kids]))
    reports, _ = run(scans)
    hits = [i for i, r in enumerate(reports) if "child_accumulation" in rules_of(r, 100)]
    assert hits and hits[0] == 10  # first scan with a kept count at least 300 s old
    [f] = [x for x in reports[hits[0]]["findings"] if x["rule"] == "child_accumulation"]
    assert f["severity"] == "info" and f["evidence"]["series"][0][1] == 5


def test_background_waits_of_a_live_session_are_not_accumulation():
    # Real shape 29.11 (re-review B3): the main session's subagents left 41 waiting bash shells, each with its own
    # conhost and a sleep child; they appeared in one jump (34 -> 56 counted processes before the fix).
    def shells(n):
        out = []
        for j in range(n):
            out += [proc(2000 + j, 100, "bash.exe", NOW - 3600), proc(3000 + j, 2000 + j, "conhost.exe", NOW - 3600),
                    proc(4000 + j, 2000 + j, "sleep.exe", NOW - 3500)]
        return out
    mcp = [proc(1000 + j, 100, "node.exe", NOW - 3600) for j in range(9)]
    scans = [snap(NOW + i * 30, [host(), session(), *mcp, *shells(25 if i < 12 else 41)]) for i in range(20)]
    reports, state = run(scans)
    assert all("child_accumulation" not in rules_of(r) for r in reports)  # one jump is not sustained growth
    key = f"100:{tk(NOW - 7200)}"
    assert state["procs"][key]["desc"][-1][1] == 9 + 41  # one branch per shell: conhost and sleep not counted


def test_repeated_alerts_are_deduplicated_until_cooldown_or_change():
    reports, state = run(busy_child_scans(io_grows=False))
    flags = [[x["new"] for x in r["findings"] if x["pid"] == 200] for r in reports]
    assert flags == [[], [], [], [True], [False]]  # alerted when the window reached 300 s, then held
    [f] = [f for f in reports[-1]["findings"] if f["pid"] == 200]
    def at(t, io=1000):
        return snap(t, [host(), session(), proc(200, 100, "python.exe", NOW - 60, 10 + 0.98 * (t - NOW), 0.98, io=io)])

    [r], state = run([at(NOW + 500)], state=state)
    [f2] = [f for f in r["findings"] if f["pid"] == 200]
    assert f2["new"] is False and f2["first_alerted_at"] == f["first_alerted_at"]
    assert "already reported" in w.format_text(r) and "no_observable_progress" in w.format_text(r, show_all=True)
    # after the cooldown it is new again
    [r3], state = run([at(NOW + 600)], state=state, rules=w.Rules(cooldown_s=0))
    assert [x["new"] for x in r3["findings"] if x["pid"] == 200] == [True]
    # a change of state (progress appears: another rule) is alerted at once
    [r4], state = run([at(NOW + 700, io=5000)], state=state)
    assert [(x["rule"], x["new"]) for x in r4["findings"] if x["pid"] == 200] == [("sustained_high_cpu", True)]


B64 = "dGhpcyBpcyBhIHNlY3JldC/rZXk+dmFsdWUrbW9yZQ=="
SECRET_CASES = {  # review probes watchdog-redaction-gaps (13) and redact_probe2 (33): command -> must not be visible
    "tool --token=tok777x": "tok777x",
    "curl -H X-Api-Key:hdr888y https://x": "hdr888y",
    "git clone https://user:tok999z@host.invalid/r.git": "tok999z",
    "git clone https://TOKENASUSER123456@host.invalid/r.git": "TOKENASUSER123456",
    "curl https://h.invalid/x?key=qk12345&sig=SIGSIG0987": "qk12345",
    "curl https://h.invalid/blob?sv=2024&sig=AzSasSig%2Babc123": "AzSasSig",
    "tool --data " + B64: "dGhpcyBpcyBhIHNlY3JldC",
    "tool " + B64: "dGhpcyBpcyBhIHNlY3JldC",
    "tool " + B64.rstrip("="): "dGhpcyBpcyBhIHNlY3JldC",  # base64 without padding: has '/' but is no path
    "msbuild /p:Password=msb111pw x.sln": "msb111pw",
    "net use \\\\srv\\share Pw0rd!net /user:dom\\u": "Pw0rd!net",
    "runas /user:x /savecred cmd /p:pw222run": "pw222run",
    'tool --header="X-Api-Key: hdr333quoted" x': "hdr333quoted",
    'cmd.exe /e:ON /v:OFF /d /c "deploy --pass cmdc444pw"': "cmdc444pw",
    'cmd /d /s /c "set T=abc && deploy hunter8"': "hunter8",
    'bash -lc "deploy --pass bashlc555pw"': "bashlc555pw",
    'sh -ec "export T=sh556pw"': "sh556pw",
    'tool --header="Authorization: Bearer brr444quoted12345"': "brr444quoted12345",
    "psql postgresql://u:pgpw555@h/db": "pgpw555",
    "tool -password:pwcolon666": "pwcolon666",
    "tool /password pwslash777": "pwslash777",
    "docker run -e DB_PASSWORD=dock888 img": "dock888",
    "python -c \"import os; os.environ['T']='pyc999secret'\"": "pyc999secret",
    "pwsh -NoProfile -EncodedCommand ZQBjAGgAbwAgAHMAZQBjAHIAZQB0AA==": "ZQBjAGgAbwAgAHMAZQBjAHIAZQB0AA",
    'node -e "fetch(u,{headers:{k:\'nodee777\'}})"': "nodee777",
    "curl -u admin:hunter2pass https://x": "hunter2pass",
    "tool --pass hunter3pass": "hunter3pass",
    "tool --db-pw hunter4pass": "hunter4pass",
    "ANTHROPIC_KEY=fakeanthropic999 x": "fakeanthropic999",
    "mysql -phunter5pass": "hunter5pass",
    "tool --key abcdef123456": "abcdef123456",
    'curl -H "Cookie: sid=cookie12345"': "cookie12345",
    "git clone https://user:urlpw999@example.invalid/x": "urlpw999",
    'curl -H "X-Api-Key: fakeheader777"': "fakeheader777",
    "tool --client_secret csecret555": "csecret555",
    "tool --api-key sk-ant-FAKEFAKEFAKEFAKEFAKE1234": "FAKEFAKEFAKE",
    'curl -H "Authorization: Bearer FAKEBEARERTOKEN12345"': "FAKEBEARERTOKEN12345",
    "set OPENAI_API_KEY=abc123def && run": "abc123def",
    'cmd /c "curl http://x?k=1" hunter6longopaquetoken0': "hunter6longopaquetoken0",
    "plink root:hunter7pass host": "hunter7pass",  # credentials as a plain argument
}


def test_command_shows_program_and_option_names_but_no_values():
    leaked = {c: w.safe_command(c) for c, secret in SECRET_CASES.items() if secret in (w.safe_command(c) or "")}
    assert leaked == {}
    # what stays readable: program, option names, module, script and file paths, pytest node ids
    assert w.safe_command("python -m pytest tests/x.py::test_y -n 8 -q") == "python -m pytest tests/x.py::test_y -n 8 -q"
    assert w.safe_command('"C:/Git/bash.exe" C:/Temp/claude/1/s/scratchpad/watch.sh') == \
        '"C:/Git/bash.exe" C:/Temp/claude/1/s/scratchpad/watch.sh'
    assert w.safe_command("bash /e/work/x/watch.sh") == "bash /e/work/x/watch.sh"  # a git-bash path
    assert w.safe_command('pwsh -NoProfile -File E:/x/run.ps1 -Command "secret stuff"') == \
        "pwsh -NoProfile -File E:/x/run.ps1 -Command <script>"
    # how Codex starts every child: the script after /c is hidden whole
    assert w.safe_command('cmd.exe /e:ON /v:OFF /d /c "deploy --pass x"') == "cmd.exe /e:<value> /v:<value> /d /c <script>"
    assert w.safe_command('bash -lc "sleep 100"') == "bash -lc <script>"
    assert w.safe_command("git clone https://T0KEN@h.invalid/r.git") == "git clone https://<value>@h.invalid/r.git"
    assert w.safe_command("node a.js --port 8080 --flag=v1 -x") == "node a.js --port <value> --flag=<value> -x"
    long = "prog " + " ".join(f"a{i}" for i in range(40))
    assert w.safe_command(long).endswith("a15 ...")


def test_command_line_secrets_are_redacted_and_not_stored(tmp_path):
    secret = "ghp_" + "A" * 36
    scans = busy_child_scans(io_grows=False)
    for s in scans:
        s.procs[200].cmdline = f"python tool.py --token {secret} --password=hunter22"
    reports, state = run(scans)
    [f] = [f for f in reports[-1]["findings"] if f["pid"] == 200]
    assert secret not in f["command"] and "hunter22" not in f["command"] and "<redacted>" in f["command"]
    blob = json.dumps(state)
    assert secret not in blob and "tool.py" not in blob  # no command lines in the history file


def test_restart_keeps_history_and_a_reboot_resets_it(tmp_path):
    path = tmp_path / "watchdog" / "state.json"
    scans = busy_child_scans(io_grows=False)
    reports = [w.scan(source=Fake(s), state_path=path) for s in scans]  # each scan is a fresh "process"
    assert rules_of(reports[-1], 200) == ["no_observable_progress"]
    assert reports[-1]["history"]["scans"] == len(scans) and path.is_file()
    rebooted = snap(scans[-1].wall + 60, scans[-1].procs.values(), boot=NOW + 10)
    r = w.scan(source=Fake(rebooted), state_path=path)
    assert r["history"]["reset"] == "the computer restarted since the last scan" and rules_of(r, 200) == []
    path.write_text("{broken", encoding="utf-8")
    r = w.scan(source=Fake(snap(NOW, [host()])), state_path=path)
    assert "unreadable" in r["history"]["reset"]
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == w.STATE_SCHEMA


def test_cpu_uses_each_process_own_read_moments():
    # Re-review B2: on a loaded machine the second pass over ~700 processes takes seconds; a process read late in
    # it must not look faster. Here the scan interval is 1.0 s but this process was read 1.6 s apart.
    p = proc(200, 100, "python.exe", NOW - 60, cpu_s=100.0, rate=0.0)
    p.t0, p.t1 = NOW - 1.6, NOW
    p.cpu0 = p.cpu1 - int(0.96 * 1.6 * 1e7)
    [r], _ = run([snap(NOW, [host(), session(), p])])
    [b] = [b for b in r["busy"] if b["pid"] == 200]
    assert b["cores"] == 0.96
    # an impossible delta (clock trouble) is capped at the machine's logical CPU count
    q = proc(201, 100, "python.exe", NOW - 60, cpu_s=500.0, rate=0.0)
    q.t0, q.t1 = NOW - 0.01, NOW
    q.cpu0 = q.cpu1 - int(300 * 1e7)
    [r2], _ = run([snap(NOW, [host(), session(), q], cpus=16)])
    assert [b["cores"] for b in r2["busy"] if b["pid"] == 201] == [16.0]


@pytest.mark.skipif(sys.platform != "win32", reason="the process source is implemented for Windows")
def test_real_source_slow_second_pass_does_not_inflate_cpu(monkeypatch):
    # One busy-looping child of ours is read 1.5 s late in the second pass: still about one core, not 3-4.
    python = getattr(sys, "_base_executable", sys.executable)
    spin = subprocess.Popen([python, "-c", "import time\nend = time.time() + 30\nwhile time.time() < end: pass"])
    src = w.WinSource()
    real_alive = src._alive
    slow = {"done": False}

    def late(h):
        if not slow["done"] and h == src._handles.get(spin.pid):
            slow["done"] = True
            time.sleep(1.5)
        return real_alive(h)

    monkeypatch.setattr(src, "_alive", late)
    try:
        time.sleep(0.3)
        snapshot = src.snapshot(0.3)
    finally:
        src.close()
        spin.kill()
        spin.wait(10)
    p = snapshot.procs[spin.pid]
    assert slow["done"] and p.t1 - p.t0 >= 1.5
    [r], _ = run([snapshot])
    [b] = [b for b in r["busy"] if b["pid"] == spin.pid]
    assert 0.5 <= b["cores"] <= 1.2


def test_failed_scan_keeps_the_history(tmp_path):
    # review W-P3: a scan without the process list must not erase verified parent edges
    path = tmp_path / "watchdog" / "state.json"
    pwsh = proc(150, 100, "pwsh.exe", NOW - 600)
    child = proc(200, 150, "python.exe", NOW - 500)
    w.scan(source=Fake(snap(NOW, [host(), session(), pwsh, child])), state_path=path)
    broken = w.Snapshot(NOW + 10, 0.0, 16, {}, status="error", error="the process list is not available")
    r = w.scan(source=Fake(broken), state_path=path)
    assert r["status"] == "error" and r["findings"] == []
    assert len(json.loads(path.read_text(encoding="utf-8"))["procs"]) == 3  # session, shell, child
    w.scan(source=Fake(snap(NOW + 20, [host(), session(), child])), state_path=path)  # parent gone: noticed
    r = w.scan(source=Fake(snap(NOW + 60, [host(), session(), child])), state_path=path)
    assert [(f["rule"], f["pid"]) for f in r["findings"]] == [("orphan", 200)]


def test_state_with_unexpected_values_starts_again(tmp_path):
    path = tmp_path / "watchdog" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": w.STATE_SCHEMA, "last_scan": "x", "alerts": {"machine:x": 1},
                                "procs": {"1:2": 5}}), encoding="utf-8")
    r = w.scan(source=Fake(snap(NOW, [host(), session()])), state_path=path)
    assert r["status"] == "ok" and "unexpected values (last_scan)" in r["history"]["reset"]
    assert "analysis_error" not in r
    assert json.loads(path.read_text(encoding="utf-8"))["scans"] == 1


def test_analysis_defect_is_reported_and_keeps_the_history(tmp_path, monkeypatch):
    path = tmp_path / "watchdog" / "state.json"
    w.scan(source=Fake(snap(NOW, [host(), session(), proc(200, 100, "node.exe", NOW - 60)])), state_path=path)
    before = path.read_text(encoding="utf-8")

    calls = {"n": 0}

    def once(cmdline):  # a defect that strikes the run with history; the retry without history passes
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("defect in a rule")

    monkeypatch.setattr(w, "session_of", once)
    r = w.scan(source=Fake(snap(NOW + 30, [host(), session(), proc(200, 100, "node.exe", NOW - 60)])), state_path=path)
    assert r["status"] == "partial" and r["analysis_error"].startswith("RuntimeError: defect in a rule (watchdog.py:")
    assert path.read_text(encoding="utf-8") == before  # the history is kept, not silently restarted
    assert r["agents"] and r["history"]["reset"] is None


def test_contested_cores_keeps_one_id_as_the_number_of_sessions_changes():
    def scan_with(n):
        agents = [session(100 + k * 10, cwd=f"E:\\p{k}", cmdline=CLAUDE) for k in range(n)]
        kids = [proc(500 + k, 100 + k * 10, "python.exe", NOW - 50, 50, 1.0) for k in range(n)]
        return [host(), *agents, *kids]
    reports, _ = run([snap(NOW + i, scan_with(n), busy=15.0) for i, n in enumerate((2, 3, 2))])
    flags = [[f["new"] for f in r["findings"] if f["rule"] == "cores_contested"] for r in reports]
    assert flags == [[True], [False], [False]]


def test_exact_receipt_recovers_detached_instances_without_pid_reuse_or_cross_scope(tmp_path):
    home, foreign = str(tmp_path / "home"), str(tmp_path / "foreign")
    leader = proc(501, 4242, "python.exe", NOW - 500)
    child = proc(502, 4243, "node.exe", NOW - 400)
    wrong_birth = proc(503, 4244, "python.exe", NOW - 30)
    other = proc(504, 4245, "python.exe", NOW - 30)
    match = {"status": "matched", "receipt_id": 17, "worktree": home, "project": w.project_id(home),
             "client": "codex", "session": "authorized-session", "surface": "codex-cli", "detached": True}
    pairs = {
        (leader.pid, leader.created): {**match, "process_role": "runner"},
        (child.pid, child.created): {**match, "process_role": "child"},
        (wrong_birth.pid, wrong_birth.created - 1): {**match, "receipt_id": 18},
        (other.pid, other.created): {**match, "receipt_id": 19, "worktree": foreign, "project": w.project_id(foreign),
                                     "session": "hidden-session"},
    }
    r, state = w.analyze(snap(NOW, [host(), leader, child, wrong_birth, other]), None, project=home,
                         receipt_lookup=lambda pid, ticks: pairs.get((pid, ticks), {"status": "unknown"}))
    assert [(m["pid"], m["process_role"]) for m in r["receipt_matches"]] == [(501, "runner"), (502, "child")]
    assert all(m["session"] == "authorized-session" and m["detached"] is True for m in r["receipt_matches"])
    assert set(state["procs"]) == {f"501:{leader.created}", f"502:{child.created}"}
    assert "hidden-session" not in json.dumps([r, state])
    assert not r["findings"]


def test_project_scope_uses_one_attribution_and_exposes_only_aggregate_pressure(tmp_path):
    own, foreign = tmp_path / "own", tmp_path / "own" / "private-project"
    for root in (own, foreign):
        (root / ".git").mkdir(parents=True)
    from_a = session(100, cwd=str(own))
    from_b = session(110, cwd=str(foreign), cmdline="claude.exe --session-id=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    a_task = proc(200, 100, "python.exe", NOW - 50, 100, 1.5, private=5 << 30,
                  cwd=str(own), cmdline="python /private/path.py")
    b_task = proc(210, 100, "foreign-worker.exe", NOW - 50, 100, 2.0, private=5 << 30,
                  cwd=str(foreign), cmdline="worker /only-foreign/path.py")
    b_other = proc(211, 110, "node.exe", NOW - 40, 80, 1.0, cwd=str(foreign))
    unknown = proc(220, 10, "unknown-worker.exe", NOW - 35, 80, 1.1, cwd=str(tmp_path))
    ignored = own / "Temp" / "nested"
    ignored.mkdir(parents=True)
    (ignored / "pyproject.toml").write_text("[project]\nname='unrelated'\n", encoding="utf-8")
    (own / ".gitignore").write_text("/Temp/\n", encoding="utf-8")
    uncertain = proc(230, 100, "unverified-child.exe", NOW - 45, 90, 2.0, cwd=str(ignored), private=5 << 30)
    ps = [host(), from_a, from_b, a_task, b_task, b_other, unknown, uncertain]
    r, state = w.analyze(snap(NOW, ps, busy=15), None, project=str(own))
    assert [a["pid"] for a in r["agents"]] == [100] and r["agents"][0]["descendants"] == 1
    assert [(b["pid"], b["project"]) for b in r["busy"]] == [(200, str(own))]
    f, pressure = (next(f for f in r["findings"] if f["rule"] == rule) for rule in ("memory_high", "cores_contested"))
    assert (f["pid"], f["in_project"], f["project"], f["command"]) == (200, True, str(own), "python.exe")
    assert pressure["in_project"] is None and pressure["evidence"]["busy_agent_groups"] == 2
    assert not r["coverage"]["agent_tree_no_access_sample"] and not r["coverage"]["parent_ended_unattributed_sample"]
    assert state["procs"][f"100:{from_a.created}"]["kids"] == [f"200:{a_task.created}"]
    assert w.project_of(str(ignored)) is None
    dump = json.dumps([r, state])
    for value in (foreign.name, "aaaaaaaa-aaaa", "foreign-worker.exe", "unknown-worker.exe", "private/path.py",
                  f"210:{b_task.created}", f"230:{uncertain.created}", "unverified-child.exe"):
        assert value not in dump
    rb, _ = w.analyze(snap(NOW, ps, busy=4), None, project=str(foreign))
    assert "cores_contested" not in rules_of(rb)
    [b] = [b for b in rb["busy"] if b["pid"] == 210]
    [fb] = rb["findings"]
    assert b["project"] == fb["project"] == str(foreign) and fb["ppid"] is None
    assert fb["session"] == "unknown"


def test_an_existing_working_directory_without_a_git_marker_is_unknown(tmp_path, monkeypatch):
    # The scratch area itself can be inside the AIEFFICIENCY repository on some runners.
    exists = type(tmp_path).exists
    monkeypatch.setattr(type(tmp_path), "exists", lambda path: path.name != ".git" and exists(path))
    assert w.project_of(str(tmp_path)) is None
    [report], _ = run([snap(NOW, [host(), session(cwd=str(tmp_path))])])
    assert report["agents"][0]["project"] == "unknown"


def test_losing_parent_access_does_not_prove_exit_and_a_reused_pid_starts_again():
    parent = session()
    child = proc(200, parent.pid, "python.exe", NOW - 500)
    blocked = w.Proc(parent.pid, parent.ppid, parent.name, access="denied")
    observations = [
        snap(NOW, [host(), parent, child]),
        snap(NOW + 50, [host(), blocked, child]),
        snap(NOW + 100, [host(), blocked, child]),
        snap(NOW + 150, [host(), parent, child]),
        snap(NOW + 200, [host(), session(parent.pid, born=NOW + 180), child]),
        snap(NOW + 240, [host(), session(parent.pid, born=NOW + 180), child]),
    ]
    reports, state = run(observations)
    assert [r["status"] for r in reports[:4]] == ["ok", "partial", "partial", "ok"]
    assert all(not r["findings"] for r in reports[:5])
    [f] = reports[-1]["findings"]
    assert (f["rule"], f["severity"], f["pid"]) == ("outlived_session", "info", child.pid)
    assert state["procs"][f"{child.pid}:{child.created}"]["owner"] == f"{parent.pid}:{parent.created}"
    assert state["procs"][f"{parent.pid}:{tk(NOW + 180)}"]["first"] == NOW + 200


def test_expected_progress_distinguishes_advancing_quiet_and_blocked_work():
    scans = busy_child_scans(io_grows=False)
    for observation in scans:
        observation.procs[200].progress = w.Progress("test_step", observation.wall - 3, 10)
    reports, _ = run(scans)
    [working] = reports[-1]["findings"]
    assert (working["rule"], working["severity"]) == ("sustained_high_cpu", "info")
    assert working["evidence"]["progress"]["source"] == "test_step"

    # A missed independent heartbeat can signal a blocked worker even with low CPU.
    task = proc(200, 100, "python.exe", NOW - 100, rate=0.0)
    task.progress = w.Progress("heartbeat", NOW - 10, 10)
    [r], state = run([snap(NOW, [host(), session(), task])])
    assert not r["findings"]
    [late], _ = run([snap(NOW + 1, [host(), session(), task])], state=state)
    [f] = late["findings"]
    assert (f["pid"], f["rule"], f["severity"], f["evidence"]["late_s"]) == (200, "no_observable_progress", "warn", 1)
    task.progress = w.Progress("heartbeat", NOW - 101, 10)  # witness is older than this process instance
    [r2], _ = run([snap(NOW + 2, [host(), session(), task])], state=state)
    assert not r2["findings"]


def test_consumers_do_not_share_alert_history(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "watchdog_dir", lambda: tmp_path)
    (tmp_path / ".git").mkdir()
    own = str(tmp_path)
    parent = session(cwd=own)
    task = proc(200, 100, "python.exe", NOW - 50, cwd=own, private=5 << 30)

    def scan(at, project=own, consumer="scan", use_state=True):
        return w.scan(source=Fake(snap(at, [host(), parent, task])), project=project, consumer=consumer,
                      use_state=use_state)

    assert scan(NOW)["findings"][0]["new"]
    assert not scan(NOW + 1)["findings"][0]["new"]
    assert scan(NOW + 2, consumer="watch")["findings"][0]["new"]
    assert scan(NOW + 3, project=None)["findings"][0]["new"]
    missing_scope = str(tmp_path / "other")
    assert scan(NOW + 4, project=missing_scope, use_state=False)["history"]["scans"] == 1
    assert not w.findings_path(missing_scope, consumer="scan").parent.exists()
    assert w.findings_path().parent != w.findings_path(own).parent


def test_concurrent_scan_cannot_overwrite_newer_state_and_replace_retries(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    started, publish = Event(), Event()

    class Delayed(Fake):
        def snapshot(self, interval_s):
            started.set()
            assert publish.wait(5)
            return super().snapshot(interval_s)

    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(w.scan, source=Delayed(snap(NOW, [host(), session()])), state_path=path)
        assert started.wait(5)
        try:
            w.scan(source=Fake(snap(NOW + 10, [host(), session()])), state_path=path)
        finally:
            publish.set()
        assert old.result(5)["history"]["save_error"] == "a newer scan was already stored"
    assert json.loads(path.read_text(encoding="utf-8"))["last_scan"] == NOW + 10
    replace = os.replace
    attempts = []

    def share_violation(src, dst):
        attempts.append(src)
        if len(attempts) == 1:
            raise PermissionError("simulated concurrent reader")
        return replace(src, dst)

    monkeypatch.setattr(w.os, "replace", share_violation)
    r = w.scan(source=Fake(snap(NOW + 20, [host(), session()])), state_path=path)
    assert "save_error" not in r["history"] and len(attempts) == 2
    assert json.loads(path.read_text(encoding="utf-8"))["last_scan"] == NOW + 20
    assert not list(tmp_path.glob("*.tmp"))

    def still_busy(src, dst):
        raise PermissionError("simulated persistent deny")

    monkeypatch.setattr(w.os, "replace", still_busy)
    r = w.scan(source=Fake(snap(NOW + 30, [host(), session()])), state_path=path)
    assert "history write failed" in r["history"]["save_error"]
    assert json.loads(path.read_text(encoding="utf-8"))["last_scan"] == NOW + 20
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(sys.platform != "win32", reason="the process source is implemented for Windows")
def test_real_source_rejects_a_process_born_after_the_list(monkeypatch):
    # M02: a PID that names a process born after the process list was taken is not the listed process
    src = w.WinSource()
    monkeypatch.setattr(src, "_now_ticks", lambda: 0)  # "the list was taken before every process was born"
    try:
        snapshot = src.snapshot(0.0)
    finally:
        src.close()
    assert snapshot.procs[os.getpid()].access == "gone" and snapshot.procs[os.getpid()].created is None
    src = w.WinSource()
    try:
        assert src.snapshot(0.0).procs[os.getpid()].access == "ok"  # control: the real list time
    finally:
        src.close()


@pytest.mark.skipif(sys.platform != "win32", reason="the process source is implemented for Windows")
def test_real_source_reads_a_working_folder_only_for_the_same_birth():
    # M03: the working folder is read through a new handle; a different birth means the PID was reused
    src = w.WinSource()
    try:
        src.snapshot(0.0)
        assert os.path.normcase(src._cwd(os.getpid()).rstrip("\\")) == os.path.normcase(os.getcwd().rstrip("\\"))
        src._created[os.getpid()] += 1
        assert src._cwd(os.getpid()) is None
    finally:
        src.close()


def test_state_is_bounded_and_drops_gone_processes():
    procs = [host(), session()] + [proc(1000 + j, 100, "node.exe", NOW - 10) for j in range(50)]
    [_], state = run([snap(NOW, procs)], rules=w.Rules(max_state_entries=20))
    assert len(state["procs"]) == 20
    [_], state = run([snap(NOW + 10, [host(), session()])], state=state)
    assert list(state["procs"]) == [f"100:{tk(NOW - 7200)}"]


def test_unsupported_platform_reports_honestly(monkeypatch, tmp_path):
    monkeypatch.setattr(w, "IS_WIN", False)
    r = w.scan(state_path=tmp_path / "s.json")
    assert r["status"] == "unsupported" and r["findings"] == [] and not (tmp_path / "s.json").exists()
    assert "Windows only" in w.format_text(r)


def test_cli_scan_json_contract():
    from conftest import ENTRY

    out = subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "watchdog", "scan", "--json", "--no-state",
                          "--interval", "0.2"], capture_output=True, text=True, timeout=60, env=os.environ, check=False)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout)
    assert r["schema"] == "aieff.watchdog/1" and r["observe_only"] is True
    for key in ("status", "scanned_at", "history", "machine", "coverage", "agents", "busy", "findings", "cost"):
        assert key in r
    bad = subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "watchdog", "scan", "--interval", "99"],
                         capture_output=True, text=True, timeout=60, check=False)
    assert bad.returncode == 2 and "--interval" in bad.stderr


# --- real processes (Windows) --------------------------------------------------------------------------------

FAKE_AGENT = """
import subprocess, sys, time
py = sys.executable
busy = subprocess.Popen([py, "-c", "import time\\nend = time.time() + 40\\nwhile time.time() < end: pass"])
idle = subprocess.Popen([py, "-c", "import time; time.sleep(40)"])
print(busy.pid, idle.pid, flush=True)
time.sleep(60)
"""
MARKER = "f33-fake-agent-marker"


@pytest.mark.skipif(sys.platform != "win32", reason="the process source is implemented for Windows")
def test_real_processes_measured_attributed_and_orphan_seen(monkeypatch, tmp_path):
    # Our own fake "agent" (recognised by a marker) starts a busy and an idle child. We end only the fake agent;
    # its children (ours too, self-expiring after 40 s) must then appear as having outlived their session.
    real_classify = w.classify
    monkeypatch.setattr(w, "_CANDIDATES", w._CANDIDATES | {"python.exe"})
    monkeypatch.setattr(w, "classify", lambda n, i, c: ("claude", "session") if c and MARKER in c else
                        real_classify(n, i, c))
    python = getattr(sys, "_base_executable", sys.executable)  # not the venv launcher: it adds a process
    (tmp_path / ".git").mkdir()
    agent = subprocess.Popen([python, "-c", FAKE_AGENT, MARKER], stdout=subprocess.PIPE, text=True, cwd=tmp_path)
    from aiefficiency import procwin

    kids = []
    try:
        busy_pid, idle_pid = (int(x) for x in agent.stdout.readline().split())
        kids = [(pid, procwin.created_of(pid)) for pid in (busy_pid, idle_pid)]
        time.sleep(0.5)
        path = tmp_path / "state.json"
        r1 = w.scan(1.0, state_path=path)
        mine = [a for a in r1["agents"] if a["pid"] == agent.pid]
        assert mine and mine[0]["descendants"] == 2 and mine[0]["project"] == str(tmp_path)
        busy = {b["pid"]: b for b in r1["busy"]}
        assert busy_pid in busy and busy[busy_pid]["cores"] >= 0.5 and busy[busy_pid]["agent"] == "claude"
        assert idle_pid not in busy
        assert r1["cost"]["cpu_s"] < 1.0
        agent.kill()  # the fake agent only; Windows leaves its children running
        agent.wait(10)
        r2 = w.scan(0.2, state_path=path, rules=w.Rules(orphan_grace_s=0.0))
        found = [f for f in r2["findings"] if f["rule"] == "outlived_session"]
        assert {f["pid"] for f in found} == {busy_pid, idle_pid}
        assert all(f["agent"] == "claude" and f["project"] == str(tmp_path) for f in found)
    finally:
        if agent.poll() is None:
            agent.kill()
        for pid, created in kids:  # only the processes this test started (birth time checked)
            procwin.terminate(pid, created)

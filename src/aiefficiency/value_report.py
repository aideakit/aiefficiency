"""Value summary report (`aieff report --value --days N`).

Aggregates only already-recorded local data (read-only SQLite, errors.log, launcher-errors.log,
rules/agent_rules_block.md). No new services, background collectors, or databases.
Separates measured in-process hook timings, sampled fast-path exits, and estimated process starts,
and splits real work projects from AIEFFICIENCY self-work and test or demo copies ("stands").
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import time
from pathlib import Path

from . import events, install, paths
from .screen import sample_weight

# Python startup before hook._run, measured on the author's bench for 1.9.9 (an ordinary command's whole hook
# process ~28 ms; ~38 ms up to 1.9.8), and the extra model turn per held repeat (~10 s).
STAND_STARTUP_MS = 28.0
STAND_STARTUP_SOURCE = ("bench of release 1.9.9 on the author's machine: an ordinary command's hook process ~28 ms "
                        "(~38 ms up to 1.9.8)")
HOLD_TURN_COST_S = 10.0
RULES_LIMIT_CHARS = 3000

GROUPS = ("work_projects", "aiefficiency", "stands_and_demos", "unmapped")
_HOOK_EVENTS = ("pre", "post", "postfail", "sessionstart", "subagentstart", "compact")
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\b")
_STAND_MARKERS = (
    "/claudetemp/",
    "aieff-e2e-demo",
    "/pytest-tmp/",
    "/mini-room/",
    "show-your-agent",
    "/appdata/local/temp/",
    "/temp/bench-",
    "/aieff-doctor-",
    "/aieff-mech",
)


def classify_project(root: str | None) -> str:
    """Split project roots into work_projects, aiefficiency, stands_and_demos, or unmapped."""
    if not root or not isinstance(root, str):
        return "unmapped"
    norm = root.replace("\\", "/").casefold().strip()
    if not norm:
        return "unmapped"
    padded = "/" + norm.strip("/") + "/"
    if any(marker in padded for marker in _STAND_MARKERS):
        return "stands_and_demos"
    parts = [p for p in norm.split("/") if p]
    if any(p == "aiefficiency" or p.startswith("aiefficiency-") for p in parts):
        return "aiefficiency"
    return "work_projects"


def _is_shell_tool(tool: str | None) -> bool:
    if not tool:
        return True  # legacy rows without tool name on pre/post/postfail were shell hooks
    return tool.casefold() in events.SHELL_TOOLS


def _pct(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(len(sorted_vals) * p) - 1))
    return sorted_vals[idx]


def _has_table(con, name: str) -> bool:
    row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _project_root_map(con) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for base in (paths.HOME, paths.REPO):
        base_str = str(base)
        mapping.setdefault(paths.project_id(base_str), base_str)
    if con is None:
        return mapping
    for sql in (
        "SELECT DISTINCT project, root FROM runs WHERE project IS NOT NULL AND root IS NOT NULL",
        "SELECT DISTINCT project, root FROM slot_runs WHERE project IS NOT NULL AND root IS NOT NULL"
        if _has_table(con, "slot_runs") else "",
    ):
        if not sql:
            continue
        for row in con.execute(sql):
            mapping.setdefault(row["project"], row["root"])
    return mapping


def _empty_bucket() -> dict:
    return {
        "measured": {},         # event -> [ms]
        "measured_shell_pre": 0,
        "measured_shell_post": 0,
        "sampled": {},          # event -> [(ms, weight)]
        "sampled_shell_pre": 0,
        "sampled_shell_post": 0,
        "holds_shown": 0,
        "holds_overridden": 0,
        "holds_saved_ms": 0.0,
        "reuse_count": 0,
        "reuse_saved_ms": 0.0,
        "join_count": 0,
        "join_saved_ms": 0.0,
        "start_count": 0,
        "force_count": 0,
        "outcomes": {
            "aieff_run": {"total": 0, "pass": 0, "fail": 0, "unknown": 0, "other": 0},
            "hook_direct": {"total": 0, "pass": 0, "fail": 0, "unknown": 0, "other": 0},
        },
        "slot_runs": [],
        "cards": {
            "sessionstart": [],
            "subagentstart": [],
        },
    }


def _finalize_hooks(b: dict, startup_ms: float) -> dict:
    all_measured: list[float] = []
    by_event = {}
    for ev, vals in sorted(b["measured"].items()):
        s = sorted(vals)
        all_measured.extend(s)
        by_event[ev] = {
            "calls": len(s),
            "minutes": round(sum(s) / 60_000, 3),
            "p50_ms": round(statistics.median(s), 1),
            "p95_ms": round(_pct(s, 0.95) or 0.0, 1),
        }
    all_measured.sort()
    measured_calls = len(all_measured)
    measured_shell = b["measured_shell_pre"] + b["measured_shell_post"]
    measured_min = sum(all_measured) / 60_000

    sampled_vals: list[float] = []
    sampled_calls = 0
    sampled_ms_weighted = 0.0
    sampled_by_event = {}
    for ev, items in sorted(b["sampled"].items()):
        vals = sorted(ms for ms, _ in items)
        est_calls = sum(w for _, w in items)
        est_ms = sum(ms * w for ms, w in items)
        sampled_vals.extend(vals)
        sampled_calls += est_calls
        sampled_ms_weighted += est_ms
        sampled_by_event[ev] = {
            "samples": len(vals),
            "estimated_calls": est_calls,
            "estimated_minutes": round(est_ms / 60_000, 3),
            "p50_ms": round(statistics.median(vals), 1),
            "p95_ms": round(_pct(vals, 0.95) or 0.0, 1),
        }
    sampled_vals.sort()
    sampled_shell = b["sampled_shell_pre"] + b["sampled_shell_post"]
    sampled_min = sampled_ms_weighted / 60_000

    total_hook_calls = measured_calls + sampled_calls
    launch_min = (total_hook_calls * startup_ms) / 60_000
    combined_min = measured_min + sampled_min + launch_min
    # max(pre, post) across shell tools handles both 1.8.9+ (both pre and post sampled) and pre-1.8.9 windows.
    est_shell_cmds = float(max(b["measured_shell_pre"] + b["sampled_shell_pre"],
                               b["measured_shell_post"] + b["sampled_shell_post"]))

    return {
        "measured_in_process": {
            "calls": measured_calls,
            "shell_calls": measured_shell,
            "minutes": round(measured_min, 2),
            "p50_ms": round(statistics.median(all_measured), 1) if all_measured else None,
            "p95_ms": round(_pct(all_measured, 0.95) or 0.0, 1) if all_measured else None,
            "by_event": by_event,
            "basis": "measured_in_process",
        },
        "sampled_early_exits": {
            "samples": len(sampled_vals),
            "estimated_calls": sampled_calls,
            "estimated_shell_calls": sampled_shell,
            "estimated_minutes": round(sampled_min, 2),
            "p50_ms": round(statistics.median(sampled_vals), 1) if sampled_vals else None,
            "p95_ms": round(_pct(sampled_vals, 0.95) or 0.0, 1) if sampled_vals else None,
            "by_event": sampled_by_event,
            "basis": "sampled_estimate",
            "estimate": True,
        },
        "process_launches_stand_estimate": {
            "total_hook_calls": total_hook_calls,
            "stand_startup_ms": startup_ms,
            "stand_source": STAND_STARTUP_SOURCE,
            "estimated_minutes": round(launch_min, 2),
            "basis": "stand_estimate",
            "estimate": True,
        },
        "combined_estimate": {
            "total_minutes": round(combined_min, 2),
            "estimated_shell_commands": round(est_shell_cmds, 1),
            "minutes_per_1000_shell_commands": round(combined_min * 1000 / est_shell_cmds, 2) if est_shell_cmds > 0 else None,
            "minutes_per_1000_hook_calls": round(combined_min * 1000 / total_hook_calls, 2) if total_hook_calls > 0 else None,
            "basis": "combined_estimate",
            "note": "estimated_shell_commands = max(shell_pre, shell_post) across measured + sampled shell hooks",
        },
    }


def _finalize_savings(b: dict) -> dict:
    total_holds = b["holds_shown"] + b["holds_overridden"]
    gross_hold_s = b["holds_saved_ms"] / 1000.0
    turn_deduction_s = total_holds * HOLD_TURN_COST_S
    net_hold_s = gross_hold_s - turn_deduction_s
    reuse_s = b["reuse_saved_ms"] / 1000.0
    join_s = b["join_saved_ms"] / 1000.0
    combined_net_s = net_hold_s + reuse_s + join_s
    return {
        "rerun_holds": {
            "shown_without_override": b["holds_shown"],
            "overridden": b["holds_overridden"],
            "total_holds": total_holds,
            "gross_saved_s": round(gross_hold_s, 1),
            "turn_cost_per_hold_s": HOLD_TURN_COST_S,
            "turn_deduction_s": round(turn_deduction_s, 1),
            "net_saved_s": round(net_hold_s, 1),
            "basis": "estimate_with_10s_turn_deduction",
        },
        "ready_receipts": {
            "reuse_count": b["reuse_count"],
            "reuse_saved_s": round(reuse_s, 1),
            "join_count": b["join_count"],
            "join_saved_s": round(join_s, 1),
            "start_count": b["start_count"],
            "force_count": b["force_count"],
            "basis": "earlier_run_duration_sum",
        },
        "combined_net_saved_s": round(combined_net_s, 1),
        "combined_net_saved_min": round(combined_net_s / 60.0, 2),
    }


def _finalize_outcomes(b: dict) -> dict:
    out = {}
    for src in ("aieff_run", "hook_direct"):
        o = dict(b["outcomes"][src])
        o["unknown_pct"] = round(100.0 * o["unknown"] / o["total"], 1) if o["total"] else None
        out[src] = o
    return out


def _finalize_slot(b: dict) -> dict:
    rows = b["slot_runs"]
    bypass_by_reason: dict[str, int] = {}
    ran_main = ran_side = bypass = timeout = interrupted = promoted = 0
    waits_all: list[float] = []
    waits_nonzero: list[float] = []
    hold_s = 0.0
    for r in rows:
        outcome = r["outcome"] or ""
        lane = r["lane"] or "none"
        if outcome == "ran":
            if lane == "side":
                ran_side += 1
            else:
                ran_main += 1
        elif outcome == "bypass":
            bypass += 1
            tag = r["bypass"] or "unknown"
            bypass_by_reason[tag] = bypass_by_reason.get(tag, 0) + 1
        elif outcome == "timeout":
            timeout += 1
        elif outcome == "interrupted":
            interrupted += 1
        if r["promoted"]:
            promoted += 1
        w = float(r["waited_s"] or 0.0)
        if outcome in ("ran", "timeout", "interrupted"):
            waits_all.append(w)
            if w >= 1.0:
                waits_nonzero.append(w)
        if outcome == "ran" and r["t_start"] and r["t_end"] and r["t_end"] >= r["t_start"]:
            hold_s += float(r["t_end"]) - float(r["t_start"])
    waits_all.sort()
    waits_nonzero.sort()
    total_wait_s = sum(waits_all)
    return {
        "total_runs": len(rows),
        "ran_main": ran_main,
        "ran_side": ran_side,
        "bypass_count": bypass,
        "bypass_by_reason": bypass_by_reason,
        "timeout": timeout,
        "interrupted": interrupted,
        "promoted": promoted,
        "zero_wait_runs": len(waits_all) - len(waits_nonzero),
        "waited_runs": len(waits_nonzero),
        "total_wait_s": round(total_wait_s, 1),
        "total_wait_min": round(total_wait_s / 60.0, 2),
        "p50_wait_s": round(statistics.median(waits_all), 2) if waits_all else None,
        "p95_wait_s": round(_pct(waits_all, 0.95) or 0.0, 2) if waits_all else None,
        "max_wait_s": round(waits_all[-1], 1) if waits_all else None,
        "waited_p50_s": round(statistics.median(waits_nonzero), 1) if waits_nonzero else None,
        "waited_p95_s": round(_pct(waits_nonzero, 0.95) or 0.0, 1) if waits_nonzero else None,
        "total_hold_min": round(hold_s / 60.0, 2),
        "note": "slot_runs records heavy aieff run calls since 1.8.9 (schema 10), including zero-wait and bypasses.",
    }


def _finalize_cards(b: dict) -> dict:
    out = {}
    for ev in ("sessionstart", "subagentstart"):
        rows = b["cards"][ev]
        chars = sorted(r["chars"] for r in rows)
        injected = sorted(r["chars"] for r in rows if r["chars"] > 0)
        state_total = sum(r["state_chars"] for r in rows)
        lessons_total = sum(r["lessons_chars"] for r in rows)
        out[ev] = {
            "events": len(rows),
            "injected": len(injected),
            "empty": len(rows) - len(injected),
            "total_chars": sum(chars),
            "state_chars_total": state_total,
            "lessons_chars_total": lessons_total,
            "avg_chars_all": round(sum(chars) / len(chars), 1) if chars else None,
            "avg_chars_injected": round(sum(injected) / len(injected), 1) if injected else None,
            "p50_chars": round(statistics.median(chars), 1) if chars else None,
            "p95_chars": round(_pct(chars, 0.95) or 0.0, 1) if chars else None,
        }
    return out


def _finalize_bucket(b: dict, startup_ms: float) -> dict:
    return {
        "hooks": _finalize_hooks(b, startup_ms),
        "savings": _finalize_savings(b),
        "outcomes": _finalize_outcomes(b),
        "slot": _finalize_slot(b),
        "cards": _finalize_cards(b),
    }


def _timestamped_in_window(path: Path, since_str: str, until_str: str) -> list[str]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        m = _TS_RE.match(ln)
        if m and since_str <= m.group(1) <= until_str:
            out.append(ln)
    return out


def _read_reliability(since: float, until: float, total_hook_calls: int, state: Path,
                      home_state: Path | None = None) -> dict:
    since_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since))
    until_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until))
    err_path = state / "errors.log"
    deadline = db_busy = slow_writes = other = 0
    for ln in _timestamped_in_window(err_path, since_str, until_str):
        if " SlowWrite: " in ln:
            slow_writes += 1
        elif "HookDeadline" in ln:
            deadline += 1
        elif "database is locked" in ln or "database is busy" in ln:
            db_busy += 1
        else:
            other += 1
    launcher_path = state / "launcher-errors.log"
    if not launcher_path.is_file() and home_state is not None and home_state != state:
        candidate = home_state / "launcher-errors.log"
        if candidate.is_file():
            launcher_path = candidate
    launcher_errors = len(_timestamped_in_window(launcher_path, since_str, until_str))
    hook_failures = deadline + db_busy + other + launcher_errors
    all_events = hook_failures + slow_writes
    return {
        "deadline": deadline,
        "database_busy": db_busy,
        "other_errors": other,
        "launcher_errors": launcher_errors,
        "hook_failures": hook_failures,
        "slow_writes": slow_writes,
        "total_hook_calls": total_hook_calls,
        "failures_per_10k_calls": round(10_000.0 * hook_failures / total_hook_calls, 2) if total_hook_calls > 0 else None,
        "all_log_events_per_10k_calls": round(10_000.0 * all_events / total_hook_calls, 2) if total_hook_calls > 0 else None,
        "errors_log": str(err_path),
        "launcher_errors_log": str(launcher_path),
    }


def _client_rules_state(path: Path, expected: str | None) -> tuple[bool, bool | None]:
    if not path.is_file():
        return False, None
    try:
        text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return False, None
    m = install._BLOCK_RE.search(text)
    if not m:
        return False, None
    return True, (None if expected is None else m.group(0) == expected)


def _rules_block_info() -> dict:
    src = install.RULES_SRC
    src_chars = None
    expected = None
    if src.is_file():
        try:
            src_chars = len(src.read_text(encoding="utf-8"))
            expected = install._rules_text()
        except OSError:
            src_chars = None
    t = install.targets()
    c_block, c_cur = _client_rules_state(t["claude_rules"], expected)
    x_block, x_cur = _client_rules_state(t["codex_rules"], expected)
    return {
        "source_file": str(src),
        "source_chars": src_chars,
        "limit_chars": RULES_LIMIT_CHARS,
        "within_limit": (src_chars <= RULES_LIMIT_CHARS) if src_chars is not None else None,
        "claude_block": c_block,
        "claude_current": c_cur,
        "codex_block": x_block,
        "codex_current": x_cur,
        "note": "Text size in characters is a proxy for context overhead, not a token measurement.",
    }


def _add_to_targets(buckets: dict[str, dict], group: str) -> tuple[dict, dict]:
    return buckets["all"], buckets[group]


def _global_hook_calls(con, since: float, now: float) -> int:
    """Unfiltered hook call total in window (for machine-wide reliability/10k when --project is active)."""
    if con is None:
        return 0
    total = 0
    for r in con.execute(
        "SELECT event, action FROM measurements WHERE t>=? AND t<=? AND ms IS NOT NULL", (since, now)
    ):
        if r["event"] not in _HOOK_EVENTS:
            continue
        w = sample_weight(r["action"])
        total += w if w is not None else 1
    if _has_table(con, "perf"):
        placeholders = ",".join("?" for _ in _HOOK_EVENTS)
        total += int(con.execute(
            f"SELECT COUNT(*) FROM perf WHERE t>=? AND t<=? AND ms IS NOT NULL AND event IN ({placeholders})",
            (since, now, *_HOOK_EVENTS),
        ).fetchone()[0])
    return total


def build(con, days: float = 14, root: str | None = None, *, state: Path | None = None,
          now: float | None = None, startup_ms: float = STAND_STARTUP_MS) -> dict:
    if not isinstance(days, (int, float)) or isinstance(days, bool) or not math.isfinite(days) or days <= 0:
        raise ValueError("--value needs --days > 0")
    now = time.time() if now is None else now
    since = now - days * 86400
    try:
        since_label = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since))
        until_label = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    except (OSError, OverflowError, ValueError) as exc:
        raise ValueError("--days is out of supported timestamp range") from exc

    pid = None
    resolved_root = None
    if root:
        from .fingerprint import resolve_root

        folder, kind = resolve_root(root)
        resolved_root = folder if kind != "unknown" else os.path.abspath(root)
        pid = paths.project_id(resolved_root)

    root_map = _project_root_map(con)
    if pid and resolved_root:
        root_map.setdefault(pid, resolved_root)
    buckets = {"all": _empty_bucket(), **{g: _empty_bucket() for g in GROUPS}}

    def group_for(proj: str | None, row_root: str | None = None) -> str:
        return classify_project(row_root or (root_map.get(proj) if proj else None))

    if con is not None:
        where, args = "t>=? AND t<=?", [since, now]
        if pid:
            where += " AND project=?"
            args.append(pid)

        # 1. Hook measurements (measured in-process + sampled early exits)
        for r in con.execute(
            f"SELECT project, event, tool, action, ms FROM measurements WHERE {where} AND ms IS NOT NULL", args
        ):
            ev = r["event"]
            if ev not in _HOOK_EVENTS:
                continue
            g = group_for(r["project"])
            w = sample_weight(r["action"])
            shell = _is_shell_tool(r["tool"])
            for b in _add_to_targets(buckets, g):
                if w is not None:
                    b["sampled"].setdefault(ev, []).append((float(r["ms"]), w))
                    if shell and ev == "pre":
                        b["sampled_shell_pre"] += w
                    elif shell and ev in ("post", "postfail"):
                        b["sampled_shell_post"] += w
                else:
                    b["measured"].setdefault(ev, []).append(float(r["ms"]))
                    if shell and ev == "pre":
                        b["measured_shell_pre"] += 1
                    elif shell and ev in ("post", "postfail"):
                        b["measured_shell_post"] += 1

        # Legacy perf table (unscoped, pre-1.4.0 or fallback) only when not filtering by one project
        if not pid and _has_table(con, "perf"):
            for r in con.execute("SELECT event, tool, ms FROM perf WHERE t>=? AND t<=? AND ms IS NOT NULL", (since, now)):
                ev = r["event"]
                if ev not in _HOOK_EVENTS:
                    continue
                shell = _is_shell_tool(r["tool"])
                for b in _add_to_targets(buckets, "unmapped"):
                    b["measured"].setdefault(ev, []).append(float(r["ms"]))
                    if shell and ev == "pre":
                        b["measured_shell_pre"] += 1
                    elif shell and ev in ("post", "postfail"):
                        b["measured_shell_post"] += 1

        # 2. Explicit run decisions (reuse / join / start / force)
        for r in con.execute(
            "SELECT m.project, m.action, m.run_id, m.receipt_ids, r.duration_ms, r.root "
            "FROM measurements m LEFT JOIN runs r ON r.id=m.run_id "
            "WHERE m.t>=? AND m.t<=? AND m.event='run_decision'" + (" AND m.project=?" if pid else ""),
            args,
        ):
            g = group_for(r["project"], r["root"])
            act = r["action"]
            dur = float(r["duration_ms"] or 0.0)
            if dur <= 0 and r["receipt_ids"]:
                try:
                    ids = json.loads(r["receipt_ids"])
                    if isinstance(ids, list) and ids and isinstance(ids[0], int):
                        found = con.execute("SELECT duration_ms FROM runs WHERE id=?", (ids[0],)).fetchone()
                        dur = float(found["duration_ms"] or 0.0) if found else 0.0
                except (ValueError, TypeError):
                    pass
            for b in _add_to_targets(buckets, g):
                if act == "reuse":
                    b["reuse_count"] += 1
                    b["reuse_saved_ms"] += dur
                elif act == "join":
                    b["join_count"] += 1
                    b["join_saved_ms"] += dur
                elif act == "start":
                    b["start_count"] += 1
                elif act == "force":
                    b["force_count"] += 1

        # 3. Signals: rerun_hold savings and context_injected card sizes (2.4)
        for r in con.execute(
            f"SELECT project, type, key, status, saved_ms, detail FROM signals WHERE {where} "
            "AND type IN ('rerun_hold', 'context_injected')", args,
        ):
            g = group_for(r["project"])
            if r["type"] == "rerun_hold":
                for b in _add_to_targets(buckets, g):
                    if r["status"] == "shown":
                        b["holds_shown"] += 1
                        b["holds_saved_ms"] += float(r["saved_ms"] or 0.0)
                    elif r["status"] == "overridden":
                        b["holds_overridden"] += 1
            elif r["type"] == "context_injected" and r["key"] in ("sessionstart", "subagentstart"):
                try:
                    info = json.loads(r["detail"] or "{}")
                    if not isinstance(info, dict):
                        continue
                    entry = {
                        "chars": int(info.get("chars") or 0),
                        "state_chars": int(info.get("state_chars") or 0),
                        "lessons_chars": int(info.get("lessons_chars") or 0),
                    }
                except (ValueError, TypeError):
                    continue
                for b in _add_to_targets(buckets, g):
                    b["cards"][r["key"]].append(entry)

        # 4. Run outcomes (aieff run vs direct hook)
        rwhere, rargs = "t_start>=? AND t_start<=?", [since, now]
        if pid:
            rwhere += " AND project=?"
            rargs.append(pid)
        for r in con.execute(
            f"SELECT project, root, COALESCE(source,'hook') src, outcome, COUNT(*) n FROM runs WHERE {rwhere} "
            "GROUP BY project, root, src, outcome", rargs,
        ):
            g = group_for(r["project"], r["root"])
            src_key = "aieff_run" if r["src"] == "run" else "hook_direct"
            out_key = r["outcome"] if r["outcome"] in ("pass", "fail", "unknown") else "other"
            n = int(r["n"])
            for b in _add_to_targets(buckets, g):
                o = b["outcomes"][src_key]
                o["total"] += n
                o[out_key] += n

        # 5. Machine slot runs (schema 10, 1.8.9+)
        if _has_table(con, "slot_runs"):
            for r in con.execute(
                f"SELECT project, root, mode, lane, expected_s, t_start, waited_s, t_end, promoted, outcome, bypass "
                f"FROM slot_runs WHERE {where}", args,
            ):
                g = group_for(r["project"], r["root"])
                row_d = dict(r)
                for b in _add_to_targets(buckets, g):
                    b["slot_runs"].append(row_d)

    all_final = _finalize_bucket(buckets["all"], startup_ms)
    by_group = {g: _finalize_bucket(buckets[g], startup_ms) for g in GROUPS}
    rel_hook_calls = (_global_hook_calls(con, since, now) if pid
                      else all_final["hooks"]["process_launches_stand_estimate"]["total_hook_calls"])
    active_state = state or paths.state_dir()
    home_state = None if state is not None else (paths.HOME / "state")
    reliability = _read_reliability(since, now, rel_hook_calls, active_state, home_state=home_state)
    rules_block = _rules_block_info()

    return {
        "window": {
            "days": days,
            "since": since_label,
            "until": until_label,
            "project": resolved_root or "all",
        },
        "all": all_final,
        "by_group": by_group,
        "reliability": reliability,
        "rules_block": rules_block,
        "notes": [
            ("Hook cost layers are separated to avoid double counting: measured_in_process (DB), "
             "sampled_early_exits (1/N weighted estimate), and process_launches_stand_estimate (estimated Python "
             "start-up per hook call)."),
            "Test and demo copies (stands) and AIEFFICIENCY self-work are separated from work_projects.",
            ("Receipt reads across sessions are not counted here: aieff result records nothing and aieff wait "
             "records only its own wait, so reads can only be measured from client transcripts."),
        ],
    }


def _fmt(value, suffix: str = "") -> str:
    return "-" if value is None else f"{value}{suffix}"


def _render_group(title: str, data: dict) -> list[str]:
    h = data["hooks"]
    m = h["measured_in_process"]
    s = h["sampled_early_exits"]
    l = h["process_launches_stand_estimate"]
    c = h["combined_estimate"]
    sv = data["savings"]
    rh = sv["rerun_holds"]
    rr = sv["ready_receipts"]
    oc = data["outcomes"]
    sl = data["slot"]
    cd = data["cards"]

    per1k = f"{c['minutes_per_1000_shell_commands']} min/1000 shell cmds" if c["minutes_per_1000_shell_commands"] is not None else "n/a"
    lines = [
        f"--- {title} ---",
        (f"  Hooks (combined estimate): {c['total_minutes']} min ({per1k}; ~{c['estimated_shell_commands']} shell cmds)\n"
         f"    [measured in-process]    calls={m['calls']} total={m['minutes']} min p50={_fmt(m['p50_ms'], ' ms')} p95={_fmt(m['p95_ms'], ' ms')}\n"
         f"    [sampled fast exits]     samples={s['samples']} est_calls={s['estimated_calls']} est_total={s['estimated_minutes']} min "
         f"p50={_fmt(s['p50_ms'], ' ms')} p95={_fmt(s['p95_ms'], ' ms')}\n"
         f"    [stand launch estimate]  calls={l['total_hook_calls']} x {l['stand_startup_ms']} ms = {l['estimated_minutes']} min"),
        (f"  Savings: net {sv['combined_net_saved_s']} s ({sv['combined_net_saved_min']} min)\n"
         f"    held repeats: {rh['shown_without_override']} shown, {rh['overridden']} overridden; "
         f"gross {rh['gross_saved_s']} s - turn cost {rh['turn_deduction_s']} s = net {rh['net_saved_s']} s\n"
         f"    ready receipts (aieff run): reuse {rr['reuse_count']} ({rr['reuse_saved_s']} s), "
         f"join {rr['join_count']} ({rr['join_saved_s']} s); start={rr['start_count']} force={rr['force_count']}"),
        (f"  Outcomes: aieff run total={oc['aieff_run']['total']} (pass={oc['aieff_run']['pass']} "
         f"fail={oc['aieff_run']['fail']} unknown={oc['aieff_run']['unknown']} [{_fmt(oc['aieff_run']['unknown_pct'], '%')}]); "
         f"hook direct total={oc['hook_direct']['total']} (pass={oc['hook_direct']['pass']} "
         f"fail={oc['hook_direct']['fail']} unknown={oc['hook_direct']['unknown']} [{_fmt(oc['hook_direct']['unknown_pct'], '%')}])"),
        (f"  Slot runs: total={sl['total_runs']} (main={sl['ran_main']} side={sl['ran_side']} "
         f"bypass={sl['bypass_count']} timeout={sl['timeout']} int={sl['interrupted']} promoted={sl['promoted']}); "
         f"zero-wait={sl['zero_wait_runs']} waited={sl['waited_runs']} total_wait={sl['total_wait_min']} min "
         f"p50={_fmt(sl['p50_wait_s'], ' s')} p95={_fmt(sl['p95_wait_s'], ' s')} max={_fmt(sl['max_wait_s'], ' s')}; hold={sl['total_hold_min']} min"),
        (f"  Cards injected (chars): "
         f"SessionStart n={cd['sessionstart']['events']} (shown={cd['sessionstart']['injected']} "
         f"avg_all={_fmt(cd['sessionstart']['avg_chars_all'])} avg_shown={_fmt(cd['sessionstart']['avg_chars_injected'])} "
         f"p95={_fmt(cd['sessionstart']['p95_chars'])} total={cd['sessionstart']['total_chars']}); "
         f"SubagentStart n={cd['subagentstart']['events']} (shown={cd['subagentstart']['injected']} "
         f"avg_all={_fmt(cd['subagentstart']['avg_chars_all'])} avg_shown={_fmt(cd['subagentstart']['avg_chars_injected'])} "
         f"p95={_fmt(cd['subagentstart']['p95_chars'])} total={cd['subagentstart']['total_chars']})"),
    ]
    return lines


def render(rep: dict) -> str:
    w = rep["window"]
    rel = rep["reliability"]
    rb = rep["rules_block"]
    lines = [
        f"AIEFFICIENCY value report — last {w['days']} day(s) ({w['since']} .. {w['until']}), project: {w['project']}",
        (f"Reliability (all projects, errors.log): hook_failures={rel['hook_failures']} "
         f"(deadline={rel['deadline']} db_busy={rel['database_busy']} other={rel['other_errors']} "
         f"launcher={rel['launcher_errors']}), slow_writes={rel['slow_writes']}; "
         f"failures/10k_calls={_fmt(rel['failures_per_10k_calls'])} (all_log/10k={_fmt(rel['all_log_events_per_10k_calls'])})"),
        (f"Rules block (proxy for context, not tokens): {_fmt(rb['source_chars'])} / {rb['limit_chars']} chars "
         f"(within_limit={rb['within_limit']}; claude_current={rb['claude_current']} codex_current={rb['codex_current']})"),
    ]
    lines.extend(_render_group("ALL PROJECTS", rep["all"]))
    if w["project"] == "all":
        labels = (
            ("work_projects", "WORK PROJECTS (excluding AIEFFICIENCY and stands/demos)"),
            ("aiefficiency", "AIEFFICIENCY (self)"),
            ("stands_and_demos", "STANDS & DEMOS"),
            ("unmapped", "UNMAPPED (no project root in DB)"),
        )
        for key, label in labels:
            lines.extend(_render_group(label, rep["by_group"][key]))
    lines.append("Notes:")
    for note in rep["notes"]:
        lines.append(f"  - {note}")
    return "\n".join(lines)

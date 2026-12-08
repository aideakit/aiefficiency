"""Usage report from the runtime store: what was detected, what it saved, what it cost."""

from __future__ import annotations

import json
import math
import statistics
import time

from . import store
from .paths import project_id


def build(days: float = 7, root: str | None = None) -> dict:
    from .checkrun import EXPECTED_RED_JOIN, outcome_reason

    con = store.connect()
    try:
        since = time.time() - days * 86400
        if root:
            from .fingerprint import resolve_root
            folder, kind = resolve_root(root)
            root = folder if kind != "unknown" else root
        pid = project_id(root) if root else None
        where, args = "t>=?", [since]
        if pid:
            where += " AND project=?"
            args.append(pid)
        sig = {}
        for r in con.execute(f"SELECT type, status, COUNT(*) n, SUM(COALESCE(saved_ms,0)) s FROM signals WHERE {where} "
                             "AND type NOT IN ('expected_red','context_injected') "
                             "GROUP BY type, status", args):
            sig.setdefault(r["type"], {})[r["status"]] = {"count": r["n"], "saved_ms": r["s"]}
        start = _start_advice(con, where, args)
        held = sig.get("rerun_hold", {})
        accepted = held.get("shown", {"count": 0, "saved_ms": 0})
        overridden = held.get("overridden", {"count": 0})
        rwhere, rargs = "r.t_start>=?", [since]
        if pid:
            rwhere += " AND r.project=?"
            rargs.append(pid)
        runs, reasons, expected_red = {}, {}, 0
        for r in con.execute(
            "SELECT r.outcome, CASE WHEN r.outcome IN ('unknown','incomplete','interrupted') THEN r.verdict END verdict, "
            "CASE WHEN r.outcome='lost' THEN r.note END note, COUNT(*) n, SUM(COALESCE(r.duration_ms,0)) ms, "
            "SUM(marked.id IS NOT NULL) expected_red FROM runs r" + EXPECTED_RED_JOIN
            + f"WHERE {rwhere} GROUP BY r.outcome, 2, 3", rargs,
        ):
            stats = runs.setdefault(r["outcome"], {"count": 0, "ms": 0})
            stats["count"] += r["n"]
            stats["ms"] += r["ms"]
            expected_red += r["expected_red"]
            if reason := outcome_reason(r):
                counts = reasons.setdefault(r["outcome"], {})
                counts[reason] = counts.get(reason, 0) + r["n"]
        from .screen import sample_weight

        perf = {}
        sampled_perf = {}
        query = f"SELECT event, action, ms FROM measurements WHERE {where} AND ms IS NOT NULL"
        if not pid:
            query += " UNION ALL SELECT event, action, ms FROM perf WHERE t>=?"
        for r in con.execute(query, args if pid else [since, since]):
            if (weight := sample_weight(r["action"])) is not None:
                sampled_perf.setdefault(r["event"], []).append((r["ms"], weight))
            else:
                perf.setdefault(r["event"], []).append(r["ms"])
        decisions = dict(con.execute(f"SELECT action,COUNT(*) FROM measurements WHERE {where} "
                                     "AND event='run_decision' GROUP BY action", args))
        perf_s = {}
        for ev, vals in perf.items():
            vals.sort()
            perf_s[ev] = {"n": len(vals), "p50_ms": round(statistics.median(vals), 1),
                          "p90_ms": round(vals[math.ceil(len(vals) * 0.90) - 1], 1),
                          "p95_ms": round(vals[math.ceil(len(vals) * 0.95) - 1], 1),
                          "total_s": round(sum(vals) / 1000, 1)}
        sampled_s = {}
        for ev, items in sampled_perf.items():
            vals = sorted(ms for ms, _ in items)
            est_calls = sum(w for _, w in items)
            est_total = sum(ms * w for ms, w in items)
            sampled_s[ev] = {"samples": len(vals), "estimated_calls": est_calls,
                             "p50_ms": round(statistics.median(vals), 1),
                             "p90_ms": round(vals[math.ceil(len(vals) * 0.90) - 1], 1),
                             "p95_ms": round(vals[math.ceil(len(vals) * 0.95) - 1], 1),
                             "estimated_total_s": round(est_total / 1000, 1),
                             "estimate": True}
        top = [dict(r) for r in con.execute(
            "SELECT COALESCE((SELECT cmd_key FROM runs WHERE id=signals.run_id AND project=signals.project), "
            f"signals.key) AS display, COUNT(*) AS n FROM signals WHERE {where} AND type='rerun_hold' "
            "GROUP BY display ORDER BY n DESC, display LIMIT 5", args)]
        from .redact import redact
        top = [{"key": redact(row["display"] or ""), "n": row["n"]} for row in top]
        return {
            "days": days, "project": root or "all",
            "verification_runs": runs,
            "verification_failures": {"expected_red": expected_red,
                                      "other_fail": runs.get("fail", {}).get("count", 0) - expected_red},
            "verification_outcome_reasons": reasons,
            "signals": sig,
            "start_advice": start,
            "rerun_holds": {"shown_without_observed_override": accepted.get("count", 0),
                            "accepted": accepted.get("count", 0), "overridden": overridden.get("count", 0),
                            "estimated_saved_s": round((accepted.get("saved_ms") or 0) / 1000, 1),
                            "note": "accepted is a legacy alias for shown without an observed override; "
                                    "estimated time is the sum of earlier durations. User acceptance and net savings are unknown."},
            "hook_overhead": perf_s,
            "sampled_fast_exits": sampled_s,
            "run_decisions": decisions,
            "overhead_coverage": "In-process timings; fast-path exits of ordinary shell commands are estimated from "
                                 "random sampling (sampled_fast_exits) or measured directly with AIEFF_MEASURE_EARLY=1. "
                                 "Historical unscoped timings appear only in the combined report.",
            "top_held_commands": top,
        }
    finally:
        con.close()


_FINISHED = ("pass", "fail", "unknown")
_STOPPED = ("incomplete", "interrupted", "lost")


def _start_advice(con, where: str, args: list) -> dict:
    """Pre-start advice shown and what became of the run it was shown before: linked
    by the run id, or for the hook before `aieff run` by the tool call that started the receipt."""
    out = {"shown": 0, "kinds": {}, "run_finished": 0, "run_stopped": 0, "run_running": 0, "run_unlinked": 0}
    for r in con.execute(
        "SELECT key, COALESCE((SELECT outcome FROM runs WHERE id=signals.run_id), "
        "(SELECT r.outcome FROM runs r WHERE signals.run_id IS NULL AND signals.tool_use_id IS NOT NULL "
        "AND r.tool_use_id=signals.tool_use_id AND r.session IS signals.session AND r.t_start>=signals.t-5 "
        f"ORDER BY r.t_start LIMIT 1)) AS outcome FROM signals WHERE {where} AND type='start_advice'", args,
    ):
        out["shown"] += 1
        out["kinds"][r["key"]] = out["kinds"].get(r["key"], 0) + 1
        outcome = r["outcome"]
        bucket = ("run_finished" if outcome in _FINISHED else "run_stopped" if outcome in _STOPPED
                  else "run_running" if outcome == "running" else "run_unlinked")
        out[bucket] += 1
    return out


def render_text(rep: dict) -> str:
    rh = rep["rerun_holds"]
    runs = ", ".join(f"{k} {v['count']}" for k, v in rep["verification_runs"].items()) or "none"
    lines = [f"AIEFFICIENCY report — last {rep['days']} day(s), project: {rep['project']}",
             f"Verification runs: {runs}"]
    failures = rep["verification_failures"]
    lines.append(f"Failed checks: expected red {failures['expected_red']}, other failures {failures['other_fail']}")
    for outcome, counts in rep["verification_outcome_reasons"].items():
        lines.append(f"Outcome reasons ({outcome}): " + ", ".join(f"{reason} {count}" for reason, count in counts.items()))
    lines += [(f"Held repeats: {rh['shown_without_observed_override']} shown without observed override, "
              f"{rh['overridden']} overridden. Sum of earlier durations: {rh['estimated_saved_s']} s"),
             "Advice shown: " + (", ".join(f"{t} {v['shown']['count']}" for t, v in rep["signals"].items()
                                           if t != "rerun_hold" and "shown" in v) or "none")]
    if (start := rep.get("start_advice") or {}).get("shown"):
        lines.append(f"Start advice: {start['shown']} shown ("
                     + ", ".join(f"{k} {v}" for k, v in sorted(start["kinds"].items()))
                     + f"); the run after it: finished {start['run_finished']}, stopped {start['run_stopped']}, "
                     f"still running {start['run_running']}, not linked {start['run_unlinked']}")
    if rep["run_decisions"]:
        lines.append("Explicit run decisions: " + ", ".join(f"{k}={v}" for k, v in rep["run_decisions"].items()))
    lines.append(rep["overhead_coverage"])
    for ev, p in rep["hook_overhead"].items():
        lines.append(f"Hook cost {ev}: n={p['n']} p50={p['p50_ms']} ms p95={p['p95_ms']} ms total={p['total_s']} s (in-process, excl. interpreter start)")
    for ev, p in (rep.get("sampled_fast_exits") or {}).items():
        lines.append(f"Hook cost {ev} (sampled estimate): samples={p['samples']} est_calls={p['estimated_calls']} "
                     f"p50={p['p50_ms']} ms p95={p['p95_ms']} ms est_total={p['estimated_total_s']} s "
                     "(estimate, in-process, excl. interpreter start)")
    for t in rep["top_held_commands"]:
        lines.append(f"  held {t['n']}x: {t['key'][:120]}")
    return "\n".join(lines)


def as_json(rep: dict) -> str:
    return json.dumps(rep, ensure_ascii=False, indent=2)


# --- durations of long checks (1.3.0) ---------------------------------------------------------------------------

SLOW_S = 10.0


def durations(con, run_id: int | None = None, root: str | None = None, days: float = 7, top: int = 10) -> dict:
    """Where the time of a check goes: steps of the run (project receipt), the slowest tests and test files and their
    share of the summed test time, and what moving tests slower than SLOW_S to a slow set would save. One run, or the
    median per test over the project's runs of the last `days`."""
    # Old imports can contain useful measurements but do not have the atomic-import evidence needed for signals.
    sql = ("SELECT r.id, m.ingest_status FROM runs r JOIN run_meta m ON m.run_id=r.id "
           "WHERE (m.ingest_status='complete' OR (COALESCE(r.receipt_version,0)=0 AND m.artifact_key IS NULL)) "
           "AND EXISTS(SELECT 1 FROM tests t WHERE t.run_id=r.id)")
    if run_id is not None:
        rows = con.execute(sql + " AND r.id=?", (run_id,)).fetchall()
    elif root:
        rows = con.execute(sql + " AND r.project=? AND r.t_start>=? ORDER BY r.t_start DESC",
                           (project_id(root), time.time() - days * 86400)).fetchall()
    else:
        rows = []
    ids = [row[0] for row in rows]
    legacy = [row[0] for row in rows if row[1] != "complete"]
    if not ids:
        return {"runs": [], "note": "no check with per-test results (junit) recorded for this selection"}
    per: dict[str, list[float]] = {}
    files: dict[str, str] = {}
    for rid in ids:
        for t in con.execute("SELECT test, seconds, file FROM tests WHERE run_id=? AND outcome<>'skip'", (rid,)):
            per.setdefault(t["test"], []).append(t["seconds"] or 0.0)
            files[t["test"]] = t["file"] or t["test"].split("::")[0]
    med = {k: statistics.median(v) for k, v in per.items()}
    total = sum(med.values()) or 1e-9
    tests = sorted(med.items(), key=lambda kv: -kv[1])
    by_file: dict[str, float] = {}
    for k, v in med.items():
        by_file[files[k]] = by_file.get(files[k], 0.0) + v
    slow = [(k, v) for k, v in tests if v >= SLOW_S]
    meta = con.execute("SELECT * FROM run_meta WHERE run_id=?", (ids[0],)).fetchone()
    steps = json.loads(meta["steps"] or "[]") if meta is not None else []
    wall = meta["wall_s"] if meta is not None else None
    workers = meta["workers"] if meta is not None else None
    slow_sum = sum(v for _, v in slow)
    return {
        "runs": ids, "legacy_junit_runs": legacy, "tests": len(med), "test_seconds": round(total, 1), "wall_s": wall, "workers": workers,
        "steps": [{**s, "share": round(100 * s["seconds"] / wall, 1) if wall else None} for s in steps],
        "slowest_tests": [{"test": k, "seconds": round(v, 1), "share": round(100 * v / total, 1)} for k, v in tests[:top]],
        "slowest_files": [{"file": k, "seconds": round(v, 1), "share": round(100 * v / total, 1)}
                          for k, v in sorted(by_file.items(), key=lambda kv: -kv[1])[:top]],
        "slow": {"threshold_s": SLOW_S, "tests": len(slow), "share_of_tests": round(100 * len(slow) / max(1, len(med)), 1),
                 "share_of_time": round(100 * slow_sum / total, 1),
                 "saved_wall_s_estimate": round(slow_sum / workers, 0) if workers else None},
    }


def render_durations(d: dict) -> str:
    if not d.get("runs"):
        return f"[AIEFFICIENCY] {d.get('note')}"
    one = len(d["runs"]) == 1
    head = f"check #{d['runs'][0]}" if one else f"{len(d['runs'])} checks (median per test)"
    wall = f", wall {d['wall_s'] / 60:.1f} min" if one and d.get("wall_s") else ""
    work = f", {d['workers']} workers" if one and d.get("workers") else ""
    lines = [f"[AIEFFICIENCY] durations of {head}: {d['tests']} tests, {d['test_seconds'] / 60:.1f} min of test time{wall}{work}"]
    if legacy := d.get("legacy_junit_runs"):
        lines.append(f"Includes {len(legacy)} historical JUnit import(s) with unverified completeness.")
    if one and d["steps"]:
        lines.append("steps: " + "; ".join(f"{s['name']} {s['seconds']:.0f} s" + (f" ({s['share']}%)" if s.get("share") is not None else "")
                                           for s in d["steps"]))
    lines.append("slowest tests (share of test time):")
    lines += [f"  {t['seconds']:7.1f} s {t['share']:5.1f}%  {t['test']}" for t in d["slowest_tests"]]
    lines.append("slowest test files:")
    lines += [f"  {f['seconds']:7.1f} s {f['share']:5.1f}%  {f['file']}" for f in d["slowest_files"]]
    s = d["slow"]
    save = (f"; moving them to a slow set would cut about {s['saved_wall_s_estimate'] / 60:.0f} min of wall time "
            f"(test time / workers, an estimate), but this check would stop running them: an owner decision on "
            f"coverage, not a speed-up" if s.get("saved_wall_s_estimate") else "")
    lines.append(f"tests of {s['threshold_s']:.0f} s and more: {s['tests']} ({s['share_of_tests']}% of tests) take "
                 f"{s['share_of_time']}% of the test time{save}.")
    return "\n".join(lines)

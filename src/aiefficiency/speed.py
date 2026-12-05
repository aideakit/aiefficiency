"""Speed analysis of a lead's long checks (1.7.6): what the next full check costs and where it could be shorter at the
same coverage. Deterministic, from recorded receipts and per-test times (JUnit); it runs no test.

Limits: xdist `loadgroup` pins marked tests to one worker, which JUnit does not show; test times recorded under one
worker count can change at another due to contention. Compare worker counts in real checks on the same tree.
"""

from __future__ import annotations

import heapq
import json
import os
import time

SERIES_WINDOW_S = 24 * 3600
PAIR_WINDOW_S = 36 * 3600  # passes are kept 2 days (store.PASS_KEEP_DAYS): older per-test sums are incomplete
SAME_SIZE = 0.03  # two checks run "the same set" when their test counts differ by at most 3 %
CUTS = (0.2, 0.5)
HEAVY_FILES = 2
TOP_FILES = 5
WORKER_COUNTS = (4, 6, 8, 12, 16)


def replay(times: list[float], workers: int) -> float:
    """Wall time of `times` handed in order to the first free of `workers` (pytest-xdist `load`)."""
    free = [0.0] * max(1, workers)
    heapq.heapify(free)
    for t in times:
        heapq.heappush(free, heapq.heappop(free) + t)
    return max(free) if times else 0.0


def _scope(meta, row) -> tuple[str, object]:
    return ("m.repo", meta["repo"]) if meta["repo"] else ("r.project", row["project"])


def _wall(meta, row) -> float:
    return float(meta["wall_s"] or (row["duration_ms"] or 0) / 1000)


def _mode(row) -> str:
    try:
        from .period_summary import _runner_mode

        mode = _runner_mode(dict(row))
    except Exception:  # noqa: BLE001 - a label only
        mode = "unknown"
    return {"full": "--full", "changed": "--changed", "tests": "--tests"}.get(mode, "")


# --- slowdown against comparable earlier checks (1.8.0) --------------------------------------------------------------

SLOWDOWN_PRIOR_MIN = 3
SLOWDOWN_PRIOR_MAX = 10
SLOWDOWN_WINDOW_S = 30 * 86400
# run_checks options that change which tests a full run executes: paths, workers and timeouts do not.
_SET_FLAGS = ("--ui", "--slow-recovery")


def runner_flags(row) -> dict | None:
    """The options of a recorded `run_checks` call (project_receipts._runner_options), or None for anything else."""
    try:
        from . import classify, project_receipts

        launch = project_receipts._path_key(row["cwd"]) or project_receipts._path_key(row["root"])
        invocation = classify.parse_run_checks(row["cmd_key"] or "", launch) if launch else None
        return project_receipts._runner_options(invocation.args) if invocation is not None else None
    except Exception:  # noqa: BLE001 - an unreadable command is simply not a run_checks call
        return None


def family(row, full_loose: str | None = None) -> tuple | None:
    """What a full check is comparable with: `run_checks --full` with the same test-set flags (the --root copy differs
    from branch to branch, so not the command line), or the project's own [checks] full command. None for targeted
    checks: --tests and --changed run a different selection each time, so their durations are not comparable.
    A `--fail-fast` run (1.8.1) that stays green ran everything, so it compares with the plain full check."""
    flags = runner_flags(row)
    if flags and "--full" in flags:
        return ("run_checks --full", *(f for f in _SET_FLAGS if f in flags))
    if full_loose and row["loose_key"] == full_loose:
        return ("checks.full", full_loose)
    return None


def slowdown(con, run_id: int, full_loose: str | None = None) -> dict | None:
    """The check's wall time against the median of the last green checks of its family in the same repository (the
    project without Git) at the same worker count, over SLOWDOWN_WINDOW_S; None without a family or with fewer than
    SLOWDOWN_PRIOR_MIN of them. Owner decision 04.12: the advisor runs on a red check or a slowdown, not on a normal
    green series (#2446 was analysed only because its session was new)."""
    row = con.execute("SELECT r.*, m.wall_s, m.workers, m.repo FROM runs r JOIN run_meta m ON m.run_id=r.id WHERE r.id=?",
                      (run_id,)).fetchone()
    if row is None or not row["t_end"]:
        return None
    fam = family(row, full_loose)
    if fam is None:
        return None
    scope, key = ("m.repo", row["repo"]) if row["repo"] else ("r.project", row["project"])
    prior = []
    for r in con.execute(
            f"SELECT r.*, m.wall_s, m.workers FROM runs r JOIN run_meta m ON m.run_id=r.id WHERE {scope}=? AND r.id<>? "
            "AND r.outcome='pass' AND r.t_end<? AND r.t_end>? ORDER BY r.t_end DESC LIMIT 200",
            (key, run_id, row["t_end"], row["t_end"] - SLOWDOWN_WINDOW_S)):
        if row["workers"] and r["workers"] and r["workers"] != row["workers"]:
            continue
        if family(r, full_loose) == fam:
            prior.append(_wall(r, r))
            if len(prior) >= SLOWDOWN_PRIOR_MAX:
                break
    if len(prior) < SLOWDOWN_PRIOR_MIN:
        return None
    prior.sort()
    mid = len(prior) // 2
    median = prior[mid] if len(prior) % 2 else (prior[mid - 1] + prior[mid]) / 2
    wall = _wall(row, row)
    return {"id": run_id, "wall_s": round(wall, 1), "median_s": round(median, 1), "n": len(prior),
            "ratio": round(wall / median, 2) if median else None, "family": " ".join(fam)}


def series(con, run_id: int, min_wall_s: float, window_s: float = SERIES_WINDOW_S) -> list[int]:
    """Finished checks of at least min_wall_s with complete per-test results, of the same repository (all worktrees;
    the project without Git) and session as run_id, that ended in window_s up to its end; run_id itself always."""
    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    meta = con.execute("SELECT * FROM run_meta WHERE run_id=? AND ingest_status='complete'", (run_id,)).fetchone()
    if row is None or meta is None or not row["t_end"]:
        return []
    scope, key = _scope(meta, row)
    ids = []
    for r in con.execute(
            f"SELECT r.id, r.duration_ms, m.wall_s FROM runs r JOIN run_meta m ON m.run_id=r.id WHERE {scope}=? "
            "AND r.session IS ? AND m.ingest_status='complete' AND r.outcome IN ('pass','fail') AND r.t_end<=? "
            "AND r.t_end>? ORDER BY r.t_start, r.id", (key, row["session"], row["t_end"], row["t_end"] - window_s)):
        if r["id"] == run_id or _wall(r, r) >= min_wall_s:
            ids.append(r["id"])
    return ids if run_id in ids else ids + [run_id]


def facts(con, run_id: int) -> dict | None:
    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    meta = con.execute("SELECT * FROM run_meta WHERE run_id=?", (run_id,)).fetchone()
    if row is None or meta is None:
        return None
    tests = [(t["test"], t["file"] or t["test"].split("::")[0], float(t["seconds"] or 0), t["outcome"])
             for t in con.execute("SELECT test, file, seconds, outcome FROM tests WHERE run_id=? AND outcome<>'skip' "
                                  "ORDER BY rowid", (run_id,))]
    workers = meta["workers"] if isinstance(meta["workers"], int) and meta["workers"] > 0 else None
    wall = _wall(meta, row)
    sim = replay([t[2] for t in tests], workers or 1) if tests else None
    first = next((i for i, t in enumerate(tests) if t[3] == "fail"), None)
    from .checkrun import EXPECTED_RED_JOIN

    # A red the lead marked `aieff mark expected-red N` (a test turned red on purpose, a TDD red step, a fix in progress)
    # gives the Advisor no issue to analyze.
    mark = con.execute(f"SELECT marked.id AS mark_id, marked.detail AS mark_note FROM runs r{EXPECTED_RED_JOIN}"
                       "WHERE r.id=?", (run_id,)).fetchone()
    expected = bool(mark is not None and mark["mark_id"])
    # The project receipt's own timing of the first failure (1.8.1): how long the step ran on after it.
    try:
        steps = json.loads(meta["steps"] or "[]")
    except (TypeError, ValueError):
        steps = []
    timed = next((s for s in steps if isinstance(s, dict) and s.get("first_failure_s") is not None
                  and s.get("after_first_failure_s") is not None), None)
    flags = runner_flags(row) or {}
    try:
        realtime = (json.loads(meta["notes"] or "{}") or {}).get("realtime") or {}
    except (TypeError, ValueError, AttributeError):
        realtime = {}
    return {"id": run_id, "t_start": row["t_start"], "t_end": row["t_end"], "outcome": row["outcome"],
            "mode": _mode(row), "workers": workers, "wall_s": round(wall, 1), "tests": len(tests),
            "test_s": round(sum(t[2] for t in tests), 1), "replay_s": round(sim, 1) if sim is not None else None,
            "outside_s": round(wall - sim, 1) if sim is not None and wall else None,
            # Tests recorded before the first failure, in JUnit order (xdist writes reports as they arrive, so this
            # approximates the share of the run done at the first failure; the receipt has no time of it).
            "first_fail_share_pct": round(100 * first / len(tests), 1) if first is not None else None,
            "expected_red": expected, "expected_note": (mark["mark_note"] or "") if expected else "",
            "first_fail_s": float(timed["first_failure_s"]) if timed else None,
            "after_first_fail_s": float(timed["after_first_failure_s"]) if timed else None,
            "fail_fast": "--fail-fast" in flags,
            "failed": sorted(t[0] for t in tests if t[3] == "fail"), "tree": meta["tree"], "state": meta["state"],
            "packages": meta["packages"], "repo": meta["repo"], "changed_during": meta["changed_during"],
            "receipt": meta["receipt"], "realtime": list(realtime.get("tests") or []), "_tests": tests}


def _proof(con, red: dict) -> int | None:
    """Another check of the repository on the same recorded files and packages that passed every test the red check
    failed: the red check is the cost of an unstable test. As strict as signals.unstable: neither check had files
    changing while it ran, and ENV_FLIP_MIN or more tests flipping together are a changed environment, not instability."""
    from .signals import ENV_FLIP_MIN

    if (not red["failed"] or not red["state"] or not red["packages"] or red["changed_during"]
            or len(red["failed"]) >= ENV_FLIP_MIN):
        return None
    need = set(red["failed"])
    for o in con.execute("SELECT run_id FROM run_meta WHERE repo IS ? AND state=? AND packages=? AND run_id<>? "
                         "AND ingest_status='complete' AND changed_during=0 ORDER BY t",
                         (red["repo"], red["state"], red["packages"], red["id"])):
        passed = {r[0] for r in con.execute("SELECT test FROM tests WHERE run_id=? AND outcome='pass'", (o[0],))}
        if need <= passed:
            return o[0]
    return None


def _pairs(con, base: dict, now: float) -> list[dict]:
    """Checks of the repository in PAIR_WINDOW_S that ran about the same tests as base at another worker count."""
    out = []
    if not base.get("workers") or not base["tests"] or not base["test_s"] or not base.get("repo"):
        return out
    for r in con.execute("SELECT m.run_id FROM run_meta m JOIN runs r ON r.id=m.run_id WHERE m.repo=? "
                         "AND m.ingest_status='complete' AND m.workers IS NOT NULL AND m.workers<>? AND r.t_end>? "
                         "AND r.outcome IN ('pass','fail') ORDER BY r.t_end DESC LIMIT 20",
                         (base["repo"], base["workers"], now - PAIR_WINDOW_S)):
        f = facts(con, r[0])
        if f and f["tests"] and abs(f["tests"] - base["tests"]) <= SAME_SIZE * base["tests"]:
            # Mean time of one test there against here: CPU contention and the machine's load, not worker busyness.
            out.append({"id": f["id"], "workers": f["workers"], "test_s": f["test_s"], "wall_s": f["wall_s"],
                        "tests": f["tests"], "same_tree": f["tree"] == base["tree"] and bool(f["tree"]),
                        "mean_test_time_ratio": round((f["test_s"] / f["tests"]) / (base["test_s"] / base["tests"]), 3)})
    return out


def _noise(runs: list[dict]) -> dict | None:
    """Spread of summed test time between checks of the series at one worker count over about the same tests."""
    best = None
    for w in {r["workers"] for r in runs if r["workers"]}:
        same = [r for r in runs if r["workers"] == w and r["tests"]]
        for a in same:
            group = [r for r in same if abs(r["tests"] - a["tests"]) <= SAME_SIZE * a["tests"]]
            if len(group) >= 2:
                per = [r["test_s"] / r["tests"] for r in group]
                spread = round(100 * (max(per) - min(per)) / min(per), 1) if min(per) else None
                if spread is not None and (best is None or len(group) > len(best["runs"])):
                    best = {"workers": w, "runs": [r["id"] for r in group], "spread_pct": spread}
    return best


def analyse(con, run_id: int, min_wall_s: float, now: float | None = None, slowdown_factor: float = 1.3,
            full_loose: str | None = None) -> dict:
    now = now or time.time()
    runs = [f for f in (facts(con, i) for i in series(con, run_id, min_wall_s)) if f]
    if not runs:
        return {"runs": [], "note": "no finished check with per-test results for this selection"}
    slowdowns = []
    for r in runs:
        s = slowdown(con, r["id"], full_loose)
        r["vs_median"] = s
        if s and s["ratio"] and s["ratio"] >= slowdown_factor:
            slowdowns.append(s)
    reds, unstable_tests = [], set()
    for r in runs:
        if r["outcome"] == "fail":
            by = None if r["expected_red"] else _proof(con, r)  # an intended red is neither a defect nor a flake
            reds.append({"id": r["id"], "wall_s": r["wall_s"], "failed": r["failed"][:5], "failed_count": len(r["failed"]),
                         "unstable_proven_by": by, "first_fail_share_pct": r["first_fail_share_pct"],
                         "workers": r["workers"], "t_end": r["t_end"], "expected_red": r["expected_red"],
                         "expected_note": r["expected_note"], "first_fail_s": r["first_fail_s"],
                         "after_first_fail_s": r["after_first_fail_s"], "fail_fast": r["fail_fast"],
                         "realtime": r["realtime"]})
            if by:
                unstable_tests.update(r["failed"])
    flaky = [x for x in reds if x["unstable_proven_by"]]
    # The base is the newest long green check (else the newest long one): a quick targeted check that ended later is
    # part of the series but says nothing about where the full check's time goes.
    long_runs = [r for r in runs if r["wall_s"] >= min_wall_s and r["tests"]] or [r for r in runs if r["tests"]] or runs
    base = ([r for r in long_runs if r["outcome"] == "pass"] or long_runs)[-1]
    times = [t[2] for t in base["_tests"]]
    w = base["workers"] or 1
    by_file: dict[str, float] = {}
    for _, f, s, _o in base["_tests"]:
        by_file[f] = by_file.get(f, 0.0) + s
    files = sorted(by_file.items(), key=lambda kv: -kv[1])
    total = sum(times) or 1e-9
    heavy = {f for f, _ in files[:HEAVY_FILES]}
    what_if = []
    sim = base["replay_s"] or 0.0
    for cut in CUTS:
        cut_times = [s * (1 - cut) if f in heavy else s for _, f, s, _o in base["_tests"]]
        new = replay(cut_times, w)
        what_if.append({"change": f"heavy_files_minus_{int(cut * 100)}", "files": sorted(os.path.basename(f) for f in heavy),
                        "replay_s": round(new, 1), "saved_s": round(sim - new, 1)})
    if unstable_tests:
        rest = [s for t, _f, s, _o in base["_tests"] if t not in unstable_tests]
        serial = sum(s for t, _f, s, _o in base["_tests"] if t in unstable_tests)
        new = replay(rest, w) + serial
        what_if.append({"change": "unstable_tests_serial_step", "tests": sorted(unstable_tests)[:5],
                        "replay_s": round(new, 1), "saved_s": round(sim - new, 1),
                        "avoided_red_s": round(sum(x["wall_s"] for x in flaky), 1)})
    series_wall = sum(r["wall_s"] for r in runs)
    return {
        "run": run_id, "generated": now, "window_h": SERIES_WINDOW_S / 3600, "min_wall_s": min_wall_s,
        "runs": [{k: v for k, v in r.items() if not k.startswith("_") and k not in ("state", "packages")} for r in runs],
        "series_wall_s": round(series_wall, 1),
        "red": reds, "red_wall_s": round(sum(x["wall_s"] for x in reds), 1),
        "unstable_red_wall_s": round(sum(x["wall_s"] for x in flaky), 1),
        "base": {"id": base["id"], "workers": base["workers"], "wall_s": base["wall_s"], "tests": base["tests"],
                 "test_s": base["test_s"], "replay_s": base["replay_s"], "outside_s": base["outside_s"],
                 "busy_pct": round(100 * sum(times) / (base["wall_s"] * w), 1) if base["wall_s"] else None,
                 "files": [{"file": f, "seconds": round(s, 1), "share": round(100 * s / total, 1)} for f, s in files[:TOP_FILES]]},
        "what_if": what_if,
        "workers": {"replay": [{"workers": n, "replay_s": round(replay(times, n), 1)} for n in WORKER_COUNTS],
                    "pairs": _pairs(con, base, now)},
        "noise": _noise(runs),
        "slowdown_factor": slowdown_factor, "slowdowns": slowdowns,
        # An early stop priced by the receipts' own first-failure timing (1.8.1); runs already stopped early save nothing.
        "early_stop": {"runs": [x["id"] for x in reds if x["after_first_fail_s"] is not None and not x["fail_fast"]],
                       "saved_s": round(sum(x["after_first_fail_s"] for x in reds
                                            if x["after_first_fail_s"] is not None and not x["fail_fast"]), 1),
                       "without_timing": sum(1 for x in reds if x["after_first_fail_s"] is None)},
        "outside": [{"id": r["id"], "outside_s": r["outside_s"]} for r in runs if r["outside_s"] is not None],
    }


# --- report ---------------------------------------------------------------------------------------------------

def _f(x, digits: int = 1) -> str:
    return "—" if x is None else f"{x:.{digits}f}"


def _m(seconds) -> str:
    return "—" if seconds is None else _f(seconds / 60)


def _dur(seconds) -> str:
    """A span with its unit: seconds under a minute, else minutes (1.8.2: an early stop of 1.8 s read "0.0 min")."""
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{_f(seconds, 1)} s" if seconds < 10 else f"{seconds:.0f} s"
    return f"{_m(seconds)} min"


def _short(test: str) -> str:
    return test.split("::")[-1][:60]


def _early_stop_text(e: dict) -> str:
    """What stopping at the first failure would have saved, from the receipts' timing where they have it (1.8.1)."""
    head = "Stopping at the first failure (`--fail-fast` for diagnostic runs). "
    rest = (f" Runs without first-failure timestamps: {e['without_timing']}. JUnit order estimates only the share "
            "of tests run." if e.get("without_timing") else "")
    if e.get("runs"):
        return (head + f"Up to {_dur(e['saved_s'])} across failed runs "
                f"#{', #'.join(map(str, e['runs']))} from receipt timings. In-flight tests can reduce the savings." + rest)
    return head + "These receipts lack first-failure timing for the pytest step (`first_failure_s`, `after_first_failure_s`)."


def render_markdown(a: dict, title: str = "", agent: str | None = None, agent_note: str = "") -> str:
    """Render the measured report and the optional Advisor section."""
    if not a.get("runs"):
        return f"# {title or 'Long-check speed report'}\n\nNo finished checks with test results.\n"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(a["generated"]))
    out = [f"# {title or 'Long-check speed report'}", "",
           (f"Generated by AIEFFICIENCY at {when}. The series covers this session's checks in the repository over "
            f"{a['window_h']:.0f} h, with a minimum duration of {_m(a['min_wall_s'])} min. "
            "Estimates use recorded receipts and test timings and assume the same coverage.")]
    out += ["", "## Advisor", "", agent_note or ("" if agent else "Advisor has not run.")]
    if agent:
        out += ["", agent.strip()]
    out += ["", "## Check series", "",
            "| ID | Start | Mode | Workers | Outcome | Min | vs. median | Outside pytest, min | Failed tests |",
            "|---|---|---|---|---|---|---|---|---|"]
    for r in a["runs"]:
        failed = ", ".join(_short(t) for t in r["failed"][:2]) + (" …" if len(r["failed"]) > 2 else "")
        vm = r.get("vs_median")
        ratio = f"×{_f(vm['ratio'], 2)} ({_m(vm['median_s'])})" if vm and vm.get("ratio") else "—"
        mode = (r["mode"] or "—") + (" --fail-fast" if r.get("fail_fast") else "")
        outcome = "passed" if r["outcome"] == "pass" else "failed (expected)" if r.get("expected_red") else "failed"
        out.append(f"| {r['id']} | {time.strftime('%H:%M', time.localtime(r['t_start']))} | {mode} | "
                   f"{r['workers'] or '—'} | {outcome}"
                   f" | {_m(r['wall_s'])} | "
                   f"{ratio} | {_m(r['outside_s'])} | {failed} |")
    out += ["", ("The ratio compares wall time with the median of at least three comparable passing runs in the "
                 "repository. Parentheses show the median in minutes.")]
    for s in a.get("slowdowns") or []:
        out.append(f"Slowdown in #{s['id']} — {_m(s['wall_s'])} min, ×{_f(s['ratio'], 2)} the median of {_m(s['median_s'])} "
                   f"min ({s['n']} prior runs, threshold ×{_f(a.get('slowdown_factor'), 2)}).")
    out += ["", (f"Total time was {_m(a['series_wall_s'])} min (checks: {len(a['runs'])}). Failed checks accounted for "
                 f"{_m(a['red_wall_s'])} min (failures: {len(a['red'])})."), "", "## Cost of failed checks", ""]
    if not a["red"]:
        out.append("No long checks failed in this series.")
    for x in a["red"]:
        names = ", ".join(_short(t) for t in x["failed"]) + (" …" if x["failed_count"] > len(x["failed"]) else "")
        if x.get("after_first_fail_s") is not None:
            first = (f" The first failure came {_dur(x['first_fail_s'])} into pytest. The step ran for another "
                     f"{_dur(x['after_first_fail_s'])} (receipt timing)."
                     + (" This run already used fail-fast." if x.get("fail_fast") else ""))
        elif x.get("first_fail_share_pct") is not None:
            first = f" The first failure appears after ~{_f(x['first_fail_share_pct'], 0)}% of tests in JUnit record order."
        else:
            first = ""
        if x.get("realtime") and not x.get("expected_red"):
            first += (" Real-time bound under load: " + ", ".join(_short(t) for t in x["realtime"][:3])
                      + " compare measured time with a fixed limit; on a loaded machine such a test fails without a "
                      "code defect (fix it by counting from the decision point or by a fake clock, not a larger limit).")
        if x.get("expected_red"):
            note = f" ({x['expected_note']})" if x.get("expected_note") else ""
            out.append(f"- #{x['id']} ({_m(x['wall_s'])} min). Expected failure marked with `aieff mark expected-red`"
                       f"{note}. Failed tests include {names}.")
        elif x["unstable_proven_by"]:
            out.append(f"- #{x['id']} ({_m(x['wall_s'])} min). Only {names} failed. They passed on the same files "
                       f"and packages in #{x['unstable_proven_by']}, which is evidence of flakiness.{first}")
        else:
            out.append(f"- #{x['id']} ({_m(x['wall_s'])} min). Failed tests include {names}. To check for flakiness, rerun "
                       f"the failing test IDs from the receipt on the same tree.{first}")
    if a["red"]:
        share = round(100 * a["unstable_red_wall_s"] / a["series_wall_s"]) if a["series_wall_s"] else 0
        out += ["", (f"Runs with confirmed flaky failures took {_m(a['unstable_red_wall_s'])} min ({share}% of the series)."),
                "", _early_stop_text(a.get("early_stop") or {})]
    b = a["base"]
    out += ["", f"## Time breakdown for #{b['id']}", "",
            (f"- {b['tests']} tests on {b['workers'] or 1} workers, {_m(b['wall_s'])} min of wall time, "
             f"{_m(b['test_s'])} min of summed test time and {_f(b['busy_pct'])}% worker utilization."),
            (f"- Replaying recorded test times on {b['workers'] or 1} workers gives {_m(b['replay_s'])} min. "
             f"The recorded time outside pytest was {_m(b['outside_s'])} min."),
            "- Files with the highest share of test time include "
            + ", ".join(f"{os.path.basename(f['file'])} {_f(f['share'])}%" for f in b["files"]) + ".",
            "", "| Scenario | Estimated wall time, min | Gain per run |", "|---|---|---|"]
    for wi in a["what_if"]:
        if wi["change"].startswith("heavy_files_minus_"):
            what = f"{' and '.join(wi['files'])} run {wi['change'].rsplit('_', 1)[1]}% faster"
            gain = f"{wi['saved_s']:.0f} s"
        else:
            what = "Run flaky tests sequentially, including " + ", ".join(_short(t) for t in wi["tests"])
            gain = (f"{wi['saved_s']:.0f} s (negative means a longer run). Could avoid up to {_m(wi['avoided_red_s'])} min "
                    "of failed checks if contention caused the failures.")
        out.append(f"| {what} | {_m(wi['replay_s'])} | {gain} |")
    out += ["", "## Worker count", "",
            "Replay with fixed test durations and different worker counts. Contention can change actual durations.",
            ", ".join(f"{p['workers']} workers — {_m(p['replay_s'])} min" for p in a["workers"]["replay"]) + "."]
    pairs = a["workers"]["pairs"]
    if pairs:
        for p in pairs[:4]:
            tree = "same tree" if p["same_tree"] else "different tree"
            out.append(f"- #{p['id']} ran on {p['workers']} workers. Mean test time was ×"
                       f"{_f(p['mean_test_time_ratio'], 2)} the baseline ({tree}).")
    if not any(p["same_tree"] for p in pairs):
        out.append(f"- Compare worker counts by running the same tree with {b['workers'] or 1} and a different worker "
                   "count on an idle machine.")
    n = a["noise"]
    out += ["", "## Variation between runs", "",
            (f"Comparable checks on {n['workers']} workers (#{', #'.join(map(str, n['runs']))}) differed in mean test "
             f"time by {_f(n['spread_pct'])}%. Detecting a smaller gain takes more than one run." if n else
             "Estimating variation requires at least two comparable checks with the same worker count.")]
    return "\n".join(out) + "\n"

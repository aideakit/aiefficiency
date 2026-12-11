"""`aieff report --compare N M` (1.8.7): the per-test difference of two checks, read only.

Without it the Advisor wrote its own scripts to compare the JUnit of two runs (shared and new IDs, per file), outside
its allowed commands. This reads the recorded per-test results of both checks (`tests` table) and lists,
per test file: tests only in M (new) and only in N (vanished) with their times, and shared tests whose time or outcome
changed. A time change counts from CHANGED_MIN_S and CHANGED_SHARE of the earlier time, so run-to-run noise of short
tests stays out.

1.9.7: the same comparison also gives a before/after verdict on two checks the lead names (`verdict`: did a remedy help, by the step it targeted, the sum of test times or the wall time),
and `failure_count` counts the failures of named tests before and after a flaky-test fix. Both replace measuring in the
background: the lead says which two receipts to compare.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

CHANGED_MIN_S = 1.0
CHANGED_SHARE = 0.2
# 1.9.7: a verdict needs a gain of at least VERDICT_SHARE of the earlier time and VERDICT_MIN_S seconds; when
# exactly one of the two checks ran under load (other work kept at least LOADED_SHARE of the logical CPUs busy) the
# gain must be LOADED_VERDICT_SHARE, because a slow or fast run on a busy machine says little about the change.
VERDICT_SHARE = 0.2
LOADED_VERDICT_SHARE = 0.5
VERDICT_MIN_S = 1.0
LOADED_SHARE = 0.5
# Per-step times the project receipt may carry besides the step's duration (written by the project's runner).
STEP_EXTRAS = ("after_junit_s", "first_failure_s", "after_first_failure_s")


def _tests(con, run_id: int) -> dict[str, dict]:
    rows = con.execute("SELECT test, outcome, seconds, file FROM tests WHERE run_id=?", (run_id,)).fetchall()
    return {r["test"]: {"outcome": r["outcome"], "seconds": round(float(r["seconds"] or 0.0), 3),
                        "file": r["file"]} for r in rows}


def _val(row, key):
    """A column of a database row, None when the row or the column is missing (older or minimal databases)."""
    # sqlite3.Row: `in` would look at the values, so the names come from keys().
    return row[key] if row is not None and key in row.keys() else None  # noqa: SIM118


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _steps(meta) -> dict[str, dict]:
    """The steps of a check by name (a repeated name adds up): seconds and, when the project receipt carries them,
    STEP_EXTRAS. run_meta.steps keeps first_failure_s and after_first_failure_s but not after_junit_s (results._step), so
    the pytest step's after_junit_s is read from the project receipt file, as the speed report does."""
    try:
        raw = json.loads(_val(meta, "steps") or "[]")
    except (TypeError, ValueError):
        raw = []
    out: dict[str, dict] = {}
    for s in raw if isinstance(raw, list) else []:
        seconds = _num(s.get("seconds", s.get("duration_s"))) if isinstance(s, dict) else None
        if seconds is None:
            continue
        step = out.setdefault(str(s.get("name", "?")), {"seconds": 0.0})
        step["seconds"] += seconds
        for key in STEP_EXTRAS:
            if _num(s.get(key)) is not None:
                step.setdefault(key, float(s[key]))
    if "pytest" in out and "after_junit_s" not in out["pytest"]:
        from . import speed

        value = speed.receipt_facts(_val(meta, "receipt")).get("after_junit_s")
        if value is not None:
            out["pytest"]["after_junit_s"] = value
    return out


def _load_share(meta, row) -> float | None:
    """The share of the logical CPUs other work kept busy over the check: the project receipt's load, else the runner's
    own measurement with the check's processes left out (speed.load_facts); else the whole machine's busy share
    (machine_busy_cores / logical_cpus). None when none of them is known."""
    from . import speed

    share = speed.load_share(speed.load_facts(_val(meta, "receipt"), row))
    if share is None:
        busy, cpus = _val(row, "machine_busy_cores"), _val(row, "logical_cpus")
        share = round(busy / cpus, 3) if busy is not None and cpus else None
    return share


def _side(con, rid: int) -> dict | None:
    """What a comparison reads of one check; None when there is no such check."""
    row = con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
    if row is None:
        return None
    try:
        meta = con.execute("SELECT * FROM run_meta WHERE run_id=?", (rid,)).fetchone()
    except sqlite3.OperationalError:  # a database without run_meta
        meta = None
    wall = _val(meta, "wall_s") or (_val(row, "duration_ms") or 0) / 1000
    return {"id": rid, "outcome": _val(row, "outcome"), "repo": _val(meta, "repo") or None,
            "wall_s": round(float(wall), 3) if wall else None, "steps": _steps(meta),
            "load": _load_share(meta, row), "tests": _tests(con, rid)}


def _pair(before: float | None, after: float | None) -> dict:
    return {"before_s": None if before is None else round(before, 3),
            "after_s": None if after is None else round(after, 3),
            "delta_s": None if before is None or after is None else round(after - before, 3)}


def _compare_steps(sa: dict, sb: dict) -> list[dict]:
    """Per step of either check: before_s, after_s, delta_s (None when the step is on one side only) and, for each of
    STEP_EXTRAS present on either side, the same three numbers under `extra`."""
    out = []
    for name in [*sa["steps"], *(k for k in sb["steps"] if k not in sa["steps"])]:
        x, y = sa["steps"].get(name, {}), sb["steps"].get(name, {})
        step = {"name": name, **_pair(x.get("seconds"), y.get("seconds"))}
        extra = {key: _pair(x.get(key), y.get(key)) for key in STEP_EXTRAS if key in x or key in y}
        if extra:
            step["extra"] = extra
        out.append(step)
    return out


def build(con, n: int, m: int) -> dict:
    """The difference of check M against check N: per test (when both checks have JUnit results), per step, the wall time,
    the machine load and the verdict. ValueError when a check is unknown or when there is nothing to compare: no per-test
    results on a side and no steps on a side either."""
    for rid in (n, m):
        if con.execute("SELECT 1 FROM runs WHERE id=?", (rid,)).fetchone() is None:
            raise ValueError(f"no check #{rid}")
    sa, sb = _side(con, n), _side(con, m)
    a, b = sa["tests"], sb["tests"]
    tests_available = bool(a) and bool(b)
    # 1.9.7: a check without JUnit results (a run that stopped early, a project without them) is still
    # comparable by its steps and wall time.
    if not tests_available and not (sa["steps"] and sb["steps"]):
        for rid, t in ((n, a), (m, b)):
            if not t:
                raise ValueError(f"check #{rid} has no per-test results (JUnit) recorded")
    paths_by_class = defaultdict(set)
    for tests in (a, b):
        for test, row in tests.items():
            if row["file"]:
                paths_by_class[test.partition("::")[0]].add(row["file"])

    def file_for(test: str, row: dict, peer: dict) -> str:
        path = row["file"] or peer.get(test, {}).get("file")
        if path:
            return path
        classname = test.partition("::")[0]
        # A new or vanished test can share a path with other tests from its JUnit class.
        paths = paths_by_class.get(classname, ())
        return next(iter(paths)) if len(paths) == 1 else classname

    files: dict[str, dict] = {}

    def slot(f: str) -> dict:
        return files.setdefault(f, {"file": f, "new": [], "vanished": [], "changed": [], "before_s": 0.0,
                                    "after_s": 0.0})

    for test, x in a.items():
        s = slot(file_for(test, x, b))
        s["before_s"] += x["seconds"]
        if test not in b:
            s["vanished"].append({"test": test, "seconds": x["seconds"], "outcome": x["outcome"]})
    for test, y in b.items():
        s = slot(file_for(test, y, a))
        s["after_s"] += y["seconds"]
        x = a.get(test)
        if x is None:
            s["new"].append({"test": test, "seconds": y["seconds"], "outcome": y["outcome"]})
            continue
        delta = y["seconds"] - x["seconds"]
        if x["outcome"] != y["outcome"] or (abs(delta) >= CHANGED_MIN_S and abs(delta) >= CHANGED_SHARE * x["seconds"]):
            s["changed"].append({"test": test, "before_s": x["seconds"], "after_s": y["seconds"],
                                 "delta_s": round(delta, 3), "before": x["outcome"], "after": y["outcome"]})
    out = []
    for f in files.values():
        f["before_s"], f["after_s"] = round(f["before_s"], 3), round(f["after_s"], 3)
        f["delta_s"] = round(f["after_s"] - f["before_s"], 3)
        if f["new"] or f["vanished"] or f["changed"]:
            for k in ("new", "vanished"):
                f[k].sort(key=lambda t: -t["seconds"])
            f["changed"].sort(key=lambda t: -abs(t["delta_s"]))
            out.append(f)
    out.sort(key=lambda f: -abs(f["delta_s"]))
    shared = len(a.keys() & b.keys())
    return {"runs": [n, m], "files": out if tests_available else [],
            "totals": {"tests_before": len(a), "tests_after": len(b), "shared": shared,
                       "new": len(b) - shared, "vanished": len(a) - shared,
                       "changed": sum(len(f["changed"]) for f in out),
                       "before_s": round(sum(x["seconds"] for x in a.values()), 1),
                       "after_s": round(sum(y["seconds"] for y in b.values()), 1)},
            "threshold": {"min_s": CHANGED_MIN_S, "share": CHANGED_SHARE},
            "tests_available": tests_available, "steps": _compare_steps(sa, sb),
            "wall": {"before_s": sa["wall_s"], "after_s": sb["wall_s"],
                     "delta_s": None if sa["wall_s"] is None or sb["wall_s"] is None
                     else round(sb["wall_s"] - sa["wall_s"], 3)},
            "load": {"before": sa["load"], "after": sb["load"]}, "verdict": _verdict(sa, sb, None)}


def _fmt(x: float) -> str:
    return f"{x:.1f}"


def _pct(share: float) -> str:
    return f"{share * 100:+.0f} %".replace("-", "−")


def _metric_values(sa: dict, sb: dict, metric: str | None) -> tuple[str | None, float | None, float | None, str]:
    """(metric, before_s, after_s, label) for the metric asked for or, without one, the step both checks have that
    changed most in seconds, else the sum of test times, else the wall time. The values are None when a side lacks it."""
    if metric is None:
        common = [k for k in sa["steps"] if k in sb["steps"]]
        if common:
            metric = "step:" + max(common, key=lambda k: abs(sb["steps"][k]["seconds"] - sa["steps"][k]["seconds"]))
        elif sa["tests"] and sb["tests"]:
            metric = "tests_total"
        else:
            metric = "wall"
    if metric.startswith("step:"):
        name = metric[5:]
        before, after = (s["steps"].get(name, {}).get("seconds") for s in (sa, sb))
        return metric, before, after, f"step {name}"
    if metric == "tests_total":
        total = [round(sum(t["seconds"] for t in s["tests"].values()), 3) if s["tests"] else None for s in (sa, sb)]
        return metric, total[0], total[1], "summed test time"
    if metric == "wall":
        return metric, sa["wall_s"], sb["wall_s"], "wall time"
    raise ValueError(f"unknown metric {metric!r}: use step:<name>, tests_total or wall")


def _verdict(sa: dict | None, sb: dict | None, metric: str | None, ids: tuple[int, int] = (0, 0)) -> dict:
    n, m = (sa["id"], sb["id"]) if sa and sb else ids
    out = {"verdict": "insufficient data", "metric": metric, "before_s": None, "after_s": None, "delta_s": None,
           "share": None, "basis": "", "load": None, "notes": [], "runs": [n, m]}
    notes = out["notes"]

    def insufficient(note: str) -> dict:
        notes.append(note)
        out["basis"] = note
        return out

    for rid, side in ((n, sa), (m, sb)):
        if side is None:
            return insufficient(f"there is no check #{rid} in the database")
        if side["outcome"] not in ("pass", "fail"):
            return insufficient(f"check #{rid} has not finished (outcome: {side['outcome'] or 'unknown'})")
    if not sa["repo"] or not sb["repo"]:
        return insufficient("one of the checks has no recorded repository: they cannot be compared")
    if sa["repo"] != sb["repo"]:
        return insufficient(f"the checks are from different repositories ({sa['repo']} and {sb['repo']})")
    shares = (sa["load"], sb["load"])
    if any(s is not None for s in shares):
        out["load"] = {"before": shares[0], "after": shares[1]}
    key, before, after, label = _metric_values(sa, sb, metric)
    out["metric"] = key
    if before is not None and after is not None:
        out["before_s"], out["after_s"] = round(before, 3), round(after, 3)
        out["delta_s"] = round(after - before, 3)
        out["share"] = round((after - before) / before, 4) if before > 0 else None
    if sa["outcome"] == "fail":
        notes.append(f"check #{n} failed: its steps may have stopped early, so its times are incomplete")
    if sa["outcome"] == "pass" and sb["outcome"] == "fail":
        notes.append(f"after the change check #{m} failed; check #{n} before it passed")
        out["verdict"], out["basis"] = "worse", f"check #{m} failed, and check #{n} passed"
        return out
    if before is None or after is None:
        return insufficient(f"{label}: no value in check #{n if before is None else m}")
    loaded = [s is not None and s >= LOADED_SHARE for s in shares]
    limit = VERDICT_SHARE
    if loaded[0] != loaded[1]:
        limit = LOADED_VERDICT_SHARE
        notes.append(f"check #{n if loaded[0] else m} ran under load (other work kept at least "
                     f"{LOADED_SHARE * 100:.0f} % of the CPUs busy), the other did not: threshold {limit * 100:.0f} % "
                     f"instead of {VERDICT_SHARE * 100:.0f} %")
    if after <= (1 - limit) * before and before - after >= VERDICT_MIN_S:
        out["verdict"] = "helped"
    elif after >= (1 + limit) * before and after - before >= VERDICT_MIN_S:
        out["verdict"] = "worse"
    else:
        out["verdict"] = "not visible"
    pct = f" ({_pct(out['share'])})" if out["share"] is not None else ""
    out["basis"] = f"{label} {_fmt(before)} → {_fmt(after)} s{pct}"
    return out


def verdict(con, before_id: int, after_id: int, metric: str | None = None) -> dict:
    """Did the change between two checks of one repository help? Compares one metric of check `before_id` and check
    `after_id`: "step:<name>", "tests_total" or "wall" (without one: the step that changed most, else the tests, else
    the wall time). helped = after <= 0.8 x before and at least 1 s faster; worse = after >= 1.2 x before and at least 1 s
    slower, or a red check after a green one; otherwise "not visible"; "insufficient data" for another repository, an
    unknown or unfinished check or a metric missing on a side. When exactly one check ran under load the share is 50 %
    (1.9.7). Read only; the keys: verdict, metric, before_s, after_s, delta_s, share, basis, load, notes, runs."""
    return _verdict(_side(con, before_id), _side(con, after_id), metric, (before_id, after_id))


def failure_count(con, repo: str, tests: list[str], since_t: float, before_n: int = 10, after_min: int = 5) -> dict:
    """Failures of named tests before and after a flaky-test fix at `since_t`. A check counts when a test named in
    `tests` ran in it (a test id equal to the name, a file path equal to it, or an id starting with name + "::"; skipped
    tests did not run) and it is a finished check of the repository `repo`; it counts as failed when such a test
    failed in it. "before" is the last `before_n` such checks that ended before `since_t`, "after" all that ended at or
    after it. A verdict needs `after_min` checks after the fix; one with no failure before cannot be told from luck."""
    names = [t for t in tests if t]
    out = {"verdict": "insufficient data", "before": {"checks": 0, "failed": 0}, "after": {"checks": 0, "failed": 0},
           "basis": "", "notes": []}
    if not names:
        out["notes"].append("no test was named")
        out["basis"] = out["notes"][0]
        return out
    match = " OR ".join("t.test=? OR t.file=? OR substr(t.test, 1, ?)=?" for _ in names)
    params: list = [repo]
    for name in names:
        params += [name, name, len(name) + 2, name + "::"]
    rows = con.execute(
        "SELECT r.id, r.t_end, MAX(t.outcome='fail') AS failed FROM runs r JOIN run_meta m ON m.run_id=r.id "
        "JOIN tests t ON t.run_id=r.id WHERE m.repo=? AND r.outcome IN ('pass','fail') AND r.t_end IS NOT NULL "
        f"AND t.outcome<>'skip' AND ({match}) GROUP BY r.id ORDER BY r.t_end, r.id", params).fetchall()
    before = [r for r in rows if r["t_end"] < since_t][-before_n:] if before_n > 0 else []
    after = [r for r in rows if r["t_end"] >= since_t]
    out["before"] = {"checks": len(before), "failed": sum(1 for r in before if r["failed"])}
    out["after"] = {"checks": len(after), "failed": sum(1 for r in after if r["failed"])}
    b, a = out["before"], out["after"]
    out["basis"] = (f"before the fix {b['failed']} failed of {b['checks']} checks, after it {a['failed']} of "
                    f"{a['checks']}")
    if a["checks"] < after_min:
        out["notes"].append(f"only {a['checks']} of the {after_min} checks needed after the fix: too early to judge")
    elif b["failed"] == 0:
        out["verdict"] = "not visible"
        out["notes"].append("the test did not fail in these checks before the fix: no improvement can show")
    elif a["failed"] == 0:
        out["verdict"] = "helped"
    elif a["failed"] / a["checks"] > b["failed"] / b["checks"]:
        out["verdict"] = "worse"
    else:
        out["verdict"] = "not visible"
    return out


def _s(x: float, sign: bool = False) -> str:
    return f"{x:+.1f}" if sign else f"{x:.1f}"


def render(d: dict, top: int = 10) -> str:
    n, m = d["runs"]
    t = d["totals"]
    lines = [f"Check #{n} → #{m} (test times from JUnit, s; read only)"]
    if d.get("tests_available", True):
        lines.append(f"Tests: {t['tests_before']} → {t['tests_after']}; shared {t['shared']}, new {t['new']}, vanished "
                     f"{t['vanished']}, changed {t['changed']} (by at least {_s(d['threshold']['min_s'])} s and "
                     f"{d['threshold']['share']:.0%} of the time, or a different outcome). Summed time: "
                     f"{_s(t['before_s'])} → {_s(t['after_s'])} ({_s(t['after_s'] - t['before_s'], True)}).")
        if not d["files"]:
            lines.append("No differences by file.")
    else:
        lines.append("At least one of the checks has no per-test results (JUnit): compared by steps and wall time "
                     "only.")
    for f in d["files"]:
        lines += ["", f"{f['file']}: {_s(f['before_s'])} → {_s(f['after_s'])} s ({_s(f['delta_s'], True)})"]
        for x in f["new"][:top]:
            lines.append(f"  + {x['test']}  {_s(x['seconds'])} s  {x['outcome']}")
        for x in f["vanished"][:top]:
            lines.append(f"  - {x['test']}  {_s(x['seconds'])} s  {x['outcome']}")
        for x in f["changed"][:top]:
            out = f"  {x['before']} → {x['after']}" if x["before"] != x["after"] else ""
            lines.append(f"  ~ {x['test']}  {_s(x['before_s'])} → {_s(x['after_s'])} s "
                         f"({_s(x['delta_s'], True)}){out}")
        hidden = sum(max(0, len(f[k]) - top) for k in ("new", "vanished", "changed"))
        if hidden:
            lines.append(f"  … {hidden} more (--top, --json)")
    lines += _render_steps(d)
    v = d.get("verdict")
    if v:
        lines += [f"Note: {note}" for note in v["notes"]]
        lines.append(f"Verdict: {v['verdict']} — {v['basis']}")
    return "\n".join(lines) + "\n"


def _render_steps(d: dict) -> list[str]:
    """The "Steps" part: steps that changed by CHANGED_MIN_S or CHANGED_SHARE of their earlier time, the wall time and the
    machine load. A step the checks do not both have is shown with the side it is on."""
    lines = []
    for s in d.get("steps") or []:
        before, after = s["before_s"], s["after_s"]
        if before is None or after is None:
            side, seconds = (d["runs"][1], after) if before is None else (d["runs"][0], before)
            lines.append(f"  {s['name']}: only in #{side} ({_s(seconds)} s)")
            continue
        if abs(after - before) < CHANGED_MIN_S and abs(after - before) < CHANGED_SHARE * before:
            continue
        extra = ""
        junit = (s.get("extra") or {}).get("after_junit_s")
        if junit and junit["before_s"] is not None and junit["after_s"] is not None:
            extra = f"; after JUnit {_s(junit['before_s'])} → {_s(junit['after_s'])} s"
        lines.append(f"  {s['name']}: {_s(before)} → {_s(after)} s ({_s(after - before, True)}){extra}")
    wall = d.get("wall") or {}
    if wall.get("delta_s") is not None:
        lines.append(f"  wall: {_s(wall['before_s'])} → {_s(wall['after_s'])} s ({_s(wall['delta_s'], True)})")
    load = d.get("load") or {}
    if load.get("before") is not None or load.get("after") is not None:
        shown = ["unknown" if x is None else f"{x:.0%}" for x in (load.get("before"), load.get("after"))]
        lines.append(f"  machine load: {shown[0]} → {shown[1]}")
    return ["", f"Steps (changed by at least {_s(CHANGED_MIN_S)} s or {CHANGED_SHARE:.0%}):", *lines] if lines else []

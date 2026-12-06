"""`aieff report --compare N M` (1.8.7): the per-test difference of two checks, read only.

Without it the Advisor wrote its own scripts to compare the JUnit of two runs (shared and new IDs, per file), outside
its allowed commands. This reads the recorded per-test results of both checks (`tests` table) and lists,
per test file: tests only in M (new) and only in N (vanished) with their times, and shared tests whose time or outcome
changed. A time change counts from CHANGED_MIN_S and CHANGED_SHARE of the earlier time, so run-to-run noise of short
tests stays out.
"""

from __future__ import annotations

CHANGED_MIN_S = 1.0
CHANGED_SHARE = 0.2


def _tests(con, run_id: int) -> dict[str, dict]:
    rows = con.execute("SELECT test, outcome, seconds, file FROM tests WHERE run_id=?", (run_id,)).fetchall()
    return {r["test"]: {"outcome": r["outcome"], "seconds": round(float(r["seconds"] or 0.0), 3),
                        "file": r["file"] or r["test"].split("::")[0]} for r in rows}


def build(con, n: int, m: int) -> dict:
    """The difference of check M against check N. ValueError when a check is unknown or has no per-test results."""
    for rid in (n, m):
        if con.execute("SELECT 1 FROM runs WHERE id=?", (rid,)).fetchone() is None:
            raise ValueError(f"no check #{rid}")
    a, b = _tests(con, n), _tests(con, m)
    for rid, t in ((n, a), (m, b)):
        if not t:
            raise ValueError(f"check #{rid} has no per-test results (JUnit) recorded")
    files: dict[str, dict] = {}

    def slot(f: str) -> dict:
        return files.setdefault(f, {"file": f, "new": [], "vanished": [], "changed": [], "before_s": 0.0,
                                    "after_s": 0.0})

    for test, x in a.items():
        slot(x["file"])["before_s"] += x["seconds"]
        if test not in b:
            slot(x["file"])["vanished"].append({"test": test, "seconds": x["seconds"], "outcome": x["outcome"]})
    for test, y in b.items():
        s = slot(y["file"])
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
    return {"runs": [n, m], "files": out,
            "totals": {"tests_before": len(a), "tests_after": len(b), "shared": shared,
                       "new": len(b) - shared, "vanished": len(a) - shared,
                       "changed": sum(len(f["changed"]) for f in out),
                       "before_s": round(sum(x["seconds"] for x in a.values()), 1),
                       "after_s": round(sum(y["seconds"] for y in b.values()), 1)},
            "threshold": {"min_s": CHANGED_MIN_S, "share": CHANGED_SHARE}}


def _s(x: float, sign: bool = False) -> str:
    return f"{x:+.1f}" if sign else f"{x:.1f}"


def render(d: dict, top: int = 10) -> str:
    n, m = d["runs"]
    t = d["totals"]
    lines = [f"Check #{n} → #{m} (test times from JUnit, s; read only)",
             (f"Tests: {t['tests_before']} → {t['tests_after']}; shared {t['shared']}, new {t['new']}, vanished "
              f"{t['vanished']}, changed {t['changed']} (by at least {_s(d['threshold']['min_s'])} s and "
              f"{d['threshold']['share']:.0%} of the time, or a different outcome). Summed time: {_s(t['before_s'])} → "
              f"{_s(t['after_s'])} ({_s(t['after_s'] - t['before_s'], True)}).")]
    if not d["files"]:
        lines.append("No differences by file.")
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
    return "\n".join(lines) + "\n"

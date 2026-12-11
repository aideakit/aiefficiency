"""Signals for long checks (1.3.0), computed from per-test results (results.py) and git. Advice only: nothing here
holds or stops a command.

1. shared-cause hypothesis - matching failures (test, message signature, direct test code) on a different named
   branch and state. Matching failures on the same branch are history of the branch;
2. unstable test - on the same state (tree, uncommitted state, packages; runs during which files changed are left out)
   a test failed in one check and passed in another. Several tests flipping together call for a comparison of
   conditions. A weaker hypothesis uses the same readable graph of static repository Python imports;
3. outdated before it ends - a check that usually takes at least [signals] long_check_minutes starts while the branch
   got 2+ commits in 20 minutes or is being checked. Uncommitted changes count only together with commits or a running
   check.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sqlite3
import time
from collections import deque
from typing import NamedTuple


def repo_common_dir(root: str, *, env=None) -> str:
    """results.repo_common_dir, with results imported on the first call: it pulls in ast, xml and dataclasses (about
    14 ms), and the long-check question of an `aieff run` hook needs none of them."""
    from . import results

    return results.repo_common_dir(root, env=env)


def repo_info(root: str) -> dict:
    """results.repo_info, with results imported on the first call (see repo_common_dir)."""
    from . import results

    return results.repo_info(root)


COMMIT_WINDOW_S = 20 * 60
COMMITS_ACTIVE = 2
MARK_TTL_MIN = 60
REVIEW_SCAN_MAX = 5000
ENV_FLIP_MIN = 3
SOFT_PASSES_MIN = 2
SOFT_MAX_FAILS = 3
COMMON_NOTICE_WINDOW_S = 1800


def _ago(t: float, now: float | None = None) -> str:
    s = max(0, (now or time.time()) - t)
    clock = time.strftime("%H:%M", time.localtime(t))
    return f"{clock}, {int(s // 60)} min ago" if s < 5400 else f"{clock}, {s / 3600:.0f} h ago"


def _short(test: str) -> str:
    return test.split("::")[-1][:70]


def _meta(con, run_id: int):
    return con.execute("SELECT * FROM run_meta WHERE run_id=? AND ingest_status='complete'", (run_id,)).fetchone()


# --- 1. common cause --------------------------------------------------------------------------------------

def _named(branch: str | None) -> bool:
    return bool(branch and branch not in ("HEAD", "(detached)"))


def common_cause(con, run_id: int, window_h: float) -> dict | None:
    meta = _meta(con, run_id)
    if meta is None or meta["changed_during"] or not meta["state"] or not _named(meta["branch"]):
        return None
    failed = con.execute("SELECT COUNT(*) FROM tests WHERE run_id=? AND outcome='fail'", (run_id,)).fetchone()[0]
    if not failed:
        return None
    rows = con.execute(
        "SELECT t.run_id, t.test, t.sig, t.code, m.branch, m.state, m.t, m.receipt FROM tests t "
        "JOIN tests mine ON mine.run_id=? AND mine.test=t.test AND mine.sig=t.sig AND mine.code=t.code "
        "JOIN run_meta m ON m.run_id=t.run_id WHERE m.repo=? AND mine.outcome='fail' AND t.outcome='fail' "
        "AND t.sig<>'' AND t.code<>'' AND m.ingest_status='complete' AND m.changed_during=0 AND m.state<>? "
        "AND m.t>=? AND (m.t<? OR (m.t=? AND m.run_id<?))",
        (run_id, meta["repo"], meta["state"], meta["t"] - window_h * 3600, meta["t"], meta["t"], run_id)).fetchall()
    by_run: dict[int, list] = {}
    across: dict[str, set[str]] = {}
    for r in rows:
        if _named(r["branch"]):
            by_run.setdefault(r["run_id"], []).append(r)
            if r["branch"] != meta["branch"]:
                across.setdefault(r["test"], set()).add(r["branch"])
    across_matches = [r for rs in by_run.values() for r in rs
                      if r["branch"] != meta["branch"] and (len(rs) >= 2 or len(across[r["test"]]) >= 2)]
    same_branch = [r for rs in by_run.values() if len(rs) >= 2 for r in rs if r["branch"] == meta["branch"]]
    every = across_matches or same_branch
    if not every:
        return None
    first = min(every, key=lambda r: (r["t"], r["run_id"]))
    last = max(every, key=lambda r: (r["t"], r["run_id"]))
    matched = {r["test"] for r in every}
    from .attribution import digest

    return {"tests": sorted(matched), "matched": len(matched), "failed": failed, "cross_branch": bool(across_matches),
            "first": {"id": first["run_id"], "branch": first["branch"], "t": first["t"], "receipt": first["receipt"]},
            "last": {"id": last["run_id"], "branch": last["branch"], "t": last["t"], "receipt": last["receipt"]},
            "runs": len({r["run_id"] for r in every}),
            "branches": sorted({r["branch"] for r in every if r["branch"]}),
            "evidence": digest(sorted({(r["run_id"], r["test"], r["sig"], r["code"]) for r in every}))}


def common_text(c: dict) -> str:
    f, last = c["first"], c.get("last") or c["first"]
    names = ", ".join(_short(t) for t in c["tests"][:4]) + (" ..." if len(c["tests"]) > 4 else "")
    where = f"check #{last['id']} ({last['branch'] or 'no branch'}, {_ago(last['t'])})"
    more = (f" and {c['runs'] - 1} more check(s) since #{f['id']} ({f['branch'] or 'no branch'}, {_ago(f['t'])})"
            if c["runs"] > 1 else "")
    receipt = f"; receipt {last['receipt']}" if last.get("receipt") else ""
    seen = f"{c['matched']} of {c['failed']} failure(s) ({names})"
    if not c["cross_branch"]:
        return (f"[AIEFFICIENCY] {seen} repeated on {last['branch']} in {where}{more}{receipt}. "
                "The failure signatures and direct test code match. The cause remains open.")
    return (f"[AIEFFICIENCY] Likely a shared cause: {seen} also occurred on another branch in {where}{more}{receipt}. "
            "The failure signatures and direct test code match. Compare deeper dependencies, fixtures, data and environment.")


# --- 2. unstable tests ------------------------------------------------------------------------------------

def unstable(con, run_id: int, skip_tests: set[str] | None = None) -> dict:
    """Separate source comparisons and outcome observations for this run."""
    out: dict = {"strict": [], "env_flip": [], "soft": [], "history": []}
    meta = _meta(con, run_id)
    if meta is None:
        return out
    mine = {r["test"]: r for r in con.execute("SELECT test, outcome, seconds, code, deep FROM tests WHERE run_id=?", (run_id,))}
    if not mine:
        return out
    flagged: set[str] = set()
    grouped: set[str] = set()
    if meta["state"] and not meta["changed_during"]:
        others = con.execute("SELECT run_id, packages FROM run_meta WHERE repo=? AND state=? AND ingest_status='complete' "
                             "AND changed_during=0 AND (t<? OR (t=? AND run_id<?))",
                             (meta["repo"], meta["state"], meta["t"], meta["t"], run_id)).fetchall()
        for o in others:
            flips = []
            for r in con.execute("SELECT test, outcome, seconds FROM tests WHERE run_id=? AND outcome IN ('pass','fail')",
                                 (o["run_id"],)):
                m = mine.get(r["test"])
                if m is not None and m["outcome"] in ("pass", "fail") and m["outcome"] != r["outcome"]:
                    flips.append((r["test"], m["outcome"], m["seconds"], r["outcome"], r["seconds"]))
            packages_compared = bool(meta["packages"] and o["packages"])
            packages_match = packages_compared and meta["packages"] == o["packages"]
            if len(flips) >= ENV_FLIP_MIN:
                out["env_flip"].append({"id": o["run_id"], "tests": len(flips),
                                        "packages_match": packages_match if packages_compared else None})
                grouped.update(f[0] for f in flips)
            elif packages_match:
                for test, here, s_here, there, s_there in flips:
                    out["strict"].append({"test": test, "here": here, "there": there, "id": o["run_id"],
                                          "s_here": s_here, "s_there": s_there})
                    flagged.add(test)
    out["strict"] = [item for item in out["strict"] if item["test"] not in grouped]
    skip = (skip_tests or set()) | flagged | grouped
    # Failures a shared cause explains do not count (in one full run 6 of its 7 failures were the environment).
    failed_here = sum(1 for t, m in mine.items() if m["outcome"] == "fail" and t not in (skip_tests or set()))
    for test, m in mine.items():
        # Softer rule only for an isolated failure: many failures in one run are a breakage, not instability.
        # A dirty copy's test code is not what the tree's blobs say: the verdict stays undetermined.
        if (m["outcome"] != "fail" or test in skip or failed_here > SOFT_MAX_FAILS or meta["changed_during"]
                or _dirty_state(meta["state"])):
            continue
        rows = con.execute("SELECT t.run_id, t.outcome FROM tests t JOIN run_meta mm ON mm.run_id=t.run_id "
                           "WHERE mm.repo=? AND t.test=? AND (?='' OR t.deep=?) "
                           "AND mm.ingest_status='complete' AND mm.changed_during=0 "
                           "AND (mm.t<? OR (mm.t=? AND mm.run_id<?)) "
                           "AND t.outcome IN ('pass','fail') ORDER BY mm.t DESC, mm.run_id DESC LIMIT 50",
                           (meta["repo"], test, m["deep"], m["deep"], meta["t"], meta["t"], run_id)).fetchall()
        passes = [r["run_id"] for r in rows if r["outcome"] == "pass"]
        fails = sum(1 for r in rows if r["outcome"] == "fail")
        if len(passes) >= SOFT_PASSES_MIN and len(passes) > fails:
            category = "soft" if m["deep"] else "history"
            out[category].append({"test": test, "passes": len(passes), "latest": passes[0]})
    return out


def unstable_lines(u: dict) -> list[str]:
    lines = []
    for e in u["env_flip"][:2]:
        packages = {True: "recorded package signatures match", False: "recorded package signatures differ",
                    None: "package comparison is unavailable"}[e["packages_match"]]
        lines.append(f"[AIEFFICIENCY] {e['tests']} tests changed outcome together since check #{e['id']} on the same "
                     f"recorded file state. {packages.capitalize()}. Compare fixtures, order, parameters and execution conditions.")
    for s in u["strict"][:4]:
        t = f" (here {s['s_here']:.1f} s, there {s['s_there']:.1f} s)" if s["s_here"] and s["s_there"] else ""
        lines.append(f"[AIEFFICIENCY] Unstable test candidate: {_short(s['test'])} {'failed' if s['here'] == 'fail' else 'passed'} "
                     f"here and {'passed' if s['there'] == 'pass' else 'failed'} in check #{s['id']} on the same files and "
                     f"packages{t}. Re-run it alone under the same recorded conditions to check for instability.")
    for s in u["soft"][:3]:
        lines.append(f"[AIEFFICIENCY] Probably unstable: {_short(s['test'])} failed here but passed in {s['passes']} other "
                     f"check(s) with the same test and static repository Python imports (latest #{s['latest']}). "
                     "The cause remains open, including data, environment and load.")
    for s in u.get("history", [])[:3]:
        lines.append(f"[AIEFFICIENCY] {_short(s['test'])} failed here and passed in {s['passes']} earlier check(s) "
                     f"(latest #{s['latest']}). The repository dependency comparison is incomplete.")
    return lines


def evaluate(con, run_id: int, window_h: float, durations_min_s: float | None = None) -> dict:
    """Signals 1 and 4 for a run that was just ingested, and the durations line of a long run (durations_min_s: None =
    off); kept in run_meta.notes."""
    c = common_cause(con, run_id, window_h)
    u = unstable(con, run_id, set(c["tests"]) if c and c["cross_branch"] else None)
    notes = {"common": c, "unstable": u}
    if realtime := (notes_of(con, run_id) or {}).get("realtime"):
        notes["realtime"] = realtime  # results.ingest: failed asserts on measured real time (1.8.3)
    if durations_min_s is not None and (r := repeat_note(con, run_id, durations_min_s, u)):
        notes["repeat"] = r
    if durations_min_s is not None and (d := durations_note(con, run_id, durations_min_s)):
        notes["durations"] = d
    con.execute("UPDATE run_meta SET notes=? WHERE run_id=?", (json.dumps(notes), run_id))
    return notes


def note_lines(notes: dict | None) -> list[str]:
    if not notes:
        return []
    lines = [common_text(notes["common"])] if notes.get("common") else []
    lines += unstable_lines(notes.get("unstable") or {"strict": [], "env_flip": [], "soft": []})
    lines += [repeat_text(notes["repeat"])] if notes.get("repeat") else []
    lines += [realtime_text(notes["realtime"])] if notes.get("realtime") else []
    return lines + ([durations_text(notes["durations"])] if notes.get("durations") else [])


def realtime_text(r: dict) -> str:
    names = ", ".join(_short(t) for t in r["tests"][:3]) + (" ..." if r["count"] > 3 else "")
    return (f"[AIEFFICIENCY] {r['count']} failed test(s) compare measured real time with a fixed bound ({names}): "
            "under machine load such a test fails with no defect in the code. Re-run them alone on the same files "
            "first; a lasting fix measures from the moment of the decision or uses a fake clock, not a larger bound.")


# --- cost of a red long check that an unstable test caused (1.7.5) ------------------------------------------------

REPEAT_WINDOW_S = 24 * 3600


def _wall_s(con, run_id: int) -> float:
    row = con.execute("SELECT m.wall_s, r.duration_ms FROM runs r LEFT JOIN run_meta m ON m.run_id=r.id WHERE r.id=?",
                      (run_id,)).fetchone()
    return float((row["wall_s"] or (row["duration_ms"] or 0) / 1000) if row is not None else 0)


def repeat_note(con, run_id: int, min_wall_s: float, u: dict, now: float | None = None) -> dict | None:
    """A red check of at least min_wall_s whose every failed test passed in another check on the same recorded files
    and packages (signal 2, strict): its time went to an unstable test, not to a defect. Noted on whichever of the two
    checks came second, with the sum of such red checks in the repository over REPEAT_WINDOW_S. Case: two full checks
    (17.5 and 13.7 min) failed on one test each that passed on the same tree, 31 min
    of a day's 116 min of full checks, while the speed advice only named the heaviest test files."""
    try:
        pairs: dict[int, list[dict]] = {}
        for s in u.get("strict") or []:
            pairs.setdefault(s["id"], []).append(s)
        for other, flips in sorted(pairs.items(), key=lambda kv: -kv[0]):
            mine_red = flips[0]["here"] == "fail"
            if any((f["here"] == "fail") != mine_red for f in flips):
                continue  # each failed something the other passed: two different failures, not one flaky run
            red = run_id if mine_red else other
            row = con.execute("SELECT outcome FROM runs WHERE id=?", (red,)).fetchone()
            failed = {r[0] for r in con.execute("SELECT test FROM tests WHERE run_id=? AND outcome='fail'", (red,))}
            flipped = {f["test"] for f in flips}
            wall = _wall_s(con, red)
            if row is None or row["outcome"] != "fail" or not failed or failed - flipped or wall < min_wall_s:
                continue
            meta = _meta(con, run_id)
            scope, key = ("m.repo", meta["repo"]) if meta["repo"] else (
                "r.project", con.execute("SELECT project FROM runs WHERE id=?", (run_id,)).fetchone()[0])
            reds = {red: wall}
            for n in con.execute(f"SELECT m.notes FROM run_meta m JOIN runs r ON r.id=m.run_id WHERE {scope}=? "
                                 "AND m.run_id<>? AND r.t_end>? AND m.notes LIKE '%\"repeat\": {%'",
                                 (key, run_id, (now or time.time()) - REPEAT_WINDOW_S)):
                earlier = (json.loads(n[0]) or {}).get("repeat") or {}
                if isinstance(earlier.get("red"), int):
                    reds.setdefault(earlier["red"], float(earlier.get("wall_s") or 0))
            return {"red": red, "wall_s": wall, "other": run_id if red != run_id else other, "here_red": mine_red,
                    "tests": sorted(failed), "day_runs": len(reds), "day_wall_s": round(sum(reds.values()), 1)}
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        return None
    return None


def repeat_text(n: dict) -> str:
    names = ", ".join(_short(t) for t in n["tests"][:3]) + (" ..." if len(n["tests"]) > 3 else "")
    who = (f"This check ({n['wall_s'] / 60:.1f} min) failed only on {names}, which passed in check #{n['other']}"
           if n.get("here_red") else
           f"Check #{n['red']} ({n['wall_s'] / 60:.1f} min) failed only on {names}, which passed here")
    return (f"[AIEFFICIENCY] {who} on the same files and packages: that red check's time went to an unstable test, not "
            f"to a defect. Long red checks of this repository lost this way in the last 24 h: {n['day_runs']} "
            f"({n['day_wall_s'] / 60:.1f} min). A stable test removes this cost; a rerun only repeats it.")


# --- durations of a long check (1.7.2) ---------------------------------------------------------------------------

DURATIONS_EVERY_S = 20 * 3600
DURATIONS_FILES = 3


def durations_note(con, run_id: int, min_wall_s: float, now: float | None = None) -> dict | None:
    """Where the time of a finished check of at least min_wall_s went (report.durations of this run), at most once per
    repository (all its worktrees; the project without one) and session in DURATIONS_EVERY_S; None for a shorter check,
    a check without per-test times, or a session that already got the line there. Case: a multi-agent session, the
    report was there and nobody ran it."""
    from .report import durations

    try:
        meta = _meta(con, run_id)
        row = con.execute("SELECT project, duration_ms, session FROM runs WHERE id=?", (run_id,)).fetchone()
        if meta is None or row is None:
            return None
        wall = meta["wall_s"] or (row["duration_ms"] or 0) / 1000
        if not wall or wall < min_wall_s:
            return None
        # Once per repository: every worktree has its own project id (a multi-agent session checks each candidate
        # in a new one). And once per session: otherwise one session's run uses the day's line and the full runs
        # of another lead that follow get none.
        scope, key = ("m.repo", meta["repo"]) if meta["repo"] else ("r.project", row["project"])
        if con.execute(
                f"SELECT 1 FROM run_meta m JOIN runs r ON r.id=m.run_id WHERE {scope}=? AND r.session IS ? "
                "AND m.run_id<>? AND r.t_end>? AND m.notes LIKE '%\"durations\": {%' LIMIT 1",
                (key, row["session"], run_id, (now or time.time()) - DURATIONS_EVERY_S)).fetchone():
            return None
        d = durations(con, run_id, top=DURATIONS_FILES)
        if not d.get("runs") or not d.get("tests"):
            return None
        return {"run": run_id, "wall_s": wall, "workers": d.get("workers"), "tests": d["tests"],
                "test_seconds": d["test_seconds"], "slow": d["slow"],
                "files": [[os.path.basename(f["file"]), f["share"]] for f in d["slowest_files"]]}
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        return None


def durations_text(n: dict) -> str:
    wall, workers = n["wall_s"], n.get("workers")
    busy = (f", {workers} workers busy {min(100, round(100 * n['test_seconds'] / (wall * workers)))}% of it"
            if workers else "")
    files = ", ".join(f"{name} {share}%" for name, share in n["files"])
    s = n["slow"]
    slow = ""
    if s.get("tests"):
        save = s.get("saved_wall_s_estimate") or 0
        # 1.7.5: a slow set is fewer tests in this check, not a faster check (the project runner --full runs -m "not slow").
        slow = (f"; {s['tests']} tests of {s['threshold_s']:.0f} s and more take {s['share_of_time']}% of the test time"
                + (f" (a slow set would cut about {save / 60:.0f} min, an estimate, but this check would stop running "
                   "them: an owner decision on coverage, not a speed-up)" if save >= 60 else ""))
    return (f"[AIEFFICIENCY] This check took {wall / 60:.1f} min for {n['tests']} tests{busy}. Largest test files by "
            f"test time: {files}{slow}. Breakdown: `aieff report --durations --run {n['run']}`. "
            f"Session history: `aieff report --speed --run {n['run']}`. "
            "Advice only; once a day per repository and session.")


def _dirty_state(state) -> bool:
    """True when the run's file state is a tree plus a hash of uncommitted changes (results._run_metadata: "tree|hash")."""
    return isinstance(state, str) and "|" in state and not state.endswith("|clean")


def notes_of(con, run_id: int) -> dict | None:
    m = _meta(con, run_id)
    try:
        notes = json.loads(m["notes"]) if m is not None and m["notes"] else None
    except ValueError:
        return None
    if isinstance(notes, dict) and isinstance(notes.get("unstable"), dict) and _dirty_state(m["state"]):
        # 1.8.4 stored "probably unstable" for a dirty copy by comparing its committed test code. The stored
        # claim is not read back: the test or its imports may differ in that copy.
        notes = {**notes, "unstable": {**notes["unstable"], "soft": [], "history": []}}
    return notes


def automatic_lines(con, run_id: int, allow_suppression: bool = True) -> list[str]:
    """Keep full receipt notes. Suppress a recent identical notice across turns of the same actor."""
    from .attribution import digest

    notes = notes_of(con, run_id)
    if not notes or not notes.get("common"):
        return note_lines(notes)
    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        return note_lines(notes)
    common = notes["common"]
    key = digest(row["cwd_key"], row["identity_key"], row["agent_role"], row["task_id"], row["surface"])
    evidence = digest(row["fp_pre"], row["fp_post"], row["env"], row["env_post"], common)
    eligible = bool(
        allow_suppression and not row["independent"] and common.get("evidence") and row["session"] and row["project"]
        and (row["client"] == "claude" or row["client"] == "codex" and row["surface"] and row["turn_id"])
        and row["kind"] == "git"
        and row["cwd_key"] and row["identity_key"] and row["fp_post"] and row["fp_pre"] == row["fp_post"]
        and row["env"] and row["env"] == row["env_post"]
        and (row["agent_role"] == "main" or row["agent_role"] == "subagent" and row["agent"])
    )
    now = time.time()
    try:
        prior = (
            "SELECT fp FROM signals WHERE project=? AND client=? AND session=? AND agent IS ? "
            "AND type='common_cause_notice' AND status='shown' AND key=? AND t BETWEEN ? AND ? ORDER BY id DESC LIMIT 1"
        )
        status = con.execute(
            "INSERT INTO signals(t,project,client,session,agent,type,key,fp,run_id,status,tool_use_id,"
            "agent_role,surface,task_id,turn_id) SELECT ?,?,?,?,?,'common_cause_notice',?,?,?,"
            f"CASE WHEN ? AND ({prior})=? THEN 'suppressed' ELSE 'shown' END, ?,?,?,?,? RETURNING status",
            (now, row["project"], row["client"], row["session"], row["agent"], key, evidence, run_id, eligible,
             row["project"], row["client"], row["session"], row["agent"], key, now - COMMON_NOTICE_WINDOW_S, now,
             evidence, row["tool_use_id"], row["agent_role"], row["surface"], row["task_id"], row["turn_id"]),
        ).fetchone()[0]
    except sqlite3.Error:
        return note_lines(notes)
    return note_lines({**notes, "common": None}) if status == "suppressed" else note_lines(notes)


# --- Loop observations requested through the session report -----------------------------------

LOOP_SAMPLE_LIMIT = 1_000
LOOP_CHECK_GAP_S = 300
LOOP_WAIT_GAP_S = 60
_LOOP_SUMMARY = {
    "same_failure": "Three recorded checks returned the same failure on matching recorded inputs.",
    "alternating_checks": ("Two recorded checks alternated. Each repeated with matching input and result evidence."),
    "empty_waits": "Three recorded waits for the same target set timed out. Worker progress is unknown.",
}


class _CheckResult(NamedTuple):
    identity: str
    invocation: str
    cwd: str
    fingerprint: str
    environment: str
    outcome: str
    exit_code: int | None
    output_hash: str


def _loop_actor(row, client):
    if (not row["surface"] or (client == "codex" and not row["turn_id"])
            or (row["agent_role"] != "main" and not (row["agent_role"] == "subagent" and row["agent"]))):
        return None
    return tuple(row[key] for key in ("surface", "worktree", "agent_role", "agent", "task_id", "turn_id"))


def _loop_result(row):
    """Produce a comparable result only from a complete observation linked to its own receipt."""
    if row["event"] not in ("post", "postfail") or not row["tool_use_id"] or not row["event_key"]:
        return None
    if (row["action"] == "wait-timeout" and row["activity_key"] and row["elapsed_ms"] is not None
            and row["duration_source"] in ("client_duration", "hook_interval")):
        return row["activity_key"]
    if row["receipt_id"] is None or row["outcome"] not in ("pass", "fail"):
        return None
    if (not all(row[key] for key in ("identity_key", "invocation_key", "cwd_key", "fp_pre", "env", "out_hash"))
            or row["fp_pre"] != row["fp_post"] or row["env"] != row["env_post"]
            or row["t_start"] is None or row["t_end"] is None
            or not row["t_start"] <= row["t_end"] <= row["t"]):
        return None
    return _CheckResult(*(row[key] for key in (
        "identity_key", "invocation_key", "cwd_key", "fp_pre", "env", "outcome", "exit_code", "out_hash",
    )))


def _loop_pattern(recent):
    """Classify a suffix of non-overlapping observations and return its kind and evidence length."""
    sig = [signature for _, signature in recent]
    if len(sig) < 3:
        return None, 0
    latest = sig[-1]
    if isinstance(latest, str):
        return ("empty_waits", 3) if sig[-3:] == [latest] * 3 else (None, 0)
    if latest.outcome == "fail" and sig[-3:] == [latest] * 3:
        return "same_failure", 3
    if len(sig) == 4:
        a, b, next_a, next_b = sig
        if (a == next_a and b == next_b and a.identity != b.identity
                and (a.cwd, a.fingerprint) == (b.cwd, b.fingerprint) and "fail" in (a.outcome, b.outcome)):
            return "alternating_checks", 4
    return None, 0


def loop_opportunities(con, project: str | list[str], client: str, session: str, since: float, top: int) -> list[dict]:
    """Read a bounded slice of retained events. Each observation describes known calls, not intent or worker state.
    `project` is one project ID or a list of them (the worktrees of one repository)."""
    from .checkrun import RECEIPT_VERSION
    from .screen import NOT_SAMPLED_SQL

    projects = json.dumps([project] if isinstance(project, str) else sorted(project))
    rows = con.execute(
        "WITH sample AS (SELECT rowid AS obs_id,* FROM measurements WHERE project IN (SELECT value FROM json_each(?)) "
        f"AND client=? AND session=? AND t>=? AND {NOT_SAMPLED_SQL} "
        "ORDER BY t DESC, rowid DESC LIMIT ?) "
        "SELECT m.*,r.id AS receipt_id,r.identity_key,r.invocation_key,r.cwd_key,r.fp_pre,r.fp_post,r.env,r.env_post,r.out_hash,"
        "r.outcome,r.exit_code,r.t_start,r.t_end,r.duration_ms FROM sample m LEFT JOIN runs r "
        "ON r.id=m.run_id AND r.project=m.project AND r.client=m.client AND r.session=m.session "
        "AND r.tool_use_id=m.tool_use_id AND COALESCE(r.agent,'')=COALESCE(m.agent,'') AND r.agent_role=m.agent_role "
        "AND r.surface=m.surface AND r.task_id IS m.task_id AND r.turn_id IS m.turn_id "
        "AND r.kind='git' AND r.source='hook' AND r.receipt_version=? AND r.independent=0 "
        "WHERE m.event IN ('post','postfail','sessionstart','compact','run_decision','receipt_wait') "
        "ORDER BY m.t DESC,m.obs_id DESC",
        (projects, client, session, since, LOOP_SAMPLE_LIMIT, RECEIPT_VERSION),
    ).fetchall()
    wait_calls = {}
    ambiguous_waits = set()
    for row in rows:
        if row["tool_use_id"] and (row["action"] or "").startswith("wait-"):
            key = (_loop_actor(row, client), row["tool_use_id"])
            target = row["activity_key"]
            if wait_calls.setdefault(key, target) != target:
                ambiguous_waits.add(key)
    lanes = {}
    last_reported = {}
    findings = []
    for row in reversed(rows):
        if row["action"] == "duplicate":
            continue
        actor = _loop_actor(row, client)
        if actor is None:
            # Unattributed activity can be a boundary within any of this session's lanes.
            lanes.clear()
            last_reported.clear()
            continue
        signature = None if (actor, row["tool_use_id"]) in ambiguous_waits else _loop_result(row)
        if signature is None:
            lanes.pop(actor, None)
            last_reported.pop(actor, None)
            continue
        recent = lanes.setdefault(actor, deque(maxlen=4))
        is_wait = isinstance(signature, str)
        if recent:
            previous, previous_signature = recent[-1]
            started = row["t"] - row["elapsed_ms"] / 1000 if is_wait else row["t_start"]
            previous_finished = previous["t"] if isinstance(previous_signature, str) else previous["t_end"]
            gap = started - previous_finished
            if (is_wait != isinstance(previous_signature, str)
                    or not 0 <= gap <= (LOOP_WAIT_GAP_S if is_wait else LOOP_CHECK_GAP_S)):
                recent.clear()
                last_reported.pop(actor, None)
        if any(observed["tool_use_id"] == row["tool_use_id"] for observed, _ in recent):
            continue
        recent.append((row, signature))
        label, count = _loop_pattern(recent)
        if label is None:
            last_reported.pop(actor, None)
            continue
        pattern = (label, frozenset(sig for _, sig in list(recent)[-count:]))
        if last_reported.get(actor) == pattern:
            continue
        last_reported[actor] = pattern
        evidence = [observed for observed, _ in list(recent)[-count:]]
        duration_field = "elapsed_ms" if is_wait else "duration_ms"
        times = [observed[duration_field] for observed in evidence]
        findings.append({
            "type": label, "summary": _LOOP_SUMMARY[label], "count": count,
            "agent_role": row["agent_role"], "agent": row["agent"], "turn_id": row["turn_id"],
            "tool_call_ids": [observed["tool_use_id"] for observed in evidence],
            "receipt_ids": [observed["receipt_id"] for observed in evidence if observed["receipt_id"] is not None],
            "first_at": evidence[0]["t"], "recorded_at": row["t"],
            "elapsed_ms": round(sum(times), 2) if all(value is not None for value in times) else None,
        })
    return list(reversed(findings[-top:]))


# --- card: shared failures still open ------------------------------------------------------------------------

def card_line(con, root: str, window_h: float = 48, now: float | None = None) -> str | None:
    repo = repo_common_dir(root)
    if not repo:
        return None
    now = now or time.time()
    rows = con.execute(
        "SELECT t.test, t.sig, t.code, m.branch, m.state, m.t, t.run_id FROM tests t JOIN run_meta m ON "
        "m.run_id=t.run_id WHERE m.repo=? AND t.outcome='fail' AND t.sig<>'' AND t.code<>'' AND m.state IS NOT NULL "
        "AND m.ingest_status='complete' AND m.changed_during=0 AND m.t BETWEEN ? AND ? "
        "AND NOT EXISTS(SELECT 1 FROM tests p JOIN run_meta pm ON pm.run_id=p.run_id "
        "WHERE p.test=t.test AND p.outcome='pass' AND pm.repo=m.repo AND pm.ingest_status='complete' "
        "AND pm.changed_during=0 AND pm.t>m.t AND pm.t<=?)",
        (repo, now - window_h * 3600, now, now)).fetchall()
    groups: dict = {}
    for r in rows:
        if _named(r["branch"]):
            groups.setdefault((r["test"], r["sig"], r["code"]), []).append(r)
    items = []
    for group in groups.values():
        branches = {r["branch"] for r in group}
        if len(branches) < 2 or len({r["state"] for r in group}) < 2:
            continue
        first = min(group, key=lambda r: (r["t"], r["run_id"]))
        items.append(f"{_short(first['test'])} on {len(branches)} branches since check #{first['run_id']}")
    if not items:
        return None
    return "known shared failures with matching signatures and direct test code: " + "; ".join(items[:2])


# --- 3. outdated before it ends ------------------------------------------------------------------------------

def add_mark(con, root: str, branch: str | None, kind: str, minutes: float, by: str, done: bool = False) -> dict:
    info = repo_info(root)
    repo = info.get("repo") or os.path.normcase(os.path.abspath(root))
    branch = branch or info.get("branch") or ""
    now = time.time()
    if done:
        n = con.execute("UPDATE marks SET done=? WHERE repo=? AND branch=? AND kind=? AND done IS NULL",
                        (now, repo, branch, kind)).rowcount
        return {"repo": repo, "branch": branch, "kind": kind, "closed": n}
    con.execute("INSERT INTO marks(repo, branch, kind, t, until, done, by) VALUES(?,?,?,?,?,NULL,?)",
                (repo, branch, kind, now, now + minutes * 60, by))
    return {"repo": repo, "branch": branch, "kind": kind, "until": now + minutes * 60}


def _slug(s: str) -> str:
    return re.sub(r"[\\/_ .]+", "-", s.strip().lower()).strip("-")


def _recent_file(folder: str, since: float) -> float | None:
    n = 0
    for dirpath, _dirs, names in os.walk(folder):
        for name in names:
            n += 1
            try:
                m = os.path.getmtime(os.path.join(dirpath, name))
            except OSError:
                continue
            if m >= since:
                return m
            if n >= REVIEW_SCAN_MAX:
                return None
    return None


def review_dirs_active(main: str, branch: str, globs: list[str], minutes: float, now: float) -> list[str]:
    if not branch or branch == "HEAD":
        return []
    slug, tail = _slug(branch), _slug(branch.rsplit("/", 1)[-1])
    out = []
    for g in globs:
        for d in glob_dirs(main, g):
            name = _slug(os.path.basename(d.rstrip("\\/")))
            named = name in (slug, tail) or name.startswith(slug + "-") or fnmatch.fnmatch(name, f"*{slug}")
            if named and _recent_file(d, now - minutes * 60) is not None:
                out.append(d)
    return out


def glob_dirs(base: str, pattern: str) -> list[str]:
    import glob as _glob

    return [p for p in _glob.glob(os.path.join(base, pattern)) if os.path.isdir(p)]


def expected_s(con, project: str, loose: str) -> float | None:
    rows = con.execute("SELECT duration_ms FROM runs WHERE project=? AND loose_key=? AND duration_ms>0 "
                       "AND outcome IN ('pass','fail','unknown') ORDER BY t_end DESC LIMIT 5", (project, loose)).fetchall()
    vals = sorted(r[0] for r in rows)
    return vals[len(vals) // 2] / 1000 if vals else None


def long_check(con, project: str, loose: str, cfg) -> tuple[float | None, bool]:
    """(usual duration in seconds, whether the check is long). Long: usually at least long_check_minutes, or the
    project's full check ([checks] full). Under parallel work the same full check took 22 min against a 9-min
    median of quiet days, so the median alone missed it. One indexed query, no snapshot: callers ask it before
    they take one."""
    from . import checkrun

    exp = expected_s(con, project, loose)
    full = str((cfg.checks or {}).get("full") or "")
    is_full = bool(full) and checkrun.keys_for(full)[3] == loose
    return exp, is_full or (exp is not None and exp >= cfg.long_check_minutes * 60)


def stale_reasons(con, root: str, project: str, loose: str, changed_files: int, cfg, now: float | None = None,
                  exclude_run: int = 0) -> tuple[float | None, list[str]]:
    """(usual duration in seconds, reasons) when a long check may be outdated before it ends; reasons [] otherwise."""
    from . import checkrun

    now = now or time.time()
    exp, long = long_check(con, project, loose, cfg)
    if not long:
        return exp, []
    from .results import _git, _text  # not for a short check: results costs about 10 ms to import

    info = repo_info(root)
    branch = info.get("branch") or ""
    reasons = []
    if info:
        stamps = _text(_git(root, "log", f"--since={int(now - COMMIT_WINDOW_S)}", "--format=%ct", "HEAD")).split()
        if len(stamps) >= COMMITS_ACTIVE:
            reasons.append(f"the branch got {len(stamps)} commits in the last {COMMIT_WINDOW_S // 60} min")
    for r in con.execute("SELECT * FROM runs WHERE outcome='running' AND source='run' AND id<>? ORDER BY t_start DESC "
                         "LIMIT 10", (exclude_run,)).fetchall():
        if not (checkrun.runner_alive(r) or checkrun._starting(r)):
            continue
        same_copy = os.path.normcase(os.path.abspath(r["root"] or "")) == os.path.normcase(os.path.abspath(root))
        if same_copy or (info and repo_info(r["root"] or "").get("repo") == info["repo"]
                         and repo_info(r["root"]).get("branch") == branch):
            reasons.append(f"check #{r['id']} (`{(r['cmd_key'] or '')[:60]}`) is running on this branch")
            break
    # Uncommitted files are the normal state of a copy during work: alone they made this advice appear almost every
    # time. They count only together with branch activity (recent commits or a running check).
    if changed_files and reasons:
        reasons.insert(0, f"the copy has {changed_files} uncommitted file(s)")
    if info:
        for m in con.execute("SELECT * FROM marks WHERE repo=? AND branch=? AND done IS NULL AND until>?",
                             (info["repo"], branch, now)).fetchall():
            reasons.append(f"a {m['kind']} of this branch is marked as running since {_ago(m['t'], now)}")
            break
        dirs = review_dirs_active(info["main"], branch, cfg.review_dirs, cfg.review_active_minutes, now)
        if dirs:
            reasons.append(f"review folder {os.path.basename(dirs[0])} was written in the last "
                           f"{cfg.review_active_minutes:.0f} min")
    return exp, reasons


STALE_REPEAT_S = 6 * 3600


def stale_once(con, root: str, loose: str, state: str | None, now: float | None = None) -> bool:
    """True the first time for this check, branch and file state (then recorded): the advice is shown once, not on
    every start of the same check on the same state."""
    now = now or time.time()
    info = repo_info(root)
    key = f"{info.get('repo') or root}|{info.get('branch') or ''}|{loose}"[:400]
    seen = con.execute("SELECT 1 FROM signals WHERE type='stale_advice' AND key=? AND COALESCE(fp,'')=? AND t>=?",
                       (key, state or "", now - STALE_REPEAT_S)).fetchone()
    if seen:
        return False
    con.execute("INSERT INTO signals(t, project, client, session, agent, type, key, fp, status) "
                "VALUES(?, '', '', '', '', 'stale_advice', ?, ?, 'shown')", (now, key, state or ""))
    return True


def stale_text(exp_s: float | None, reasons: list[str], *, generic: bool = False) -> str:
    usual = f"usually takes {exp_s / 60:.0f} min here" if exp_s else "is the project's full check"
    prefix = "This check" if generic else f"This check {usual} and"
    return (f"[AIEFFICIENCY] {prefix} may be outdated before it ends: "
            + "; ".join(reasons) + ". Consider running it once those changes settle, or a narrower check now "
            "(advice only; nothing was held).")


def _recent_full_failures(con, repository: str, now: float) -> list[str]:
    from .checkrun import EXPECTED_RED_JOIN
    from .project_receipts import _RECEIPT
    from .redact import redact

    rows = con.execute(
        "SELECT r.id, m.receipt, t.test, t.file FROM run_meta m JOIN runs r ON r.id=m.run_id "
        "JOIN tests t ON t.run_id=r.id " + EXPECTED_RED_JOIN +
        " WHERE marked.id IS NULL AND m.repo=? AND m.t>? AND m.t<=? "
        "AND m.ingest_status='complete' AND r.outcome='fail' AND t.outcome='fail' "
        "AND m.receipt LIKE '%full_%' AND t.seconds>0 AND t.seconds<10 "
        "AND t.file<>'' "
        # A test that passed in a later run of the same repository is fixed: the advice once named a failure for
        # two more runs after three later runs had passed the test. JUnit may leave the file empty there.
        "AND NOT EXISTS (SELECT 1 FROM run_meta m2 JOIN tests p ON p.run_id=m2.run_id WHERE m2.repo=m.repo "
        "AND m2.t>m.t AND m2.t<=? AND m2.ingest_status='complete' AND p.test=t.test AND p.outcome='pass') "
        # Nor after a later green full run: the fix may rename the test, which then never passes under its old name
        # (a renamed parametrised case was named for three more runs after a green full run no longer had it).
        "AND NOT EXISTS (SELECT 1 FROM run_meta m3 JOIN runs r3 ON r3.id=m3.run_id WHERE m3.repo=m.repo "
        "AND m3.t>m.t AND m3.t<=? AND m3.ingest_status='complete' AND m3.receipt LIKE '%full_%' AND r3.outcome='pass') "
        "ORDER BY m.t DESC, r.id DESC, t.test LIMIT 100",
        (repository, now - 86400, now, now, now),
    )
    failures = {}
    for row in rows:
        match = _RECEIPT.fullmatch(os.path.basename(row["receipt"]))
        if match is None or match[1] != "full":
            continue
        key = row["file"], row["test"]
        if key not in failures:
            classname, _, case = key[1].partition("::")
            qualified = classname.removeprefix(key[0][:-3].replace("/", ".")).lstrip(".")
            node = "::".join(part for part in (qualified, case) if part) if case else classname
            failures[key] = f'{redact(key[0])}::{redact(node)} (#{row["id"]})'
        if len(failures) == 3:
            break
    return list(failures.values())


def _failures_seen(con, session: str, basis: str, now: float, kind: str = "recent_failures") -> bool:
    """The same advice line was already shown in this session."""
    return bool(session) and con.execute(
        "SELECT 1 FROM signals WHERE type='start_advice' AND key=? AND session=? AND detail=? "
        "AND t>? LIMIT 1", (kind, session, basis, now - 86400)).fetchone() is not None


TARGETED_FIRST_TAIL = "run the tests of the change first, the full run only after them (advice only; nothing was held)."
_FAILED_TAIL = "fix it first, the full run only after it passes (advice only; nothing was held)."


def targeted_commands(cfg) -> list[str]:
    """The project's targeted checks ([[checks.rule]] run) while [checks] targeted_first is on; [] = no such notion."""
    rules = (cfg.checks or {}).get("rule")
    if not cfg.targeted_first or not isinstance(rules, list):
        return []
    return [rule["run"] for rule in rules
            if isinstance(rule, dict) and isinstance(rule.get("run"), str) and rule["run"].strip()]


def _runner_targeted_first(root: str, repository: str) -> tuple[str, str] | None:
    """(advice, basis) before the runner's --full when no --changed or --tests receipt checked these files; None when
    a check passed on them (a passing full run is reused by the runner) or the receipts cannot be read."""
    from .project_receipts import tree_receipts

    found = tree_receipts(root, repository)
    if found is None:
        return None
    tree, receipts = found
    if any(r["verdict"] == "green" for r in receipts):
        return None
    red = next((r for r in receipts if r["verdict"] == "red" and (r["mode"] != "full" or r["escalated"])), None)
    if red:
        return f"[AIEFFICIENCY] The targeted check of these files failed ({red['file']}): " + _FAILED_TAIL, f"red={red['file']}"
    return (f"[AIEFFICIENCY] No run_checks --changed or --tests receipt on this tree ({tree[:7]}) yet: "
            + TARGETED_FIRST_TAIL, f"none={tree}")


def _declared_targeted_first(con, project: str, loose: str, fp, cfg, commands: list[str],
                             now: float) -> tuple[str, str] | None:
    """(advice, basis) before the project's [checks] full when none of its [[checks.rule]] checks finished on these
    files (the recorded file state of AIEFFICIENCY receipts); None for another command, a short full check or a pass."""
    from . import checkrun

    full = str((cfg.checks or {}).get("full") or "")
    if not full or not fp.value or checkrun.keys_for(full)[3] != loose:
        return None
    exp = expected_s(con, project, loose)
    if exp is not None and exp < cfg.long_check_minutes * 60:
        return None
    looses = {checkrun.keys_for(command)[3] for command in commands} | {loose}
    base = checkrun._base_value(fp.value)
    rows = con.execute(
        f"SELECT id, outcome, loose_key, fp_pre, fp_post FROM runs WHERE project=? AND outcome IN ('pass','fail') "
        f"AND loose_key IN ({','.join('?' * len(looses))}) AND t_end>? ORDER BY t_end DESC LIMIT 200",
        (project, *sorted(looses), now - 7 * 86400)).fetchall()
    same = [r for r in rows if base in (checkrun._base_value(r["fp_pre"]), checkrun._base_value(r["fp_post"]))]
    if any(r["outcome"] == "pass" for r in same):
        return None
    red = next((r for r in same if r["loose_key"] != loose), None)
    if red:
        return f"[AIEFFICIENCY] The targeted check #{red['id']} failed on these files: " + _FAILED_TAIL, f"red=#{red['id']}"
    text = ("[AIEFFICIENCY] No targeted check of this project ([[checks.rule]] in .aiefficiency.toml; `aieff plan` "
            "names it) finished on these files yet: ")
    return text + TARGETED_FIRST_TAIL, f"none={base}"[:300]


def start_advice(con, root: str, project: str, loose: str, fp, cfg, *,
                 command: str = "", cwd: str = "", argv: tuple[str, ...] | None = None,
                 exclude_run: int = 0, trace: list | None = None, session: str = "") -> str | None:
    """The existing preflight, with duration and recent failures if the runner exposes evidence. Each line shown
    adds (advice kind, what it is based on) to `trace` for record_start_advice. Before a selective run
    (--tests, --changed) the recent failures are named once per session and failure set (`session`): on the real
    database 149 of 325 selective runs in 7 days would have repeated it, 4 shows remain."""
    trace = [] if trace is None else trace
    from . import classify

    lines = []
    flags = None
    now = time.time()
    if "run_checks" in command.casefold() and fp.kind == "git":
        from . import project_receipts, results  # about 10 ms to import: only the project runner's own checks use them

        call = classify.parse_run_checks(command, cwd, argv)
        flags = project_receipts._runner_options(call.args) if call else None
        if flags:
            repo = results.repo_common_dir(root)
            script = os.path.abspath(call.script or os.path.join(cwd, "scripts", "run_checks.py"))
            script_root = os.path.dirname(os.path.dirname(script))
            if (repo and os.path.normcase(script) == os.path.normcase(os.path.join(script_root, "scripts", "run_checks.py"))
                    and os.path.isfile(script) and results.repo_common_dir(script_root) == repo):
                previous = project_receipts.last_comparable_run(root, cwd, flags, repo, now)
                if previous:
                    if previous["duration_s"] < cfg.long_check_minutes * 60:
                        return None
                    workers = previous["workers"]
                    mode = "one stream (--workers off)" if workers == "off" else f"{workers} workers"
                    lines.append(f"[AIEFFICIENCY] Last comparable --{previous['mode']} on this worktree: "
                                 f"{previous['duration_s'] / 60:.1f} min, {mode}.")
                    trace.append(("last_comparable", previous["file"]))
                failures = _recent_full_failures(con, repo, now)  # every runner mode: --full, --tests, --changed
                basis = ",".join(dict.fromkeys(re.findall(r"\(#(\d+)\)$", item)[0] for item in failures))
                if failures and ("--full" in flags or not _failures_seen(con, session, basis, now)):
                    lines.append("[AIEFFICIENCY] Fast tests that failed full runs here in the last 24 h: "
                                 + ", ".join(failures) + ".")
                    trace.append(("recent_failures", basis))
                # The runner's own --changed/--tests are the targeted checks; [[checks.rule]] says the project uses
                # them. Another receipt folder (--receipts-dir) is not searched, so it gets no advice.
                if ("--full" in flags and "--receipts-dir" not in command and targeted_commands(cfg)
                        and (first := _runner_targeted_first(root, repo))
                        and not _failures_seen(con, session, first[1], now, "targeted_first")):
                    lines.insert(0, first[0])
                    trace.append(("targeted_first", first[1]))
    elif command and "run_checks" not in command.casefold() and fp.value and (commands := targeted_commands(cfg)):
        first = _declared_targeted_first(con, project, loose, fp, cfg, commands, now)
        if first and not _failures_seen(con, session, first[1], now, "targeted_first"):
            lines.append(first[0])
            trace.append(("targeted_first", first[1]))
    exp, reasons = stale_reasons(con, root, project, loose, fp.files if fp.kind == "git" and fp.value else 0, cfg, now,
                                 exclude_run=exclude_run)
    if reasons and stale_once(con, root, loose, fp.value, now):
        lines.append(stale_text(exp, reasons, generic=bool(flags)))
        running = re.findall(r"check #(\d+) ", " ".join(reasons))
        trace.append(("stale", f"reasons={len(reasons)}" + "".join(f",running=#{rid}" for rid in running)))
    return "\n".join(lines) or None


def record_start_advice(con, actor, project: str, trace: list, run_id: int | None, fp: str | None = None) -> None:
    """One signal start_advice per pre-start advice line actually shown: key = advice kind, detail = the
    receipt or reasons it is based on, run_id = the run it was shown before when known, tool_use_id = the call."""
    now = time.time()
    for kind, basis in trace:
        con.execute(
            "INSERT INTO signals(t, project, client, session, agent, type, key, fp, run_id, status, detail, "
            "tool_use_id, agent_role, surface, task_id, turn_id) "
            "VALUES(?,?,?,?,?,'start_advice',?,?,?,'shown',?,?,?,?,?,?)",
            (now, project or "", actor.client, actor.session or "", actor.agent or "", kind, fp, run_id or None,
             (basis or "")[:300], actor.call, actor.role, actor.surface, actor.task, actor.turn))

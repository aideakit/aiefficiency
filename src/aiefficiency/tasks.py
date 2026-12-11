"""Priority tasks of a repository (1.9.7).

The speed advisor's answer names its top remedy in a PRIORITY block (speed_agent.priority_of). Recording the answer
makes it a task of the repository, not of the session: one remedy id is one task, kept in the speed state folder, which
a new state generation copies (runtime_state.STATE_FILES). Statuses: open -> taken -> applied | declined | escalated |
superseded | expired (72 h after it opened; shown, never dropped). The lead, or the executor it assigned,
takes the task (`aieff tasks take`); a claim lapses when the taking session shows no activity for 30 min (a renewed take,
a check it ran). Only the taker declines, with a reason; applied needs evidence (a commit or receipts). For a pair of
receipts `#N,#M` AIEFFICIENCY writes the verdict (run_compare.verdict); a flaky-test remedy (metric failures:<test>) is
judged by that test's failures in the checks after it (run_compare.failure_count). AIEFFICIENCY records who took and who
resolved a task; it does not check roles. A remedy the owner or the maintainer decides starts as `escalated`.

Delivery, one text everywhere (line()): the last line of `aieff run|result|wait` and a field of their --json, a line
after the session-start card and before a check command, never to a subagent; OPEN_TASKS.md for the owner next to the
speed reports. There is no message to the user yet: Codex does not show a hook's systemMessage in `codex exec`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Self

EXPIRE_S = 72 * 3600
CLAIM_SILENT_S = 30 * 60
LIVE = ("open", "taken")
FILE = "tasks.json"
OWNER_FILE = "OPEN_TASKS.md"
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,47}")
METRIC_RE = re.compile(r"step:[\w.-]{1,60}|tests_total|wall|failures:\S.{0,199}|none")
DECIDERS = {"lead": "lead", "owner": "owner", "maintainer": "maintainer"}
STATUS_TEXT = {"open": "open", "taken": "taken", "applied": "applied", "declined": "declined",
               "escalated": "escalated to the owner", "superseded": "superseded", "expired": "expired"}
RESOLUTIONS = ("applied", "declined", "escalated")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_PAIR = re.compile(r"#?(\d+)\s*,\s*#?(\d+)")
_ONE = re.compile(r"#(\d+)")


class Busy(RuntimeError):
    """Another process holds the tasks lock."""


def _dir() -> Path:
    from .speed_agent import _dir as speed_dir

    return speed_dir()


def _path() -> Path:
    return _dir() / FILE


def exists() -> bool:
    return _path().is_file()


def load() -> list[dict]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("tasks") if isinstance(data, dict) else None
    return [t for t in items or [] if isinstance(t, dict) and t.get("id") and t.get("repo")]


class _Locked:
    """The tasks file under the speed folder's lock discipline (speed_agent._acquire); saves on a clean exit when
    `changed` is set."""

    def __enter__(self) -> Self:
        from .speed_agent import _acquire

        _dir().mkdir(parents=True, exist_ok=True)
        self.lock = _dir() / "tasks.lock"
        for _ in range(50):
            if _acquire(self.lock, 0):
                break
            time.sleep(0.1)
        else:
            raise Busy("another AIEFFICIENCY process is changing the tasks; try again in a few seconds")
        self.tasks = load()
        self.changed = False
        return self

    def __exit__(self, kind, value, tb) -> None:
        from .speed_agent import _write

        try:
            if kind is None and self.changed:
                _write(_path(), json.dumps({"version": 1, "tasks": self.tasks}, ensure_ascii=False, indent=1))
        finally:
            self.lock.unlink(missing_ok=True)


def scope_of(root: str, kind: str) -> str:
    """The repository key of a folder, as the speed job stores it (run_meta.repo: the shared Git directory, the same
    for every worktree), or the project id outside Git."""
    from .checkrun import git_common_dir
    from .paths import project_id

    if kind == "git" and (common := git_common_dir(root)):
        return common
    return project_id(root)


def _opened(t: dict) -> float:
    return float(t.get("opened") or t.get("created") or 0)


def _last_seen(t: dict, con=None) -> float:
    taken = t.get("taken") if isinstance(t.get("taken"), dict) else {}
    seen = float(taken.get("seen") or taken.get("t") or 0)
    if con is not None and taken.get("session"):
        try:
            row = con.execute("SELECT MAX(MAX(t_start, COALESCE(t_end, 0))) FROM runs WHERE session=?",
                              (taken["session"],)).fetchone()
            seen = max(seen, float(row[0] or 0))
        except (sqlite3.Error, TypeError, ValueError):
            pass
    return seen


def effective(t: dict, now: float, con=None) -> str:
    """The status as of now: a live task past 72 h is expired, a claim of a silent session lapsed (open)."""
    status = str(t.get("status"))
    if status in LIVE and now - _opened(t) > EXPIRE_S:
        return "expired"
    if status == "taken" and now - _last_seen(t, con) > CLAIM_SILENT_S:
        return "open"
    return status


def _event(t: dict, now: float, what: str, actor=None, note: str | None = None) -> None:
    entry = {"t": now, "event": what}
    if actor is not None:
        entry.update(client=actor.client, session=actor.session)
    if note:
        entry["note"] = note[:300]
    t.setdefault("history", []).append(entry)


def _expire(tasks: list[dict], now: float) -> set[str]:
    """Persist the 72-hour expiry; the repositories whose tasks changed."""
    scopes = set()
    for t in tasks:
        if t.get("status") in LIVE and now - _opened(t) > EXPIRE_S:
            t["status"] = "expired"
            t["resolution"] = {"status": "expired", "t": _opened(t) + EXPIRE_S}
            _event(t, now, "expired", note="72 h without a resolution")
            scopes.add(t["repo"])
    return scopes


def _sentence(text) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) > 300:
        text = text[:299].rstrip() + "…"
    return text.rstrip(" .") + "." if text else ""


def _ago(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


def line(t: dict, now: float, con=None, more: int = 0) -> str:
    """The task line for the lead (the same text on every channel)."""
    from .messages import aieff

    a, tid = aieff(), t["id"]
    state = ""
    status = effective(t, now, con)
    taken = t.get("taken") if isinstance(t.get("taken"), dict) else {}
    if status == "taken":
        state = (f" Taken by {taken.get('client') or 'unknown'} session {str(taken.get('session') or '?')[:8]} "
                 f"{_ago(now - float(taken.get('t') or now))} ago.")
    elif t.get("status") == "taken":
        state = " Its claim lapsed (the taking session was silent for 30 min): free to take."
    text = (f"[AIEFFICIENCY] PRIORITY TASK {tid} for this repository's lead, before the next full check: "
            f"{_sentence(t.get('action'))} Verify: {_sentence(t.get('verify'))}{state} Take it: `{a} tasks take {tid}`; "
            f"resolve: `{a} tasks resolve {tid} --applied --evidence <commit|#N,#M>` or `--declined \"<why>\"` or "
            f"`--escalated \"<what the owner decides>\"`.")
    if more:
        text += f" {more} more: `{a} tasks`."
    return text


def _live_of(scope: str, now: float, con=None) -> list[dict]:
    live = [t for t in load() if t["repo"] == scope and effective(t, now, con) in LIVE]
    return sorted(live, key=_opened)


def repo_task(root: str, kind: str, con=None, now: float | None = None) -> dict | None:
    """The repository's first live task as a --json field, or None; reads nothing when there are no tasks."""
    if not root or not exists():
        return None
    now = now or time.time()
    live = _live_of(scope_of(root, kind), now, con)
    if not live:
        return None
    t = live[0]
    return {"id": t["id"], "status": effective(t, now, con), "action": t.get("action"), "verify": t.get("verify"),
            "metric": t.get("metric"), "decider": t.get("decider"), "more": len(live) - 1,
            "line": line(t, now, con, len(live) - 1)}


def repo_line(root: str, kind: str, con=None, now: float | None = None) -> str | None:
    task = repo_task(root, kind, con, now)
    return task["line"] if task else None


# --- creation from an advisor answer ---------------------------------------------------------------------------

def from_answer(block: dict, *, scope: str, main: str, project: str, case: str, rid, proposal: int | None,
                by: dict | None, now: float | None = None) -> tuple[dict, str]:
    """A valid PRIORITY block (speed_agent.priority_of) of a recorded answer becomes the repository's task: created,
    "repeated" (the remedy is open or taken already: one remedy, one task), "reopened" (it had expired), or
    "closed" (resolved earlier: the repeat is counted, the resolution stays). A block naming `Supersedes: <id>`
    replaces that live task. Decider owner or maintainer: the task starts escalated."""
    now = now or time.time()
    with _Locked() as box:
        scopes = _expire(box.tasks, now) | {scope}
        same = next((t for t in box.tasks if t["repo"] == scope and t["id"] == block["id"]), None)
        if same is None:
            decider = block["decider"]
            t = {"id": block["id"], "repo": scope, "main": main, "project": project, "case": case, "rid": rid,
                 "proposal": proposal, "created": now, "opened": now, "action": block["action"],
                 "verify": block["verify"], "metric": block["metric"], "expected": block.get("expected"),
                 "decider": decider, "by": by or {}, "status": "open", "repeats": 0}
            _event(t, now, "created", note=f"case {case}, request {rid}")
            if decider != "lead":
                t["status"] = "escalated"
                t["resolution"] = {"status": "escalated", "t": now, "reason": f"decider: {decider}"}
                _event(t, now, "escalated", note=f"the advisor names {decider} as the decider")
            box.tasks.append(t)
            what = "created"
        else:
            t = same
            t["repeats"] = int(t.get("repeats") or 0) + 1
            t["last_t"] = now
            if t.get("status") == "expired":
                t.update(status="open", opened=now, taken=None, resolution=None, action=block["action"],
                         verify=block["verify"], metric=block["metric"])
                _event(t, now, "reopened", note=f"proposed again in request {rid}")
                what = "reopened"
            elif t.get("status") in LIVE:
                _event(t, now, "repeated", note=f"proposed again in request {rid}")
                what = "repeated"
            else:
                _event(t, now, "proposed again", note=f"request {rid}; stays {t.get('status')}")
                what = "closed"
            if proposal is not None:
                t["case"], t["proposal"] = case, proposal
        old = block.get("supersedes")
        if old and old != t["id"]:
            prev = next((x for x in box.tasks if x["repo"] == scope and x["id"] == old and x.get("status") in LIVE),
                        None)
            if prev is not None:
                prev["status"] = "superseded"
                prev["resolution"] = {"status": "superseded", "t": now, "reason": f"replaced by {t['id']}"}
                _event(prev, now, "superseded", note=f"replaced by {t['id']}")
        box.changed = True
        task = dict(t)
    for s in scopes:
        write_owner_file(s)
    return task, what


# --- taking and resolving ----------------------------------------------------------------------------------------

def _find(box: _Locked, scope: str, tid: str) -> dict | None:
    return next((t for t in box.tasks if t["repo"] == scope and t["id"] == tid), None)


def _same_taker(t: dict, actor) -> bool:
    taken = t.get("taken") if isinstance(t.get("taken"), dict) else {}
    if not taken:
        return False
    if taken.get("session") or actor.session:
        return taken.get("session") == actor.session
    return taken.get("client") == actor.client


def take(scope: str, tid: str, actor, con=None, now: float | None = None) -> tuple[int, str]:
    now = now or time.time()
    with _Locked() as box:
        scopes = _expire(box.tasks, now)
        box.changed = bool(scopes)
        t = _find(box, scope, tid)
        if t is None:
            return 2, f"no task {tid} in this repository; `aieff tasks` lists them"
        status = effective(t, now, con)
        if status not in LIVE:
            return 2, f"task {tid} is {status}; nothing to take"
        if status == "taken" and not _same_taker(t, actor):
            taken = t["taken"]
            return 2, (f"task {tid} is taken by {taken.get('client')} session {str(taken.get('session') or '?')[:8]} "
                       f"{_ago(now - float(taken.get('t') or now))} ago; it becomes free after 30 min of that "
                       "session's silence")
        renewed = status == "taken"
        t["status"] = "taken"
        t["taken"] = {"client": actor.client, "session": actor.session, "agent": actor.agent,
                      "t": float(t["taken"]["t"]) if renewed else now, "seen": now}
        _event(t, now, "claim renewed" if renewed else "taken", actor)
        box.changed = True
        scopes.add(scope)
    for s in scopes:
        write_owner_file(s)
    return 0, (f"task {tid}: claim renewed" if renewed else
               f"task {tid} taken; resolve it before the next full check (`aieff tasks resolve {tid} ...`); "
               "repeat the take to keep it while you work without running checks")


def parse_evidence(text: str | None) -> dict | None:
    """`#N,#M` (a receipt pair before and after), `#N` (one receipt) or a commit hash; None when it is neither."""
    s = (text or "").strip()
    if m := _PAIR.fullmatch(s):
        return {"receipts": [int(m.group(1)), int(m.group(2))]}
    if m := _ONE.fullmatch(s):
        return {"receipts": [int(m.group(1))]}
    if _COMMIT.fullmatch(s.lower()):
        return {"commit": s.lower()}
    return None


def _check_evidence(ev: dict, main: str | None, con) -> str | None:
    """Why the evidence does not hold, or None."""
    if "commit" in ev:
        if not main or not Path(main).is_dir():
            return None  # the main folder is gone: the commit is recorded as given
        try:
            ok = subprocess.run(["git", "-C", main, "cat-file", "-e", ev["commit"] + "^{commit}"], capture_output=True,
                                timeout=10, check=False).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return None
        return None if ok else f"commit {ev['commit']} is not in the repository {main}"
    if con is None:
        return None
    for rid in ev["receipts"]:
        row = con.execute("SELECT outcome FROM runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            return f"there is no check #{rid}"
        if row["outcome"] not in ("pass", "fail"):
            return f"check #{rid} has not finished ({row['outcome']})"
    return None


def _failure_tests(metric: str) -> list[str]:
    return [x.strip() for x in metric[len("failures:"):].split(",") if x.strip()]


def evidence_verdict(con, ev: dict, metric: str | None, repo: str, since_t: float) -> dict | None:
    """AIEFFICIENCY's verdict for applied evidence: a receipt pair compares the task's metric;
    a flaky-test remedy counts the named test's failures after the fix; anything else waits for a pair."""
    from . import run_compare

    metric = metric or ""
    if con is None:
        return None
    if metric.startswith("failures:"):
        return {**run_compare.failure_count(con, repo, _failure_tests(metric), since_t), "kind": "failures",
                "since_t": since_t}
    if len(ev.get("receipts") or []) == 2:
        a, b = ev["receipts"]
        m = metric if metric.startswith("step:") or metric in ("tests_total", "wall") else None
        return {**run_compare.verdict(con, a, b, m), "kind": "pair"}
    return {"verdict": "insufficient data", "kind": "pending",
            "basis": "name a pair of receipts before and after: --evidence #N,#M"}


def resolve(scope: str, tid: str, status: str, actor, *, evidence: str | None = None, reason: str | None = None,
            con=None, now: float | None = None) -> tuple[int, str, dict | None]:
    """applied (with evidence), declined (only by the taker, with a reason) or escalated (with what the owner
    decides). An applied task takes a later receipt pair (`--applied --evidence #N,#M` again) for its verdict."""
    now = now or time.time()
    if status not in RESOLUTIONS:
        return 2, f"a resolution is one of {', '.join(RESOLUTIONS)}", None
    ev = None
    if status == "applied":
        ev = parse_evidence(evidence)
        if ev is None:
            return 2, "applied needs --evidence: a commit hash, #N (a receipt) or #N,#M (receipts before and after)", None
    elif not (reason or "").strip():
        return 2, f"{status} needs a reason", None
    with _Locked() as box:
        scopes = _expire(box.tasks, now)
        box.changed = bool(scopes)
        t = _find(box, scope, tid)
        if t is None:
            return 2, f"no task {tid} in this repository; `aieff tasks` lists them", None
        current = effective(t, now, con)
        adding = status == "applied" and current == "applied"
        if current not in LIVE and not adding:
            return 2, f"task {tid} is {current} already", None
        if status == "declined" and (t.get("status") != "taken" or not _same_taker(t, actor)):
            return 2, (f"only the session that took task {tid} declines it: take it first with "
                       f"`aieff tasks take {tid}`"), None
        if ev is not None and (why := _check_evidence(ev, t.get("main"), con)):
            return 2, why, None
        res = {"status": status, "t": now, "client": actor.client, "session": actor.session}
        if ev is not None:
            res["evidence"] = evidence.strip()
            res["verdict"] = evidence_verdict(con, ev, t.get("metric"), scope,
                                              float((t.get("resolution") or {}).get("t") or now) if adding else now)
        if reason:
            res["reason"] = reason.strip()[:300]
        if adding:
            t["resolution"].update(evidence=res["evidence"], verdict=res["verdict"])
            _event(t, now, "evidence added", actor, res["evidence"])
        else:
            t["status"] = status
            t["resolution"] = res
            _event(t, now, status, actor, res.get("evidence") or res.get("reason"))
        box.changed = True
        task = dict(t)
        scopes.add(scope)
    for s in scopes:
        write_owner_file(s)
    _mark_proposal(task, status, evidence, reason)
    verdict = (task["resolution"] or {}).get("verdict") or {}
    tail = f"; verdict: {verdict.get('verdict')} — {verdict.get('basis')}" if verdict else ""
    return 0, f"task {tid}: {status}{tail}", task


def _mark_proposal(task: dict, status: str, evidence: str | None, reason: str | None) -> None:
    """Mirror the resolution on the series' proposal the task came from, so the next advisor request lists it."""
    if not task.get("case") or task.get("proposal") is None:
        return
    try:
        from .speed_agent import set_proposal

        set_proposal(task["case"], int(task["proposal"]), status, evidence=evidence, reason=reason,
                     verdict=(task.get("resolution") or {}).get("verdict"))
    except Exception:  # noqa: BLE001, S110 - the task is resolved; the series list catches up on the next mark
        pass


def linked(case: str, proposal: int) -> dict | None:
    return next((t for t in load() if t.get("case") == case and t.get("proposal") == proposal), None)


def refresh(con, scope: str | None = None, now: float | None = None) -> None:
    """Persist expiry and update flaky-test verdicts that were waiting for checks (called by `aieff tasks` and by the
    speed job after a long check); rewrites the owner file of what changed."""
    if not exists():
        return
    now = now or time.time()
    with _Locked() as box:
        scopes = _expire(box.tasks, now)
        for t in box.tasks:
            res = t.get("resolution") if isinstance(t.get("resolution"), dict) else None
            v = (res or {}).get("verdict") if res else None
            if (scope and t["repo"] != scope) or t.get("status") != "applied" or not isinstance(v, dict) \
                    or v.get("kind") != "failures" or v.get("verdict") != "insufficient data" or con is None:
                continue
            new = evidence_verdict(con, {}, t.get("metric"), t["repo"], float(v.get("since_t") or res["t"]))
            if new and (new.get("verdict"), new.get("after")) != (v.get("verdict"), v.get("after")):
                res["verdict"] = new
                if new.get("verdict") != "insufficient data":
                    _event(t, now, "verdict", note=f"{new.get('verdict')}: {new.get('basis')}")
                scopes.add(t["repo"])
        box.changed = bool(scopes)
    for s in scopes:
        write_owner_file(s)


# --- the owner's file ----------------------------------------------------------------------------------------------

def owner_file(scope: str, tasks: list[dict] | None = None) -> Path | None:
    """OPEN_TASKS.md of a repository: next to its speed reports ([speed] report_dir) when Git ignores that folder,
    else in the state folder (never an untracked file in someone's repository, as speed_agent.report_path)."""
    from . import config
    from .speed_agent import _ignored

    own = [t for t in (tasks if tasks is not None else load()) if t["repo"] == scope]
    if not own:
        return None
    newest = max(own, key=lambda t: float(t.get("created") or 0))
    main = Path(newest.get("main") or "")
    if newest.get("main") and main.is_dir():
        cfg = config.load(str(main))
        rel = f"{cfg.speed_report_dir.strip('/')}/{OWNER_FILE}"
        if _ignored(main, rel):
            return main / rel
    return _dir() / "reports" / str(newest.get("project") or "unknown") / OWNER_FILE


def _when(t: float | None) -> str:
    return time.strftime("%d.%m %H:%M", time.localtime(float(t))) if t else "—"


def _cell(text) -> str:
    return re.sub(r"\s+", " ", str(text or "—")).replace("|", "/").strip()[:300]


def _verdict_text(v) -> str:
    if not isinstance(v, dict):
        return "—"
    return f"{v.get('verdict')}: {v.get('basis') or ''}".strip(": ")


def render_owner(tasks: list[dict], now: float | None = None) -> str:
    now = now or time.time()
    main = next((t.get("main") for t in sorted(tasks, key=lambda t: -float(t.get("created") or 0)) if t.get("main")),
                "")
    live = [t for t in tasks if effective(t, now) in LIVE]
    done = sorted((t for t in tasks if effective(t, now) not in LIVE),
                  key=lambda t: -float((t.get("resolution") or {}).get("t") or t.get("created") or 0))
    out = [f"# AIEFFICIENCY tasks: {Path(main).name if main else 'repository'}", "",
           (f"Updated {time.strftime('%d.%m.%Y %H:%M', time.localtime(now))}. The repository's tasks from the speed "
            "advisor's answers: the answer's top remedy is resolved before the next full check. This file is "
            "rewritten on every change; agents list the tasks with `aieff tasks`."), "", "## Open", ""]
    if live:
        out += ["| Task | Opened | Action | Verify | Metric | State |", "|---|---|---|---|---|---|"]
        for t in live:
            taken = t.get("taken") if isinstance(t.get("taken"), dict) else {}
            state = STATUS_TEXT.get(effective(t, now), "")
            if effective(t, now) == "taken":
                state += (f" ({taken.get('client')}, session {str(taken.get('session') or '?')[:8]}, "
                          f"{_when(taken.get('t'))})")
            if t.get("repeats"):
                state += f"; proposed again {t['repeats']} time{'' if t['repeats'] == 1 else 's'}"
            out.append(f"| `{t['id']}` | {_when(_opened(t))} | {_cell(t.get('action'))} | {_cell(t.get('verify'))} | "
                       f"{_cell(t.get('metric'))} | {state} |")
    else:
        out.append("None.")
    out += ["", "## Closed", ""]
    if done:
        out += ["| Task | Outcome | When | Who | Evidence or reason | Verdict |", "|---|---|---|---|---|---|"]
        for t in done[:50]:
            res = t.get("resolution") if isinstance(t.get("resolution"), dict) else {}
            who = (f"{res.get('client')}, session {str(res.get('session') or '?')[:8]}" if res.get("client") else "—")
            basis = res.get("evidence") or res.get("reason") or "—"
            out.append(f"| `{t['id']}` | {STATUS_TEXT.get(effective(t, now), t.get('status'))} | "
                       f"{_when(res.get('t'))} | {_cell(who)} | {_cell(basis)} | "
                       f"{_cell(_verdict_text(res.get('verdict')))} |")
    else:
        out.append("None.")
    return "\n".join(out) + "\n"


def write_owner_file(scope: str) -> Path | None:
    from .speed_agent import _write

    tasks = load()
    try:
        path = owner_file(scope, tasks)
        if path is not None:
            _write(path, render_owner([t for t in tasks if t["repo"] == scope]))
        return path
    except OSError:
        return None


# --- `aieff tasks` -----------------------------------------------------------------------------------------------

def listing(scope: str | None, con=None, now: float | None = None) -> list[dict]:
    """The tasks of a repository (all repositories when scope is None), live first; each with its `effective` status."""
    now = now or time.time()
    items = [dict(t, effective=effective(t, now, con)) for t in load() if scope is None or t["repo"] == scope]
    return sorted(items, key=lambda t: (t["effective"] not in LIVE, -float(t.get("created") or 0)))


def render_listing(items: list[dict], where: str, owner: Path | None, now: float | None = None) -> str:
    now = now or time.time()
    if not items:
        return f"[AIEFFICIENCY] no priority tasks for {where}\n"
    out = [f"[AIEFFICIENCY] priority tasks for {where}" + (f" (owner file: {owner})" if owner else "") + ":"]
    for t in items:
        status = t["effective"]
        head = f"{t['id']}  {status}  opened {_when(_opened(t))}  decider {t.get('decider')}  metric {t.get('metric')}"
        if status == "taken":
            taken = t.get("taken") or {}
            head += f"  taken by {taken.get('client')} {str(taken.get('session') or '?')[:8]} {_when(taken.get('t'))}"
        out.append(head)
        if status in LIVE:
            out += [f"  action: {_sentence(t.get('action'))}", f"  verify: {_sentence(t.get('verify'))}"]
        res = t.get("resolution") if isinstance(t.get("resolution"), dict) else None
        if res and status not in LIVE:
            out.append(f"  {res.get('status')} {_when(res.get('t'))}"
                       + (f" by {res.get('client')} {str(res.get('session') or '?')[:8]}" if res.get("client") else "")
                       + (f"; evidence {res['evidence']}" if res.get("evidence") else "")
                       + (f"; {res['reason']}" if res.get("reason") else ""))
            if isinstance(res.get("verdict"), dict):
                out.append(f"  verdict: {_verdict_text(res['verdict'])}")
    return "\n".join(out) + "\n"

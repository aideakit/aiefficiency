"""`aieff` command line. The `hook` subcommand stays import-light for speed."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


def _hook(argv: list[str]) -> int:
    from .hook import main
    return main(argv)


def _clients(value: str) -> list[str]:
    return ["claude", "codex"] if value == "all" else [value]


def cmd_install(a) -> int:
    _need_repo()
    from . import install
    rules_only = bool(getattr(a, "rules_only", False))
    res = install.install(_clients(a.client), rules=not a.no_rules, dry=a.dry_run, codex_wait=a.codex_wait,
                          rules_only=rules_only)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not rules_only and "codex" in _clients(a.client):
        trust = install.codex_trust()
        if trust and not all(t["trust_entry"] for t in trust):
            print("Codex: new hooks must be approved once by you in Codex before they run "
                  "(see docs/hooks.md, 'Codex: approving the hooks'). AIEFFICIENCY never writes trust state.")
    return 0


def cmd_uninstall(a) -> int:
    _need_repo()
    from . import install
    print(json.dumps(install.uninstall(_clients(a.client), rules=not a.keep_rules, dry=a.dry_run), ensure_ascii=False, indent=2))
    return 0


def cmd_status(a) -> int:
    from . import __version__, install, store
    from .paths import disabled_flag, state_dir
    info = install.status()
    info["version"] = __version__
    info["state_dir"] = str(state_dir())
    info["disabled"] = bool(os.environ.get("AIEFF_DISABLE")) or disabled_flag().exists()
    try:
        con = store.connect()
        info["db"] = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("runs", "signals", "perf", "measurements")}
        con.close()
    except Exception as exc:  # noqa: BLE001
        info["db"] = {"error": str(exc)}
    err = state_dir() / "errors.log"
    lines = err.read_text(encoding="utf-8", errors="replace").splitlines() if err.exists() else []
    info["recent_errors"] = lines[-5:]
    # Hook calls that ended without their record (fail open) and long writes, last 7 days (1.7.4): not silent losses.
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 7 * 86400))
    week = [line for line in lines if line[:19] >= since]
    info["hook_losses_7d"] = {"deadline": sum("HookDeadline" in line for line in week),
                              "database_busy": sum("database is locked" in line or "database is busy" in line
                                                   for line in week),
                              "slow_writes": sum(" SlowWrite: " in line for line in week)}
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_toggle(a, off: bool) -> int:
    from .paths import disabled_flag
    f = disabled_flag()
    f.parent.mkdir(parents=True, exist_ok=True)
    if off:
        f.write_text(time.strftime("%Y-%m-%d %H:%M:%S") + " disabled by aieff disable\n", encoding="utf-8")
        print(f"AIEFFICIENCY paused for all sessions (flag {f}). Resume: aieff enable")
    else:
        f.unlink(missing_ok=True)
        print("AIEFFICIENCY active." + (" (AIEFF_DISABLE is set in this environment)" if os.environ.get("AIEFF_DISABLE") else ""))
    return 0


def cmd_report(a) -> int:
    from . import report
    if a.compare is not None and len(a.compare) > 1:  # `--compare N M`: two checks, per test
        from . import run_compare, store

        if len(a.compare) != 2 or not all(x.isdigit() for x in a.compare) or a.session is not None or a.current \
                or a.client is not None or a.losses or a.never_run or a.repository or a.project_receipts \
                or a.summary or a.durations or a.speed or a.value or a.run is not None:
            raise ValueError("--compare N M takes two check numbers and only --top and --json")
        con = store.connect_readonly()
        try:
            rep = run_compare.build(con, int(a.compare[0]), int(a.compare[1]))
        finally:
            con.close()
        _print(report.as_json(rep) if a.json else run_compare.render(rep, a.top))
        return 0
    if a.compare is not None:
        a.compare = a.compare[0]
    if a.value:
        from . import store, value_report

        if (a.losses or a.never_run or a.repository or a.project_receipts or a.summary or a.durations
                or a.speed or a.run is not None or a.current or a.session is not None or a.client is not None
                or a.compare is not None or a.from_date is not None or a.to_date is not None):
            raise ValueError("--value takes only --days, --project and --json")
        days = 14 if a.days is None else a.days
        con = store.connect_readonly() if store.db_path().exists() else None
        try:
            rep = value_report.build(con, days, a.project)
        finally:
            if con is not None:
                con.close()
        _print(report.as_json(rep) if a.json else value_report.render(rep))
        return 0
    if a.losses:
        from . import losses, period_summary, store

        if (a.never_run or a.repository or a.project_receipts or a.summary or a.durations or a.run is not None
                or a.current or a.client is not None or a.compare is not None):
            raise ValueError("--losses takes only --project, --days or --from/--to, --session and --json")
        since, until = period_summary.bounds(1 if a.days is None and a.from_date is None else a.days,
                                             a.from_date, a.to_date)
        sessions = {s.strip() for s in (a.session or "").split(",") if s.strip()} or None
        con = store.connect_readonly() if store.db_path().exists() else None
        try:
            rep = losses.build(con, os.path.abspath(a.project or os.getcwd()), since, until, sessions)
        finally:
            if con is not None:
                con.close()
        _print(report.as_json(rep) if a.json else losses.render(rep))
        return 0
    if a.never_run:
        from . import never_run, store

        if (a.repository or a.project_receipts or a.summary or a.durations or a.run is not None or a.current
                or a.session is not None or a.client is not None or a.compare is not None
                or a.from_date is not None or a.to_date is not None):
            raise ValueError("--never-run takes only --project, --days and --json")
        con = store.connect_readonly() if store.db_path().exists() else None
        try:
            rep = never_run.build(con, os.path.abspath(a.project or os.getcwd()), 7 if a.days is None else a.days)
        finally:
            if con is not None:
                con.close()
        _print(report.as_json(rep) if a.json else never_run.render(rep))
        return 0
    if not a.summary and (a.from_date is not None or a.to_date is not None):
        raise ValueError("--from and --to require --summary")
    if a.repository or a.project_receipts or a.summary:
        from . import repository_report, store

        if a.session is not None or a.current or a.client is not None or a.compare is not None or a.durations or a.run is not None:
            raise ValueError("repository analysis cannot be combined with session analysis, --durations or --run")
        window = None
        if a.summary:
            from . import period_summary

            window = period_summary.bounds(a.days, a.from_date, a.to_date)
        project = os.path.abspath(a.project or os.getcwd())
        con = store.connect_readonly() if store.db_path().exists() else None
        try:
            if window is not None:
                rep = period_summary.build(con, project, *window)
                rendered = period_summary.render(rep) if not a.json else report.as_json(rep)
            else:
                rep = repository_report.build(con, project, 7 if a.days is None else a.days, a.top,
                                              include_project_receipts=a.project_receipts)
                rendered = repository_report.render(rep) if not a.json else report.as_json(rep)
        finally:
            if con is not None:
                con.close()
        _print(rendered)
        return 0
    a.days = 7 if a.days is None else a.days
    if a.session is not None or a.current or a.compare is not None or a.client is not None:
        from . import attribution, session_report, store
        from .events import identifier

        if a.durations or a.run is not None:
            raise ValueError("session analysis cannot be combined with --durations or --run")
        actor = attribution.cli_actor() if a.current else None
        session = identifier(a.session) if not actor else actor.session
        client = a.client or (actor.client if actor else None)
        if not session or client not in ("claude", "codex") or actor and actor.client != client:
            raise ValueError("give --session ID --client claude|codex, or use --current inside a known client session")
        if a.compare is not None and (not identifier(a.compare) or a.compare == session):
            raise ValueError("--compare requires a different session ID of the same client and project")
        con = store.connect_readonly()
        try:
            rep = session_report.build(con, os.path.abspath(a.project or os.getcwd()), client, session, a.days, a.top)
            if a.compare:
                rep["comparison"] = session_report.build(con, os.path.abspath(a.project or os.getcwd()),
                                                         client, a.compare, a.days, a.top)
        finally:
            con.close()
        _print(report.as_json(rep) if a.json else session_report.render(rep))
        return 0
    if a.speed:
        from . import config, speed, speed_agent, store

        if a.run is None or a.durations:
            raise ValueError("--speed takes --run N (a finished check of the series) and --json")
        con = store.connect_readonly()
        try:
            row = con.execute("SELECT root, cwd FROM runs WHERE id=?", (a.run,)).fetchone()
            cfg = config.load(row["root"] or row["cwd"]) if row is not None else config.ProjectConfig()
            full = str((cfg.checks or {}).get("full") or "")
            d = speed.analyse(con, a.run, cfg.speed_minutes * 60, slowdown_factor=cfg.speed_slowdown_factor,
                              full_loose=speed_agent._full_loose(cfg), busy_share=cfg.speed_busy_load_pct / 100,
                              full_cmd=full or None)
            st = speed_agent.case_state(con, a.run)  # the recorded advisor answer of the series, as in the report file
        finally:
            con.close()
        if a.json:
            _print(json.dumps({**d, "config_error": cfg.speed_error or None}, ensure_ascii=False, indent=2))
        else:
            warn = f"[AIEFFICIENCY] {cfg.speed_error}: the background report and advisor are off.\n" if cfg.speed_error else ""
            _print(warn + speed.render_markdown(d, agent=st.get("agent"), agent_note=speed_agent._agent_note(st)))
        return 0
    if a.durations:
        from . import fingerprint, store
        root = fingerprint.resolve_root(a.project or os.getcwd())[0] if not a.run else None
        con = store.connect()
        try:
            d = report.durations(con, a.run, root, a.days, a.top)
        finally:
            con.close()
        _print(json.dumps(d, ensure_ascii=False, indent=2) if a.json else report.render_durations(d))
        return 0
    rep = report.build(a.days, a.project)
    print(report.as_json(rep) if a.json else report.render_text(rep))
    return 0


def cmd_speed_job(a) -> int:
    from . import speed_agent

    own_job = None
    if os.name == "nt":  # the detached job process only: every process it starts ends with it
        from . import procwin

        own_job = procwin.OwnJob()
    return speed_agent.job(a.run, own_job)


def cmd_tasks(a) -> int:
    """1.9.7: the repository's priority tasks (tasks.py); exit 0, 2 for a refused input, 3 when
    another process holds the tasks."""
    from . import attribution, fingerprint, store, tasks

    root, kind = fingerprint.resolve_root(os.path.abspath(a.project or os.getcwd()))
    scope = tasks.scope_of(root, kind)
    resolution = [x for x, given in (("applied", a.applied), ("declined", a.declined is not None),
                                     ("escalated", a.escalated is not None)) if given]
    if a.action == "list" and (a.task or resolution or a.evidence):
        raise ValueError("`aieff tasks` lists; `aieff tasks take <id>` and `aieff tasks resolve <id> ...` change a task")
    if a.action != "list" and not a.task:
        raise ValueError(f"aieff tasks {a.action} needs the task id")
    if a.action == "take" and (resolution or a.evidence):
        raise ValueError("aieff tasks take takes only the task id")
    if a.action == "resolve" and len(resolution) != 1:
        raise ValueError("aieff tasks resolve takes one of --applied --evidence E, --declined WHY, --escalated WHAT")
    if a.evidence and resolution != ["applied"]:
        raise ValueError("--evidence goes with --applied")
    try:
        con = store.connect()
    except (sqlite3.Error, OSError):
        con = None  # the list still shows; claims and verdicts without the receipts
    try:
        if a.action == "list":
            tasks.refresh(con, None if a.all else scope)
            items = tasks.listing(None if a.all else scope, con)
            if a.json:
                _print(json.dumps(items, ensure_ascii=False, indent=2))
            else:
                owner = None if a.all else tasks.owner_file(scope)
                _print(tasks.render_listing(items, "all repositories" if a.all else root, owner).rstrip("\n"))
            return 0
        actor = attribution.cli_actor()
        if a.action == "take":
            code, text = tasks.take(scope, a.task, actor, con)
            task = None
        else:
            status = resolution[0]
            code, text, task = tasks.resolve(scope, a.task, status, actor, evidence=a.evidence,
                                             reason=a.declined if status == "declined" else a.escalated, con=con)
        if a.json and code == 0:
            _print(json.dumps({"ok": True, "message": text, "task": task}, ensure_ascii=False, indent=2))
        else:
            print(f"aieff tasks: {text}", file=sys.stderr if code else sys.stdout)
        return code
    except tasks.Busy as exc:
        print(f"aieff tasks: {exc}", file=sys.stderr)
        return 3
    finally:
        if con is not None:
            con.close()


def cmd_advisor_record(a) -> int:
    from . import attribution, speed_agent, store

    if a.proposal is not None or a.status is not None:
        if a.proposal is None or a.status is None or a.tokens is not None or a.duration is not None:
            print("aieff advisor-record: --proposal and --status go together, with --evidence or --reason only",
                  file=sys.stderr)
            return 2
        try:
            con = store.connect()
        except (sqlite3.Error, OSError):
            con = None  # marked without a verdict
        try:
            code, text = speed_agent.mark_proposal(a.case, a.proposal, a.status, evidence=a.evidence,
                                                   reason=a.reason, actor=attribution.cli_actor(), con=con)
        finally:
            if con is not None:
                con.close()
        print(f"aieff advisor-record: {text}", file=sys.stderr if code else sys.stdout)
        return code
    if a.evidence is not None or a.reason is not None:
        print("aieff advisor-record: --evidence and --reason go with --proposal N --status", file=sys.stderr)
        return 2
    if a.priority_file is not None:
        try:
            with open(a.priority_file, encoding="utf-8-sig", errors="replace") as f:
                block = f.read(speed_agent.ANSWER_MAX + 1)
        except OSError as exc:
            print(f"aieff advisor-record: cannot read the PRIORITY block: {exc}", file=sys.stderr)
            return 2
        code, text = speed_agent.priority_record(a.case, block)
        print(f"aieff advisor-record: {text}", file=sys.stderr if code else sys.stdout)
        return code
    if a.answer is None and a.declined is None:
        print("aieff advisor-record: give --file, --declined, --priority-file or --proposal with --status",
              file=sys.stderr)
        return 2
    tokens = None
    if a.tokens is not None and a.tokens.strip().lower() == "unknown":
        tokens = "unknown"  # 1.9.7: the client showed no token counts
    elif a.tokens is not None:
        parts = [x.strip() for x in a.tokens.split(",")]
        if len(parts) != 4 or not all(x.isdigit() for x in parts):
            print("aieff advisor-record: --tokens takes four whole numbers: input,cache_read,cache_write,output, "
                  "or unknown", file=sys.stderr)
            return 2
        tokens = dict(zip(("input", "cache_read", "cache_write", "output"), map(int, parts), strict=True))
    if a.duration is not None and not (0 <= a.duration < 7 * 86400):
        print("aieff advisor-record: --duration takes the run time in seconds", file=sys.stderr)
        return 2
    answer = None
    if a.answer is not None:
        try:
            if a.answer == "-":
                answer = sys.stdin.buffer.read().decode("utf-8-sig", "replace")
            else:
                with open(a.answer, encoding="utf-8-sig", errors="replace") as f:
                    answer = f.read(speed_agent.ANSWER_MAX + 1)
        except OSError as exc:
            print(f"aieff advisor-record: cannot read the answer: {exc}", file=sys.stderr)
            return 2
    code, text = speed_agent.record(a.case, answer=answer, declined=a.declined, model=a.model, effort=a.effort,
                                    client=a.client, tokens=tokens, duration_s=a.duration)
    if code == 0 and answer is not None:
        for problem in speed_agent.form_problems(answer):
            print(f"aieff advisor-record: warning: {problem}", file=sys.stderr)
    print(f"aieff advisor-record: {text}", file=sys.stderr if code else sys.stdout)
    return code


def cmd_mark(a) -> int:
    from . import checkrun, signals, store

    if a.kind == "expected-red":
        if a.id is None or not 1 <= a.id < 2**63:
            raise ValueError("mark expected-red needs a positive receipt id")
        if a.branch is not None or a.project is not None or a.minutes is not None or a.done:
            raise ValueError("--branch, --project, --minutes and --done apply to mark review")
        if a.remove and a.note is not None:
            raise ValueError("--note cannot be combined with --remove")
    elif a.id is not None or a.note is not None or a.remove:
        raise ValueError("receipt id, --note and --remove apply to mark expected-red")

    con = store.connect()
    try:
        if a.kind == "expected-red":
            res = checkrun.mark_expected_red(con, a.id, a.note, remove=a.remove)
        else:
            who = checkrun.identity()
            minutes = a.minutes if a.minutes is not None else 60
            res = signals.add_mark(con, a.project or os.getcwd(), a.branch, a.kind, minutes,
                                   f"{who['client']} {who['session'][:8]}".strip(), done=a.done)
    finally:
        con.close()
    _print(json.dumps(res, ensure_ascii=False))
    return 0


def cmd_ingest(a) -> int:
    """Read per-test results of finished checks again (checks recorded before 1.3.0, or with a late junit)."""
    from . import checkrun, config, store
    con = store.connect()
    try:
        ids = a.ids or [r[0] for r in con.execute(
            "SELECT r.id FROM runs r LEFT JOIN run_meta m ON m.run_id=r.id WHERE r.outcome IN ('pass','fail','unknown') "
            "AND r.t_end>=? AND COALESCE(m.ingest_status,'pending')<>'complete' ORDER BY r.t_end", (time.time() - a.hours * 3600,))]
        result = {"read": [], "pending": [], "error": []}
        for rid in ids:
            row = con.execute("SELECT root FROM runs WHERE id=?", (rid,)).fetchone()
            if row is None or not row[0]:
                result["error"].append({"id": rid, "detail": "missing run or root"})
                continue
            lines = checkrun.analyse(con, rid, config.load(row[0]))
            record = con.execute("SELECT ingest_status,ingest_detail FROM run_meta WHERE run_id=?", (rid,)).fetchone()
            status = record[0] if record else "pending"
            if status == "complete":
                result["read"].append(rid)
            else:
                result[status].append({"id": rid, "detail": record[1] if record else "no eligible artifact"})
            for ln in lines:
                _print(f"#{rid}: {ln}")
    finally:
        con.close()
    _print(json.dumps(result, ensure_ascii=False))
    return 1 if result["error"] else 0


def cmd_deploy(a) -> int:
    _need_repo()
    from . import install
    print(json.dumps(install.deploy(), indent=2))
    return 0


def cmd_rollback(a) -> int:
    _need_repo()
    from . import install
    print(json.dumps(install.rollback(a.state_dir), indent=2))
    return 0


def cmd_restore_state(a) -> int:
    _need_repo()
    from . import install
    print(json.dumps(install.restore_state(a.backup, a.destination), indent=2))
    return 0


def cmd_backup(a) -> int:
    from . import backup
    res = backup.run(keep=a.keep, if_due=a.if_due)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def _expect_minutes(text: str) -> float:
    value = float(text)
    if not 0 < value <= 24 * 60:
        raise argparse.ArgumentTypeError("--expect takes minutes, more than 0 and up to 1440")
    return value


def cmd_slot(a) -> int:
    from . import machine_slot

    st = machine_slot.status()
    if a.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    _print(f"[AIEFFICIENCY] machine slot ({st['lock']}): "
           + (f"held by {machine_slot.holder_text(st['holder'])}" if st["holder"] else "free")
           + (f"; waiting: {len(st['waiters'])}, in serving order" if st["waiters"] else ""))
    if st["holder"]:
        _print(f"  holder {machine_slot.activity_text(st['holder_activity'])}")
        if stalled := machine_slot.stall_text(st["holder"], st["holder_activity"]):
            _print(f"  {stalled}")
    side = st.get("side")
    if side and side.get("lane") == "reserved":
        _print("  side lane: closed while the holder runs alone (a measurement, aieff run --heavy)")
    elif side:
        _print(f"  side lane: {machine_slot.holder_text(side)}")
    for i, w in enumerate(st["waiters"], 1):
        _print(f"  {i}. {machine_slot.waiter_text(w)}")
    return 0


def cmd_gc(a) -> int:
    from . import store
    con = store.connect()
    print(json.dumps(store.gc(con, force=True)))
    con.close()
    return 0


def cmd_lesson(a) -> int:
    from . import fingerprint, lessons
    root = None
    if a.project:
        root, _ = fingerprint.find_root(a.project)
    if a.action == "add":
        rec = lessons.add(a.scope, a.text, a.applies or "", a.evidence or "", root, a.status, a.review_days,
                          source=os.environ.get("CLAUDE_CODE_SESSION_ID", "") or "cli", role=a.role or "",
                          command_contains=tuple(a.command_contains))
        print(json.dumps(rec, ensure_ascii=False, indent=2))
    elif a.action == "list":
        for it in lessons.list_all(root):
            if a.all or it.get("status") != "retired":
                print(f"{it['id']} [{it.get('status')}] ({it.get('scope')}) {it.get('text')} | when: {it.get('applies')} | "
                      f"evidence: {it.get('evidence')} | review by {it.get('review_by')}")
    elif a.action in ("confirm", "retire", "review"):
        print(json.dumps(lessons.change(a.id, a.action, a.note or a.evidence or "", root, a.review_days), ensure_ascii=False, indent=2))
    elif a.action == "promote":
        if not root:
            raise SystemExit("--project is required")
        print(json.dumps(lessons.promote(a.id, root, a.evidence or ""), ensure_ascii=False, indent=2))
    return 0


def cmd_context(a) -> int:
    from . import startup, store

    if a.checkpoint is not None and not a.continuation:
        raise ValueError("--checkpoint requires --continuation")
    if a.query and a.continuation:
        raise ValueError("--continuation cannot be combined with --query")
    options = {"query": a.query, "role": a.role, "continuation": a.continuation, "checkpoint": a.checkpoint}
    con = None
    try:
        if not a.query:
            try:
                con = store.connect_readonly(timeout=0.0)
            except (sqlite3.Error, OSError, RuntimeError):
                pass  # A missing state snapshot does not cancel access to confirmed lessons.
        cwd = os.path.abspath(a.project or os.getcwd())
        try:
            text = startup.context_card(con, cwd, **options)
        except sqlite3.Error:
            text = startup.context_card(None, cwd, **options)
    finally:
        if con is not None:
            con.close()
    _print(text or "No matching AIEFFICIENCY context for this project.")
    return 0


def cmd_watchdog(a) -> int:
    from threading import TIMEOUT_MAX

    from . import attribution, store, watchdog

    if not 0 <= a.interval <= 60:
        raise ValueError("--interval must be from 0 to 60 seconds")
    if a.action == "watch" and (not 5 <= a.period <= TIMEOUT_MAX or a.count < 0):
        raise ValueError("watch needs a supported --period of at least 5 seconds and nonnegative --count")
    project = os.path.abspath(a.project) if a.project else None

    def sample(interval, rules=None):
        con = None
        attempted = False
        lookup_status = "not_sampled"

        def lookup(pid, created_ticks):
            nonlocal con, attempted, lookup_status
            try:
                if not attempted:
                    attempted = True
                    con = store.connect_readonly(timeout=0.0)
                if con is not None:
                    lookup_status = "available"
                    return attribution.process_receipt(con, pid, created_ticks)
            except (sqlite3.Error, OSError, RuntimeError):
                lookup_status = "unavailable"
                if con is not None:
                    con.close()
                    con = None
            return {"status": attribution.UNKNOWN}

        try:
            report = watchdog.scan(interval, project=project, rules=rules, use_state=not a.no_state,
                                   receipt_lookup=lookup, consumer=a.action)
            report["receipt_lookup"] = lookup_status
            return report
        finally:
            if con is not None:
                con.close()

    def display(report):
        _print(json.dumps(report) if a.json else watchdog.format_text(report, a.all))

    if a.action == "scan":
        report = sample(a.interval)
        display(report)
        return 2 if report["status"] == "error" else 0

    rules = watchdog.Rules(max_gap_s=max(1.5 * a.period, a.period + 10))
    count = 0
    try:
        while True:
            report = sample(a.interval if count == 0 else 0.0, rules)
            count += 1
            fresh = [f for f in report["findings"] if f.get("new")]
            if fresh and not a.no_state:
                watchdog.append_log(watchdog.findings_path(project, "watch"),
                                    [{"at": report["scanned_at"], **f} for f in fresh])
            if a.json or a.all or fresh or count == 1 or report["status"] == "error":
                display(report)
            if a.count and count >= a.count:
                return 2 if report["status"] == "error" else 0
            time.sleep(max(0.0, a.period - report["cost"]["wall_s"]))
    except KeyboardInterrupt:
        return 0


def _need_repo() -> None:
    """Install/deploy/rollback copy and register the repository code: refuse from a deployed release."""
    from .paths import REPO
    if not (REPO / "src" / "aiefficiency").is_dir():
        raise RuntimeError("maintenance commands run from the repository: "
                           "python -I -B <AIEFFICIENCY folder>\\bin\\aieff.py")


# --- check receipts ----------------------------------------------------------------------------

def _print(text: str) -> None:
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def cmd_run(a) -> int:
    from . import attribution, checkrun, store

    argv = list(a.command or [])
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not argv:
        raise ValueError("give the check after --, e.g. aieff run -- uv run pytest -q")
    spec = checkrun.RunSpec(argv, a.cwd or os.getcwd(), shell=a.shell, label=a.label or "", scope=a.scope or "",
                            timeout_s=a.timeout or 0.0, background=a.background, live=a.live, heavy=a.heavy,
                            expect_s=(a.expect or 0.0) * 60, inputs=tuple(a.input or ()),
                            progress_file=a.progress_file or "")
    # A busy state database before the check starts is answered with one line and exit 2, never a traceback with
    # exit 1 that an agent reads as a failed check. After the start, receipt writes keep their retries.
    started = False
    try:
        con = store.connect()
    except sqlite3.OperationalError as exc:
        return _busy_exit(exc, "nothing was run")
    try:
        if a.attach:  # the detached runner started by --background
            started = True
            checkrun.execute(con, a.attach, spec)
            return 0
        earlier, running, info = checkrun.reusable(con, spec)
        if not info["cfg"].enabled:
            _print("[AIEFFICIENCY] off for this project (.aiefficiency.toml): running without a receipt.")
            started = True
            what, _ = checkrun.exec_spec(argv, a.shell, spec.cwd)
            return subprocess.call(what, cwd=spec.cwd)
        actor = attribution.cli_actor()
        project, worktree = attribution.scoped(info["root"], info["kind"])
        activity_key = attribution.digest(checkrun.cwd_key(info["eff"]), spec.shell, spec.argv)
        handoff = info["project"], info["eff"], None if spec.shell else tuple(spec.argv)
        if not a.force and earlier is not None:
            _print(checkrun.reuse_text(earlier, info))
            tail = checkrun.tail_of(earlier)
            if tail:
                _print("last lines of that run:\n" + tail)
            if earlier["out_file"]:
                _print(f"log: {earlier['out_file']}")
            caller = attribution.caller(con, actor, *handoff)
            attribution.record_cli(con, caller, "run_decision", "reuse", project, worktree,
                                   ids=(earlier["id"],), activity_key=activity_key)
            _print_task(con, info["root"], info["kind"], caller)
            return 0
        if not a.force and running is not None:
            caller = attribution.caller(con, actor, *handoff)
            return _join_running(con, a, running, caller, project, worktree, activity_key)
        if not a.force and info.get("docs_since"):
            rid, docs = info["docs_since"]
            _print(f"[AIEFFICIENCY] check #{rid} passed on these files, but docs changed since "
                   f"({', '.join(docs[:5]) or 'not listed'}); a check may read them, so it runs again.")
        # Look again under the write lock and insert in the same transaction: two agents that both found nothing
        # running a moment ago start one run, not two. The lock is held only for
        # this lookup and the insert, not for the fingerprint above (hooks wait at most 2 s for the database).
        store.write_within(con, "BEGIN IMMEDIATE")
        locked = time.perf_counter()
        try:
            again = None if a.force or not info["cfg"].gate_rerun or info["fp"].value is None else checkrun.running_same(
                con, info["project"], info["identity"], info["eff"], info["fp"].value, env=info["env"])
            actor = attribution.caller(con, actor, *handoff)
            run_id = checkrun.start_record(con, spec, info, actor) if again is None else 0
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            store.note_slow_write("aieff run start", locked)
        if again is not None:
            return _join_running(con, a, again, actor, project, worktree, activity_key)
        _print_preflight(con, info, spec, run_id, actor)
        attribution.record_cli(con, actor, "run_decision", "force" if a.force else "start", project, worktree,
                               ids=(run_id,), activity_key=activity_key)
        log = con.execute("SELECT out_file FROM runs WHERE id=?", (run_id,)).fetchone()[0]
        started = True
        if a.background:
            # The detached worker registers its own exact identity. A Windows Python launcher can fork a new PID.
            checkrun.spawn_background(run_id, spec)
            row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            hint = checkrun.wait_hint(con, row)
            desktop = checkrun.in_claude_desktop()
            wait_cmd = (f"`aieff wait {run_id} --timeout {checkrun.DESKTOP_WAIT_CAP_S}` per call" if desktop
                        else f"`aieff wait {run_id} --timeout <seconds>` once")
            _print(f"[AIEFFICIENCY] check #{run_id} started in the background: `{info['key']}` in {spec.cwd}\n"
                   f"log: {log}\n"
                   f"Do other work. For the outcome run {wait_cmd} (it returns as soon "
                   f"as the check ends) or `aieff result {run_id}` later. {checkrun.wait_how()} "
                   + (hint + " " if hint else "")
                   + f"Give the id {run_id} to a subagent instead of running the check again.")
            _print_task(con, info["root"], info["kind"], actor)
            return 0
        _print(f"[AIEFFICIENCY] check #{run_id} started: `{info['key']}` in {spec.cwd} (log: {log}); "
               "the receipt follows when it ends.")
        d = checkrun.execute(con, run_id, spec)
        if d["signals"]:
            from .signals import automatic_lines

            try:
                d["signals"] = automatic_lines(con, run_id, allow_suppression=not a.force)
            except sqlite3.Error:
                pass  # Keep the full receipt when optional suppression has no state.
        _print(checkrun.render(d, own_run=True))
        _print_task(con, info["root"], info["kind"], actor)
        if d["outcome"] == "interrupted":
            if d["how"] == checkrun.INPUTS_CHANGED:
                return checkrun.EXIT["other"]
            return 124 if d["how"] == "timeout" else 130
        if d["outcome"] == "fail" and not d["exit_code"]:
            # FAILED by the output while the shell line exited 0 (its last part): never report success.
            return checkrun.EXIT["fail"]
        if d["outcome"] == "unknown" and not d["exit_code"]:
            return checkrun.EXIT["other"]
        return d["exit_code"] if isinstance(d["exit_code"], int) else checkrun.exit_for(d)
    except sqlite3.OperationalError as exc:
        if started:
            raise
        return _busy_exit(exc, "nothing was run")
    finally:
        con.close()


def _priority_task(con, root: str | None, kind: str | None, actor=None) -> dict | None:
    """1.9.7: the repository's open priority task for the end of `aieff run|result|wait`, the
    channel every client has, hooks or not. None for a subagent the pre-hook handoff named; `result` and `wait`
    cannot tell one (no client passes the agent to the command), so the line names the lead it is for."""
    if actor is not None and actor.agent or not root:
        return None
    try:
        from . import tasks

        return tasks.repo_task(root, kind or "", con)
    except Exception:  # noqa: BLE001 - the receipt never depends on the tasks
        return None


def _print_task(con, root: str | None, kind: str | None, actor=None) -> None:
    if task := _priority_task(con, root, kind, actor):
        _print(task["line"])


def _busy_exit(exc: sqlite3.OperationalError, what: str) -> int:
    """One line on stderr and exit 2 when another writer holds the state database; other errors propagate."""
    from . import checkrun, store

    if not store.is_busy(exc):
        raise exc
    print(f"error: state database busy, {what}; try again in a few seconds", file=sys.stderr)
    return checkrun.EXIT["error"]


def _print_preflight(con, info: dict, spec, run_id: int, actor=None) -> None:
    """Advice before a long check that may be outdated before it ends (signals.stale_reasons); never stops it."""
    try:
        from . import checkrun, signals

        if info["kind"] == "unknown":
            return
        cwd, command = checkrun.shell_scope_command(spec.cwd, spec.display) if spec.shell else (spec.cwd, spec.display)
        trace = []
        if advice := signals.start_advice(
            con, info["root"], info["project"], info["loose"], info["fp"], info["cfg"],
            cwd=cwd, command=command, argv=None if spec.shell else tuple(spec.argv), exclude_run=run_id, trace=trace,
            session=(actor.session or "") if actor is not None else "",
        ):
            _print(advice)
            if actor is not None and trace:
                signals.record_start_advice(con, actor, info["project"], trace, run_id, info["fp"].value)
    except Exception:  # noqa: BLE001 - advice only
        return


def _join_running(con, a, running, actor, project, worktree, activity_key) -> int:
    """An identical check runs already: point to it (--background) or wait for it instead of a second run."""
    from . import attribution, checkrun

    ids = (running["id"],)
    attribution.record_cli(con, actor, "run_decision", "join", project, worktree, ids=ids, activity_key=activity_key)
    _print(checkrun.running_text(running))
    if a.background:
        _print(f"Not started a second time. Get its result with `aieff wait {running['id']}` or "
               f"`aieff result {running['id']}`; for a separate run add --force.")
        return 0
    _print("Waiting for it instead of starting a second run (add --force for a separate run).")
    rows, done, _ = _timed_wait(con, ids, a.timeout or 24 * 3600, False, actor, project, worktree, "join")
    d = checkrun.describe(con, rows[0], reconcile=False)
    _print(checkrun.render(d))
    _print_task(con, rows[0]["root"], rows[0]["kind"], actor)
    return checkrun.exit_for(d) if done else checkrun.EXIT["timeout"]


def _timed_wait(con, ids, timeout, any_done, actor, project, worktree, action):
    from . import attribution, checkrun

    started = time.perf_counter()
    try:
        rows, done = checkrun.wait(con, ids, timeout, any_done=any_done)
    except KeyboardInterrupt:
        attribution.record_cli(con, actor, "receipt_wait", action + "_interrupted", project, worktree,
                               (time.perf_counter() - started) * 1000, ids)
        raise
    elapsed_ms = (time.perf_counter() - started) * 1000
    attribution.record_cli(con, actor, "receipt_wait", action + ("_done" if done else "_timeout"),
                           project, worktree, elapsed_ms, ids)
    return rows, done, elapsed_ms


def cmd_result(a) -> int:
    from . import checkrun, store

    con = store.connect()
    try:
        if a.list:
            return _result_list(con, a)
        row = checkrun.find(con, a.id, a.project, a.command)
        if row is None:
            _print("[AIEFFICIENCY] no recorded check found" + (f" with id {a.id}" if a.id else " for this project"))
            return checkrun.EXIT["error"]
        d = checkrun.describe(con, row, a.lines)
        task = _priority_task(con, row["root"], row["kind"])
        if a.json:
            _print(json.dumps({**d, "priority_task": task}, ensure_ascii=False, indent=2))
        else:
            _print(checkrun.render(d))
            if task:
                _print(task["line"])
        return checkrun.exit_for(d)
    finally:
        con.close()


def _result_list(con, a) -> int:
    from . import checkrun
    from .paths import project_id

    snapshots = {}
    root, _ = checkrun.batch_root(a.project or os.getcwd(), snapshots)
    rows = con.execute("SELECT * FROM runs WHERE project=? AND outcome<>'incomplete' ORDER BY t_start DESC LIMIT ?",
                       (project_id(root), a.limit)).fetchall()
    items = [checkrun.describe(con, r, 0, snapshots=snapshots) for r in rows]
    if a.json:
        _print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    if not items:
        _print(f"[AIEFFICIENCY] no recorded checks for {root}")
        return 0
    _print(f"[AIEFFICIENCY] recorded checks for {root} (newest first; 'holds' = valid for the current files):")
    for d in items:
        state = d["validity"]["state"]
        when = time.strftime("%m-%d %H:%M", time.localtime(d["started"]))
        dur = checkrun._dur(d["duration_ms"]) if d["duration_ms"] is not None else "-"
        _print(f"#{d['id']:<5} {when} {d['status']:<19} {state:<14} {dur:>8}  {d['by']['client'] or '?':<6} "
               f"{d['command'][:90]}")
    return 0


def cmd_wait(a) -> int:
    from . import attribution, checkrun, store

    con = store.connect()
    try:
        ids = a.ids
        if not ids:
            row = checkrun.find(con, None, a.project, a.command, running_only=True)
            if row is None:
                _print("[AIEFFICIENCY] nothing running for this project" + (f" matching '{a.command}'" if a.command else ""))
                return checkrun.EXIT["error"]
            ids = [row["id"]]
        project, worktree = attribution.scope_for(os.path.abspath(a.project or os.getcwd()) if not a.ids else os.getcwd())
        actor = attribution.cli_actor()
        try:
            rows, done, elapsed_ms = _timed_wait(con, tuple(dict.fromkeys(ids)), a.timeout, a.any,
                                                 actor, project, worktree, "explicit")
        except KeyboardInterrupt:
            _print("[AIEFFICIENCY] stopped waiting; the check itself keeps running.")
            return 130
        snapshots = {}
        items = [checkrun.describe(con, r, a.lines, snapshots=snapshots, reconcile=False) for r in rows]
        task = _priority_task(con, rows[0]["root"], rows[0]["kind"]) if rows else None
        if a.json:
            _print(json.dumps({"finished": done, "waited_s": round(elapsed_ms / 1000, 1), "checks": items,
                               "priority_task": task}, ensure_ascii=False, indent=2))
        else:
            for d in items:
                if d["outcome"] == "running":
                    row = con.execute("SELECT * FROM runs WHERE id=?", (d["id"],)).fetchone()
                    # The usual-duration hint counts from the receipt's start, which includes a wait for the slot.
                    hint = "" if d["wait_reason"] == "machine_slot" else checkrun.wait_hint(con, row)
                    progress = checkrun.progress_text(d.get("progress"))
                    _print(f"[AIEFFICIENCY] check #{d['id']}: {d['state']} after waiting {elapsed_ms / 1000:.0f} s "
                           "(exit code 124 = the wait timed out, not a failure; "
                           f"started {checkrun._ago(d['started'])}; `{d['command'][:120]}`). "
                           + checkrun.wait_reason_text(d["wait_reason"], d.get("machine_slot", ""),
                                                       progress=bool(progress)) + " "
                           + (progress + ". " if progress else "")
                           + (hint + " " if hint else
                              (f"Wait again with `--timeout {checkrun.DESKTOP_WAIT_CAP_S}`. "
                               if checkrun.in_claude_desktop()
                               else "Wait again once with a timeout that covers the expected rest. "))
                           + checkrun.wait_how() + " "
                           + "Meanwhile do independent work, or rely on the client's notification for a background command.")
                else:
                    _print(checkrun.render(d))
            if task:
                _print(task["line"])
        if not done:
            return checkrun.EXIT["timeout"]
        completed = [d for d in items if d["outcome"] != "running"] if a.any else items
        return checkrun.exit_for_all(completed)
    finally:
        con.close()


def cmd_plan(a) -> int:
    from . import fingerprint, plan, store

    root, kind = fingerprint.resolve_root(a.project or os.getcwd())
    con = store.connect()
    try:
        p = plan.build(root, kind, a.base, con, preflight=a.preflight, independent=a.independent)
    finally:
        con.close()
    _print(json.dumps(p, ensure_ascii=False, indent=2) if a.json else plan.render(p))
    return 0


def cmd_cancel(a) -> int:
    from . import checkrun, store

    con = store.connect()
    try:
        who = checkrun.identity()
        res = checkrun.cancel(con, a.id, f"{who['client']} {who['session'][:8]}".strip())
        _print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("cancelled") else 1
    finally:
        con.close()


def _hook_argv(client: str, event: str) -> list[str]:
    """The deployed launcher when there is one (what the installed hooks run), else the repo entry."""
    from .paths import LAUNCHER, RUNTIME

    if LAUNCHER.exists() and (RUNTIME / "current").exists():
        return [sys.executable, "-I", "-B", str(LAUNCHER), "--client", client, "--event", event]
    entry = Path(__file__).resolve().parents[2] / "bin" / "aieff.py"
    return [sys.executable, "-I", "-B", str(entry), "hook", "--client", client, "--event", event]


def _run_hook(payload: dict, client: str, event: str, env: dict) -> tuple[dict | None, float]:
    t0 = time.perf_counter()
    res = subprocess.run(_hook_argv(client, event),
                         input=json.dumps(payload).encode(), capture_output=True, env=env, timeout=30, check=False)
    ms = (time.perf_counter() - t0) * 1000
    out = res.stdout.decode().strip()
    return (json.loads(out) if out else None), ms


def cmd_rules(a) -> int:
    from . import fingerprint, project_rules
    from .paths import state_dir

    roots = a.paths or [os.getcwd()]
    if (a.tasks or a.dry_run) and a.action != "connect":
        print("error: --tasks and --dry-run go with connect only", file=sys.stderr)
        return 2
    if a.dry_run and not a.tasks:
        print("error: --dry-run goes with connect --tasks", file=sys.stderr)
        return 2
    if a.action == "connect":
        if len(roots) != 1:
            raise SystemExit("connect takes exactly one project folder")
        root, kind = fingerprint.resolve_root(roots[0])
        if kind == "unknown":
            print("error: project scope is unknown; project rules connection aborted", file=sys.stderr)
            return 2
        backups = str(state_dir() / "backups" / "project-rules")
        if a.tasks:  # 1.9.7: the priority-tasks block in AGENTS.md, then the usual CLAUDE.md import
            res = project_rules.connect_tasks(root, backups, roots[0], dry_run=a.dry_run)
            if res.get("error"):
                print(f"error: {res['error']}", file=sys.stderr)
                return 2
        else:
            res = project_rules.connect(root, backups, roots[0])
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    out, exit_code = [], 0
    for p in roots:
        if os.path.isdir(p):
            root, kind = fingerprint.resolve_root(p)
            if kind == "unknown":
                print(f"error: project scope is unknown for {p}", file=sys.stderr)
                exit_code = 2
            else:
                out.append(project_rules.check(root, p))
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for r in out:
            dup = f", {r['identical_lines']} identical lines in both files" if r["identical_lines"] else ""
            print(f"{r['status']:24} {r['root']}  | Claude: {r['claude_loads']} | Codex: {r['codex_loads']}{dup}")
    return exit_code


def _rules_block_step() -> dict:
    """The rules block installed in the clients' global files is the current source. A client file without our
    block is not checked; no block at all is a failure."""
    from . import install

    info = install.status()
    present = [n for n in ("claude_rules", "codex_rules") if info[n]["block"]]
    stale = [info[n]["file"] for n in present if info[n]["current"] is False]
    step = {"step": "rules block current", "ok": bool(present) and not stale}
    if stale or not present:
        step["fix"] = ("rules block out of date in " + ", ".join(stale) if stale else "no rules block installed") + \
            ": aieff install --dry-run, then aieff install"
    return step


def cmd_update(a) -> int:
    from . import update_manager

    action = a.action or "install"
    if action == "check":
        res = update_manager.check_updates(force=not a.background, background=a.background)
        if a.background:
            return 0
        if a.json:
            _print(json.dumps(res, ensure_ascii=False, indent=2))
        elif not res.get("ok"):
            print(f"error: {res.get('error', 'update check failed')}", file=sys.stderr)
            return 1
        elif res.get("update_available") and res.get("latest"):
            _print(update_manager.format_user_notification(res["latest"], res.get("installed")))
        else:
            latest = res.get("latest") or {}
            ver = latest.get("version") or "unknown"
            _print(f"[AIEFFICIENCY] Up to date (installed {res.get('installed')}, latest public {ver}).")
        return 0 if res.get("ok") else 1

    if action == "status":
        info = update_manager.get_status()
        _print(json.dumps(info, ensure_ascii=False, indent=2) if a.json else update_manager.render_status(info))
        return 0

    if action == "later":
        res = update_manager.snooze(days=a.days)
        if a.json:
            _print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            _print(f"[AIEFFICIENCY] Update reminder snoozed for {res['snoozed_days']} day(s) (until {res['snoozed_until']}).")
        return 0

    if action == "skip":
        res = update_manager.skip_version(a.version)
        if a.json:
            _print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            _print(f"[AIEFFICIENCY] Skipped version {res['skipped']}. Newer releases will still notify.")
        return 0

    if action in ("disable", "enable"):
        res = update_manager.set_enabled(action == "enable")
        if a.json:
            _print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            state = "enabled" if res["enabled"] else "disabled"
            _print(f"[AIEFFICIENCY] Automatic update checks {state}.")
        return 0

    if action == "install":
        res = update_manager.perform_update(
            yes=a.yes,
            dry_run=a.dry_run,
            sha256=a.sha256,
            require_checksum=a.require_checksum,
        )
        if a.json:
            _print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("up_to_date"):
            _print(f"[AIEFFICIENCY] {res['message']}")
        elif res.get("dry_run"):
            _print(
                f"[AIEFFICIENCY] Dry run: {res['installed']} -> {res['available']} "
                f"({res['install_kind']}, checksum={'yes' if res['checksum_available'] else 'none'})"
            )
            _print(f"  Download: {res['download_url']}")
            _print(f"  Details:  {res['release_url']}")
        elif res.get("updated"):
            _print(
                f"[AIEFFICIENCY] Updated {res['previous_version']} -> {res['installed_version']} "
                f"(doctor ok; rollback: `{res['rollback_command']}`)."
            )
            if res.get("install_note"):
                _print(f"  Note: {res['install_note']}")
        elif res.get("cancelled"):
            _print(f"[AIEFFICIENCY] {res['message']}")
        else:
            print(f"error: {res.get('error', 'update failed')}", file=sys.stderr)
            if res.get("rollback_info"):
                print(f"rollback: {res['rollback_info']}", file=sys.stderr)
            return 1
        return 0 if res.get("ok") else 1

    raise ValueError(f"unknown update action: {action}")


def cmd_doctor(a) -> int:
    """End-to-end self-test of the hook process with simulated payloads in a throw-away state dir."""
    results, times = [], []
    with tempfile.TemporaryDirectory(prefix="aieff-doctor-") as tmp:
        env = {**os.environ, "AIEFF_STATE_DIR": str(Path(tmp) / "state")}
        env.pop("AIEFF_DISABLE", None)
        proj = Path(tmp) / "proj"
        proj.mkdir()
        (proj / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (proj / "mod.py").write_text("X = 1\n", encoding="utf-8")
        sid = str(uuid.uuid4())
        cmd = "python -m pytest -q"
        check = [sys.executable, "-c", "print('Ran 1 test in 0.0s'); print(); print('OK')"]
        (proj / ".aiefficiency.toml").write_text("[gate]\nhold = true\n" + "".join(
            f"[[checks.inputs]]\nargv = {json.dumps(argv)}\nfiles = []\nenv = []\n"
            for argv in (cmd.split(), check)
        ), encoding="utf-8")

        def step(name, payload, event, client="claude", expect=None):
            out, ms = _run_hook(payload, client, event, env)
            times.append(ms)
            ok = expect(out)
            results.append({"step": name, "ok": ok, "ms": round(ms)})
            return out

        base = {"session_id": sid, "cwd": str(proj), "tool_name": "Bash"}
        step("first run allowed", {**base, "hook_event_name": "PreToolUse", "tool_use_id": "t1", "tool_input": {"command": cmd}},
             "pre", expect=lambda o: o is None)
        step("first run recorded", {**base, "hook_event_name": "PostToolUse", "tool_use_id": "t1", "duration_ms": 42000,
                                    "tool_input": {"command": cmd}, "tool_response": {"stdout": "3 passed in 41.9s", "stderr": "", "interrupted": False}},
             "post", expect=lambda o: o is None)
        step("identical repeat held", {**base, "session_id": "other-" + sid, "hook_event_name": "PreToolUse", "tool_use_id": "t2",
                                       "tool_input": {"command": cmd}}, "pre",
             expect=lambda o: bool(o) and o["hookSpecificOutput"].get("permissionDecision") == "deny")
        step("deliberate repeat runs", {**base, "session_id": "other-" + sid, "hook_event_name": "PreToolUse", "tool_use_id": "t3",
                                        "tool_input": {"command": cmd}}, "pre", expect=lambda o: o is None)
        time.sleep(0.05)
        (proj / "mod.py").write_text("X = 2\n", encoding="utf-8")
        step("after a file change it runs", {**base, "session_id": "third-" + sid, "hook_event_name": "PreToolUse", "tool_use_id": "t4",
                                              "tool_input": {"command": cmd}}, "pre", expect=lambda o: o is None)
        step("codex payload accepted", {"session_id": "cx-" + sid, "turn_id": "1", "cwd": str(proj), "hook_event_name": "PreToolUse",
                                        "model": "m", "permission_mode": "default", "tool_name": "Bash", "tool_use_id": "c1",
                                        "tool_input": {"command": "ruff check ."}}, "pre", client="codex", expect=lambda o: o is None)
        r = subprocess.run(_hook_argv("claude", "pre"),
                           input=b"not json", capture_output=True, env=env, timeout=30, check=False)
        results.append({"step": "garbage input fails open", "ok": r.returncode == 0 and not r.stdout.strip()})
        # Check receipts through the agent launcher (the deployed release when there is one).
        from .paths import CLI_LAUNCHER, RUNTIME
        cli = ([sys.executable, "-I", "-B", str(CLI_LAUNCHER)] if CLI_LAUNCHER.exists() and (RUNTIME / "current").exists()
               else [sys.executable, "-I", "-B", str(Path(__file__).resolve().parents[2] / "bin" / "aieff.py")])
        r = subprocess.run([*cli, "run", "--", *check], cwd=str(proj), capture_output=True, env=env, timeout=60, check=False)
        out = r.stdout.decode("utf-8", "replace")
        results.append({"step": "aieff run keeps a receipt", "ok": r.returncode == 0 and "PASSED" in out})
        r = subprocess.run([*cli, "result", "--json"], cwd=str(proj), capture_output=True, env=env, timeout=60, check=False)
        try:
            ok = json.loads(r.stdout.decode("utf-8", "replace"))["validity"]["state"] == "holds"
        except (ValueError, KeyError, TypeError):
            ok = False
        results.append({"step": "aieff result reads it back (holds)", "ok": ok, "cli": " ".join(cli[3:])})
    results.append(_rules_block_step())
    ok = all(x["ok"] for x in results)
    print(json.dumps({"ok": ok, "hook_command": " ".join(_hook_argv("claude", "pre")[2:]), "steps": results, "hook_process_ms": {"max": round(max(times)), "median": round(sorted(times)[len(times) // 2])}}, indent=2))
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    if argv[:1] == ["hook"]:
        return _hook(argv[1:])
    from . import __version__
    from .runtime_launch import configure_cli_output

    configure_cli_output()
    p = argparse.ArgumentParser(prog="aieff", description="AIEFFICIENCY: efficiency signals for coding agents")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("install", help="add hooks (and the rules block) for Claude Code and/or Codex")
    s.add_argument("--client", choices=["claude", "codex", "all"], default="all")
    s.add_argument("--no-rules", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--codex-wait", dest="codex_wait", action="store_true", default=None,
                   help="add the Codex wait_agent hook (a new hook: approve it once in Codex /hooks)")
    s.add_argument("--no-codex-wait", dest="codex_wait", action="store_false",
                   help="remove the Codex wait_agent hook (default: keep what is installed)")
    s.add_argument("--rules-only", action="store_true",
                   help="update only existing managed rules blocks in client files (never touches hooks or runtime)")
    s.set_defaults(fn=cmd_install)

    s = sub.add_parser("uninstall", help="remove our hooks (and the rules block); other settings stay")
    s.add_argument("--client", choices=["claude", "codex", "all"], default="all")
    s.add_argument("--keep-rules", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_uninstall)

    sub.add_parser("status", help="installation, trust, database and recent errors").set_defaults(fn=cmd_status)
    sub.add_parser("doctor", help="self-test with simulated hook events").set_defaults(fn=cmd_doctor)
    sub.add_parser("disable", help="pause for all sessions without touching settings").set_defaults(fn=lambda a: cmd_toggle(a, True))
    sub.add_parser("enable", help="resume after disable").set_defaults(fn=lambda a: cmd_toggle(a, False))
    sub.add_parser("gc", help="expire runtime data older than the retention period").set_defaults(fn=cmd_gc)
    s = sub.add_parser("backup", help="copy the state database and project lessons to <state>/db-backups (daily, "
                                      "started by the first session of the day)")
    s.add_argument("--if-due", action="store_true", help="only when the newest backup is older than 20 h")
    s.add_argument("--keep", type=int, default=3, help="newest backups to keep (default 3)")
    s.set_defaults(fn=cmd_backup)
    s = sub.add_parser("slot", help="who holds the machine slot for heavy checks "
                                    "and who waits for it (changes nothing but removing tickets of dead waiters)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_slot)
    sub.add_parser("deploy", help="publish the repository release and its state for all hooks").set_defaults(fn=cmd_deploy)
    s = sub.add_parser("rollback", help="switch to the previous release and its state")
    s.add_argument("--state-dir", type=Path, help="use a separately restored state directory for that release")
    s.set_defaults(fn=cmd_rollback)
    s = sub.add_parser("restore-state", help="copy a deployment backup into a fresh directory")
    s.add_argument("backup", type=Path)
    s.add_argument("destination", type=Path)
    s.set_defaults(fn=cmd_restore_state)

    s = sub.add_parser("report", help="what was detected and saved, hook cost")
    s.add_argument("--days", type=float, help="rolling window in days (default: 7)")
    s.add_argument("--project")
    s.add_argument("--json", action="store_true")
    s.add_argument("--repository", action="store_true", help="show activity across worktrees of one Git repository")
    s.add_argument("--project-receipts", action="store_true",
                   help="include compatible project runner receipts in the repository report")
    s.add_argument("--summary", action="store_true", help="show compact repository totals including project receipts")
    s.add_argument("--from", dest="from_date", help="summary start as an ISO date or timestamp (default zone: local)")
    s.add_argument("--to", dest="to_date", help="summary end, excluded, as an ISO date or timestamp (default zone: local)")
    s.add_argument("--durations", action="store_true",
                   help="where the time of long checks goes: slowest tests and files, steps, share of tests >= 10 s")
    s.add_argument("--run", type=int, help="with --durations: one check (default: the project's checks of --days); "
                                           "with --speed: the newest check of the series")
    s.add_argument("--speed", action="store_true",
                   help="speed report of a session's long checks up to --run N: series, cost of red checks an unstable "
                        "test caused, time outside pytest, replay of recorded test times on N workers, what-ifs, noise")
    s.add_argument("--never-run", action="store_true",
                   help="tests no check in the worktrees of this Git repository executed in --days (only skipped), "
                        "grouped by the JUnit skip reason, platform skips apart")
    s.add_argument("--value", action="store_true",
                   help="value summary from already-recorded data: hook cost layers, per-1000-cmd "
                        "estimate, savings, unknown outcomes, slot_runs, reliability/10k, rules & card sizes, "
                        "split into work projects, AIEFFICIENCY itself and test or demo copies (default --days 14)")
    s.add_argument("--losses", action="store_true",
                   help="where the agents of this project lost time (read-only, from transcripts, receipts and the "
                        "database): proven losses apart from possible ones; --session ID[,ID] narrows to those "
                        "sessions and the sessions they started; window --days (default 1) or --from/--to")
    s.add_argument("--top", type=int, default=10)
    selection = s.add_mutually_exclusive_group()
    selection.add_argument("--session", help="analyze one exact session in this project, with --client "
                                             "(with --losses: one or more session IDs, comma-separated)")
    selection.add_argument("--current", action="store_true", help="analyze the current client session when its identity is available")
    s.add_argument("--client", choices=("claude", "codex"), help="client of --session")
    s.add_argument("--compare", nargs="+", metavar="ID",
                   help="one value: show a second session from the same client and project alongside the first; "
                        "two check numbers N M: new, vanished and changed tests of M against N, per file (read only)")
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("context", help="show current project context or find a confirmed lesson")
    s.add_argument("--project", help="folder in the project (default current folder)")
    s.add_argument("--query", default="", help="lesson ID or search terms")
    s.add_argument("--role", choices=("unknown", "main", "subagent"), default="unknown")
    s.add_argument("--continuation", action="store_true", help="show current revision and receipt pointers for a handoff")
    s.add_argument("--checkpoint", help="with --continuation: path to an existing task checkpoint")
    s.set_defaults(fn=cmd_context)

    s = sub.add_parser("mark", help="mark a branch review or annotate an expected check failure")
    s.add_argument("kind", choices=["review", "expected-red"])
    s.add_argument("id", nargs="?", type=int, help="with expected-red: the failed check's receipt id")
    s.add_argument("--note", help="with expected-red: optional evidence for why the failure was expected")
    s.add_argument("--remove", action="store_true", help="with expected-red: remove the annotation")
    s.add_argument("--branch", help="default: the branch of --project or the current folder")
    s.add_argument("--project", help="any folder of the repository (default: the current folder)")
    s.add_argument("--minutes", type=float, help="the review mark ends by itself after this (default 60)")
    s.add_argument("--done", action="store_true", help="the review ended")
    s.set_defaults(fn=cmd_mark)

    s = sub.add_parser("speed-job", help="internal: refresh the speed report of a long check's series and, within the "
                                         "daily limit, ask the session's lead for the read-only advisor (or run it "
                                         "in the background)")
    s.add_argument("--run", type=int, required=True)
    s.set_defaults(fn=cmd_speed_job)

    s = sub.add_parser("advisor-record", help="put the final message of the Advisor subagent you started (after an "
                                              "AIEFFICIENCY request notice) into the speed report, or decline it")
    s.add_argument("--case", required=True, help="the case id from the notice")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--file", "--answer", dest="answer",
                   help="file with the advisor's final message, recorded verbatim ('-': standard input)")
    g.add_argument("--declined", help="why you will not run the advisor for this request")
    g.add_argument("--proposal", type=int, help="with --status: number of an earlier proposal of this series")
    g.add_argument("--priority-file", help="file with a corrected PRIORITY block for the case's last recorded answer "
                                           "(its own block had an error and created no task)")
    s.add_argument("--status", choices=("applied", "declined", "escalated", "not-done", "done", "measured"),
                   help="with --proposal: what became of that proposal (applied needs --evidence; declined and "
                        "escalated need --reason; done is the old word for applied without evidence; measured is "
                        "written by AIEFFICIENCY)")
    s.add_argument("--evidence", help="with --status applied: a commit hash, #N or #N,#M (receipts before and after; "
                                      "AIEFFICIENCY writes the verdict)")
    s.add_argument("--reason", help="with --status declined or escalated: why, or what the owner decides")
    s.add_argument("--model", default="unknown", help="the model you set for the advisor (default: unknown)")
    s.add_argument("--effort", default="unknown", help="the reasoning effort you set (default: unknown)")
    s.add_argument("--client", help="codex or claude (default: the client that ran the check)")
    s.add_argument("--tokens", help="the advisor's tokens by kind as your client shows them: "
                                    "input,cache_read,cache_write,output (four whole numbers), or unknown")
    s.add_argument("--duration", type=float, help="the advisor's run time in seconds")
    s.set_defaults(fn=cmd_advisor_record)

    s = sub.add_parser("tasks", help="the repository's priority tasks from the speed advisor's PRIORITY blocks "
                                     "(1.9.7): list them, take one, resolve it")
    s.add_argument("action", nargs="?", default="list", choices=["list", "take", "resolve"])
    s.add_argument("task", nargs="?", help="with take and resolve: the task id (the remedy id)")
    s.add_argument("--project", help="any folder of the repository (default: the current folder)")
    s.add_argument("--all", action="store_true", help="list the tasks of every repository")
    s.add_argument("--applied", action="store_true", help="resolve: the remedy is applied (needs --evidence)")
    s.add_argument("--evidence", help="with --applied: a commit hash, #N, or #N,#M (receipts before and after; "
                                      "AIEFFICIENCY writes the verdict)")
    s.add_argument("--declined", metavar="WHY", help="resolve: you will not apply it (only the session that took it)")
    s.add_argument("--escalated", metavar="WHAT", help="resolve: what the owner decides")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_tasks)

    s = sub.add_parser("ingest", help="read per-test results (junit, project receipt) of finished checks again")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--hours", type=float, default=48, help="without ids: checks of the last hours not read yet")
    s.set_defaults(fn=cmd_ingest)

    s = sub.add_parser("rules", help="project rules: what Claude and Codex load (check) or add @AGENTS.md (connect)")
    s.add_argument("action", choices=["check", "connect"])
    s.add_argument("paths", nargs="*", help="project folders (default: the current folder)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--tasks", action="store_true",
                   help="with connect: keep the AIEFFICIENCY priority-tasks block in AGENTS.md (created if missing)")
    s.add_argument("--dry-run", action="store_true", help="with connect --tasks: show what would change, write nothing")
    s.set_defaults(fn=cmd_rules)

    s = sub.add_parser("run", help="run a check and keep a receipt (outcome, who, when, on which files); "
                                   "reuses a receipt that still holds; --background detaches it")
    s.add_argument("--cwd", help="folder to run in (default: the current folder)")
    s.add_argument("--background", action="store_true", help="start detached and return at once with the receipt id")
    s.add_argument("--force", action="store_true", help="run even if a receipt for this state exists or one is running")
    s.add_argument("--shell", action="store_true", help="run the words as one shell command line (cmd.exe / sh)")
    s.add_argument("--timeout", type=float, default=0.0, help="stop the check after this many seconds (default: none)")
    s.add_argument("--label", help="short label kept in the receipt")
    s.add_argument("--scope", help="what the check covers (e.g. 'tests/test_api.py only'), kept in the receipt")
    s.add_argument("--live", action="store_true", help="also print the output while it runs (it always goes to the log)")
    s.add_argument("--heavy", action="store_true",
                   help="a load-sensitive or machine-wide heavy check (load test, benchmark, big suite): wait for the "
                        "machine slot first and hold the machine alone (never a side job, and none beside it); "
                        "full checks and parallel pytest runs take the slot anyway")
    s.add_argument("--expect", type=_expect_minutes, metavar="MIN",
                   help="expected run time in minutes, used when the command has no green history: shown to the "
                        "slot's queue and, when short ([slot] side_max_s), makes a check without --heavy eligible for "
                        "the side lane")
    s.add_argument("--input", action="append", metavar="PATH",
                   help="a file or folder the check reads that the project snapshot does not cover (an ignored "
                        "Artifacts/ or Temp/ folder, a fixture outside the project); repeatable. Its content is hashed "
                        "(SHA-256) into the receipt, so reuse and validity are known without taking the whole folder in")
    s.add_argument("--progress-file", metavar="PATH",
                   help="a file the check writes progress to; `aieff result` and `aieff wait` show its last line "
                        "and its age while the check runs")
    s.add_argument("--attach", type=int, help=argparse.SUPPRESS)
    s.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command and its arguments")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("result", help="show a check receipt: outcome, who and when, whether it holds for the current files")
    s.add_argument("id", nargs="?", type=int)
    s.add_argument("--project", help="any folder in the project (default: the current folder)")
    s.add_argument("--command", help="newest receipt whose command contains this text")
    s.add_argument("--list", action="store_true", help="recent receipts of the project, one line each")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--lines", type=int, default=20, help="last output lines to show")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_result)

    s = sub.add_parser("wait", help="block until checks end (returns as soon as they do), then show their receipts")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--timeout", type=float, default=110.0,
                   help="seconds to wait at most (default 110, under common tool limits; 0 = just look)")
    s.add_argument("--any", action="store_true", help="return when the first of several ends")
    s.add_argument("--project", help="without ids: the newest running check of this project")
    s.add_argument("--command", help="without ids: the newest running check whose command contains this text")
    s.add_argument("--lines", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_wait)

    s = sub.add_parser("plan", help="advice on a sufficient check for the current changes (targeted checks, reasons to "
                                    "widen, uncovered files, receipts that still hold)")
    s.add_argument("--project", help="any folder in the project (default: the current folder)")
    s.add_argument("--base", help="git: also count commits since this revision")
    s.add_argument("--json", action="store_true")
    s.add_argument("--preflight", action="store_true", help="check project and observed worktree or receipt conflicts")
    s.add_argument("--independent", action="store_true", help="plan a fresh check without reuse or join advice")
    s.set_defaults(fn=cmd_plan)

    s = sub.add_parser("cancel", help="stop a running check started by aieff run (its whole process tree)")
    s.add_argument("id", type=int)
    s.set_defaults(fn=cmd_cancel)

    s = sub.add_parser("watchdog", help="observe agent processes, receipt identity and contention")
    s.add_argument("action", choices=("scan", "watch"))
    s.add_argument("--json", action="store_true", help="one JSON object per scan")
    s.add_argument("--interval", type=float, default=1.0, help="seconds between two CPU samples")
    s.add_argument("--project", help="show process detail only for this project")
    s.add_argument("--all", action="store_true", help="also show findings within the cooldown")
    s.add_argument("--no-state", action="store_true", help="skip reading or writing watchdog scan history")
    s.add_argument("--period", type=float, default=30.0, help="watch interval in seconds")
    s.add_argument("--count", type=int, default=0, help="watch stops after this many scans (0 waits for Ctrl+C)")
    s.set_defaults(fn=cmd_watchdog)

    s = sub.add_parser("update", help="check for public releases, manage reminders, or install a verified update")
    s.add_argument("action", nargs="?", choices=["install", "check", "status", "later", "skip", "disable", "enable"],
                   default="install")
    s.add_argument("version", nargs="?", help="version to skip (with `update skip`)")
    s.add_argument("--days", type=int, default=7, help="days to snooze reminders (with `update later`, default 7)")
    s.add_argument("--yes", action="store_true", help="confirm update installation (only after explicit user approval)")
    s.add_argument("--dry-run", action="store_true", help="preview update without modifying files")
    s.add_argument("--sha256", help="expected SHA-256 digest of the release archive")
    s.add_argument("--require-checksum", action="store_true", help="refuse update unless a SHA-256 checksum is verified")
    s.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_update)

    s = sub.add_parser("lesson", help="record, confirm, retire, list, promote lessons")
    s.add_argument("action", choices=["add", "list", "confirm", "retire", "review", "promote"])
    s.add_argument("id", nargs="?")
    s.add_argument("--scope", choices=["project", "global"], default="project")
    s.add_argument("--project", help="any folder inside the project")
    s.add_argument("--role", choices=("main", "subagent"), help="limit a lesson to this known role")
    s.add_argument("--command-contains", action="append", default=[],
                   help="also show this confirmed lesson before shell commands containing all specified fragments")
    s.add_argument("--text")
    s.add_argument("--applies")
    s.add_argument("--evidence")
    s.add_argument("--note")
    s.add_argument("--status", choices=["candidate", "confirmed"], default="candidate")
    s.add_argument("--review-days", type=int, default=90)
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_lesson)

    a = p.parse_args(argv)
    if a.cmd == "lesson" and a.action == "add" and not a.text:
        p.error("lesson add needs --text")
    if a.cmd == "lesson" and a.action != "add" and (a.role or a.command_contains):
        p.error("--role and --command-contains are only valid with lesson add")
    if a.cmd == "lesson" and a.action in ("confirm", "retire", "review", "promote") and not a.id:
        p.error("this action needs a lesson id")
    try:
        return a.fn(a)
    except (ValueError, KeyError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except sqlite3.DatabaseError as exc:
        from .paths import state_dir

        # SQLite keeps the primary result code in the low byte of extended codes.
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if a.cmd in ("result", "wait", "cancel", "mark") and isinstance(exc, sqlite3.OperationalError):
            from .store import is_busy

            if is_busy(exc):  # one line instead of a traceback with exit 1
                print("error: state database busy, nothing was changed; try again in a few seconds", file=sys.stderr)
                return 2
        if a.cmd == "result" and code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            print(f"error: state database in {state_dir()}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(exc, sqlite3.OperationalError) or "unable to open" not in str(exc).lower():
            raise
        print(f"error: state database in {state_dir()}: {exc}. Nothing was run. The state folder must be writable "
              f"for this process; in a sandbox (Codex workspace-write) add it to the writable roots: see docs/hooks.md, "
              f"'Codex sandbox'.", file=sys.stderr)
        return 2

"""Machine slot: one participating heavy operation at a time on this computer.

Full checks, parallel pytest runs and explicitly heavy workloads queue before starting.
Light checks keep running in parallel. The check runner waits outside the hook.

Contract for external runners that share the slot:
- lock file: AIEFF_MACHINE_LOCK, else <TEMP>/aiefficiency_machine_slot.lock;
- the holder keeps an OS lock on one byte at offset 1<<30 (msvcrt on Windows, flock elsewhere) and writes its record
  (JSON: pid, started = process creation FILETIME ticks, copy, mode, since) into the file; release truncates it; the
  OS drops the lock when the holder dies, so a crashed or killed holder never leaves the slot taken;
- a waiter keeps an OS-locked ticket <pid>_<ms>.json in <lock>.queue with its record plus "queued"; the lock goes to
  the first live waiter, mode "full" first, then by queue time; a ticket whose lock can be taken is a dead waiter's.

Queue policy, with the external runners' sort key unchanged: both sides pick the head with the same key from the
same ticket fields, so they always agree on it (two different orders could each defer to the other side's head and
stall). AIEFFICIENCY steers only through the fields of its own tickets: the real mode is in "aieff_mode"; a ticket
that waited longer than [slot] max_wait_min rewrites its "mode" to "full" with its original "queued", so it is served
before every later ticket of any mode. An external runner's own tickets do not age this way unless it implements the
same rewrite. A declared full check whose median is under [slot] light_full_s and that runs no xdist workers does
not take the slot at all. Side lane (in a replay of one day's recorded jobs the summed wait fell from 942 to 374 min):
one short check (expected <= [slot] side_max_s from the median of the same command, else `aieff run --expect`) may
start beside a holder whose declared expected run is >= [slot] side_holder_min; never beside a holder of unknown
duration, never two at once (an exclusive lock <lock>.side, which external runners need not read). A measurement
(`aieff run --heavy`, 1.9.4) is exclusive: it never takes the side lane, and it holds <lock>.side too, so nothing runs
beside it.

Nesting: the runner that holds the slot gives its check AIEFF_MACHINE_SLOT=<lock>|<pid>|<ticks>; an `aieff run`
inside that check sees its own holder there and does not wait. A `run_checks` call queued from inside the check (its
ticket's process descends from the runner) gets the slot handed over: the runner releases it instead of deadlocking.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import time

from . import procwin

LOCK_NAME = "aiefficiency_machine_slot.lock"
OFFSET = 1 << 30
HELD_ENV = "AIEFF_MACHINE_SLOT"     # "<lock path>|<pid>|<ticks>" in the environment of a check that holds the slot
OFF_VALUES = ("off", "0", "false", "no")
POLL_S = 2.0                        # how often a waiting runner looks again
HANDOFF_POLL_S = 5.0                # how often a holding runner looks for a nested waiter of its own check
SIDE_SUFFIX = ".side"               # the side lane's lock next to the machine lock
# Holder activity (1.9.4), an optional protocol any holder may follow: `<lock>.beat` (or `<lock>.side.beat`) is JSON
# {pid, started, cpu_s, cpu_ts, output_ts, updated_ts}, replaced atomically; `aieff slot` and a waiting receipt read it.
BEAT_SUFFIX = ".beat"
BEAT_S = 30.0                       # how often a holding runner refreshes its activity record
STALL_S = 600.0                     # no CPU use and no output this long (and past the expected end, when known): stalled
IDLE_CORES = 0.05                   # CPU growth under this share of one core between two beats counts as none
SIDE_WAIT_S = 240.0                 # a measurement holding the slot waits this long at most for a running side job


def lock_path() -> str:
    env = os.environ.get("AIEFF_MACHINE_LOCK")
    return os.path.abspath(env) if env else os.path.join(tempfile.gettempdir(), LOCK_NAME)


def disabled() -> bool:
    return (os.environ.get(HELD_ENV) or "").strip().casefold() in OFF_VALUES


class _FileLock:
    def __init__(self, path: str):
        self.path = path
        self._fd: int | None = None
        self._guard = threading.Lock()  # release() may run from the handoff watcher and from close() at once

    def try_acquire(self, info: dict) -> bool:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps(info, ensure_ascii=False).encode("utf-8"))
        os.fsync(fd)
        self._fd = fd
        return True

    def rewrite(self, info: dict) -> bool:
        """Replace the record of a held file in place; the OS lock (a byte at OFFSET) stays. False when not held."""
        with self._guard:
            if self._fd is None:
                return False
            data = json.dumps(info, ensure_ascii=False).encode("utf-8")
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, data)
            os.ftruncate(self._fd, len(data))
            os.fsync(self._fd)
            return True

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        with self._guard:
            if self._fd is None:
                return
            fd, self._fd = self._fd, None
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
        if os.name == "nt":
            import msvcrt

            with contextlib.suppress(OSError):
                os.lseek(fd, OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)


def _read(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        data = json.loads(text) if text else None
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _alive(record: dict) -> bool:
    pid = record.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    ticks = record.get("started")
    return procwin.alive(pid, created_ticks=ticks if isinstance(ticks, int) else None) is not False


def holder(path: str | None = None) -> dict | None:
    """The current holder's record, or None when the slot is free (an empty file, or the record of a dead process).
    Reads only: probing the lock itself would make this process the holder for a moment."""
    record = _read(path or lock_path())
    return record if record and _alive(record) else None


def descends_from(pid: int, ancestor: int, table: dict | None = None) -> bool:
    """`pid` is `ancestor` or below it in the process tree. Each parent must be older than its child: a dead parent's
    pid reused by an unrelated process breaks the chain instead of joining it."""
    table = procwin._process_table() if table is None else table
    seen: set[int] = set()
    created = procwin.created_of(pid)
    while pid != ancestor and pid in table and pid not in seen and len(seen) < 64:
        seen.add(pid)
        parent = table[pid][0]
        parent_created = procwin.created_of(parent)
        if parent_created is not None and created is not None and parent_created > created:
            return False
        pid, created = parent, parent_created
    return pid == ancestor


class SlotUnavailable(Exception):
    """The lock file or its queue cannot be used (an OS error that persisted over several polls)."""


class SlotTimeout(Exception):
    """The wait reached the check's own time limit."""


def waiters(path: str | None = None, mine: str | None = None) -> list[tuple[tuple, str, dict]]:
    """Live waiters in serving order (the project runner's rule: mode "full" first, then queue time); removes dead tickets."""
    queue = (path or lock_path()) + ".queue"
    try:
        names = [n for n in os.listdir(queue) if n.endswith(".json")]
    except OSError:
        return []
    live = []
    for name in names:
        ticket = os.path.join(queue, name)
        if ticket != mine:
            probe = _FileLock(ticket)
            try:
                taken = probe.try_acquire({})
            except OSError:
                continue
            if taken:  # nobody holds the ticket: its waiter is gone
                probe.release()
                with contextlib.suppress(OSError):
                    os.unlink(ticket)
                continue
        data = _read(ticket)
        if not data or not isinstance(data.get("pid"), int):
            continue
        try:
            queued = float(data.get("queued") or 0.0)
        except (TypeError, ValueError):
            queued = 0.0
        live.append(((0 if data.get("mode") == "full" else 1, queued, data["pid"]), ticket, data))
    return sorted(live, key=lambda item: item[0])


def real_mode(record: dict) -> str:
    """The check's own mode: an aieff ticket's "mode" is its queue class and may read "full" for a heavy check."""
    return str(record.get("aieff_mode") or record.get("mode") or "?")


def describe(record: dict | None) -> str:
    if not record:
        return "nobody"
    by = record.get("by")
    what = f"{by} ({real_mode(record)})" if by else f"external runner ({real_mode(record)})"
    return f"{what}, pid {record.get('pid')}, in {record.get('copy') or '?'}, since {record.get('since') or '?'}"


def _ts(record: dict, key: str = "since") -> float | None:
    """Epoch seconds of a record's start ("since_ts", else its ISO "since", as both sides write it)."""
    value = record.get(f"{key}_ts")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = record.get(key)
    if not isinstance(text, str) or not text:
        return None
    from datetime import datetime

    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _mins(seconds: float) -> str:
    return f"{seconds / 60:.1f} min" if seconds >= 60 else f"{max(seconds, 0):.0f} s"


def _expected(record: dict) -> float | None:
    value = record.get("expected_s")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def holder_text(record: dict | None, now: float | None = None) -> str:
    """The holder with its run time and expected end (its start plus the median of the same command, when known)."""
    if not record:
        return "nobody"
    now = time.time() if now is None else now
    text = describe(record)
    since = _ts(record)
    if since is None:
        return text + "; end unknown"
    ran = now - since
    expected = _expected(record)
    if expected is None:
        return text + f"; running {_mins(ran)}, end unknown (no median of its command)"
    left = since + expected - now
    end = time.strftime("%H:%M", time.localtime(since + expected))
    return text + (f"; running {_mins(ran)} of ~{_mins(expected)} expected, ends ~{end} (in {_mins(left)})" if left > 0
                   else f"; running {_mins(ran)}, over its expected {_mins(expected)} (expected end {end} passed)")


def waiter_text(record: dict, now: float | None = None) -> str:
    """A waiting ticket: who, its real mode, its queue class when different, wait so far and expected run time."""
    now = time.time() if now is None else now
    by = record.get("by") or "external runner"
    parts = [f"{by} ({real_mode(record)}) in {record.get('copy') or '?'}"]
    if record.get("aieff_mode") and record.get("mode") != record.get("aieff_mode"):
        parts.append(f"queued as {record.get('mode')}: {record.get('queue_reason') or 'policy'}")
    queued = record.get("queued")
    ok = isinstance(queued, (int, float)) and not isinstance(queued, bool) and queued > 0
    parts.append(f"waiting {_mins(now - queued)}" if ok else "waiting ?")
    expected = _expected(record)
    parts.append(f"expected run ~{_mins(expected)}" if expected else "expected run unknown")
    return f"pid {record.get('pid')}: " + ", ".join(parts)


def activity(record: dict | None, path: str | None = None) -> dict | None:
    """The activity record a holder publishes next to its lock `path` (Held.start_beat), when it is this holder's
    (same pid and process start); None when the holder publishes none (an external runner, a runner before 1.9.4)."""
    if not record:
        return None
    data = _read((path or lock_path()) + BEAT_SUFFIX)
    if not data or data.get("pid") != record.get("pid") or data.get("started") != record.get("started"):
        return None
    return data


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def activity_text(act: dict | None, now: float | None = None) -> str:
    """The holder's activity in a few words: CPU in use or idle since when, its last output, a record not refreshed."""
    if act is None:
        return "activity unknown (this holder publishes no activity record)"
    now = time.time() if now is None else now
    cpu_ts, out_ts, beat_ts = _num(act.get("cpu_ts")), _num(act.get("output_ts")), _num(act.get("updated_ts"))
    parts = ["CPU " + ("unknown" if cpu_ts is None else "in use" if now - cpu_ts < 2 * BEAT_S
                       else f"idle for {_mins(now - cpu_ts)}"),
             "output " + ("unknown" if out_ts is None else f"{_mins(now - out_ts)} ago")]
    if beat_ts is not None and now - beat_ts > 3 * BEAT_S:
        parts.append(f"record not refreshed for {_mins(now - beat_ts)}")
    return "activity: " + ", ".join(parts)


def stall_text(record: dict | None, act: dict | None, now: float | None = None) -> str:
    """A warning when the holder shows no progress: neither CPU use nor output for STALL_S and, when its expected run
    is known, past its expected end. Empty otherwise, and for a holder that publishes no activity. Nothing is
    stopped and no one else's check is cancelled: the warning names where to look at the holder."""
    if not record or act is None:
        return ""
    now = time.time() if now is None else now
    cpu_ts, out_ts = _num(act.get("cpu_ts")), _num(act.get("output_ts"))
    if cpu_ts is None or out_ts is None:
        return ""
    quiet = now - max(cpu_ts, out_ts)
    since, expected = _ts(record), _expected(record)
    if quiet < STALL_S or (since is not None and expected is not None and now < since + expected):
        return ""
    run = re.fullmatch(r"aieff run #(\d+)", str(record.get("by") or ""))
    look = (f"`aieff result {run[1]}` (its log and who started it)" if run
            else f"process {record.get('pid')} in {record.get('copy') or '?'}")
    return (f"WARNING: the slot's holder shows no progress: no CPU use and no output for {_mins(quiet)}"
            + (", past its expected end" if expected is not None else "") + f"; look at it: {look}")


def status() -> dict:
    """For `aieff slot` and receipts: lock path, holder and waiters, read only (dead tickets are cleaned); the
    holders' activity records when they publish one."""
    path = lock_path()
    current, side = holder(path), holder(side_path(path))
    return {"lock": path, "holder": current, "side": side, "waiters": [data for _, _, data in waiters(path)],
            "holder_activity": activity(current, path), "side_activity": activity(side, side_path(path))}


def position_of(pid: int | None, path: str | None = None) -> tuple[int, int] | None:
    """(1-based place, number of waiters) of runner `pid`'s ticket in serving order, or None without a ticket."""
    if not pid:
        return None
    queued = waiters(path or lock_path())
    for index, (_, _, data) in enumerate(queued):
        if data.get("pid") == pid:
            return index + 1, len(queued)
    return None


# --- which checks take the slot -------------------------------------------------------------------------

_XDIST = re.compile(r"(?<![\w-])(?:-n\s*=?\s*|--numprocesses(?:=|\s+))(auto|logical|\d+)(?![\w-])")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_SEPARATORS = re.compile(r"\|\||&&|[|;&\n]")


def _xdist_workers(text: str) -> bool:
    for m in _XDIST.finditer(text):
        value = m.group(1)
        if not value.isdigit() or int(value) > 1:
            return True
    return False


def _pytest_with_workers(display: str) -> bool:
    """pytest with -n 2+ / auto among its own arguments: quoted values are ignored, and so are other commands of a
    pipeline or list (`… | tail -n 30`, `git log -n 5; pytest`), whose -n is not pytest's."""
    for part in _SEPARATORS.split(_QUOTED.sub("''", display)):
        words = part.split()
        for i, word in enumerate(words):
            name = os.path.basename(word.replace("\\", "/")).casefold()
            if name.startswith(("pytest", "py.test")):
                if _xdist_workers(" ".join(words[i + 1:])):
                    return True
                break
    return False


def mode_for(display: str, argv: list[str] | None, cwd: str, cfg, *, heavy: bool,
             history: tuple[float | None, int] = (None, 0)) -> tuple[str | None, str]:
    """('full' | 'heavy', why) when this check takes the slot, else (None, why). Heavy: `aieff run --heavy`, the
    project's declared full check ([checks] full), or pytest with two or more xdist workers.
    An external run_checks wrapper can explicitly take responsibility for the shared lock.
    `history` = (median seconds, count) of the earlier green runs of the same command: a declared full check with a
    median under [slot] light_full_s from at least [slot] min_runs runs and no xdist workers is light (a 12-test full
    check of 5-16 s used to wait 5.7-20.6 min for the slot)."""
    from . import classify
    from .checkrun import keys_for

    if disabled():
        return None, "machine slot off (AIEFF_MACHINE_SLOT=off)"
    inherited = inherited_holder()
    if inherited:
        return None, f"inside a check that holds the machine slot ({inherited})"
    record = holder()
    if record and record.get("pid") != os.getpid() and descends_from(os.getpid(), record["pid"]):
        return None, f"inside the process tree of the slot's holder ({describe(record)})"
    invocation = classify.parse_run_checks(display, cwd, tuple(argv) if argv else None)
    if invocation is not None and os.environ.get("AIEFF_RUN_CHECKS_OWNS_SLOT") == "1":
        return None, "run_checks takes the machine lock itself"
    if invocation is not None and "--full" in invocation.args:
        return "full", "the project runner's full check"
    full = str(((cfg.checks or {}) if cfg is not None else {}).get("full") or "")
    if full and keys_for(full)[3] == keys_for(display)[3]:
        median_s, runs = history
        light_s = float(getattr(cfg, "slot_light_full_s", 60.0))
        min_runs = int(getattr(cfg, "slot_min_runs", 3))
        if (median_s is not None and runs >= min_runs and median_s < light_s and not heavy
                and not _pytest_with_workers(display)):
            return None, (f"the project's full check is light: median {_mins(median_s)} of {runs} earlier green runs "
                          f"is under [slot] light_full_s = {light_s:g} s and it runs no xdist workers; "
                          "it ran without the machine slot")
        return "full", "the project's full check ([checks] full)"
    if heavy:
        return "heavy", "aieff run --heavy"
    if _pytest_with_workers(display):
        return "heavy", "pytest with xdist workers"
    return None, "light check"


# Why a check went without the slot, as a short tag for the slot record (1.8.9, `slot_runs.bypass`). A "light check"
# leaves no record (None); since 1.10.0 a run_checks --full under its own lock is recorded as "runner_lock".
BYPASS_TAGS = (("machine slot off", "slot_off"), ("inside a check that holds", "nested"),
               ("inside the process tree", "nested_tree"), ("the project's full check is light", "light_history"),
               ("run_checks takes the machine lock itself", "runner_lock"))


def bypass_tag(why: str) -> str | None:
    return next((tag for prefix, tag in BYPASS_TAGS if why.startswith(prefix)), None)


def slot_class(display: str, argv: list[str] | None, cwd: str, cfg, *, heavy: bool) -> str | None:
    """'full' | 'heavy' when the check is heavy by its own class (declared full check, --heavy, xdist workers) whatever
    the holder situation, else None: for the slot record of a check that was nested in a holder, ran with the slot off
    or was light by history."""
    from . import classify
    from .checkrun import keys_for

    invocation = classify.parse_run_checks(display, cwd, tuple(argv) if argv else None)
    if invocation is not None:
        # 1.10.0: the runner takes its own lock, yet its full mode is a heavy run of this machine; it gets a bypass
        # record ("runner_lock") so the slot history sees it.
        return "full" if "--full" in invocation.args else None
    full = str(((cfg.checks or {}) if cfg is not None else {}).get("full") or "")
    if full and keys_for(full)[3] == keys_for(display)[3]:
        return "full"
    return "heavy" if heavy or _pytest_with_workers(display) else None


def inherited_holder() -> str | None:
    """'pid N' when this process runs inside a check whose runner still holds the same slot, else None."""
    value = os.environ.get(HELD_ENV) or ""
    parts = value.split("|")
    if len(parts) != 3 or os.path.normcase(parts[0]) not in (os.path.normcase(lock_path()),
                                                             os.path.normcase(side_path())):
        return None
    record = holder(parts[0])
    if not record or str(record.get("pid")) != parts[1] or str(record.get("started")) != parts[2]:
        return None
    return f"pid {parts[1]}"


# --- holding ------------------------------------------------------------------------------------------

class Held:
    """The slot of one runner: `env` goes to the check; `close()` releases (also after a handoff, harmlessly)."""

    def __init__(self, lock: _FileLock, info: dict, waited_s: float, first_holder: str | None):
        self._lock, self.info, self.waited_s, self.first_holder = lock, info, waited_s, first_holder
        self.handed_to: str | None = None
        self.queue_note = ""  # promotion after a long wait, when it happened
        self.lane = "main"    # "side": a short check started beside a long holder (side_path), not in the slot
        self.beside = ""
        self.reserved: _FileLock | None = None  # a measurement's hold on the side lane (no side job beside it)
        self.overran = ""  # the side job a measurement stopped waiting for after SIDE_WAIT_S and ran beside
        self.closed_at: float | None = None  # epoch seconds when the slot was given back (for the slot record)
        self._stop = threading.Event()
        self._watch: threading.Thread | None = None
        self._beat: threading.Thread | None = None

    @property
    def env(self) -> dict[str, str]:
        return {HELD_ENV: f"{self._lock.path}|{self.info['pid']}|{self.info['started']}"}

    def watch_nested(self) -> None:
        """Release the slot when a waiter descended from this runner queues for it (a run_checks inside the check):
        holding it would deadlock. The slot goes back to the queue in its order, so the nested run gets it when it is
        first; the rest of this check runs without the slot. A side job holds no place in the queue: nothing to do."""
        if self.lane == "side":
            return

        def loop():
            me = os.getpid()
            while not self._stop.wait(HANDOFF_POLL_S) and self._lock.held:
                queued = waiters(self._lock.path)
                if not queued:
                    continue
                table = procwin._process_table()
                for _, _, data in queued:
                    if isinstance(data.get("pid"), int) and descends_from(data["pid"], me, table):
                        self.handed_to = describe(data)
                        self._give_back()  # a measurement's side lane too: kept, it deadlocked the next one
                        return

        self._watch = threading.Thread(target=loop, daemon=True)
        self._watch.start()

    def start_beat(self, sample) -> None:
        """Publish this holder's activity next to its lock every BEAT_S while it holds it (BEAT_SUFFIX). `sample()`
        returns (CPU seconds of the check's processes, ended ones included, or None; bytes of its output or None).
        cpu_ts / output_ts: when the CPU last grew by at least IDLE_CORES of a core, when the output last grew."""
        path = self._lock.path + BEAT_SUFFIX
        start = time.time()
        last = {"cpu": None, "out": None, "t": start, "cpu_ts": start, "output_ts": start}

        def write() -> None:
            try:
                cpu, out = sample()
            except Exception:  # noqa: BLE001 - activity is a courtesy to the queue; never stop the check for it
                cpu, out = None, None
            now = time.time()
            if cpu is not None and last["cpu"] is not None and now > last["t"] and \
                    (cpu - last["cpu"]) / (now - last["t"]) >= IDLE_CORES:
                last["cpu_ts"] = now
            if out is not None and last["out"] is not None and out > last["out"]:
                last["output_ts"] = now
            last.update(cpu=cpu, out=out, t=now)
            record = {"pid": self.info["pid"], "started": self.info["started"],
                      "cpu_s": round(cpu, 1) if cpu is not None else None,
                      "cpu_ts": last["cpu_ts"] if cpu is not None else None,
                      "output_ts": last["output_ts"] if out is not None else None, "updated_ts": now}
            tmp = f"{path}.{os.getpid()}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(record, f)
                os.replace(tmp, path)  # a reader sees the old record or the new one, never half of one
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)

        def loop():
            write()
            while not self._stop.wait(BEAT_S) and self._lock.held:
                write()

        self._beat = threading.Thread(target=loop, daemon=True)
        self._beat.start()

    def _give_back(self) -> None:
        """Give the slot back (close, or a handoff to a nested run): stop the activity record and remove it while the
        lock is still held, so no later holder's record can be removed; then free the side lane a measurement kept,
        and the slot last, so a side job never sees a free side lane beside this exclusive holder."""
        self._stop.set()
        if self._beat is not None and self._beat is not threading.current_thread():
            self._beat.join(timeout=2)
        if self.closed_at is None:
            self.closed_at = time.time()
        if self._beat is not None and self._lock.held:
            data = _read(self._lock.path + BEAT_SUFFIX)
            if data and data.get("pid") == self.info["pid"]:
                with contextlib.suppress(OSError):  # a reader holding it open leaves a record activity() rejects
                    os.unlink(self._lock.path + BEAT_SUFFIX)
        if self.reserved is not None:
            self.reserved.release()
        self._lock.release()

    def close(self) -> None:
        self._stop.set()
        if self._watch is not None and self._watch is not threading.current_thread():
            self._watch.join(timeout=2)
        self._give_back()

    def note(self) -> str:
        parts = []
        if self.lane == "side":
            parts.append(f"machine slot: ran on the side lane beside {self.beside} (a short check beside a long holder; "
                         "one side job at a time)")
        if self.waited_s >= 1:
            minutes = self.waited_s / 60
            when = f"{minutes:.1f} min" if minutes >= 1 else f"{self.waited_s:.0f} s"
            parts.append(f"machine slot: waited {when} before start behind {self.first_holder or 'another heavy run'}"
                         + (f" ({self.queue_note})" if self.queue_note else ""))
        if self.handed_to:
            parts.append(f"machine slot released for a nested run queued inside this check ({self.handed_to}); "
                         "the rest of the check ran without it")
        if self.overran:
            parts.append(f"machine slot: the side job {self.overran} still ran after {_mins(SIDE_WAIT_S)}; this "
                         "measurement started beside it, so its timing may include that load")
        return "; ".join(parts)


ERROR_POLLS = 5  # consecutive polls with an OS error on the lock file before the runner gives up on the slot


def _poll_s() -> float:
    try:
        value = float(os.environ.get("AIEFF_MACHINE_SLOT_POLL") or POLL_S)
    except ValueError:
        return POLL_S
    return value if 0 < value <= 60 else POLL_S


def side_path(path: str | None = None) -> str:
    """The side lane's lock: one short check at a time beside a long holder (AIEFFICIENCY only)."""
    return (path or lock_path()) + SIDE_SUFFIX


def side_lane_open(record: dict | None, min_holder_s: float) -> bool:
    """A side job may start beside `record` only when the holder is alive and declares an expected run of at least
    `min_holder_s`; never beside a holder of unknown duration (an external runner, a check without history) and never
    beside a measurement (an exclusive holder, `aieff run --heavy`)."""
    if not record or record.get("exclusive"):
        return False
    expected = _expected(record)
    return expected is not None and expected >= min_holder_s


def _reserve_side(path: str, info: dict, poll: float, timeout_s: float | None, started: float,
                  on_wait=None) -> tuple[_FileLock | None, str | None, bool]:
    """A measurement holds the machine alone: with the main slot taken, it also takes the side lane's lock, so no side
    job starts beside it, and first waits for a side job that already runs (at most [slot] side_max_s expected).
    Returns (the side lock or None, who it waited for, overran). None: the side lock keeps failing with an OS error
    (side jobs cannot take it either), or the side job ran past SIDE_WAIT_S (overran = True: a side job
    that hangs, or one that waits for a nested run behind this measurement, would otherwise keep the machine idle or
    deadlocked); the measurement then runs, and its record still closes the side lane to new jobs. Raises SlotTimeout
    at `timeout_s` (counted from `started`, the wait's start)."""
    side = _FileLock(side_path(path))
    waited_for: str | None = None
    errors = 0
    since = time.monotonic()
    while True:
        try:
            if side.try_acquire({**info, "lane": "reserved"}):
                return side, waited_for, False
            errors = 0
        except OSError:
            errors += 1
            if errors >= ERROR_POLLS:
                return None, None, False
        if waited_for is None:
            current = holder(side_path(path))
            waited_for = describe(current) if current else "a side job"
            if on_wait is not None and current:
                on_wait("side lane used by", current, None)
        if timeout_s and time.monotonic() - started >= timeout_s:
            raise SlotTimeout(f"waited {timeout_s:.0f} s for {waited_for} on the side lane to end")
        if time.monotonic() - since >= SIDE_WAIT_S:
            return None, waited_for, True
        time.sleep(poll)


def _try_side(path: str, info: dict, min_holder_s: float) -> tuple[_FileLock, str] | None:
    current = holder(path)
    if not side_lane_open(current, min_holder_s):
        return None
    side = _FileLock(side_path(path))
    record = {**info, "lane": "side", "beside": describe(current)}
    if "since_ts" in record:
        record.update(since=time.strftime("%Y-%m-%dT%H:%M:%S%z"), since_ts=time.time())
    try:
        if side.try_acquire(record):  # the side lock is exclusive: never two side jobs at once
            info.update(record)
            return side, describe(current)
    except OSError:
        pass
    return None


def acquire(info: dict, *, on_wait=None, poll_s: float | None = None, timeout_s: float | None = None,
            promote_after_s: float | None = None, side_lane_after_s: float | None = None,
            trace: dict | None = None) -> Held:
    """Wait in the shared queue until the slot is ours. `info` is the holder record (pid, started, copy, mode, since,
    by); `on_wait(state, record, place)` is called once, when the wait starts (place: (n, of) of this ticket, or
    None without one). A killed runner drops its lock and its ticket with its process. Raises SlotTimeout after
    `timeout_s` (the check's own --timeout), SlotUnavailable when the lock file keeps failing with an OS error (a
    transient one, e.g. an antivirus scan, is retried).
    The ticket's "aieff_mode" is the real mode. After `promote_after_s` of waiting the ticket rewrites its "mode" to
    "full", keeping its "queued" time (served before every later ticket on both sides).
    `side_lane_after_s`: this is a short check eligible for the side lane; it starts there, without the main lock,
    when the holder's expected run is at least this long and no other side job runs (Held.lane == "side").
    `trace` (1.8.9, for the slot record) is filled as the wait goes, also when it ends by an exception: "queued_at"
    (epoch seconds at the call), "behind" (who held or led the queue first), "promoted" (True after the promotion) and
    "started_at" (epoch seconds when the slot or side lane was taken). It touches no lock or ticket file."""
    path = lock_path()
    if trace is not None:
        trace["queued_at"] = time.time()
    poll = poll_s if poll_s is not None else _poll_s()
    lock = _FileLock(path)
    ticket: _FileLock | None = None
    ticket_info: dict = {}
    queue_ok = True
    first: str | None = None
    announced = False
    note = ""
    started = time.monotonic()
    errors = 0
    try:
        while True:
            queued = waiters(path, ticket.path if ticket else None) if queue_ok else []
            head = queued[0] if queued else None
            if head is None or (ticket is not None and head[1] == ticket.path):
                if "since_ts" in info:  # the hold starts now, not when the wait started (expected end = start + median)
                    info.update(since=time.strftime("%Y-%m-%dT%H:%M:%S%z"), since_ts=time.time())
                try:
                    taken = lock.try_acquire(info)
                    errors = 0
                except OSError as exc:
                    errors += 1
                    if errors >= ERROR_POLLS:
                        raise SlotUnavailable(f"{type(exc).__name__}: {exc}") from exc
                    taken = False
                if taken:
                    if ticket is not None:  # the slot is ours: the queue no longer lists this runner
                        ticket.release()
                        with contextlib.suppress(OSError):
                            os.unlink(ticket.path)
                        ticket = None
                    reserved, side_job, overran = None, None, False
                    if info.get("exclusive"):
                        try:
                            reserved, side_job, overran = _reserve_side(path, info, poll, timeout_s, started,
                                                                        None if announced else on_wait)
                        except BaseException:
                            lock.release()  # a timeout or Ctrl+C while the side job ran: the slot goes back
                            raise
                        if trace is not None and side_job and "behind" not in trace:
                            trace["behind"] = side_job
                    held = Held(lock, info, time.monotonic() - started, first or side_job)
                    held.reserved = reserved
                    held.overran = side_job if overran else ""
                    held.queue_note = note
                    if trace is not None:
                        trace["started_at"] = time.time()
                    return held
                record, state = _read(path) or {}, "held by"
            else:
                record, state = head[2], "queued behind"
            if side_lane_after_s:
                side = _try_side(path, info, side_lane_after_s)
                if side is not None:
                    held = Held(side[0], info, time.monotonic() - started, first)
                    held.lane, held.beside, held.queue_note = "side", side[1], note
                    if trace is not None:
                        trace["started_at"] = time.time()
                    return held
            if timeout_s and time.monotonic() - started >= timeout_s:
                raise SlotTimeout(f"waited {timeout_s:.0f} s behind {describe(record)}")
            if first is None:
                first = describe(record)
                if trace is not None:
                    trace["behind"] = first
            if ticket is None and queue_ok:
                candidate = _FileLock(os.path.join(path + ".queue", f"{os.getpid()}_{int(time.time() * 1000)}.json"))
                ticket_info = {**info, "aieff_mode": info.get("mode"), "queued": time.time()}
                try:
                    if candidate.try_acquire(ticket_info):
                        ticket = candidate
                    else:
                        queue_ok = False
                except OSError:
                    queue_ok = False  # no ticket: wait without the queue, as the project runner does
            if not announced:
                announced = True
                if on_wait is not None:
                    place = position_of(info.get("pid"), path) if ticket is not None else None
                    on_wait(state, record, place)
            if (ticket is not None and promote_after_s and ticket_info.get("mode") != "full"
                    and time.time() - ticket_info["queued"] >= promote_after_s):
                waited = _mins(time.time() - ticket_info["queued"])
                promoted = {**ticket_info, "mode": "full",
                            "queue_reason": f"promoted after waiting {waited} (> [slot] max_wait_min)"}
                try:
                    if ticket.rewrite(promoted):
                        ticket_info = promoted
                        note = promoted["queue_reason"]
                        if trace is not None:
                            trace["promoted"] = True
                except OSError:
                    pass  # stays in its mode; the next poll tries again
            time.sleep(poll)
    finally:
        if ticket is not None:
            ticket.release()
            with contextlib.suppress(OSError):
                os.unlink(ticket.path)


def holder_info(mode: str, cwd: str, by: str, expected_s: float | None = None, *, exclusive: bool = False) -> dict:
    """The record external runners read (pid, started, copy, mode, since) plus ours: by, aieff_mode, since_ts and expected_s
    (median of the same command's green runs, for the expected end shown to the queue). "since" is refreshed when the
    slot is taken (acquire), so it is the hold's start, not the wait's. `exclusive` (a measurement, `aieff run
    --heavy`): no side job beside this holder; acquire also takes the side lane's lock for it."""
    info = {"pid": os.getpid(), "started": procwin.own_created_ticks(), "copy": cwd, "mode": mode,
            "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "by": by, "aieff_mode": mode, "since_ts": time.time()}
    if expected_s:
        info["expected_s"] = round(float(expected_s), 1)
    if exclusive:
        info["exclusive"] = True
    return info


def queue_text(pid: int | None) -> str | None:
    """For a receipt that waits: its place in the queue, who is ahead and the holder with its expected end."""
    if not pid:
        return None
    path = lock_path()
    queued = waiters(path)
    for index, (_, _, data) in enumerate(queued):
        if data.get("pid") == pid:
            text = f"place {index + 1} of {len(queued)} in the queue"
            if index:
                text += f", behind {waiter_text(queued[index - 1][2])}"
            current = holder(path)
            if not current:
                return text + "; slot free right now"
            stalled = stall_text(current, activity(current, path))
            return text + f"; slot held by {holder_text(current)}" + (f". {stalled}" if stalled else "")
    return None


def waiting_for(pid: int | None) -> dict | None:
    """The record ahead of runner `pid` when that runner waits in the queue (a live ticket of its own), else None."""
    if not pid:
        return None
    path = lock_path()
    queued = waiters(path)
    for index, (_, _, data) in enumerate(queued):
        if data.get("pid") == pid:
            ahead = holder(path) if index == 0 else queued[index - 1][2]
            return ahead or {}
    return None

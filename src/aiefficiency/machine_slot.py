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


def describe(record: dict | None) -> str:
    if not record:
        return "nobody"
    what = record.get("by") or f"external runner ({record.get('mode') or '?'})"
    return f"{what}, pid {record.get('pid')}, in {record.get('copy') or '?'}, since {record.get('since') or '?'}"


def status() -> dict:
    """For `aieff slot` and receipts: lock path, holder and waiters, read only (dead tickets are cleaned)."""
    path = lock_path()
    return {"lock": path, "holder": holder(path), "waiters": [data for _, _, data in waiters(path)]}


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


def mode_for(display: str, argv: list[str] | None, cwd: str, cfg, *, heavy: bool) -> tuple[str | None, str]:
    """('full' | 'heavy', why) when this check takes the slot, else (None, why). Heavy: `aieff run --heavy`, the
    project's declared full check ([checks] full), or pytest with two or more xdist workers.
    An external run_checks wrapper can explicitly take responsibility for the shared lock."""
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
        return "full", "the project's full check ([checks] full)"
    if heavy:
        return "heavy", "aieff run --heavy"
    if _pytest_with_workers(display):
        return "heavy", "pytest with xdist workers"
    return None, "light check"


def inherited_holder() -> str | None:
    """'pid N' when this process runs inside a check whose runner still holds the same slot, else None."""
    value = os.environ.get(HELD_ENV) or ""
    parts = value.split("|")
    if len(parts) != 3 or os.path.normcase(parts[0]) != os.path.normcase(lock_path()):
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
        self._stop = threading.Event()
        self._watch: threading.Thread | None = None

    @property
    def env(self) -> dict[str, str]:
        return {HELD_ENV: f"{self._lock.path}|{self.info['pid']}|{self.info['started']}"}

    def watch_nested(self) -> None:
        """Release the slot when a waiter descended from this runner queues for it (a run_checks inside the check):
        holding it would deadlock. The slot goes back to the queue in its order, so the nested run gets it when it is
        first; the rest of this check runs without the slot."""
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
                        self._lock.release()
                        return

        self._watch = threading.Thread(target=loop, daemon=True)
        self._watch.start()

    def close(self) -> None:
        self._stop.set()
        if self._watch is not None:
            self._watch.join(timeout=2)
        self._lock.release()

    def note(self) -> str:
        parts = []
        if self.waited_s >= 1:
            minutes = self.waited_s / 60
            when = f"{minutes:.1f} min" if minutes >= 1 else f"{self.waited_s:.0f} s"
            parts.append(f"machine slot: waited {when} before start behind {self.first_holder or 'another heavy run'}")
        if self.handed_to:
            parts.append(f"machine slot released for a nested run queued inside this check ({self.handed_to}); "
                         "the rest of the check ran without it")
        return "; ".join(parts)


ERROR_POLLS = 5  # consecutive polls with an OS error on the lock file before the runner gives up on the slot


def _poll_s() -> float:
    try:
        value = float(os.environ.get("AIEFF_MACHINE_SLOT_POLL") or POLL_S)
    except ValueError:
        return POLL_S
    return value if 0 < value <= 60 else POLL_S


def acquire(info: dict, *, on_wait=None, poll_s: float | None = None, timeout_s: float | None = None) -> Held:
    """Wait in the project runner's queue until the slot is ours. `info` is the holder record (pid, started, copy, mode, since,
    by); `on_wait(state, record)` is called once, when the wait starts. A killed runner drops its lock and its ticket
    with its process. Raises SlotTimeout after `timeout_s` (the check's own --timeout), SlotUnavailable when the
    lock file keeps failing with an OS error (a transient one, e.g. an antivirus scan, is retried)."""
    path = lock_path()
    poll = poll_s if poll_s is not None else _poll_s()
    lock = _FileLock(path)
    ticket: _FileLock | None = None
    queue_ok = True
    first: str | None = None
    started = time.monotonic()
    errors = 0
    try:
        while True:
            queued = waiters(path, ticket.path if ticket else None) if queue_ok else []
            head = queued[0] if queued else None
            if head is None or (ticket is not None and head[1] == ticket.path):
                try:
                    taken = lock.try_acquire(info)
                    errors = 0
                except OSError as exc:
                    errors += 1
                    if errors >= ERROR_POLLS:
                        raise SlotUnavailable(f"{type(exc).__name__}: {exc}") from exc
                    taken = False
                if taken:
                    return Held(lock, info, time.monotonic() - started, first)
                record, state = _read(path) or {}, "held by"
            else:
                record, state = head[2], "queued behind"
            if timeout_s and time.monotonic() - started >= timeout_s:
                raise SlotTimeout(f"waited {timeout_s:.0f} s behind {describe(record)}")
            if first is None:
                first = describe(record)
                if on_wait is not None:
                    on_wait(state, record)
            if ticket is None and queue_ok:
                candidate = _FileLock(os.path.join(path + ".queue", f"{os.getpid()}_{int(time.time() * 1000)}.json"))
                try:
                    if candidate.try_acquire({**info, "queued": time.time()}):
                        ticket = candidate
                    else:
                        queue_ok = False
                except OSError:
                    queue_ok = False  # no ticket: wait without the queue, as the project runner does
            time.sleep(poll)
    finally:
        if ticket is not None:
            ticket.release()
            with contextlib.suppress(OSError):
                os.unlink(ticket.path)


def holder_info(mode: str, cwd: str, by: str) -> dict:
    return {"pid": os.getpid(), "started": procwin.own_created_ticks(), "copy": cwd, "mode": mode,
            "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "by": by}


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

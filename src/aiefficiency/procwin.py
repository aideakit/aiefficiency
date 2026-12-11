"""Process helpers for check receipts: liveness with PID-reuse protection, waiting on a process, and a
kill-on-close job that takes a run's whole process tree down with its runner.

Windows: ctypes on kernel32 only. The approach (Job Object with KILL_ON_JOB_CLOSE, creation time to tell a
process from a later one with the same PID) follows an earlier process-job helper by the same author. That helper
is a protocol back end for a Node module and keeps output in
memory until the end; receipts need a live log and an external cancel, so the runner joins a job itself.
Other systems: os.kill(pid, 0) liveness and process groups; creation time is not checked there.
"""

from __future__ import annotations

import os
import sys
import time

IS_WIN = sys.platform == "win32"
# True once this process is in an OwnJob: a child it starts cannot break away and ends with it (speed_agent defers).
OWN_JOB_ACTIVE = False
STILL_ACTIVE = 259
SYNCHRONIZE = 0x00100000
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102
_EPOCH_DIFF_100NS = 116444736000000000  # FILETIME (1601) -> Unix epoch (1970)

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class _BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes",
                                                    "OtherBytes")]

    class _ExtLimit(ctypes.Structure):
        _fields_ = [("Basic", _BasicLimit), ("Io", _IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    def _fn(name, args, res=wintypes.BOOL):
        f = getattr(_k32, name)
        f.argtypes, f.restype = args, res
        return f

    _OpenProcess = _fn("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE)
    _CloseHandle = _fn("CloseHandle", [wintypes.HANDLE])
    _GetExitCodeProcess = _fn("GetExitCodeProcess", [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)])
    _GetProcessTimes = _fn("GetProcessTimes", [wintypes.HANDLE] + [ctypes.POINTER(_FILETIME)] * 4)
    _WaitForSingleObject = _fn("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD)
    _TerminateProcess = _fn("TerminateProcess", [wintypes.HANDLE, wintypes.UINT])
    _GetCurrentProcess = _fn("GetCurrentProcess", [], wintypes.HANDLE)
    _CreateJobObjectW = _fn("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE)
    _SetInformationJobObject = _fn("SetInformationJobObject",
                                   [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD])
    _AssignProcessToJobObject = _fn("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE])
    _QueryInformationJobObject = _fn("QueryInformationJobObject",
                                     [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                      ctypes.c_void_p])
    _GetSystemTimes = _fn("GetSystemTimes", [ctypes.POINTER(_FILETIME)] * 3)

    class _BasicAccounting(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION (class 1)
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

    def _created_ticks(handle) -> int | None:
        c, e, k, u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not _GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return None
        return (c.hi << 32) | c.lo

    def _created(handle) -> float | None:
        return created_seconds(_created_ticks(handle))


def created_seconds(ticks: int | None) -> float | None:
    return (ticks - _EPOCH_DIFF_100NS) / 1e7 if ticks is not None else None


def own_created_ticks() -> int | None:
    return _created_ticks(_GetCurrentProcess()) if IS_WIN else None


def child_created_ticks(proc) -> int | None:
    """Read the identity from the original Windows Popen handle, even for a short-lived process."""
    handle = getattr(proc, "_handle", None) if IS_WIN else None
    return _created_ticks(int(handle)) if handle else None


def system_times() -> tuple[int, int] | None:
    """(idle, kernel + user) CPU time of the whole machine in 100 ns ticks, summed over the logical CPUs
    (GetSystemTimes: kernel time includes idle time), or None where it is not available."""
    if not IS_WIN:
        return None
    idle, kern, user = _FILETIME(), _FILETIME(), _FILETIME()
    if not _GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        return None
    return (idle.hi << 32) | idle.lo, ((kern.hi << 32) | kern.lo) + ((user.hi << 32) | user.lo)


def own_cpu_ticks() -> int | None:
    """Kernel + user CPU time of this process in 100 ns ticks, or None."""
    if not IS_WIN:
        return None
    c, e, k, u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
    if not _GetProcessTimes(_GetCurrentProcess(), ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
        return None
    return ((k.hi << 32) | k.lo) + ((u.hi << 32) | u.lo)


def own_created() -> float | None:
    """Creation time of this process (Unix seconds), or None where it is not available."""
    if IS_WIN:
        return _created(_GetCurrentProcess())
    return None


def created_of(pid: int | None) -> float | None:
    """Creation time of another process (Unix seconds), or None."""
    if not IS_WIN or not pid:
        return None
    h = _open(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not h:
        return None
    try:
        return _created(h)
    finally:
        _CloseHandle(h)


ERROR_ACCESS_DENIED = 5
ERROR_NO_MORE_FILES = 18
ERROR_INVALID_PARAMETER = 87


def _open_err(pid: int, access: int):
    """(handle or None, Windows error code). ERROR_ACCESS_DENIED means the process may well be alive: a Codex
    agent sandbox gets it for a runner started outside the sandbox."""
    if not IS_WIN or pid <= 0:
        return None, 0
    h = _OpenProcess(access, False, pid)
    return (h or None), (0 if h else ctypes.get_last_error())


def _open(pid: int, access: int):
    return _open_err(pid, access)[0]


def _listed(pid: int) -> bool | None:
    """Is a process with this pid in the system process list (Toolhelp works in the Codex sandbox)? None: no list."""
    table = _process_table()
    if not table:
        return None
    return pid in table


def _matches_process(handle, created: float | None, created_ticks: int | None = None) -> bool | None:
    if created_ticks is not None:
        actual = _created_ticks(handle)
        return None if actual is None else actual == created_ticks
    if created is None:
        return True
    actual = _created(handle)
    return None if actual is None else abs(actual - created) <= 1e-6


def alive(pid: int | None, created: float | None = None, created_ticks: int | None = None) -> bool | None:
    """True/False when known; None when the platform cannot tell (no pid recorded)."""
    if not pid:
        return None
    if IS_WIN:
        h, _ = _open_err(pid, PROCESS_QUERY_LIMITED_INFORMATION)
        if not h:
            return False if _listed(pid) is False else None
        try:
            code = wintypes.DWORD()
            if not _GetExitCodeProcess(h, ctypes.byref(code)):
                return None
            if code.value != STILL_ACTIVE:
                return False
            return _matches_process(h, created, created_ticks)
        finally:
            _CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def wait_exit(pid: int, created: float | None, timeout_s: float, *, created_ticks: int | None = None) -> bool:
    """Block until the process ends (True) or the timeout passes (False). Windows waits on the process
    handle (no polling); elsewhere, and on Windows when the handle may not be opened for waiting (a Codex sandbox
    and a runner started outside it), it checks liveness at growing intervals (at most every 2 s)."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    h, err = _open_err(pid, SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION) if IS_WIN else (None, 0)
    if IS_WIN and not h and err == ERROR_INVALID_PARAMETER:
        return True
    if h:
        try:
            matches = _matches_process(h, created, created_ticks)
            if matches is False:
                return True
            while matches is True:
                left = deadline - time.monotonic()
                # Wait in slices of at most 1 s so Ctrl+C in the waiting shell is honoured.
                res = _WaitForSingleObject(h, int(max(0.0, min(left, 1.0)) * 1000))
                if res == WAIT_OBJECT_0:
                    return True
                if res != WAIT_TIMEOUT:
                    break
                if time.monotonic() >= deadline:
                    return False
        finally:
            _CloseHandle(h)
    step = 0.1
    while True:
        live = alive(pid, created) if created_ticks is None else alive(pid, created_ticks=created_ticks)
        if live is False:
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(step, left))
        step = min(step * 1.5, 2.0)


def terminate(pid: int, created: float | None) -> bool:
    """End one process (on Windows its kill-on-close job then ends the rest of the tree)."""
    if IS_WIN:
        h = _open(pid, PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE)
        if not h:
            return False
        try:
            if _matches_process(h, created) is not True:
                return False
            # A Windows process handle also opens after natural exit. Do not attribute that exit to us.
            if _WaitForSingleObject(h, 0) != WAIT_TIMEOUT:
                return False
            return bool(_TerminateProcess(h, 0xC000013A))
        finally:
            _CloseHandle(h)
    import signal

    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
        return True
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except OSError:
            return False


class OwnJob:
    """Put the current process into a new job with KILL_ON_JOB_CLOSE. Every process it starts afterwards
    is in the job too, so when this process ends for any reason (finished, killed by a client's tool
    timeout, cancelled) the kernel ends the whole tree it started. Children ask for nothing: no race."""

    def __init__(self):
        self.handle = None
        self.error = ""
        if not IS_WIN:
            self.error = "not Windows"
            return
        job = _CreateJobObjectW(None, None)
        if not job:
            self.error = f"CreateJobObjectW failed ({ctypes.get_last_error()})"
            return
        lim = _ExtLimit()
        lim.Basic.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _SetInformationJobObject(job, 9, ctypes.byref(lim), ctypes.sizeof(lim)) or \
                not _AssignProcessToJobObject(job, _GetCurrentProcess()):
            self.error = f"job setup failed ({ctypes.get_last_error()})"
            _CloseHandle(job)
            return
        self.handle = job
        global OWN_JOB_ACTIVE
        OWN_JOB_ACTIVE = True

    def cpu_ticks(self) -> int | None:
        """Kernel + user CPU time of every process ever in the job, this one and the ended ones included, in 100 ns
        ticks (basic accounting): short-lived children that a process snapshot never sees are counted too."""
        if not self.handle:
            return None
        info = _BasicAccounting()
        if not _QueryInformationJobObject(self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
            return None
        return int(info.TotalUserTime) + int(info.TotalKernelTime)

    def kill_others(self) -> int:
        """End every other process in the job (timeout or interrupt), keeping this one alive."""
        if not self.handle:
            return 0

        class _PidList(ctypes.Structure):
            _fields_ = [("Assigned", wintypes.DWORD), ("InList", wintypes.DWORD),
                        ("Ids", ctypes.c_size_t * 4096)]

        lst = _PidList()
        if not _QueryInformationJobObject(self.handle, 3, ctypes.byref(lst), ctypes.sizeof(lst), None):
            return 0
        me, n = os.getpid(), 0
        for i in range(lst.InList):
            pid = int(lst.Ids[i])
            if pid == me:
                continue
            h = _open(pid, PROCESS_TERMINATE)
            if h:
                try:
                    n += bool(_TerminateProcess(h, 0xC000013A))
                finally:
                    _CloseHandle(h)
        return n


# --- ancestor chain: which agent process actually started this command -----------------------------

MAX_ANCESTORS = 64


def ancestor_names() -> list[str] | None:
    """Executable names from this process up its parent chain (this process first), or None when the system
    gives no chain. Windows: a Toolhelp snapshot. Elsewhere: /proc. A parent that has exited ends the chain."""
    table = _process_table()
    if not table:
        return None
    names, pid, seen = [], os.getpid(), set()
    while pid in table and pid not in seen and len(names) < MAX_ANCESTORS:
        seen.add(pid)
        parent, name = table[pid]
        names.append(name)
        pid = parent
    return names or None


def _process_table() -> dict[int, tuple[int, str]]:
    try:
        if IS_WIN:
            return _toolhelp_table()
        table = {}
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                try:
                    with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as f:
                        stat = f.read()
                except OSError:
                    continue
                name = stat[stat.find("(") + 1:stat.rfind(")")]
                table[int(entry)] = (int(stat[stat.rfind(")") + 2:].split()[1]), name)
        return table
    except Exception:  # noqa: BLE001 - no chain is a normal answer, never a failure of the command
        return {}


def _toolhelp_table() -> dict[int, tuple[int, str]]:
    class _Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    snapshot = _fn("CreateToolhelp32Snapshot", [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE)
    first = _fn("Process32FirstW", [wintypes.HANDLE, ctypes.POINTER(_Entry)])
    nxt = _fn("Process32NextW", [wintypes.HANDLE, ctypes.POINTER(_Entry)])
    h = snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not h or h == wintypes.HANDLE(-1).value:
        return {}
    table = {}
    try:
        e = _Entry()
        e.dwSize = ctypes.sizeof(_Entry)
        ok = first(h, ctypes.byref(e))
        while ok:
            table[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), e.szExeFile)
            ok = nxt(h, ctypes.byref(e))
        if ctypes.get_last_error() != ERROR_NO_MORE_FILES:
            return {}  # A partial snapshot doesn't prove that a PID is absent.
    finally:
        _CloseHandle(h)
    return table

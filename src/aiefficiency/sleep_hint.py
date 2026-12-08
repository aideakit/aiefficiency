"""The one loss-finder level-2 hint that is on.

One subagent spent 76.5 agent-minutes in foreground `sleep 60` calls (a loss report). From the second
shell call of one agent that sleeps 30 s or more, the PreToolUse hook tells that agent how to wait for the event
instead; then again every REPEAT_EVERY such calls. Text and one small counter file per agent, no database. Every other
level-2 hint stays off. `AIEFF_SLEEP_HINT=0` turns this one off.
"""

from __future__ import annotations

import json
import os
import re
import time

MIN_SLEEP_S = 30.0
SHOW_AT = 2
REPEAT_EVERY = 10
KEEP_S = 2 * 86400  # counter files of agents idle this long are removed when a new one is made

_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600}
_SLEEP = re.compile(
    r"(?:^|[\s;&|(])(?:"
    r"sleep\s+(?P<sleep>\d+(?:\.\d+)?)(?P<unit>[smh]?)(?![\w.])"
    r"|start-sleep\s+-(?:milliseconds|m)\s+(?P<ms>\d+)"
    r"|start-sleep(?:\s+-(?:seconds|s))?\s+(?P<ps>\d+(?:\.\d+)?)"
    r"|timeout(?:\.exe)?\s+/t\s+(?P<timeout>\d+)"
    r"|ping\s+-n\s+(?P<ping>\d+)\s+127\.0\.0\.1)",
    re.IGNORECASE)


def sleep_seconds(command: str) -> float:
    """Seconds the command sleeps by its literal sleep calls (a loop's sleep counts once)."""
    total = 0.0
    for m in _SLEEP.finditer(command):
        if m["sleep"]:
            total += float(m["sleep"]) * _UNIT[m["unit"].lower()]
        elif m["ms"]:
            total += int(m["ms"]) / 1000
        elif m["ps"]:
            total += float(m["ps"])
        elif m["timeout"]:
            total += int(m["timeout"])
        elif m["ping"]:
            total += max(0, int(m["ping"]) - 1)  # n echo requests one second apart
    return total


def _bump(folder: str, key: str, now: float) -> int:
    import hashlib

    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, hashlib.sha256(key.encode("utf-8")).hexdigest()[:24] + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            count = int(json.load(f).get("count", 0))
    except (OSError, ValueError, AttributeError):
        count = 0
        _prune(folder, now)
    count += 1
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"count": count, "t": now}, f)
    os.replace(tmp, path)
    return count


def _prune(folder: str, now: float) -> None:
    try:
        for entry in os.scandir(folder):
            if entry.is_file() and now - entry.stat().st_mtime > KEEP_S:
                os.remove(entry.path)
    except OSError:
        return


def note(ev, state_dir: str, now: float | None = None) -> str | None:
    """The hint for this shell call, or None. Counts each call of one agent that sleeps MIN_SLEEP_S or more."""
    if os.environ.get("AIEFF_SLEEP_HINT", "1") == "0" or not ev.session:
        return None
    seconds = sleep_seconds(ev.command)
    if seconds < MIN_SLEEP_S:
        return None
    now = time.time() if now is None else now
    try:
        count = _bump(os.path.join(state_dir, "hints", "sleep"), f"{ev.client}|{ev.session}|{ev.agent or ''}", now)
    except OSError:
        return None
    if count < SHOW_AT or (count - SHOW_AT) % REPEAT_EVERY:
        return None
    return (f"[AIEFFICIENCY] This is sleep call #{count} of {MIN_SLEEP_S:.0f} s or more by this agent "
            f"({seconds:.0f} s now). A sleep waits blind and its time is lost. Wait for the event instead: "
            "for a check, `aieff wait <id> --timeout <s>` returns as soon as it ends; for a background command, "
            "the client's completion notification (Codex: one `wait` with `yield_time_ms` >= 30000); for a file "
            "or process, one bounded loop that ends on it. Meanwhile do independent work.")

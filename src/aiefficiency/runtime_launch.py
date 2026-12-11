"""Release selection shared by repository and deployed launchers (stdlib only)."""

from __future__ import annotations

import os
import sys

LAUNCH_ERRORS = "launcher-errors.log"


def _note_hook_failure(home: str, exc: BaseException) -> None:
    """A hook that cannot start fails open and the agent sees nothing: leave one line,
    at most one a minute, in <home>/state/launcher-errors.log for `aieff status`. Never raises."""
    try:
        import time

        path = os.path.join(home, "state", LAUNCH_ERRORS)
        try:
            info = os.stat(path)
            if time.time() - info.st_mtime < 60:
                return
            mode = "w" if info.st_size > 64 * 1024 else "a"
        except OSError:
            mode = "a"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode, encoding="utf-8") as file:
            file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} hook launch failed: {type(exc).__name__}: {str(exc)[:200]}\n")
    except Exception:  # noqa: BLE001, S110 - the hook fails open whatever happens here
        pass


class _ScanContext:  # what _json.make_scanner reads from a json.JSONDecoder, with that class's defaults
    strict = True
    object_hook = None
    object_pairs_hook = None
    parse_float = float
    parse_int = int
    parse_constant = {"-Infinity": float("-inf"), "Infinity": float("inf"), "NaN": float("nan")}.__getitem__


def _loads(text: str):
    """json.loads without importing json: that import brings re, about 12 ms of every hook process (1.9.9). The same
    code as aiefficiency/_fastjson.py, which a launcher cannot import before it has chosen the release."""
    try:
        import _json

        body = text.strip(" \t\n\r")
        if body[:1] == "{":
            value, end = _json.make_scanner(_ScanContext)(body, 0)
            if end == len(body):
                return value
    except Exception:  # noqa: BLE001, S110 - json.loads below gives the result or the error of record
        pass
    import json

    return json.loads(text)


def configure_cli_output() -> None:
    """Keep redirected CLI output in UTF-8 even when Windows pipes use a legacy code page."""
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, "encoding", None) == "utf-8" and getattr(stream, "errors", None) == "backslashreplace":
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError):
            pass


def reject_multiline_batch_arguments() -> bool:
    # cmd.exe can discard CR/LF and the remainder of an argument before Python sees argv.
    # The batch launcher passes the original cmd command line without interpreting it again.
    command_line = os.environ.pop("_AIEFF_BATCH_CMDLINE", "")
    if "\r" not in command_line and "\n" not in command_line:
        return False
    print("error: aieff.cmd cannot forward arguments containing a line break. "
          "Use a script file for the check or invoke aieff.py directly. Nothing was run.", file=sys.stderr)
    return True


def release_schema(runtime: str, name: str) -> int:
    import re

    path = os.path.join(runtime, "releases", name, "aiefficiency", "store.py")
    try:
        with open(path, encoding="utf-8") as file:
            version = re.search(r"^SCHEMA_VERSION\s*=\s*(\d+)\s*$", file.read(), re.MULTILINE)
    except OSError as exc:
        raise RuntimeError(f"cannot read release {name}'s database schema") from exc
    if not version:
        raise RuntimeError(f"cannot establish release {name}'s database schema")
    return int(version[1])


def configured_state(home: str) -> str:
    return os.path.abspath(os.environ.get("AIEFF_STATE_DIR") or os.path.join(home, "state"))


def same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def release_name(value: object) -> str:
    if not isinstance(value, str) or not value or not value.isascii() or not all(
        char.isalnum() or char in "._-" for char in value
    ) or value in (".", ".."):
        raise RuntimeError("invalid runtime release name")
    return value


def _entry(value: object) -> None:
    if not isinstance(value, dict) or not isinstance(value.get("state"), str) or not os.path.isabs(value["state"]):
        raise RuntimeError("invalid runtime state path")
    release_name(value.get("release"))
    if type(value.get("schema")) is not int or value["schema"] < 1:
        raise RuntimeError("invalid runtime schema version")


def read_pointer(runtime: str, legacy_state: str) -> dict:
    """Read one publication. Legacy names work while the stable launchers are being updated."""
    current = os.path.join(runtime, "current")
    try:
        with open(current, encoding="utf-8") as file:
            raw = file.read().strip()
    except FileNotFoundError:
        return {"base_state": legacy_state, "active": None, "previous": None}
    if raw.startswith("{"):
        try:
            pointer = _loads(raw)
        except ValueError as exc:
            raise RuntimeError("invalid runtime publication") from exc
        if pointer.get("format") != 1 or not isinstance(pointer.get("base_state"), str) or not os.path.isabs(
            pointer["base_state"]
        ):
            raise RuntimeError("unsupported runtime publication")
        control = pointer.get("control_state")
        if control is not None and (not isinstance(control, str) or not os.path.isabs(control)):
            raise RuntimeError("invalid runtime control state path")
        _entry(pointer.get("active"))
        if pointer.get("previous") is not None:
            _entry(pointer["previous"])
        return pointer
    name = release_name(raw)
    try:
        with open(os.path.join(runtime, "previous"), encoding="utf-8") as file:
            previous = file.read().strip()
    except FileNotFoundError:
        previous = ""
    return {
        "base_state": legacy_state,
        "active": {"release": name, "state": legacy_state, "schema": release_schema(runtime, name)},
        "previous": {"release": release_name(previous), "state": legacy_state} if previous else None,
    }


def sqlite_version(database: str) -> int:
    import sqlite3
    from pathlib import Path

    path = Path(database)
    if not path.exists():
        return 0
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
    try:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version < 8 and any(row[1] == "receipt_version" for row in con.execute("PRAGMA table_info(runs)")):
            # A direct legacy executable can restamp user_version while the V3 tables still exist.
            return 8
        return version
    finally:
        con.close()


def check_schema(state: str, target: int, action: str) -> None:
    version = sqlite_version(os.path.join(state, "aieff.sqlite3"))
    if version > target:
        raise RuntimeError(f"{action} blocked: database schema {version} exceeds release schema {target} in {state}")


def bind_state(runtime: str, home: str, repo_schema: int | None = None) -> dict | None:
    os.environ.pop("AIEFF_RUNTIME_CONTROL_DIR", None)
    requested = configured_state(home)
    pointer = read_pointer(runtime, requested)
    active = pointer["active"]
    if active is None:
        return None
    explicit = os.environ.get("AIEFF_STATE_DIR")
    # Independent state directories still work. A retained rollback target or backup is not an independent database.
    participating = (not explicit or same_path(requested, pointer["base_state"])
                     or same_path(requested, active["state"]))
    previous = pointer["previous"]
    if not participating and ((previous and same_path(requested, previous["state"]))
                              or os.path.isfile(os.path.join(requested, "state-backup.json"))):
        raise RuntimeError("state is reserved for rollback; inspect a separate copy")
    selected = active["state"] if participating else requested
    if repo_schema is not None and participating and repo_schema != active["schema"]:
        raise RuntimeError("repository schema differs from the active release; use runtime/aieff.py "
                           "(runtime/aieff.cmd on Windows where present) or an isolated state directory")
    if active["schema"] < 8 and repo_schema is None:
        check_schema(selected, active["schema"], "launch")
    os.environ["AIEFF_STATE_DIR"] = selected
    control = pointer.get("control_state") if participating else None
    if control:
        os.environ["AIEFF_RUNTIME_CONTROL_DIR"] = control
    return {**active, "managed": "format" in pointer, "previous": previous, "control_state": control}


def _historical_legacy(runtime: str, active: dict, hook: bool) -> None:
    """Keep 1.3.2 usable for fresh checks and history while its receipt identity is insufficient."""
    from aiefficiency import fingerprint

    reason = "historical legacy receipt; run a fresh check"

    def historical_fingerprint(root, kind, *_args, **_kwargs):
        return fingerprint.Fingerprint(root, kind, None, note=reason)

    fingerprint.compute = historical_fingerprint
    if hook or sys.argv[1:2] == ["hook"]:
        from aiefficiency import startup

        # A legacy subagent card labels every shown line reusable, including running rows.
        startup.subagent_card = lambda *_args: None
        if control := active["control_state"]:
            from aiefficiency import hook as legacy_hook

            legacy_hook.disabled_flag_str = lambda: os.path.join(control, "DISABLED")
    else:
        from aiefficiency import checkrun

        if control := active["control_state"]:
            from pathlib import Path

            from aiefficiency import paths

            paths.disabled_flag = lambda: Path(control) / "DISABLED"

        if sys.argv[1:2] == ["cancel"]:
            from aiefficiency import procwin

            terminate = procwin.terminate
            procwin.terminate = lambda pid, created: bool(procwin.IS_WIN and created is not None and terminate(pid, created))

        execute = checkrun.execute
        validity = checkrun.validity

        def historical_validity(row):
            if row["outcome"] in ("pass", "fail", "unknown"):
                return {"state": "unknown", "detail": reason}
            return validity(row)

        checkrun.validity = historical_validity

        def execute_fresh(*args, **kwargs):
            outcome = execute(*args, **kwargs)
            if outcome["outcome"] == "unknown" and outcome["exit_code"] == 0:
                return {**outcome, "exit_code": None}
            return outcome

        checkrun.execute = execute_fresh
        if sys.argv[1:2] == ["status"]:
            from aiefficiency import install

            previous = active["previous"] or {}
            install.runtime_info = lambda: {
                "launcher": os.path.join(runtime, "aieff_hook.py"),
                "cli_launcher": os.path.join(runtime, "aieff.py"),
                "current": active["release"], "previous": previous.get("release", ""),
                "active_state": active["state"], "previous_state": previous.get("state"),
                "active_schema": active["schema"], "previous_schema": previous.get("schema"),
                "receipt_mode": "historical",
            }


def launch(runtime: str, hook: bool) -> int:
    if not hook and sys.argv[1:2] != ["hook"]:
        configure_cli_output()
        if reject_multiline_batch_arguments():
            return 2
    home = os.environ.setdefault("AIEFF_HOME", os.path.dirname(runtime))
    try:
        active = bind_state(runtime, home)
        if active is None:
            raise RuntimeError("no active AIEFFICIENCY release")
        sys.path.insert(0, os.path.join(runtime, "releases", active["release"]))
        if active["managed"] and active["schema"] < 8:
            _historical_legacy(runtime, active, hook)
        if hook:
            from aiefficiency.hook import main
        else:
            from aiefficiency.cli import main
    except Exception as exc:  # noqa: BLE001 - the hook always fails open, the CLI reports the refusal
        if not hook:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        _note_hook_failure(home, exc)
        return 0
    return main(sys.argv[1:])

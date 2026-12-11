"""Confirmed experience: problem -> action -> evidence -> when it applies.

Append-only JSONL logs; the current view is the fold of all records per id.
- project lessons: <state>/projects/<project-id>/lessons.jsonl (outside the project folder,
  so projects without git or write access work the same way);
- global lessons: <repo>/knowledge/lessons.jsonl, versioned with AIEFFICIENCY itself
  (a global entry starts as a candidate and reaches all projects after a separate confirmation).
Only lessons with status "confirmed" and recorded evidence appear in context.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import unicodedata
from pathlib import Path

from ._lazy import lazy_module
from .paths import HOME, cwd_key, project_id, state_dir

secrets = lazy_module("secrets")  # with hmac, random and base64, about 3 ms; only adding a lesson or saving a file needs it

GLOBAL_FILE = HOME / "knowledge" / "lessons.jsonl"
MAX_SHOWN = 5
MAX_CHARS = 900
MAX_QUERY_CHARS = 160
ROLES = ("main", "subagent")
_ID = re.compile(r"[GP]-[0-9a-f]{6}")
_TERM = re.compile(r"[^\W_]+")
_TIMED_LOG = re.compile(r"\b(?:worklog|[\w-]*(?:decisions|report)[\w-]*)\.md\b", re.IGNORECASE)
_WRITES_LOG = re.compile(r"\b(?:add-content|set-content|out-file|tee-object|appendalltext|writealltext|tee)\b|>>?",
                         re.IGNORECASE)
_CLOCK = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b")


def project_file(root: str) -> Path:
    return state_dir() / "projects" / project_id(root) / "lessons.jsonl"


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(line)
    try:
        write_screen_words()
    except OSError:
        pass


def _fold(path: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not path.is_file():
        return out
    global_scope = path == GLOBAL_FILE
    prefix = "G-" if global_scope else "P-"
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        lid = rec.get("id")
        if not isinstance(lid, str) or not lid.startswith(prefix) or not _ID.fullmatch(lid):
            continue
        cur = out.get(lid)
        op = rec.get("op")
        if op == "add" and cur is None:
            cur = out[lid] = {k: v for k, v in rec.items() if k not in ("op", "history")}
            if global_scope:
                cur["status"] = "candidate"
        elif cur is None or op not in ("confirm", "retire", "review"):
            continue
        elif op == "confirm":
            note, evidence = rec.get("note"), rec.get("evidence")
            if (rec.get("status") != "confirmed" or not isinstance(note, str) or not note.strip()
                    or not isinstance(evidence, str) or not evidence.strip()):
                continue
            cur.update(status="confirmed", evidence=evidence)
        elif op == "retire":
            cur["status"] = "retired"
        if op != "add":
            cur.update({k: rec[k] for k in ("t", "note", "review_by") if rec.get(k) not in (None, "")})
        cur.setdefault("history", []).append({"op": op, "t": rec.get("t"), "note": rec.get("note", "")})
    return out


def add(scope: str, text: str, applies: str, evidence: str, root: str | None = None,
        status: str = "candidate", review_days: int = 90, source: str = "", *, role: str = "",
        command_contains: tuple[str, ...] = ()) -> dict:
    from .redact import redact

    if scope not in ("project", "global"):
        raise ValueError("scope must be project or global")
    if scope == "global":
        status = "candidate"
    if status == "confirmed" and not evidence.strip():
        raise ValueError("a confirmed lesson needs --evidence")
    if scope == "project" and not root:
        raise ValueError("project scope needs a project root")
    if role and role not in ROLES:
        raise ValueError("lesson role must be main or subagent")
    if len(command_contains) > 8 or any(not part.strip() or len(part) > 120 or not part.isprintable() or redact(part) != part
                                       for part in command_contains):
        raise ValueError("give up to 8 printable --command-contains values of 1–120 characters without secrets")
    lid = ("G-" if scope == "global" else "P-") + secrets.token_hex(3)
    rec = {
        "op": "add", "id": lid, "t": _now(), "scope": scope, "text": text.strip(), "applies": applies.strip(),
        "evidence": evidence.strip(), "status": status, "source": source,
        "review_by": (dt.date.today() + dt.timedelta(days=review_days)).isoformat(),
        "project_root": os.path.abspath(root) if root else "",
    }
    if role:
        rec["role"] = role
    if command_contains:
        rec["command_contains"] = [part.strip() for part in command_contains]
    _append(GLOBAL_FILE if scope == "global" else project_file(root), rec)
    return rec


def _locate(lid: str, root: str | None) -> Path:
    if lid.startswith("G-"):
        return GLOBAL_FILE
    if not root:
        raise ValueError("project lesson ids need --project")
    return project_file(root)


def change(lid: str, op: str, note: str, root: str | None = None, review_days: int = 90) -> dict:
    path = _locate(lid, root)
    cur = _fold(path).get(lid)
    if cur is None:
        raise KeyError(f"lesson {lid} not found in {path}")
    rec = {"op": op, "id": lid, "t": _now(), "note": note.strip()}
    if op == "confirm":
        if not note.strip():
            raise ValueError("confirm needs evidence")
        rec.update(status="confirmed", evidence=(cur.get("evidence", "") + " | " + note.strip()).strip(" |"),
                   review_by=(dt.date.today() + dt.timedelta(days=review_days)).isoformat())
    elif op == "retire":
        rec.update(status="retired")
    elif op == "review":
        rec.update(review_by=(dt.date.today() + dt.timedelta(days=review_days)).isoformat())
    else:
        raise ValueError(op)
    _append(path, rec)
    return {**cur, **rec}


def promote(lid: str, root: str, evidence: str) -> dict:
    """Copy a project lesson into the global log as a candidate (needs a separate confirm)."""
    cur = _fold(project_file(root)).get(lid)
    if cur is None:
        raise KeyError(lid)
    new = add("global", cur["text"], cur.get("applies", ""), f"from {lid} ({root}): {evidence}",
              status="candidate", source=f"promoted:{lid}", role=cur.get("role", ""),
              command_contains=tuple(cur.get("command_contains", ())))
    _append(project_file(root), {"op": "review", "id": lid, "t": _now(), "note": f"promoted as {new['id']}"})
    return new


def list_all(root: str | None) -> list[dict]:
    items = list(_fold(GLOBAL_FILE).values())
    if root:
        items += list(_fold(project_file(root)).values())
    return items


def _context_records(path: Path):
    try:
        return _fold(path).values()
    except (OSError, UnicodeError):
        return ()


def _context_fields(record: dict) -> tuple[str, str] | None:
    from .redact import redact

    text, applies = record.get("text"), record.get("applies", "")
    if not isinstance(text, str) or not isinstance(applies, str) or not text.strip():
        return None
    raw = f"{text} {applies}"
    if len(raw) > MAX_CHARS or any(
        ch not in "\r\n\t" and unicodedata.category(ch).startswith("C") for ch in raw
    ):
        return None
    safe_text = " ".join(text.split())
    safe_applies = " ".join(applies.split())
    line = f"{safe_text} {safe_applies}"
    if redact(raw) != raw or redact(line) != line:
        return None
    return safe_text, safe_applies


def for_session(root: str, *, role: str = "unknown", query: str = "", limit: int = MAX_SHOWN,
                max_chars: int = MAX_CHARS, include_global: bool = True, deduplicate: bool = False,
                linked_origin: str | None = None, command: str | None = None) -> list[dict]:
    """Select bounded confirmations for the requested work, preserving distinct records for existing callers."""
    from .messages import lessons_block

    if not root or limit <= 0 or len(query) > MAX_QUERY_CHARS:
        return []
    query = query.strip().casefold()
    terms = set(_TERM.findall(query))
    if query and not terms:
        return []
    today = dt.date.today()
    sources = [("project", root, project_file(root))]
    if linked_origin and cwd_key(linked_origin) != cwd_key(root):
        sources.append(("project", linked_origin, project_file(linked_origin)))
    if include_global or query or role in ROLES:
        sources.append(("global", None, GLOBAL_FILE))
    candidates = []
    for scope, origin_root, path in sources:
        records = _context_records(path)
        root_key = cwd_key(origin_root) if origin_root is not None else None
        inherited = origin_root is not None and origin_root != root
        for record in records:
            evidence = record.get("evidence")
            if record.get("status") != "confirmed" or not isinstance(evidence, str) or not evidence.strip():
                continue
            if record.get("scope") != scope:
                continue
            if scope == "project":
                origin = record.get("project_root")
                if not isinstance(origin, str) or not os.path.isabs(origin) or cwd_key(origin) != root_key:
                    continue
            audience = record.get("role", "")
            if audience and (audience not in ROLES or audience != role):
                continue
            if scope == "global" and not (include_global or query or audience):
                continue
            if command is not None and not _matches_command(record, command):
                continue
            fields = _context_fields(record)
            if fields is None:
                continue
            text, applies = fields
            key = text.casefold(), applies.casefold()
            lid = record["id"]
            if terms and query != lid.casefold() and not terms.issubset(_TERM.findall(" ".join(key))):
                continue
            try:
                review = dt.date.fromisoformat(record.get("review_by", ""))
            except (TypeError, ValueError):
                review = None
            review_due = review is None or review < today
            if inherited and (review_due or not applies):
                continue
            if review is None:
                text += " (review date unknown)"
            elif review_due:
                text += " (review due)"
            item = {**record, "text": text, "applies": applies or "applicability unspecified"}
            candidates.append((review_due, key, item))
    chosen, seen = [], set()
    if deduplicate:
        # A newly confirmed copy takes precedence over the same lesson when its review is due.
        candidates.sort(key=lambda candidate: candidate[0])
    for _, key, item in candidates:
        if deduplicate and key in seen:
            continue
        if len(lessons_block([*chosen, item])) > min(max_chars, MAX_CHARS):
            continue
        chosen.append(item)
        seen.add(key)
        if len(chosen) >= min(limit, MAX_SHOWN):
            break
    return chosen


def _matches_command(record: dict, command: str) -> bool:
    if record.get("command_event") == "timed-log-update" and _TIMED_LOG.search(command):
        return bool(_WRITES_LOG.search(command) and _CLOCK.search(command))
    parts = record.get("command_contains")
    if not isinstance(parts, list) or not 1 <= len(parts) <= 8:
        return False
    folded = command.casefold()
    return all(isinstance(part, str) and 1 <= len(part) <= 120 and part.casefold() in folded for part in parts)


_TIMED_LOG_RULE = [
    ["worklog", "decisions", "report"],
    [".md"],
    [":"],
    ["add-content", "set-content", "out-file", "tee-object", "appendalltext", "writealltext", "tee", ">"],
]


def _lesson_screen_rules(record: dict) -> list[list[list[str]]]:
    """Screen rules (AND of OR-groups) that are a superset of `_matches_command(record, ...)`."""
    out: list[list[list[str]]] = []
    event = record.get("command_event")
    if event == "timed-log-update":
        out.append(_TIMED_LOG_RULE)
    elif isinstance(event, str) and event.strip():
        out.append([[""]])  # unknown future command_event: always take the full path
    parts = record.get("command_contains")
    if isinstance(parts, list) and 1 <= len(parts) <= 8:
        groups = [[part.casefold()] for part in parts if isinstance(part, str) and 1 <= len(part) <= 120]
        if len(groups) == len(parts):
            out.append(groups)
    return out


def write_screen_words() -> str:
    """Write `<state>/lesson-words.json` for `screen._lesson_reason` from every lesson file `pre_shell_lesson` reads."""
    from . import screen

    state = screen.state_dir()
    global_path = str(GLOBAL_FILE)
    sources: dict[str, list[int]] = {}
    rules: list[list[list[str]]] = []
    for path in screen.lesson_sources(state, global_path):
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        sources[path] = [st.st_mtime_ns, st.st_size]
        # Let OSError propagate rather than writing empty rules over a transiently unreadable lesson file.
        try:
            records = _fold(Path(path)).values()
        except UnicodeError:
            records = ()
        for record in records:
            evidence = record.get("evidence")
            if record.get("status") != "confirmed" or not isinstance(evidence, str) or not evidence.strip():
                continue
            for rule in _lesson_screen_rules(record):
                if rule not in rules:
                    rules.append(rule)
    os.makedirs(state, exist_ok=True)
    target = os.path.join(state, screen.LESSON_WORDS)
    tmp = f"{target}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump({"global": global_path, "sources": sources, "rules": rules}, f, ensure_ascii=False)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return target

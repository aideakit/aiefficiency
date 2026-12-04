"""`aieff plan`: advice on a sufficient check for the current changes. It records facts; the agent decides.

What it looks at:
- changed files: git — uncommitted changes (plus commits since --base); without git — files modified after the
  newest receipt of this project. Docs and logs ([fingerprint] ignore) are listed apart: they rarely need a check.
- project policy in `.aiefficiency.toml`:

      [checks]
      full = "uv run pytest -q"                       # the complete check of this project
      full_when = ["pyproject.toml", "src/core/**"]   # changes here call for the complete check
      [[checks.rule]]
      paths = ["src/api/**"]                          # changed files matching these globs ...
      run = "uv run pytest -q tests/api"              # ... are covered by this command ({files} = those files)

- built-in matching when no rule covers a changed file: Python tests named after the module or importing it;
  Rust: the crate of the file (`cargo test -p <crate>`); Node: test files named after the file or requiring it,
  and a ChangeCheck profile when the project has one and AIEFF_TOOLS_ROOT points to an external ChangeCheck tool;
- receipts: show earlier passing evidence for the current recorded inputs alongside the project policy.
- optional preflight: observe recorded checks in this scope and configured full checks in linked Git worktrees.

Limits: matching is static (names and import lines); dynamic loading, data files and external state are not
seen, so "not covered" files and the stated triggers are where the agent's judgement is needed.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import time

from . import config

MANIFESTS = ("pyproject.toml", "setup.cfg", "setup.py", "requirements*.txt", "uv.lock", "poetry.lock", "pytest.ini",
             "tox.ini", "conftest.py", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
             "tsconfig*.json", "Cargo.lock", "go.mod", "go.sum", ".env", ".env.*")
SOURCE_EXT = {".py", ".rs", ".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".html", ".css"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".pytest_cache",
             "Temp", "temp", "tmp", ".tox", ".mypy_cache", ".ruff_cache", "coverage", ".next"}
MAX_TEST_FILES = 4000
MAX_SCAN_BYTES = 64 * 1024
MANY_CHANGED = 25
TOOLS_ROOT = os.environ.get("AIEFF_TOOLS_ROOT", "")  # optional external tool library (not part of AIEFFICIENCY)
CHANGECHECK = os.path.abspath(os.path.join(TOOLS_ROOT, "ChangeCheck", "cli.cjs")) if TOOLS_ROOT else ""


def _git(root: str, *args: str) -> str | None:
    cmd = ["git", "--no-optional-locks", "-C", root, *args]
    # Retry a transient timeout on the read-only change scan once. A second timeout leaves the plan incomplete.
    attempts = 2 if args[:1] == ("status",) else 1
    for _ in range(attempts):
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=5, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            continue
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None
    return None


def _match(rel: str, globs) -> bool:
    rel = rel.replace("\\", "/")
    name = rel.rsplit("/", 1)[-1]
    for g in globs:
        g = g.replace("\\", "/")
        if fnmatch.fnmatchcase(rel.lower(), g.lower()) or ("/" not in g and fnmatch.fnmatchcase(name.lower(), g.lower())):
            return True
        if g.endswith("/**") and rel.lower().startswith(g[:-3].lower() + "/"):
            return True
    return False


def _argument(path: str) -> str:
    if os.name != "nt":
        return shlex.quote(path)
    # The Windows client displays commands for PowerShell. Literal strings also preserve dollar signs.
    if re.fullmatch(r"[A-Za-z0-9_./\\:-]+", path):
        return path
    return "'" + path.replace("'", "''") + "'"


def changed_files(root: str, kind: str, base: str | None, con, project: str) -> tuple[list[str], str]:
    """Relative paths of changed files and a description of the reference point."""
    files, reference, _ = _change_set(root, kind, base, con, project)
    return files, reference


def _change_set(root, kind, base, con, project):
    if kind == "unknown":
        return [], "changed files unknown: could not establish project root", False
    if kind == "git":
        out = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        files: list[str] = []
        if out is None:
            return [], "changed files unknown: git status failed", False
        if out:
            if not out.endswith("\0"):
                return [], "changed files unknown: incomplete git status", False
            parts = out[:-1].split("\0")
            i = 0
            while i < len(parts):
                ent = parts[i]
                i += 1
                if len(ent) < 4 or ent[2] != " ":
                    return [], "changed files unknown: malformed git status", False
                status, path = ent[:2], ent[3:]
                if any(flag in status for flag in "RC"):
                    if i == len(parts) or not parts[i]:
                        return [], "changed files unknown: incomplete git rename", False
                    files.append(parts[i])
                    i += 1
                files.append(path)
        ref = "uncommitted changes"
        complete = True
        if base and _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}") is None:
            # Said, not swallowed: before 1.2.9 an unknown revision gave the uncommitted files labelled as changes
            # since it (Codex review of 1.2.8, item 11).
            ref = f"uncommitted changes only: --base {base} is not a known revision here, commits are not counted"
            base = None
            complete = False
        if base:
            diff = _git(root, "diff", "--no-renames", "-z", "--name-only", f"{base}...HEAD", "--")
            if diff is None:
                diff = _git(root, "diff", "--no-renames", "-z", "--name-only", base, "HEAD", "--")
            if diff is None:
                return sorted(set(files)), "changed files unknown: git diff failed; showing uncommitted paths only", False
            files += [name for name in diff.split("\0") if name]
            ref = f"changes since {base} (commits and uncommitted)"
        head = (_git(root, "rev-parse", "--short", "HEAD") or "").strip()
        return sorted(set(files)), ref + (f", HEAD {head}" if head else ""), complete
    row = con.execute("SELECT t_start FROM runs WHERE project=? AND outcome IN ('pass','fail') ORDER BY t_start DESC "
                      "LIMIT 1", (project,)).fetchone() if con is not None else None
    if row is None:
        return [], "no git and no recorded check to compare with: changed files unknown", False
    since = row[0]
    files = []
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for n in names:
            p = os.path.join(dirpath, n)
            try:
                if os.path.getmtime(p) > since:
                    files.append(os.path.relpath(p, root).replace("\\", "/"))
            except OSError:
                continue
            if len(files) > 2000:
                break
        if len(files) > 2000:  # stop the whole walk, not only this folder (audit A7)
            break
    return sorted(files), "files modified after the newest recorded check (" + time.strftime(
        "%Y-%m-%d %H:%M", time.localtime(since)) + "; no git, deleted files unknown)", False


def _test_files(root: str) -> list[str]:
    out = []
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for n in names:
            low = n.lower()
            if (low.startswith("test_") and low.endswith(".py")) or low.endswith("_test.py") or \
                    re.search(r"\.(test|spec)\.(c|m)?[jt]sx?$", low):
                out.append(os.path.relpath(os.path.join(dirpath, n), root).replace("\\", "/"))
                if len(out) >= MAX_TEST_FILES:
                    return out
    return out


def _read_head(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(MAX_SCAN_BYTES).decode("utf-8", "replace")
    except OSError:
        return ""


def _py_module_names(rel: str) -> set[str]:
    parts = rel[:-3].replace("\\", "/").split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    names = set()
    for start in range(len(parts)):  # src/pkg/mod -> pkg.mod, mod
        if parts[start] in ("src", "lib"):
            continue
        names.add(".".join(parts[start:]))
    return {n for n in names if n}


def _python_runner(root: str) -> str:
    venv = next((p for p in (os.path.join(root, ".venv", "Scripts", "python.exe"), os.path.join(root, ".venv", "bin", "python"))
                 if os.path.isfile(p)), None)
    has_pytest = os.path.isfile(os.path.join(root, "conftest.py")) or os.path.isfile(os.path.join(root, "pytest.ini"))
    py = os.path.join(root, "pyproject.toml")
    if os.path.isfile(py):
        text = _read_head(py)
        has_pytest = has_pytest or "pytest" in text
    if os.path.isfile(os.path.join(root, "uv.lock")):
        return "uv run pytest -q" if has_pytest else "uv run python -m unittest"
    exe = os.path.relpath(venv, root) if venv else "python"
    return f"{exe} -m pytest -q" if has_pytest else f"{exe} -m unittest"


def _crate_of(root: str, rel: str) -> str | None:
    d = os.path.dirname(os.path.join(root, rel))
    while True:
        cargo = os.path.join(d, "Cargo.toml")
        if os.path.isfile(cargo):
            m = re.search(r"^\[package\][^\[]*?^name\s*=\s*\"([^\"]+)\"", _read_head(cargo), re.MULTILINE | re.DOTALL)
            if m:
                return m.group(1)
        if os.path.normcase(d) == os.path.normcase(root) or os.path.dirname(d) == d:
            return None
        d = os.path.dirname(d)


def build(root: str, kind: str, base: str | None = None, con=None, *,
          preflight: bool = False, independent: bool = False) -> dict:
    from . import checkrun, fingerprint
    from .paths import project_id

    cfg = config.load(root)
    checks = cfg.checks
    project = project_id(root)
    files, ref, complete = _change_set(root, kind, base, con, project)
    docs = [f for f in files if fingerprint._matcher(cfg.fp_ignore)(f)]
    code = [f for f in files if f not in docs]
    suggestions: dict[str, dict] = {}   # command -> {"covers": {file: why}}
    covered: dict[str, str] = {}

    def add(cmd: str, f: str, why: str) -> None:
        s = suggestions.setdefault(cmd, {"covers": {}})
        s["covers"].setdefault(f, why)
        covered.setdefault(f, cmd)

    for rule in checks.get("rule", []) or []:
        globs, run = rule.get("paths") or [], str(rule.get("run") or "")
        hit = [f for f in files if _match(f, globs)]
        if hit and run:
            cmd = run.replace("{files}", " ".join(_argument(f) for f in hit)) if "{files}" in run else run
            for f in hit:
                add(cmd, f, f"project rule {globs}")

    tests = None
    py_tests: list[str] = []
    node_tests: list[str] = []
    for f in code:
        if f in covered:
            continue
        ext = os.path.splitext(f)[1].lower()
        name = os.path.basename(f).lower()
        if tests is None:
            tests = _test_files(root)
            py_tests = [t for t in tests if t.endswith(".py")]
            node_tests = [t for t in tests if not t.endswith(".py")]
        if f in tests:
            if ext == ".py":
                add(f"{_python_runner(root)} {_argument(f)}", f, "changed test")
            else:
                add(f"node --test {_argument(f)}", f, "changed test")
            continue
        if ext == ".py":
            stem = name[:-3]
            mods = _py_module_names(f)
            hits = [t for t in py_tests if os.path.basename(t).lower() in (f"test_{stem}.py", f"{stem}_test.py")]
            why = {t: "test named after it" for t in hits}
            pat = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import\s+([\w, ()*]+)|import\s+([\w., ]+))", re.MULTILINE)
            for t in py_tests:
                if t in why:
                    continue
                text = _read_head(os.path.join(root, t))
                for m in pat.finditer(text):
                    src, names, plain = m.group(1), m.group(2), m.group(3)
                    cands = set()
                    if src:
                        cands.add(src)
                        cands |= {f"{src}.{n.strip(' ()')}" for n in (names or "").split(",") if n.strip(" ()")}
                    if plain:
                        cands |= {p.strip().split(" as ")[0] for p in plain.split(",")}
                    if cands & mods:
                        why[t] = "imports it"
                        break
            for t, w in why.items():
                add(f"{_python_runner(root)} {_argument(t)}", f, f"{t} ({w})")
        elif ext == ".rs" or name == "cargo.toml":
            crate = _crate_of(root, f)
            if crate:
                add(f"cargo test -p {crate}", f, f"crate {crate}")
        elif ext in (".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx"):
            stem = re.sub(r"\.(c|m)?[jt]sx?$", "", name)
            for t in node_tests:
                tb = os.path.basename(t).lower()
                if tb.startswith(stem + ".") or stem in _read_head(os.path.join(root, t)):
                    add(f"node --test {_argument(t)}", f, f"{t} (named after it or requires it)")

    # Several commands for the same runner become one invocation.
    merged: dict[str, dict] = {}
    for cmd, s in suggestions.items():
        m = re.match(r"^(uv run pytest -q|uv run python -m unittest|\S+ -m pytest -q|\S+ -m unittest|node --test) (\S+)$", cmd)
        key = m.group(1) if m else cmd
        e = merged.setdefault(key, {"args": [], "covers": {}})
        if m and m.group(2) not in e["args"]:
            e["args"].append(m.group(2))
        e["covers"].update(s["covers"])
    targeted = []
    for key, e in merged.items():
        cmd = key + (" " + " ".join(e["args"]) if e["args"] else "")
        targeted.append({"command": cmd, "covers": e["covers"]})

    triggers = []
    trigger_files = set()  # already a reason for the full check: not also "add a test" (e.g. conftest.py)
    full_when = checks.get("full_when") or []
    for f in files:
        if _match(f, full_when):
            triggers.append(f"{f} matches [checks] full_when")
            trigger_files.add(f)
        elif f in code and _match(f, MANIFESTS) and f.count("/") <= 1:
            triggers.append(f"{f} is a manifest, lock or test configuration file")
            trigger_files.add(f)
    uncovered = [f for f in code if f not in covered and f not in trigger_files
                 and os.path.splitext(f)[1].lower() in SOURCE_EXT]
    if uncovered:
        triggers.append(f"{len(uncovered)} changed source file(s) with no matched check")
    if len(code) > MANY_CHANGED:
        triggers.append(f"{len(code)} changed files")
    other = [f for f in code if f not in covered and f not in uncovered]

    notes = []
    if (os.path.isfile(os.path.join(root, "tests", "coverage-profile.json"))
            and os.path.isfile(CHANGECHECK) and shutil.which("node")):
        notes.append(f"this project has a ChangeCheck profile: `node {_argument(CHANGECHECK)} change check --root {_argument(root)}` selects "
                     "the affected tests by its coverage map and runs them")
    receipts = []
    if not complete:
        triggers.append("changed paths are incomplete; review the project policy before selecting checks")
    proven = set()
    if con is not None and complete and cfg.enabled and cfg.gate_rerun and not cfg.error and not independent:
        root_key = checkrun.cwd_key(root)
        rows = con.execute("SELECT * FROM runs WHERE project=? AND cwd_key=? AND identity_key IS NOT NULL "
                           "AND outcome IN ('pass','fail','unknown') ORDER BY t_end DESC, id DESC LIMIT 100",
                           (project, root_key))
        seen, snapshots = set(), {}
        for r in rows:
            if (not r["root"] or not r["cwd"] or checkrun.cwd_key(r["root"]) != root_key
                    or checkrun.cwd_key(r["cwd"]) != root_key):
                continue
            identity = r["identity_key"]
            if identity in seen or checkrun.validity(r, snapshots)["state"] != "holds":
                continue
            seen.add(identity)
            eligible = ((r["duration_ms"] or 0) >= cfg.min_seconds * 1000 and
                        (r["t_end"] or 0) >= time.time() - cfg.max_age_minutes * 60)
            if eligible and r["outcome"] == "pass":
                proven.add(identity)
                receipts.append({"id": r["id"], "command": r["cmd_key"], "ended": r["t_end"],
                                 "duration_ms": r["duration_ms"], "by": r["client"]})
    for t in targeted:
        t["holds"] = bool(proven and checkrun.plan_identities(t["command"], root) & proven)
    full = str(checks.get("full") or "")
    full_holds = bool(full and proven and checkrun.plan_identities(full, root) & proven)
    result = {"root": root, "reference": ref, "changes_complete": complete, "changed": code, "docs_only": docs,
              "targeted": targeted, "uncovered": uncovered, "other_changed": other, "full": full,
              "full_triggers": triggers, "full_receipt_holds": full_holds, "receipts_holding": receipts[:5],
              "notes": notes, "config_error": cfg.error}
    if independent:
        result["independent"] = True
    if preflight:
        from . import execution_advice

        worktrees = None
        if con is not None and full and complete and cfg.enabled and not cfg.error:
            worktrees = _git(root, "worktree", "list", "--porcelain", "-z")
        result["preflight"] = execution_advice.observe(con, result, cfg, worktrees)
    return result


def render(p: dict) -> str:
    lines = [f"[AIEFFICIENCY] check plan for {p['root']} (facts and advice; you decide what is sufficient)"]
    ch = p["changed"]
    shown = ", ".join(ch[:8]) + (f" and {len(ch) - 8} more" if len(ch) > 8 else "")
    lines.append(f"changed: {len(ch)} file(s) - {p['reference']}" + (f": {shown}" if ch else ""))
    if p["docs_only"]:
        lines.append(f"docs/logs changed (project rules apply): {', '.join(p['docs_only'][:6])}"
                     + (" ..." if len(p["docs_only"]) > 6 else ""))
    if p["targeted"]:
        lines.append("targeted checks for these changes:")
        for i, t in enumerate(p["targeted"], 1):
            why = "; ".join(f"{f}: {w}" for f, w in list(t["covers"].items())[:4])
            hold = "  [earlier receipt holds for the recorded inputs]" if t["holds"] else ""
            lines.append(f"  {i}. {t['command']}   - {why}{hold}")
    elif ch:
        lines.append("targeted checks: none matched")
    if p["full"]:
        state = "; ".join(p["full_triggers"]) or "no trigger in these changes"
        if p["full_receipt_holds"]:
            state += " (earlier receipt holds for the recorded inputs)"
        lines.append(f"full check `{p['full']}`: {state}")
    elif p["full_triggers"]:
        lines.append("reasons to widen the check: " + "; ".join(p["full_triggers"]))
    if p["uncovered"]:
        lines.append("not covered by any matched check: " + ", ".join(p["uncovered"][:8])
                     + (" ..." if len(p["uncovered"]) > 8 else "") + " (widen the check or add a test)")
    for r in p["receipts_holding"]:
        lines.append(f"receipt that holds now: #{r['id']} `{r['command'][:100]}` passed "
                     f"{time.strftime('%H:%M', time.localtime(r['ended']))} ({(r['duration_ms'] or 0) / 1000:.0f} s, {r['by']})")
    if p.get("independent"):
        lines.append("Independent check requested. Follow the project policy and use `aieff run --force -- <command>`.")
    elif p["receipts_holding"] or "preflight" in p:
        lines.append("Use `aieff run --force` for a required fresh result, flakiness or changes outside the recorded inputs.")
    if "preflight" in p:
        from . import execution_advice

        lines.extend(execution_advice.render(p["preflight"]))
    lines += [f"note: {n}" for n in p["notes"]]
    if p["config_error"]:
        lines.append(f"config problem: {p['config_error']}")
    if not p["full"] and not p["config_error"]:
        lines.append("(project policy: add [checks] full / full_when / rule to .aiefficiency.toml for exact advice)")
    lines.append("limits: static name/import matching; dynamic loading, data files and external state are not seen.")
    return "\n".join(lines)

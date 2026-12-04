"""HookDeadline on the post hook of the project runner run_checks checks (owner's task 03.12.2026; errors.log 03.12 00:05:30,
18:04:45, 18:44:32). Replayed on a copy of the project runner with its 62 worktrees, the post hook of a recorded run_checks check
took 6.8 s idle: 3.2 s confirming every worktree of the repository with one `git rev-parse` each (the project receipt
proof needs two of them) and 2.9 s parsing all 653 Python files of the repository for the per-test code keys of the
JUnit import, on every check, whatever changed. The post of a compound command with run_checks (unrecorded-check
path) took 3.2 s, all of it the worktree confirmation. Both now do only the work the answer needs; the answer is the same.
"""

import ast
import json
import os
import subprocess
from datetime import UTC, datetime

import pytest
from conftest import Agent
from test_long_checks import commit, git, repo
from test_project_receipts import write_receipt
from test_worktree_check_hooks import _git, check_worktree  # noqa: F401 - fixture

from aiefficiency import results, store


def _outcome():
    con = store.connect()
    try:
        return con.execute("SELECT outcome, verdict FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        con.close()


GUARDS = ["tests/unit/test_skeleton.py"]


def _green_post(agent, main, target, cmd):
    folder = main / "Artifacts" / "receipts"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC)
    step = subprocess.list2cmdline(["python", "-m", "pytest", "--junitxml=results.xml", "tests/test_api.py", *GUARDS])
    path, data = write_receipt(folder, target, mode="tests", started=stamp.isoformat(), finished=stamp.isoformat(),
                               duration_s=0, steps=[{"name": "pytest", "command": step}], guards=GUARDS)
    os.utime(path, (stamp.timestamp(), stamp.timestamp()))
    agent.post(cmd, stdout=f"GREEN tree={data['tree'][:7]} tests: 35 passed, 15.1s; receipt={path}\n", exit_code=0)


# --- the project receipt proof confirms only the worktrees it asks about ----------------------------------------

def test_receipt_proof_starts_git_only_for_the_worktrees_it_needs(check_worktree, monkeypatch):  # noqa: F811
    main, target, _ = check_worktree
    for i in range(8):  # other worktrees of the same repository, as in the project runner (62)
        _git(main, "worktree", "add", "--detach", str(main / "Temp" / f"other-{i}"))
    confirmed = []
    original = results.repo_common_dir
    monkeypatch.setattr(results, "repo_common_dir", lambda root, **kw: confirmed.append(root) or original(root, **kw))
    agent = Agent(main)
    cmd = f'python scripts/run_checks.py --root="{target}" --tests tests/test_api.py 2>&1 | tail -4'
    agent.pre(cmd)
    confirmed.clear()
    _green_post(agent, main, target, cmd)
    outcome, verdict = _outcome()
    assert outcome == "pass" and verdict.startswith("project receipt"), (outcome, verdict)
    assert len(confirmed) <= 2, confirmed  # the target, and the runner's worktree when it is another one; was 10


def test_worktree_membership_is_the_same_for_the_folders_asked_about(check_worktree):  # noqa: F811
    main, target, _ = check_worktree
    replaced = main / "Temp" / "replaced"
    _git(main, "worktree", "add", "--detach", str(replaced))
    _git(main, "worktree", "add", "--detach", str(main / "Temp" / "unasked"))
    # An old registration whose checkout became another repository is not a member (a quiet case).
    os.remove(replaced / ".git")
    git(replaced, "init", "-q")
    common, every = results.repository_worktrees(str(target))
    for members in ([str(target)], [str(target), str(main)], [str(target), str(replaced)], [str(main), str(replaced)]):
        got_common, asked = results.repository_worktrees(str(target), members=members)
        assert got_common == common
        wanted = {os.path.normcase(os.path.abspath(m)) for m in members} | {os.path.normcase(os.path.abspath(target))}
        assert set(asked) == {p for p in every if p in wanted}, (members, asked, every)
    assert os.path.normcase(str(replaced)) not in every


# --- the import graph of the code keys: parsed once per blob, and only where a test reaches ----------------------

def _reference_keys(root, blobs, wanted, working=False):
    """The code keys as computed before the change: every Python file parsed on every call."""
    files = {p for p in blobs if p.endswith(".py")}
    text = results._contents(root, sorted({blobs[p] for p in files}))
    for p in files if working else ():
        if blobs[p] not in text:  # an uncommitted file: read from disk when its content has the blob's id
            data = open(os.path.join(root, p), "rb").read()  # noqa: SIM115
            if results.hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() == blobs[p]:
                text[blobs[p]] = data.decode("utf-8", "replace")
    deps = {p: results._imported(p, text[blobs[p]], files) if blobs[p] in text else (set(), False) for p in files}
    direct, deep = {}, {}
    for p in wanted:
        links, complete = deps[p]
        if not complete:
            continue
        direct[p] = results.hashlib.sha1((blobs[p] + "|" + ",".join(f"{d}:{blobs[d]}" for d in sorted(links))).encode()).hexdigest()[:16]
        seen, stack = {p}, list(links)
        while stack:
            q = stack.pop()
            if q not in seen:
                seen.add(q)
                next_links, readable = deps[q]
                complete &= readable
                stack.extend(next_links)
        if complete:
            deep[p] = results.hashlib.sha1(",".join(f"{q}:{blobs[q]}" for q in sorted(seen)).encode()).hexdigest()[:16]
    return direct, deep


@pytest.fixture
def graph(tmp_path):
    p = repo(tmp_path)
    (p / "pkg" / "sub").mkdir(parents=True)
    (p / "src" / "lib").mkdir(parents=True)
    (p / "unreached").mkdir()
    files = {
        "pkg/__init__.py": "",
        "pkg/core.py": "from . import util\nfrom .sub import leaf\n",
        "pkg/util.py": "import json\nX = 1\n",
        "pkg/sub/__init__.py": "",
        "pkg/sub/leaf.py": "from ..util import X\n",
        "src/lib/__init__.py": "",
        "src/lib/srcmod.py": "Y = 2\n",
        "pkg/dynamic.py": "import importlib\nM = importlib.import_module('pkg.util')\n",
        "pkg/broken.py": "def (:\n",
        "unreached/__init__.py": "",
        "unreached/big.py": "import pkg.core\n" + "Z = 1\n" * 50,
        "tests/test_core.py": "import pkg.core\nfrom lib import srcmod\n\ndef test_x(): pass\n",
        "tests/test_dyn.py": "from pkg import dynamic\n\ndef test_y(): pass\n",
        "tests/test_broken.py": "import pkg.broken\n\ndef test_z(): pass\n",
    }
    for name, text in files.items():
        (p / name).write_text(text, encoding="utf-8")
    git(p, "add", ".")
    git(p, "commit", "-q", "-m", "graph")
    return p


@pytest.fixture
def parsed(monkeypatch):
    """Paths of the Python sources ast.parse was given (by content: results passes the text only)."""
    seen = []
    original = ast.parse
    monkeypatch.setattr(ast, "parse", lambda source, *a, **k: seen.append(source) or original(source, *a, **k))
    return seen


WANTED = ["tests/test_core.py", "tests/test_dyn.py", "tests/test_broken.py", "tests/test_api.py"]


def test_code_keys_parse_each_blob_once_and_only_where_a_test_reaches(graph, parsed, monkeypatch):
    reads = []
    original_contents = results._contents
    monkeypatch.setattr(results, "_contents", lambda root, blobs: reads.append(len(blobs)) or original_contents(root, blobs))
    root = str(graph)
    tree = git(graph, "rev-parse", "HEAD^{tree}")
    blobs = results.tree_blobs(root, tree)
    expected = _reference_keys(root, blobs, WANTED)
    parsed.clear()
    assert results.code_keys(root, blobs, WANTED) == expected
    assert parsed and not any("Z = 1" in source for source in parsed), "a file no test reaches was parsed"
    assert len(parsed) < len([p for p in blobs if p.endswith(".py")])  # was every Python file
    parsed.clear()
    reads.clear()
    assert results.code_keys(root, blobs, WANTED) == expected
    assert parsed == []  # was every Python file again, on every check
    assert reads == []  # no `git cat-file` when every reached file has a kept answer
    assert expected[1].get("tests/test_core.py") and "tests/test_dyn.py" not in expected[1]  # src layout; dynamic

    # A changed file is parsed again, and only it; the keys follow the change.
    tree = commit(graph, "pkg/sub/leaf.py", "from ..util import X\nimport json\n")
    blobs = results.tree_blobs(root, tree)
    expected_after = _reference_keys(root, blobs, WANTED)
    parsed.clear()
    assert results.code_keys(root, blobs, WANTED) == expected_after
    assert len(parsed) == 1 and "..util" in parsed[0] and "import json" in parsed[0], parsed
    assert expected_after[1]["tests/test_core.py"] != expected[1]["tests/test_core.py"]


def test_working_tree_keys_match_and_reuse_kept_requests(graph, parsed):
    root = str(graph)
    tree = git(graph, "rev-parse", "HEAD^{tree}")
    (graph / "pkg" / "util.py").write_text("import json\nX = 3\n", encoding="utf-8")  # uncommitted
    blobs = results.working_blobs(root, tree)
    expected = _reference_keys(root, blobs, WANTED, working=True)
    assert expected[1].get("tests/test_core.py")  # the uncommitted file was read
    assert results.code_keys(root, blobs, WANTED, working=True) == expected
    parsed.clear()
    assert results.code_keys(root, blobs, WANTED, working=True) == expected
    assert parsed == []


def test_junit_import_starts_no_git_process_for_values_it_does_not_use(tmp_path, monkeypatch):
    from test_long_checks import env_cases, record

    p = repo(tmp_path)
    tree = git(p, "rev-parse", "HEAD^{tree}")
    calls = []
    original = results._git
    monkeypatch.setattr(results, "_git", lambda cwd, *args, **kw: calls.append(args) or original(cwd, *args, **kw))
    rid, _ = record(p, tmp_path, 1, "main", tree, env_cases(False), datetime.now(UTC).timestamp())
    assert ("rev-parse", "--abbrev-ref", "HEAD") not in calls and ("rev-parse", "HEAD^{tree}") not in calls, calls
    con = store.connect()
    try:
        repo_dir, status, tests = con.execute("SELECT m.repo, m.ingest_status, (SELECT COUNT(*) FROM tests t WHERE "
                                              "t.run_id=m.run_id) FROM run_meta m WHERE m.run_id=?", (rid,)).fetchone()
    finally:
        con.close()
    assert status == "complete" and tests == 2
    assert repo_dir == results.repo_info(str(p))["repo"]


@pytest.mark.parametrize("damage", ["not json", "wrong header", "bad entry"])
def test_an_unusable_kept_file_counts_as_a_miss(graph, parsed, damage):
    root = str(graph)
    blobs = results.tree_blobs(root, git(graph, "rev-parse", "HEAD^{tree}"))
    expected = _reference_keys(root, blobs, WANTED)
    assert results.code_keys(root, blobs, WANTED) == expected
    path = results._import_cache_path(root)
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if damage == "not json":
        text = "{broken"
    elif damage == "wrong header":
        data["header"] = [results.IMPORT_CACHE_FORMAT, [2, 7]]
        text = json.dumps(data)
    else:
        data["entries"] = {key: [1, "x"] for key in data["entries"]}
        text = json.dumps(data)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    parsed.clear()
    assert results.code_keys(root, blobs, WANTED) == expected
    assert parsed, "the damaged file was trusted"
    parsed.clear()
    assert results.code_keys(root, blobs, WANTED) == expected
    assert parsed == []  # rewritten whole

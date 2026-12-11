"""Release 1.9.8: the Git snapshot runs git status and git ls-files against its own copy of the index, which
Git may refresh and write; the project's index and Git folder are only read.

In a checkout whose index nobody has rewritten every tracked file sits in Git's racy window, and our git status (no
optional locks) re-read all of them on every snapshot: 0.26-0.47 s in fresh clones of two real projects, past the
3 s limit under load, and 17 ms once the copy is refreshed. These tests
hold the copy to the old answer: every snapshot value equals the one read from the project's index."""

import os
import subprocess
import threading
import time

import pytest

from aiefficiency import fingerprint
from aiefficiency.paths import state_dir_str

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
SEC = 1_000_000_000
FILES = {f"m{i}.py": f"X = {i}\n" for i in range(12)}


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, env=GIT_ENV, capture_output=True, text=True).stdout


def _racy_repo(path):
    """A checkout whose index nobody has refreshed since: every file is as old as the index, so all entries are racy."""
    path.mkdir(parents=True)
    for name, text in FILES.items():
        (path / name).write_text(text, encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    then = time.time_ns() - 100 * SEC
    for name in FILES:
        os.utime(path / name, ns=(then, then))
    _git(path, "update-index", "-q", "--refresh")
    os.utime(path / ".git" / "index", ns=(then, then))
    return path


def _git_folder(root):
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in (root / ".git").rglob("*") if p.is_file()}


def _copies():
    folder = os.path.join(state_dir_str(), "cache", "index")
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def _plain(root, monkeypatch):
    """The snapshot as before 1.9.8: Git reads the project's index."""
    with monkeypatch.context() as m:
        m.setattr(fingerprint, "_private_index", lambda _index: None)
        return fingerprint.compute(str(root), "git").value


def test_the_snapshot_refreshes_its_own_copy_and_never_writes_the_project(tmp_path, monkeypatch):
    root = _racy_repo(tmp_path / "r")
    before = _git_folder(root)
    plain = _plain(root, monkeypatch)
    assert plain is not None

    first = fingerprint.compute(str(root), "git")
    [copy] = _copies()
    copy_path = os.path.join(state_dir_str(), "cache", "index", copy)
    real_mtime = os.stat(root / ".git" / "index").st_mtime_ns
    assert first.value == plain
    assert os.stat(copy_path).st_mtime_ns > real_mtime, "git status wrote the refreshed copy"
    assert fingerprint.compute(str(root), "git").value == plain
    assert _copies() == [copy]
    assert _git_folder(root) == before, "the project's index and Git folder stay as they were"


@pytest.mark.parametrize("change", ["edit", "new", "delete"])
def test_changes_after_the_refresh_are_seen(tmp_path, monkeypatch, change):
    root = _racy_repo(tmp_path / "r")
    first = fingerprint.compute(str(root), "git").value
    assert first is not None
    if change == "edit":
        (root / "m1.py").write_text("X = 100\n", encoding="utf-8")
    elif change == "new":
        (root / "extra.py").write_text("Y = 1\n", encoding="utf-8")
    else:
        (root / "m2.py").unlink()
    after = fingerprint.compute(str(root), "git").value
    assert after not in (None, first)
    assert after == _plain(root, monkeypatch)


def test_a_new_index_version_gets_a_new_copy_and_the_old_one_goes(tmp_path, monkeypatch):
    root = _racy_repo(tmp_path / "r")
    first = fingerprint.compute(str(root), "git").value
    [old] = _copies()
    (root / "m3.py").write_text("X = 300\n", encoding="utf-8")
    _git(root, "add", "m3.py")
    staged = fingerprint.compute(str(root), "git").value
    [new] = _copies()
    assert new != old
    assert staged not in (None, first)
    assert staged == _plain(root, monkeypatch)


def test_a_racy_same_size_edit_is_still_seen(tmp_path, monkeypatch):
    """Git's racy-clean rule: an edit in the same clock tick as the index write keeps size and mtime, so only the index
    mtime tells Git to compare content. The copy keeps that mtime; with the copy time instead the edit would vanish."""
    root = _racy_repo(tmp_path / "r")
    clean = _plain(root, monkeypatch)
    then = os.stat(root / ".git" / "index").st_mtime_ns
    (root / "m5.py").write_text("X = 9\n", encoding="utf-8")
    os.utime(root / "m5.py", ns=(then, then))
    edited = _plain(root, monkeypatch)
    assert edited not in (None, clean)
    assert fingerprint.compute(str(root), "git").value == edited
    assert fingerprint.compute(str(root), "git").value == edited, "the refreshed copy still marks the edit"


@pytest.mark.parametrize("damage", ["garbage", "missing"])
def test_a_broken_or_missing_copy_falls_back_to_the_project_index(tmp_path, monkeypatch, damage):
    """Git reads a missing index file as an empty index without an error: the snapshot must notice the copy is gone."""
    root = _racy_repo(tmp_path / "r")
    plain = _plain(root, monkeypatch)
    fingerprint.compute(str(root), "git")
    [copy] = _copies()
    copy_path = os.path.join(state_dir_str(), "cache", "index", copy)
    if damage == "garbage":
        with open(copy_path, "wb") as f:
            f.write(b"not an index")
    else:
        monkeypatch.setattr(fingerprint, "_private_index", lambda _index: copy_path + "-gone")
    assert fingerprint.compute(str(root), "git").value == plain


def test_a_split_index_is_read_from_the_project(tmp_path, monkeypatch):
    root = _racy_repo(tmp_path / "r")
    _git(root, "update-index", "--split-index")
    assert any(name.startswith("sharedindex.") for name in os.listdir(root / ".git"))
    before = _git_folder(root)
    assert fingerprint._private_index(str(root / ".git" / "index")) is None
    assert fingerprint.compute(str(root), "git").value == _plain(root, monkeypatch)
    assert _copies() == []
    after = _git_folder(root)  # Git itself freshens the sharedindex.* mtime on every read, as before 1.9.8
    assert after.keys() == before.keys() and after[os.path.join(".git", "index")] == before[os.path.join(".git", "index")]


def test_an_index_named_by_the_environment_is_never_copied(tmp_path, monkeypatch):
    root = _racy_repo(tmp_path / "r")
    monkeypatch.setenv("GIT_INDEX_FILE", str(root / ".git" / "index"))
    fingerprint.compute(str(root), "git")
    assert _copies() == []


def test_a_lock_left_by_a_killed_git_is_cleared_only_when_old(tmp_path):
    root = _racy_repo(tmp_path / "r")
    index = str(root / ".git" / "index")
    copy = fingerprint._private_index(index)
    lock = copy + ".lock"
    with open(lock, "wb"):
        pass
    assert fingerprint._private_index(index) == copy and os.path.exists(lock), "a fresh lock belongs to a running Git"
    old = time.time_ns() - 2 * fingerprint.PRIVATE_LOCK_STALE_NS
    os.utime(lock, ns=(old, old))
    assert fingerprint._private_index(index) == copy and not os.path.exists(lock)


def test_copies_stay_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(fingerprint, "PRIVATE_INDEX_MAX", 2)
    roots = [_racy_repo(tmp_path / f"r{i}") for i in range(4)]
    for root in roots:
        fingerprint.compute(str(root), "git")
    assert len(_copies()) == 2
    newest = fingerprint._private_index(str(roots[-1] / ".git" / "index"))
    monkeypatch.setattr(fingerprint, "PRIVATE_INDEX_IDLE_NS", 0)
    fingerprint.compute(str(roots[0]), "git")  # a new copy: every other one counts as idle now
    assert os.path.basename(newest) not in _copies() and len(_copies()) == 1


def test_parallel_snapshots_agree(tmp_path, monkeypatch):
    root = _racy_repo(tmp_path / "r")
    plain = _plain(root, monkeypatch)
    values = []

    def snap():
        values.append(fingerprint.compute(str(root), "git").value)

    threads = [threading.Thread(target=snap) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert values == [plain] * 6
    assert fingerprint.compute(str(root), "git").value == plain
    assert len([name for name in _copies() if not name.endswith((".lock", ".tmp"))]) == 1

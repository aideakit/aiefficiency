"""Audit 02.12.2026, F-10: the Git fingerprint read and hashed every tracked file on each pre and post of a check.

Clean tracked files now count by the blob id already in `git ls-files --stage`; only changed, untracked and racily clean
files (mtime within 2 s of the index write or later) are read. The read-count tests failed on the code before the change;
the racy and stability tests are guards (the old code read every file, so it passed them too)."""

import os
import subprocess
import time

from aiefficiency import fingerprint

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
SEC = 1_000_000_000


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, env=GIT_ENV, capture_output=True, text=True).stdout


def _repo(path, files):
    path.mkdir(parents=True)
    for name, text in files.items():
        (path / name).write_text(text, encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _age(root, names, seconds=100):
    """Move the files' mtimes back and let Git record them: the files are then clean and not racy."""
    old = time.time_ns() - seconds * SEC
    for name in names:
        os.utime(root / name, ns=(old, old))
    _git(root, "update-index", "-q", "--refresh")


def _reads(monkeypatch):
    seen = []
    real = fingerprint._Snapshot.content

    def spy(self, path, *args, **kwargs):
        seen.append(os.path.basename(path))
        return real(self, path, *args, **kwargs)

    monkeypatch.setattr(fingerprint._Snapshot, "content", spy)
    return seen


FILES = {f"m{i}.py": f"X = {i}\n" for i in range(12)}


def test_clean_tracked_files_are_not_read(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r", FILES)
    _age(root, FILES)
    monkeypatch.setattr(fingerprint, "CHANGE_WINDOW_NS", 0)  # V-5: _age itself is a change a moment ago
    seen = _reads(monkeypatch)
    before = fingerprint.compute(str(root), "git")
    assert not set(seen) & set(FILES), seen
    assert before.value and before.value.startswith("g4:")

    (root / "m3.py").write_text("X = 'edited'\n", encoding="utf-8")
    (root / "new.py").write_text("Y = 1\n", encoding="utf-8")
    seen.clear()
    after = fingerprint.compute(str(root), "git")
    assert set(seen) & (set(FILES) | {"new.py"}) == {"m3.py", "new.py"}, seen
    assert after.value != before.value


def test_clean_files_of_a_linked_worktree_are_not_read(tmp_path, monkeypatch):
    """The index of a linked worktree is found through the gitdir: line of its .git file."""
    main = _repo(tmp_path / "main", FILES)
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "--detach", str(linked))
    assert (linked / ".git").is_file()
    _age(linked, FILES)
    monkeypatch.setattr(fingerprint, "CHANGE_WINDOW_NS", 0)  # V-5: _age itself is a change a moment ago
    seen = _reads(monkeypatch)
    fp = fingerprint.compute(str(linked), "git")
    assert fp.value and not set(seen) & set(FILES), seen


def test_without_a_readable_index_every_tracked_file_is_read(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r", FILES)
    _age(root, FILES)
    expected = fingerprint.compute(str(root), "git").value
    monkeypatch.setattr(fingerprint, "_git_index_file", lambda _root: None)
    seen = _reads(monkeypatch)
    assert fingerprint.compute(str(root), "git").value == expected
    assert set(FILES) <= set(seen)


def test_same_size_edit_inside_the_racy_window_changes_the_fingerprint(tmp_path):
    """Git compares the index time by seconds here: a same-size edit that keeps the mtime of the previous second is
    clean to git status. The 2 s racy window reads the file, so the edit is not a false hold."""
    root = _repo(tmp_path / "r", {"src.py": "X = 1\n", "other.py": "Y = 1\n"})
    src = root / "src.py"
    for _ in range(5):
        t0 = time.time_ns() - 1_200_000_000
        os.utime(src, ns=(t0, t0))
        _git(root, "update-index", "-q", "--refresh")
        index_ns = os.stat(root / ".git" / "index").st_mtime_ns
        if index_ns - t0 < 1_900_000_000 and t0 // SEC < index_ns // SEC:
            break
    else:
        raise AssertionError("could not place the file inside the racy window")
    before = fingerprint.compute(str(root), "git").value
    size = os.stat(src).st_size

    src.write_text("X = 2\n", encoding="utf-8")
    os.utime(src, ns=(t0, t0))
    assert os.stat(src).st_size == size
    assert fingerprint.compute(str(root), "git").value != before
    # Writing the old bytes back with the old mtime no longer restores the value: since V-5 the change time is part
    # of it, and every write moves the change time.


def test_identical_tree_keeps_its_value_when_the_index_is_written_later(tmp_path):
    """A racy file is read and counted by its blob id when its content matches the index: once a later index write
    takes it out of the window, the value stays the same."""
    root = _repo(tmp_path / "r", FILES)
    index = root / ".git" / "index"
    now = time.time_ns()
    for name in FILES:
        os.utime(root / name, ns=(now, now))
    os.utime(index, ns=(now - SEC, now - SEC))  # every file is inside the window
    racy = fingerprint.compute(str(root), "git").value
    later = now + 10 * SEC
    os.utime(index, ns=(later, later))  # a later index write: no file is inside the window
    assert fingerprint.compute(str(root), "git").value == racy
    assert fingerprint.compute(str(root), "git").value == racy

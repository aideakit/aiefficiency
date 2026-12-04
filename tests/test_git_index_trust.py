"""Review 02.12.2026, V-5: the Git snapshot trusted the index where the working file differs from what it certifies.

The F-10 fast path (1.5.1) counts a tracked file that `git status` reports clean by (mode, size, mtime, index blob id).
Four cases kept that value although the bytes a test reads changed, or gave two values for one tree:
1. a same-size edit that keeps the old mtime (Copy-Item, robocopy, tar, cp -p) - Claude R3;
2. index entries flagged assume-unchanged or skip-worktree, which git status never compares - Codex P0.1;
3. different raw bytes that give one blob after CRLF -> LF or a clean filter - Codex P0.3;
4. a file over 8 MB counted by its raw hash inside the racy window and by its blob id after it - Claude R7, Codex P3.1.
Reproducers: Temp/review-1-5-x_02122026_094854_claude and Temp/review-1-5-x_02122026_094856_codex. Every test below
except the controls was red on 1.6.6 (f08868d).

CHANGE_WINDOW_NS = 0 lets a file changed a moment ago take the fast path, so a test exercises the fast path itself and
not the read of a recently changed file."""

import os
import subprocess
import sys
import time

import pytest
from conftest import Agent, denied

from aiefficiency import fingerprint

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
SEC = 1_000_000_000
CMD = "python -m pytest -q"
PASS_OUT = "....\n============================== 3 passed in 20.01s ==============================\n"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, env=GIT_ENV, capture_output=True, text=True).stdout


def _repo(path, files, *config):
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "config", "core.autocrlf", "false")
    for item in config:
        _git(path, "config", *item)
    for name, data in files.items():
        (path / name).write_bytes(data)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _age(root, *names, seconds=3600):
    """Move the files' mtimes back and let Git record them: clean for git status and outside its racy window."""
    old = time.time_ns() - seconds * SEC
    for name in names:
        os.utime(root / name, ns=(old, old))
    _git(root, "update-index", "-q", "--refresh")


def _keep_mtime_rewrite(path, data):
    """Copy-Item, robocopy, tar and cp -p: new bytes, the old size and mtime."""
    st = os.stat(path)
    path.write_bytes(data)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_size, after.st_mtime_ns) == (st.st_size, st.st_mtime_ns)


def _reads(monkeypatch):
    seen = []
    real = fingerprint._Snapshot.content

    def spy(self, path, *args, **kwargs):
        seen.append(os.path.basename(path))
        return real(self, path, *args, **kwargs)

    monkeypatch.setattr(fingerprint._Snapshot, "content", spy)
    return seen


def _value(root):
    fp = fingerprint.compute(str(root), "git")
    assert fp.value, fp.note
    return fp.value


@pytest.fixture
def fast_path(monkeypatch):
    monkeypatch.setattr(fingerprint, "CHANGE_WINDOW_NS", 0, raising=False)


# Case 1 (Claude R3).
def test_same_size_edit_with_kept_mtime_changes_the_snapshot(tmp_path, monkeypatch, fast_path):
    root = _repo(tmp_path / "r", {"data.txt": b"AAAA\n", "mod.py": b"X = 1\n"})
    _age(root, "data.txt", "mod.py")
    seen = _reads(monkeypatch)
    before = _value(root)
    assert "data.txt" not in seen, seen  # the fast path holds the clean file
    _keep_mtime_rewrite(root / "data.txt", b"BBBB\n")
    assert not _git(root, "status", "--porcelain")
    assert _value(root) != before


def test_same_size_edit_with_kept_mtime_lifts_the_hold(git_project, fast_path):
    data = git_project / "data.txt"
    data.write_bytes(b"AAAA\n")
    _git(git_project, "add", "data.txt")
    _git(git_project, "commit", "-q", "-m", "data")
    _age(git_project, "data.txt", "mod.py")
    Agent(git_project).run(CMD, stdout=PASS_OUT, duration_ms=20000)
    _keep_mtime_rewrite(data, b"BBBB\n")
    out, _ = Agent(git_project).pre(CMD)
    assert not denied(out), out


def test_unchanged_tree_still_holds(git_project, fast_path):
    """Quiet control: with no edit the repeat is held."""
    _age(git_project, "mod.py")
    Agent(git_project).run(CMD, stdout=PASS_OUT, duration_ms=20000)
    out, _ = Agent(git_project).pre(CMD)
    assert denied(out), out


def test_unchanged_files_keep_their_value_on_the_fast_path(tmp_path, monkeypatch, fast_path):
    """Quiet control: two snapshots of an untouched tree agree without reading its clean files."""
    files = {f"m{i}.py": f"X = {i}\n".encode() for i in range(6)}
    root = _repo(tmp_path / "r", files)
    _age(root, *files)
    seen = _reads(monkeypatch)
    assert _value(root) == _value(root)
    assert not set(seen) & set(files), seen


def test_a_recently_changed_file_is_read_even_with_an_old_mtime(tmp_path, monkeypatch):
    """The change time of a file changed within CHANGE_WINDOW_NS may still equal the time of a later write (file
    system clocks tick in milliseconds), so the file is read, whatever its mtime says. The window is widened here:
    under a parallel full run (-n 8, 04.12 #2217) the setup's git calls after `os.utime` took longer than the real
    2 s, the file left the window before the snapshot, and the test failed although the code was right."""
    monkeypatch.setattr(fingerprint, "CHANGE_WINDOW_NS", 120 * SEC)
    root = _repo(tmp_path / "r", {"data.txt": b"AAAA\n", "old.py": b"X = 1\n"})
    _age(root, "data.txt", "old.py")
    seen = _reads(monkeypatch)
    _value(root)
    assert "data.txt" in seen, seen


@pytest.mark.skipif(os.name != "nt", reason="NTFS ChangeTime reader")
def test_windows_change_time_readers_agree(tmp_path):
    """The handle fallback (Windows before 11 24H2, file systems GetFileInformationByName rejects) gives the same key
    as the by-name call, and both see a same-size rewrite that keeps the mtime."""
    read = fingerprint._windows_file_key()
    data = tmp_path / "data.txt"
    data.write_bytes(b"AAAA\n")
    key = read(str(data))
    time.sleep(0.05)  # past one tick of the file system clock (15.6 ms at most)
    assert key is not None and read.by_handle(str(data)) == key
    assert key[1] == 5 and key[2] == os.stat(data).st_mtime_ns
    _keep_mtime_rewrite(data, b"BBBB\n")
    after = read(str(data))
    assert after[:3] == key[:3] and after[3] > key[3]
    assert read.by_handle(str(data)) == after
    assert read(str(tmp_path)) is None and read(str(tmp_path / "missing")) is None


# Case 2 (Codex P0.1).
@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_flagged_index_entry_is_read(tmp_path, monkeypatch, fast_path, flag):
    root = _repo(tmp_path / "r", {"data.txt": b"A\n", "mod.py": b"X = 1\n"})
    _age(root, "data.txt", "mod.py")
    _git(root, "update-index", flag, "data.txt")
    seen = _reads(monkeypatch)
    before = _value(root)
    assert "data.txt" in seen and "mod.py" not in seen, seen
    _keep_mtime_rewrite(root / "data.txt", b"B\n")
    assert not _git(root, "status", "--porcelain")
    assert _value(root) != before


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_flagged_unchanged_entry_keeps_its_value(tmp_path, fast_path, flag):
    """Quiet control: a flagged file that matches its blob keeps one value."""
    root = _repo(tmp_path / "r", {"data.txt": b"A\n"})
    _age(root, "data.txt")
    _git(root, "update-index", flag, "data.txt")
    assert _value(root) == _value(root)


def test_skip_worktree_entry_missing_from_disk_is_covered(tmp_path, fast_path):
    """A sparse checkout leaves skip-worktree entries off the disk: the snapshot stays complete."""
    root = _repo(tmp_path / "r", {"data.txt": b"A\n", "mod.py": b"X = 1\n"})
    _git(root, "update-index", "--skip-worktree", "data.txt")
    (root / "data.txt").unlink()
    before = _value(root)
    (root / "data.txt").write_bytes(b"A\n")
    assert _value(root) != before


# Case 3 (Codex P0.3).
def test_racy_crlf_rewrite_to_the_same_blob_changes_the_snapshot(tmp_path):
    root = _repo(tmp_path / "r", {".gitattributes": b"data.txt text eol=lf\n", "data.txt": b"A\r\nB\n"})
    before = _value(root)  # data.txt is inside Git's racy window and is read
    _keep_mtime_rewrite(root / "data.txt", b"A\nB\r\n")
    assert _git(root, "hash-object", "data.txt") == _git(root, "rev-parse", ":data.txt")
    assert _value(root) != before


def test_clean_filter_rewrite_to_the_same_blob_changes_the_snapshot(tmp_path, fast_path):
    root = _repo(tmp_path / "r", {".gitattributes": b"data.txt filter=lower\n", "data.txt": b"A\n"})
    python = sys.executable.replace("\\", "/")
    _git(root, "config", "filter.lower.clean",
         f"'{python}' -c 'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().lower())'")
    _git(root, "add", "--renormalize", "data.txt")
    _git(root, "commit", "-q", "-m", "lower")
    _age(root, "data.txt")
    before = _value(root)
    _keep_mtime_rewrite(root / "data.txt", b"a\n")
    assert _git(root, "hash-object", "data.txt") == _git(root, "rev-parse", ":data.txt")
    assert not _git(root, "status", "--porcelain")
    assert _value(root) != before


# Case 4 (Claude R7, Codex P3.1).
def _index_later(root, seconds=15):
    index = root / ".git" / "index"
    st = index.stat()
    os.utime(index, ns=(st.st_atime_ns, st.st_mtime_ns + seconds * SEC))


def test_large_unchanged_file_keeps_its_value_across_the_racy_window(tmp_path, fast_path):
    root = _repo(tmp_path / "r", {"fixture.bin": b"x" * (9 * 1024 * 1024)})
    racy = _value(root)  # inside Git's racy window: read and compared with its blob
    _index_later(root)
    assert not _git(root, "status", "--porcelain")
    assert _value(root) == racy  # out of the window: the blob id from the index


def test_large_crlf_file_keeps_its_value_across_the_racy_window(tmp_path, fast_path):
    """core.autocrlf: the blob holds LF. A CRLF pair split across two read blocks still converts."""
    block = 256 * 1024
    data = b"a" * (block - 1) + b"\r\n" + (b"y" * 1000 + b"\r\n") * 9000
    root = _repo(tmp_path / "r", {"mod.py": b"X = 1\n"}, ("core.autocrlf", "true"))
    (root / "big.txt").write_bytes(data)
    _git(root, "add", "big.txt")
    _git(root, "commit", "-q", "-m", "big")
    assert (root / "big.txt").read_bytes() == data
    assert int(_git(root, "cat-file", "-s", ":big.txt")) == len(data.replace(b"\r\n", b"\n"))
    os.utime(root / ".git" / "index")  # the file is inside Git's racy window
    racy = _value(root)
    _index_later(root)
    assert _value(root) == racy

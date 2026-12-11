"""Content values kept between snapshots.

A freshly checked-out worktree keeps every tracked file inside Git's racy window until the index is written again, and
the snapshot's git status never writes it: each snapshot read the whole tree (27 MB in one project, 0.7 s of the 1.5 s budget
on an idle machine) and ran out of time under load. Changed and untracked files, folder scans and named inputs were read
again on every snapshot as well. A file read once outside the racy window is now taken from the cache while its key
(mode, size, mtime, change time) and index blob stay the same; any write moves the change time, and a file whose times
lie inside CHANGE_WINDOW_NS of the read is read again.

The fast_path fixture sets CHANGE_WINDOW_NS = 0 so that files written a moment ago count as outside it; tests of the
window itself keep the real value."""

import json
import os
import subprocess
import time

import pytest

from aiefficiency import fingerprint, runtime_state

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
SEC = 1_000_000_000


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, env=GIT_ENV, capture_output=True, text=True).stdout


def _repo(path, files):
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "config", "core.autocrlf", "false")
    for name, data in files.items():
        (path / name).write_bytes(data)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    os.utime(path / ".git" / "index")  # as after a checkout: every file inside Git's racy window
    return path


def _keep_mtime_rewrite(path, data):
    st = os.stat(path)
    path.write_bytes(data)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert os.stat(path).st_size == st.st_size


def _reads(monkeypatch):
    """Names of the files whose bytes a snapshot actually read."""
    seen = []
    real = fingerprint._Snapshot._read

    def spy(self, path, *args, **kwargs):
        result = real(self, path, *args, **kwargs)
        if result is not None:  # not an absent optional file (.env, .aiefficiency.toml)
            seen.append(os.path.basename(path))
        return result

    monkeypatch.setattr(fingerprint._Snapshot, "_read", spy)
    return seen


def _value(root, kind="git"):
    fp = fingerprint.compute(str(root), kind)
    assert fp.value, fp.note
    return fp.value


@pytest.fixture
def fast_path(monkeypatch):
    monkeypatch.setattr(fingerprint, "CHANGE_WINDOW_NS", 0)


def test_racy_checkout_is_read_once_and_keeps_its_value(tmp_path, monkeypatch, fast_path, isolated_state):
    """The reported case: tracked files in the racy window are read by the first snapshot only, and the value is the one
    the fast path gives once the index is written again."""
    files = {f"m{i}.py": f"X = {i}\n".encode() for i in range(5)}
    root = _repo(tmp_path / "r", files)
    seen = _reads(monkeypatch)
    first = _value(root)
    assert set(files) <= set(seen), seen
    seen.clear()
    assert _value(root) == first
    assert not seen, seen
    _git(root, "update-index", "-q", "--refresh")
    index = root / ".git" / "index"
    os.utime(index, ns=(time.time_ns() + 60 * SEC,) * 2)  # files now well before the index: the fast path
    assert _value(root) == first
    cache = isolated_state / "cache" / "content"
    assert [p.suffix for p in cache.iterdir()] == [".json"]
    assert "cache" not in runtime_state.STATE_FILES  # not copied into a new generation


@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "untracked"])
def test_same_size_edit_after_a_cached_read_changes_the_value(tmp_path, monkeypatch, fast_path, tracked):
    root = _repo(tmp_path / "r", {"mod.py": b"X = 1\n"})
    data = root / "data.txt"
    data.write_bytes(b"AAAA\n")
    if tracked:
        _git(root, "add", "data.txt")
        _git(root, "commit", "-q", "-m", "data")
        os.utime(root / ".git" / "index")
    seen = _reads(monkeypatch)
    before = _value(root)
    assert _value(root) == before
    seen.clear()
    time.sleep(0.05)  # past one tick of the file system clock
    _keep_mtime_rewrite(data, b"BBBB\n")
    assert _value(root) != before
    assert "data.txt" in seen, seen


def test_edit_in_the_same_clock_tick_is_read_again(tmp_path, monkeypatch):
    """Git's racy rule against our clock: on a file system whose clock did not move between two writes the key stays
    the same, so an entry whose times lie inside CHANGE_WINDOW_NS of its read is never trusted."""
    root = _repo(tmp_path / "r", {"mod.py": b"X = 1\n"})
    data = root / "data.txt"
    data.write_bytes(b"AAAA\n")
    tick = time.time_ns()
    real_key = fingerprint._file_key

    def coarse(path):  # mtime and change time stuck at one tick
        key = real_key(path)
        return key and (key[0], key[1], tick, tick)

    monkeypatch.setattr(fingerprint, "_file_key", coarse)
    seen = _reads(monkeypatch)
    before = _value(root)
    seen.clear()
    _keep_mtime_rewrite(data, b"BBBB\n")
    assert _value(root) != before
    assert "data.txt" in seen, seen


def test_changed_size_is_read_again_when_the_times_did_not_move(tmp_path, monkeypatch):
    """Times that stay old (a clock set back, a file system that does not keep them) do not make a file with another
    size or mode count as unchanged: the whole key must match."""
    root = _repo(tmp_path / "r", {"mod.py": b"X = 1\n"})
    data = root / "data.txt"
    data.write_bytes(b"AAAA\n")
    old = time.time_ns() - 3600 * SEC
    real_key = fingerprint._file_key

    def frozen(path):
        key = real_key(path)
        return key and (key[0], key[1], old, old)

    monkeypatch.setattr(fingerprint, "_file_key", frozen)
    before = _value(root)
    data.write_bytes(b"AAAAB\n")
    assert _value(root) != before


def test_folder_scan_uses_the_cache(tmp_path, monkeypatch, fast_path):
    """Neighbour: a project without Git (folder scan) read every file on every snapshot."""
    root = tmp_path / "plain"
    root.mkdir()
    for i in range(4):
        (root / f"m{i}.py").write_bytes(f"X = {i}\n".encode())
    seen = _reads(monkeypatch)
    first = _value(root, "walk")
    seen.clear()
    assert _value(root, "walk") == first and not seen, seen
    time.sleep(0.05)
    _keep_mtime_rewrite(root / "m2.py", b"X = 9\n")
    assert _value(root, "walk") != first
    assert seen == ["m2.py"], seen


def test_named_inputs_use_the_cache(tmp_path, monkeypatch, fast_path):
    """Neighbour: `aieff run --input` paths were hashed again at the start and at the end of every run."""
    folder = tmp_path / "inputs"
    folder.mkdir()
    for i in range(3):
        (folder / f"d{i}.bin").write_bytes(bytes([i]) * 1000)
    named = fingerprint.normalize_named([str(folder)], str(tmp_path))
    seen = _reads(monkeypatch)
    first, why = fingerprint.named_digest(named)
    assert first and not why
    seen.clear()
    assert fingerprint.named_digest(named) == (first, "") and not seen, seen
    time.sleep(0.05)
    _keep_mtime_rewrite(folder / "d1.bin", b"\x07" * 1000)
    assert fingerprint.named_digest(named)[0] != first


def test_snapshot_past_the_budget_keeps_what_it_read(tmp_path, monkeypatch, fast_path, isolated_state):
    """A snapshot that runs out of budget still keeps the values it read, so later ones get further and finish with the
    value a full read gives."""
    root = _repo(tmp_path / "r", {"mod.py": b"X = 1\n"})
    for i in range(6):
        (root / f"u{i}.txt").write_bytes(bytes([65 + i]) * 400)
    monkeypatch.setattr(fingerprint, "MAX_BYTES", 1000)
    notes = []
    for _ in range(6):
        fp = fingerprint.compute(str(root), "git")
        if fp.value:
            break
        notes.append(fp.note)
    assert notes and "content scan budget exceeded" in notes[0], notes
    assert fp.value, notes
    monkeypatch.setattr(fingerprint, "MAX_BYTES", 256 * 1024 * 1024)
    monkeypatch.setenv("AIEFF_STATE_DIR", str(tmp_path / "other-state"))  # no cache: every file read
    assert _value(root) == fp.value


def test_broken_cache_file_is_read_as_empty(tmp_path, monkeypatch, fast_path, isolated_state):
    root = _repo(tmp_path / "r", {"mod.py": b"X = 1\n"})
    first = _value(root)
    (cache,) = (isolated_state / "cache" / "content").iterdir()
    cache.write_text("{not json", encoding="utf-8")
    seen = _reads(monkeypatch)
    assert _value(root) == first
    assert "mod.py" in seen, seen
    assert json.loads(cache.read_text(encoding="utf-8"))["v"] == 1

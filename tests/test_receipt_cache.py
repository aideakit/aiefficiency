"""The per-receipt cache of project_receipts.last_comparable_run: same answer as without it."""
from __future__ import annotations

import json
import os
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aiefficiency import project_receipts

TREE = "0123456789abcdef0123456789abcdef01234567"
NOW = time.time()
FLAGS = {"--full": (), "--workers": ("off",)}


@pytest.fixture
def env(tmp_path, monkeypatch):
    main = tmp_path / "main"
    folder = main / "Artifacts" / "receipts"
    folder.mkdir(parents=True)
    state = tmp_path / "state"
    monkeypatch.setenv("AIEFF_STATE_DIR", str(state))
    return SimpleStore(main, folder, state)


class SimpleStore:
    def __init__(self, main: Path, folder: Path, state: Path):
        self.main, self.folder, self.state = main, folder, state
        self.repository = str(main / ".git")

    def write(self, seq: int, *, ended_ago: float, length: float = 60.0, copy=None, age_s: float = 3600.0, **fields) -> Path:
        finished = datetime.fromtimestamp(NOW - ended_ago, UTC)
        data = {
            "schema": 1, "tree": TREE, "copy": str(copy or self.main), "mode": "full", "verdict": "green",
            "partial": False, "started": (finished - timedelta(seconds=length)).isoformat(timespec="seconds"),
            "finished": finished.isoformat(timespec="seconds"), "duration_s": length, "workers": "off",
            "pytest": {"tests": 3, "passed": 2, "failed": 0, "errors": 0, "skipped": 1},
            "options": {"ui": False, "slow_recovery": False}, **fields,
        }
        path = self.folder / f"full_{TREE}_20261130T182010_{seq:06}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.age(path, age_s)
        return path

    @staticmethod
    def age(path: Path, seconds: float) -> None:
        stamp = time.time_ns() - int(seconds * 1e9)
        os.utime(path, ns=(stamp, stamp))

    def call(self, flags=FLAGS, now=NOW, root=None):
        root = str(root or self.main)
        return project_receipts.last_comparable_run(root, root, flags, self.repository, now)

    def cache_files(self) -> list[Path]:
        return sorted((self.state / "cache" / "receipts").glob("*.json"))


def uncached(monkeypatch_or_none, store: SimpleStore, **kw):
    """The answer with the cache switched off, on the same files."""
    saved = project_receipts._ReceiptCache
    project_receipts._ReceiptCache = lambda *a, **k: (_ for _ in ()).throw(OSError("no cache"))
    try:
        return store.call(**kw)
    finally:
        project_receipts._ReceiptCache = saved


def count_reads(monkeypatch) -> list[str]:
    reads: list[str] = []
    original = project_receipts._read_receipt

    def counting(path, **kw):
        reads.append(path.name)
        return original(path, **kw)

    monkeypatch.setattr(project_receipts, "_read_receipt", counting)
    return reads


def test_cold_and_warm_give_the_answer_without_the_cache(env, monkeypatch):
    for seq in range(1, 6):
        env.write(seq, ended_ago=1000 - seq * 10)
    expected = uncached(monkeypatch, env)
    assert expected is not None and expected["file"].endswith("_000005.json")
    reads = count_reads(monkeypatch)
    assert env.call() == expected
    assert len(reads) == 5 and len(env.cache_files()) == 1
    reads.clear()
    assert env.call() == expected
    assert reads == []


def test_cache_keeps_per_call_inputs_out(env, monkeypatch):
    env.write(1, ended_ago=900)
    env.write(2, ended_ago=500)
    env.write(3, ended_ago=100, copy=env.main.parent / "other")
    env.call()  # fills the cache
    other, none = env.main.parent / "other", env.main.parent / "none"
    cases = [{}, {"now": NOW - 600}, {"now": NOW - 2000}, {"now": NOW + 40 * 86400},
             {"flags": {"--full": (), "--workers": ("4",)}}, {"flags": {"--full": (), "--workers": ("off",), "--ui": ()}},
             {"root": other}, {"root": none}]
    reads = count_reads(monkeypatch)
    for case in cases:
        reads.clear()
        warm = env.call(**case)
        assert reads == [], case
        assert warm == uncached(monkeypatch, env, **case), case


def test_a_later_ending_earlier_started_run_is_still_found(env, monkeypatch):
    rng = random.Random(41)
    ends = rng.sample(range(100, 5000), 60)  # file order and end order disagree
    for seq, ended_ago in enumerate(ends, 1):
        env.write(seq, ended_ago=ended_ago, length=float(rng.randint(1, 90)))
    winner = ends.index(min(ends)) + 1
    cold = env.call()
    assert cold["file"].endswith(f"_{winner:06}.json")
    reads = count_reads(monkeypatch)
    assert env.call() == cold and reads == []
    assert uncached(monkeypatch, env) == cold


def test_a_receipt_that_could_not_be_opened_is_read_again(env, monkeypatch):
    """A sharing violation (an antivirus scan, a writer) is gone on the next call: it must not hide the receipt."""
    path = env.write(1, ended_ago=500)
    original = project_receipts._read_receipt

    def locked(p, **kw):
        raise PermissionError(13, "in use", str(p))

    monkeypatch.setattr(project_receipts, "_read_receipt", locked)
    assert env.call() is None
    monkeypatch.setattr(project_receipts, "_read_receipt", original)
    found = env.call()
    assert found is not None and found["file"].endswith(path.name)


def test_receipt_rewritten_with_the_same_size_and_a_new_mtime_is_read_again(env, monkeypatch):
    path = env.write(1, ended_ago=500, length=60.5)
    assert env.call()["duration_s"] == 60.5
    env.write(1, ended_ago=500, length=61.5, age_s=1800)  # same size, other mtime
    assert path.stat().st_size == len(path.read_bytes())
    reads = count_reads(monkeypatch)
    assert env.call()["duration_s"] == 61.5
    assert reads == [path.name]


def test_receipt_rewritten_with_a_new_size_is_read_again(env, monkeypatch):
    path = env.write(1, ended_ago=500, length=60.0)
    before = path.stat().st_size
    assert env.call()["duration_s"] == 60.0
    stamp = path.stat().st_mtime_ns
    env.write(1, ended_ago=500, length=60.25, extra="longer")
    os.utime(path, ns=(stamp, stamp))  # even with the old mtime
    assert path.stat().st_size != before
    assert env.call()["duration_s"] == 60.25


def test_receipt_replaced_by_another_file_with_the_same_size_and_mtime_is_read_again(env):
    path = env.write(1, ended_ago=500, length=60.5)
    assert env.call()["duration_s"] == 60.5
    stamp = path.stat().st_mtime_ns
    other = env.write(2, ended_ago=500, length=61.5)
    assert other.stat().st_size == path.stat().st_size
    os.utime(other, ns=(stamp, stamp))
    os.replace(other, path)
    assert env.call()["duration_s"] == 61.5


def test_a_fresh_receipt_is_never_served_from_the_cache(env, monkeypatch):
    path = env.write(1, ended_ago=500, length=60.5, age_s=0.2)  # inside the racy window
    assert env.call()["duration_s"] == 60.5
    stamp = path.stat().st_mtime_ns
    env.write(1, ended_ago=500, length=61.5, age_s=0.2)
    os.utime(path, ns=(stamp, stamp))  # same size, same mtime: only the racy rule tells these apart
    assert env.call()["duration_s"] == 61.5


def test_unusable_receipts_are_skipped_and_cached_as_such(env, monkeypatch):
    env.write(1, ended_ago=900)
    env.write(2, ended_ago=800, verdict="incomplete")
    bad = env.folder / f"full_{TREE}_20261130T182010_000003.json"
    bad.write_text("{not json", encoding="utf-8")
    env.age(bad, 3600)
    env.write(4, ended_ago=700, schema=2)
    expected = uncached(monkeypatch, env)
    assert expected["file"].endswith("_000001.json")
    assert env.call() == expected
    reads = count_reads(monkeypatch)
    assert env.call() == expected
    assert reads == []
    good = env.write(3, ended_ago=100, length=5.0)  # the broken file is fixed: new size and mtime
    assert env.call()["file"] == good.name


@pytest.mark.parametrize("garbage", [
    "", "{not json", "[]", "null", '{"v": "other", "files": {}}',
    '{"v": "1:x", "files": []}', '{"v": 1, "files": {"a": 3}}',
])
def test_a_corrupt_cache_file_is_ignored_and_replaced(env, garbage):
    for seq in range(1, 4):
        env.write(seq, ended_ago=1000 - seq * 10)
    expected = env.call()
    (cache,) = env.cache_files()
    cache.write_text(garbage, encoding="utf-8")
    assert env.call() == expected
    assert json.loads(cache.read_text(encoding="utf-8"))["files"]


def test_a_well_formed_but_wrong_entry_is_ignored(env, monkeypatch):
    for seq in range(1, 4):
        env.write(seq, ended_ago=1000 - seq * 10)
    expected = env.call()
    (cache,) = env.cache_files()
    data = json.loads(cache.read_text(encoding="utf-8"))
    for _, entry in data["files"].values():
        entry["record"].pop("duration_s")  # a record that would break the caller
    cache.write_text(json.dumps(data), encoding="utf-8")
    reads = count_reads(monkeypatch)
    assert env.call() == expected
    assert len(reads) == 3


def test_an_oversized_cache_file_is_not_loaded(env, monkeypatch):
    env.write(1, ended_ago=500)
    expected = env.call()
    monkeypatch.setattr(project_receipts, "RECEIPT_CACHE_MAX_BYTES", 10)
    reads = count_reads(monkeypatch)
    assert env.call() == expected
    assert len(reads) == 1


def test_an_unusable_state_folder_does_not_fail_the_call(env, tmp_path, monkeypatch):
    env.write(1, ended_ago=500)
    expected = uncached(monkeypatch, env)
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the state folder should be", encoding="utf-8")
    monkeypatch.setenv("AIEFF_STATE_DIR", str(blocker))
    assert env.call() == expected
    assert not list(tmp_path.glob("**/*.tmp"))


def test_concurrent_writers_leave_a_loadable_file(env, monkeypatch):
    for seq in range(1, 4):
        env.write(seq, ended_ago=1000 - seq * 10)
    expected = env.call()
    (cache,) = env.cache_files()
    real_replace = os.replace
    calls = []

    def racing(src, dst):  # another hook replaces the cache file first
        calls.append(src)
        real_replace(src, dst)

    env.write(4, ended_ago=5)
    monkeypatch.setattr(os, "replace", racing)
    assert env.call()["file"].endswith("_000004.json")
    assert calls and not list(cache.parent.glob("*.tmp"))
    assert expected["file"].endswith("_000003.json")


def test_the_cache_is_kept_per_folder_and_mode(env):
    env.write(1, ended_ago=500)
    env.call()
    env.call(flags={"--changed": (), "--base": ("0" * 40,)})  # reads git, so nothing usable: no second cache file
    assert len(env.cache_files()) == 1
    assert env.cache_files()[0].name.endswith("-full.json")


def test_record_keys_match_what_the_normalizer_builds(env):
    env.write(1, ended_ago=500)
    (path,) = env.folder.glob("*.json")
    match = project_receipts._RECEIPT.fullmatch(path.name)
    record, _, _ = project_receipts._normalized_record(json.loads(path.read_text(encoding="utf-8")), match, env.repository)
    assert record.keys() == project_receipts._RECORD_KEYS

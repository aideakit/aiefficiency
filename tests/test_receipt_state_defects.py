"""Three receipt defects confirmed on 1.8.4: the worktree_clean fallback,
a dirty copy whose test changed, and the diagnostic note of partial RED/INCOMPLETE project receipts."""

import json
import time
from types import SimpleNamespace

import pytest

from aiefficiency import results

# 3. worktree_clean fallback ---------------------------------------------------------------------------------

@pytest.mark.parametrize("data, cfg, expected", [
    ({"worktree_clean": True}, None, True),
    ({"worktree_clean": False}, None, False),
    ({"clean": False, "worktree_clean": True}, None, False),  # an explicit `clean` wins
    ({"clean": True, "worktree_clean": False}, None, True),
    ({"worktree_clean": "yes"}, None, None),  # only a real boolean counts
    ({"worktree_clean": True, "ok": False}, SimpleNamespace(receipt_fields={"clean": "ok"}), False),  # user mapping wins
    ({"worktree_clean": True}, SimpleNamespace(receipt_fields={"clean": "ok"}), None),  # a mapped field is not second-guessed
    ({}, None, None),
])
def test_read_receipt_uses_worktree_clean_when_clean_is_absent(tmp_path, data, cfg, expected):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert results.read_receipt(str(path), cfg)["clean"] is expected


# 1. a dirty copy whose test changed is not "the same test" ---------------------------------------------------

def _history(tmp_path, dirty):
    """Two earlier passes on committed trees, then one failure of the same test (receipt `dirty_sha256` = dirty)."""
    from test_long_checks import commit, git, record, repo

    p = repo(tmp_path)
    trees = [git(p, "rev-parse", "HEAD^{tree}")] + [commit(p, "other.py", f"Y = {i + 5}\n") for i in range(2)]
    now = time.time()
    ok = [("tests.test_api", "test_a", "pass", 0.3, "")]
    record(p, tmp_path, 1, "a", trees[0], ok, now - 300)
    record(p, tmp_path, 2, "b", trees[1], ok, now - 200)
    bad = [("tests.test_api", "test_a", "fail", 0.3, "raw git status")]
    return p, record(p, tmp_path, 3, "c", trees[2], bad, now, dirty=dirty)


def test_a_clean_failure_is_still_probably_unstable(tmp_path):
    _, (_, lines) = _history(tmp_path, None)
    assert any("Probably unstable" in ln for ln in lines), lines


def test_a_failure_in_a_dirty_copy_is_not_called_unstable_against_the_committed_test(tmp_path):
    """The receipt names the committed tree, but the copy had a changed test (dirty_sha256)."""
    _, (rid, lines) = _history(tmp_path, "4f7f1e85")
    assert not any("Probably unstable" in ln or "earlier check" in ln for ln in lines), lines
    from aiefficiency import signals, store

    con = store.connect()
    try:
        notes = signals.notes_of(con, rid)
        assert not notes["unstable"]["soft"] and not notes["unstable"]["history"]
    finally:
        con.close()


def test_an_already_stored_soft_signal_of_a_dirty_run_is_not_printed(tmp_path):
    """A signal stored by 1.8.4 on a dirty run stays in run_meta.notes; reading it must not repeat the claim."""
    _, (rid, lines) = _history(tmp_path, None)
    assert any("Probably unstable" in ln for ln in lines)
    from aiefficiency import signals, store

    con = store.connect()
    try:
        con.execute("UPDATE run_meta SET state=replace(state, '|clean', '|4f7f1e85') WHERE run_id=?", (rid,))
        state = con.execute("SELECT state FROM run_meta WHERE run_id=?", (rid,)).fetchone()[0]
        assert state.endswith("|4f7f1e85"), state
        stored = json.loads(con.execute("SELECT notes FROM run_meta WHERE run_id=?", (rid,)).fetchone()[0])
        assert stored["unstable"]["soft"], "the stored signal is still in the database"
        assert not any("Probably unstable" in ln for ln in signals.note_lines(signals.notes_of(con, rid)))
        assert not any("Probably unstable" in ln for ln in signals.automatic_lines(con, rid))
    finally:
        con.close()

"""Expected run time by repository (1.9.4): green runs of the same work in any folder of the same repository (linked
worktrees, physical copies), with per-run absolute paths (--basetemp, report files, the copy itself) made comparable."""

import os
import shutil
import subprocess
import time

from aiefficiency import checkrun, store

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t"}


def test_history_key_makes_per_run_paths_comparable():
    key = checkrun.history_key
    a = key(r"uv run pytest -n 8 --basetemp D:/pytest-tmp/P/full-1 tests/test_x.py", r"E:\repo\wt1")
    b = key(r"uv run pytest -n 8 --basetemp=D:\pytest-tmp\P\full-2 tests/test_x.py", r"E:\repo\wt2")
    assert a == "uv run pytest -n 8 --basetemp <abs> tests/test_x.py"
    assert b == "uv run pytest -n 8 --basetemp=<abs> tests/test_x.py"
    inside1 = key(r"E:\repo\wt1\.venv\Scripts\python.exe -m pytest E:/repo/wt1/tests/test_a.py", r"E:\repo\wt1")
    inside2 = key(r"E:\repo\wt2\.venv\Scripts\python.exe -m pytest E:\repo\wt2\tests\test_a.py", r"E:\repo\wt2")
    assert inside1 == inside2 == ".venv/scripts/python.exe -m pytest tests/test_a.py"
    assert key(r"E:\repo\wt2\.venv\Scripts\python.exe -m pytest E:\repo\wt2\tests\test_b.py", r"E:\repo\wt2") != inside2
    assert key(r"D:\Python311\python.exe bench.py --junitxml=C:\Temp\r1\report.xml", "E:/repo") == (
        "d:/python311/python.exe bench.py --junitxml=<abs>/report.xml")
    assert key("pytest tests/test_x.py", "") == "pytest tests/test_x.py"
    # A path outside the folder that is not an option's value is different work, kept whole.
    assert key("python E:/bench/a/run.py", r"E:\repo\wt1") != key("python E:/bench/b/run.py", r"E:\repo\wt1")
    assert key("pytest -x E:/other/tests", r"E:\repo\wt1") == "pytest -x <abs>"  # read as the value of -x: merged
    assert key("pytest -n 8 E:/other/tests", r"E:\repo\wt1") != key("pytest -n 8 E:/other/benchmarks", r"E:\repo\wt1")


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, env=ENV, capture_output=True)


def _repo(path):
    path.mkdir()
    (path / "mod.py").write_text(f"X = '{path.name}'\n", encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", f"init {path.name}")
    return path


def _green(con, run_id, root, command, seconds, ago_s=60):
    loose = checkrun.keys_for(command)[3]
    con.execute("INSERT INTO runs(id, project, root, loose_key, outcome, duration_ms, t_start, t_end) "
                "VALUES(?, 'p', ?, ?, 'pass', ?, ?, ?)",
                (run_id, str(root), loose, int(seconds * 1000), time.time() - ago_s - seconds, time.time() - ago_s))
    return con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()


def test_a_new_worktree_gets_the_repositorys_history(tmp_path):
    main = _repo(tmp_path / "main")
    wt = tmp_path / "wt-feature"
    _git(main, "worktree", "add", "-q", str(wt))
    other = _repo(tmp_path / "other")  # another repository: its runs of the same command do not count
    full = "uv run pytest -q -n 8 --basetemp D:/pytest-tmp/P/{}"
    con = store.connect()
    try:
        for i, seconds in enumerate((100, 110, 120), 1):
            _green(con, i, main, full.format(f"run-{i}"), seconds, ago_s=600 - i)
        _green(con, 4, other, full.format("x"), 900)
        _green(con, 5, main, "uv run pytest -q tests/test_mod.py", 5)  # other work in the same repository
        row = _green(con, 9, wt, full.format("new"), 1, ago_s=0)
        assert checkrun.git_common_dir(str(wt)) == checkrun.git_common_dir(str(main)) == os.path.normcase(
            str(main / ".git"))
        assert checkrun.green_median(con, row) == (None, 0)                # the same folder and key only, as before
        assert checkrun.green_median(con, row, min_runs=3) == (110.0, 3)    # the repository, paths normalized
        copy = tmp_path / "copy"                                            # a physical copy: same root commit
        shutil.copytree(main, copy)
        _green(con, 6, copy, full.format("c"), 130, ago_s=700)
        assert checkrun.green_median(con, row, min_runs=3) == (115.0, 4)
        # Enough runs of this folder itself: they decide, the repository is not read.
        for i, seconds in enumerate((30, 31, 32), 20):
            _green(con, i, wt, full.format("new"), seconds, ago_s=30 - i)
        assert checkrun.green_median(con, row, min_runs=3) == (31.0, 3)
    finally:
        con.close()

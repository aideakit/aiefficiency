"""Found while releasing 1.9.2: the exclusion of publishing commands matched `release`, `deploy`,
`publish`, `upload` and `push` inside paths, so `pytest --basetemp D:\\pytest-tmp\\<project>\\release-192-full` and
`run_checks --root=<worktree release-192>` were no checks: three full runs had 28 false failures from
the folder name alone. In a path the word now counts only as the name of the file it points to (`./deploy.sh`,
`scripts/publish.py`), never in a folder or in a name like `release-192-full`."""

import pytest

from aiefficiency import classify


@pytest.mark.parametrize("cmd", [
    r"python -m pytest -q --basetemp D:\pytest-tmp\proj\release-192-full",
    "uv run pytest -q -p no:cacheprovider -n 8 --basetemp D:/pytest-tmp/proj/release-192-full2",
    r'python scripts/run_checks.py --root="E:\proj-wt\release-192" --tests tests/test_api.py',
    r'python scripts/run_checks.py --root "E:\work\deploy tools" --full',
    "pytest E:/work/deploy-tools/tests -q",
    "pytest -q --junitxml=E:/out/upload/junit.xml",
    "cargo test --manifest-path E:/src/publish-svc/Cargo.toml",
    "cargo test --release --target-dir E:/build/release-1.9.2",
    r"cd E:\wt\release-192 && pytest -q",
    "npm test -- --outputFile=E:/reports/push-results.json",
])
def test_the_word_inside_a_path_is_no_side_effect(cmd):
    assert classify.is_verification(cmd)


@pytest.mark.parametrize("cmd", [
    "pytest -q && ./deploy.sh",
    "pytest -q && bash scripts/deploy.sh",
    r"pytest -q && E:\tools\upload.cmd",
    "pytest -q && ./release",
    "pytest -q && node tools/publish.mjs",
    "cargo test && ./target/debug/release",
    "npm run release",
    "make deploy",
    "pytest -q && git push",
    "pytest -q && npm run deploy-prod",
    "mvn release:perform verify",
    "msbuild app.sln /t:Publish /p:OutDir=E:/out/x",
    "dotnet build /t:Deploy",
])
def test_a_publishing_step_stays_no_check(cmd):
    assert not classify.is_verification(cmd)

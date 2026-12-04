"""Found while writing the overview (29.11.2026): the exclusion of publishing commands matched the word `release`
anywhere, so `cargo build --release`, `cargo test --release` and `dotnet build -c Release` were no checks: not
recorded, their repeats not held, no note about an unrecorded check. The tests of release build configurations
failed on the code before the fix; the controls (publishing stays no check, the keys stay apart) passed."""

import shutil

import pytest
from conftest import Agent, declare_inputs, denied

from aiefficiency import classify

CARGO_PASS = "running 3 tests\n...\ntest result: ok. 3 passed; 0 failed; 0 ignored; 0 measured\n"


@pytest.mark.parametrize("cmd", [
    "cargo build --release",
    "cargo test --release",
    "dotnet build -c Release",
    "cargo clippy --release --all-targets",
    "cargo build --profile release",
    "cargo test --profile=release-lto",
    'dotnet build -c "Release"',
    "dotnet test --configuration Release",
    "dotnet build -p:Configuration=Release",
    "msbuild app.sln /p:Configuration=Release",
    'msbuild app.sln /p:"Configuration=Release"',
    "cmake --build build --config Release",
    "ctest -C Release",
    "timeout 600 cargo test --release",
    "$env:RUSTFLAGS='-D warnings'; cargo build --release",
    "cargo test --release 2>&1 | tail -20",
    "cargo test --release && cargo build --release",
])
def test_release_build_configuration_is_a_check(cmd):
    assert classify.is_verification(cmd)


@pytest.mark.parametrize("cmd", [
    "cargo publish",
    "cargo publish --release",
    "cargo release",
    "dotnet publish -c Release",
    "dotnet build -c Release -t:Publish",
    "msbuild app.sln /t:Publish /p:Configuration=Release",
    "npm run release",
    "npm run build -- --release",
    "make release",
    "make deploy",
    "mvn release:perform verify",
    "gradle build upload",
    "cmake --build build --target release",
    "cargo build --release && git push",
    "cargo test --release && cargo publish",
    "cargo build --release && ./deploy.sh",
    "cargo test --release | publisher --release",
])
def test_publishing_stays_no_check(cmd):
    assert not classify.is_verification(cmd)


@pytest.mark.parametrize("release, plain", [
    ("cargo test --release", "cargo test"),
    ("dotnet build -c Release", "dotnet build"),
])
def test_release_and_plain_build_stay_different_checks(release, plain):
    keys = [classify.command_key(c) for c in (release, plain)]
    assert keys[0] != keys[1]
    assert classify.loose_key(keys[0]) != classify.loose_key(keys[1])


def test_a_release_check_with_a_file_output_is_named_as_unrecorded():
    assert classify.contains_check("cargo build --release > build.log") == "cargo build --release > build.log"


@pytest.mark.parametrize("available", [True, False])
def test_hook_records_a_release_check_and_holds_only_its_own_repeat(project, tmp_path, monkeypatch, available):
    from test_checkrun import rows

    program = tmp_path / "cargo-fixture.exe"
    program.write_bytes(b"stable fixture program for the hook's environment snapshot")
    real_which = shutil.which

    def which(command, *args, **kwargs):
        if command == "cargo":
            return str(program) if available else None
        return real_which(command, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", which)
    declare_inputs(project, "cargo test --release")
    Agent(project).run("cargo test --release", stdout=CARGO_PASS)
    plain, action = Agent(project).pre("cargo test")
    assert not denied(plain), action
    repeat, action = Agent(project).pre("cargo test --release")
    assert bool(denied(repeat)) is available, action
    first = rows()[0]
    assert first["outcome"] == "pass"
    assert bool(first["env"] and first["env_post"]) is available

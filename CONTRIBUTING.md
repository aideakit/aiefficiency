# Contributing

Bug reports, measurements from other setups and pull requests are welcome. AIEFFICIENCY runs inside other people's agent sessions, so changes are judged by three questions: does the hook stay correct, does it stay silent unless it has something to say, and does it get no slower.

## Setting up

Fork the repository, clone your fork, and in its folder run:

```powershell
uv run pytest -q -p no:cacheprovider
ruff check src tests bin
```

The package has no runtime dependencies. The development group includes `pytest` and `pytest-xdist` for parallel runs. Python 3.11 or newer is required. With AIEFFICIENCY installed, run the full suite through the machine slot so it does not compete with other heavy checks on the computer: `aieff run -- uv run pytest -q -p no:cacheprovider -n 8`.

The tests use temporary state, runtime and client folders (`tests/conftest.py` sets `AIEFF_STATE_DIR` and redirects the runtime paths), so they never touch your real settings, database or installed hooks. Some tests start real subprocesses and git; the suite takes a few minutes on Windows.

To try a change with real clients, keep a separate installation: clone into another folder, run `python -I -B bin\aieff.py install` from there, and remember that the installation you ran `install` from last is the one the hooks use. Hooks run the deployed release, not `src/`, so run `python -I -B bin\aieff.py deploy` after each change you want to try.

## Rules for changes

- **Standard library only.** No runtime dependencies.
- **Fail open.** A hook must never stop an agent because of its own error. Catch, log to `state\errors.log` without command text, exit 0.
- **Keep the hot path light.** `hook.py` and the modules it imports for every shell command must stay fast; heavy imports go behind the point where a command is known to be a check. Records on that path use `_record.frozen_record` instead of `@dataclass` (which imports `inspect`), and modules needed only to start a process or call git (`subprocess`, `shutil`, `procwin`) are bound with `_lazy.lazy_module`; `tests/test_hook_import_cost.py` fails when an ordinary command's hook loads one of them. Regular expressions on the hot path must be linear (bounded repetition, no search from every position).
- **Prove outcomes.** Never mark a run as passed without a runner summary or the command's own exit code.
- **Silence by default.** A new message needs a measured reason, a cap on how often it appears, and a test that it does not appear in ordinary sessions.
- **Do not change client settings beyond AIEFFICIENCY's own entries,** and never write Codex trust state.
- **Add a test for each behaviour change.** Regression tests reproduce the failure first.
- **Versioning.** Releases use `x.y.n` with `n` from 0 to 9 (`1.5.9` is followed by `1.6.0`). Keep `src/aiefficiency/__init__.py`, `pyproject.toml` and `uv.lock` in sync. The SQLite schema version (`store.SCHEMA_VERSION`) changes only with the schema.
- If you change the hook set or `rules/agent_rules_block.md`, say so in the change description: users must run `install` again, and Codex users must approve changed hooks.

Code comments explain why a line exists in terms of the behaviour it protects. Do not cite private tickets, reports or dates in comments: a reader of this repository cannot open them.

## Reporting a problem

Include the client and its version, the AIEFFICIENCY version (`aieff --version`), what you expected, what happened, and the output of `aieff status`. Lines from `state\errors.log` and `state\launcher-errors.log` help; they contain no command text. For a wrong hold or a missed hold, `aieff result --list` and the receipt number are the most useful evidence. Check that nothing you paste contains private paths or secrets.

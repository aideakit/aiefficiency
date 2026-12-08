# AIEFFICIENCY: rules for agents working on this repository

These rules apply to Claude Code, Codex and any other agent that edits this repository. `CLAUDE.md` imports this file.

- **What this is.** Hooks for Claude Code and Codex plus the `aieff` CLI. Code: `src/aiefficiency/` (Python 3.11+, standard library only). User documentation: `README.md` and `docs/`. Contributor rules: `CONTRIBUTING.md`.
- **Before a code change**, run `git status`. After it, run `uv run pytest -q -p no:cacheprovider` and `ruff check` on the changed files. The tests use temporary state, runtime and client folders; never point them at real ones.
- **Hooks run a deployed release, not `src/`.** After a verified change, `python -I -B bin\aieff.py deploy` publishes it to this checkout's installation. Run `install` only when the hook set or `rules/agent_rules_block.md` changed, and check with `install --dry-run` first. Never edit the managed block in a user's `CLAUDE.md` or `AGENTS.md` by hand, and never write Codex trust state.
- **Keep the hook fail-open, fast and silent by default.** Details in `CONTRIBUTING.md`.
- **Versions** use `x.y.n` with `n` from 0 to 9; keep `src/aiefficiency/__init__.py`, `pyproject.toml` and `uv.lock` in sync. Advance the SQLite schema version only when the schema changes.
- **Documentation** is English only. When a change alters behaviour, commands, options or limits, update in the same change the matching page in `docs/`, `README.md`, and every diagram or image that shows it (edit the `docs/diagrams/*.dot` source and re-render; never hand-edit a rendered SVG) together with its alt text.
- **Publishing.** Before preparing anything for a push to GitHub (sync, docs, diagrams, release, tag, public audit), read `PUBLISHING.md` in this checkout if it exists and follow it; maintainers keep it local.
- **Measurements:** report token counts by kind (input, cache write, cache read, output) and never mix them with each other or with money. Call a cause established only when the data shows it.

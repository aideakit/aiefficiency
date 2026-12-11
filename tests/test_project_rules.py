"""One source of project rules for Claude and Codex (AGENTS.md; CLAUDE.md imports it)."""

import json
from pathlib import Path

import pytest
from conftest import Agent, context

from aiefficiency import cli, fingerprint
from aiefficiency import project_rules as pr

SHARED = "Run the full test suite only after the touched tests pass; record results in WORKLOG.md.\n"


@pytest.fixture(autouse=True)
def fixture_rule_hierarchy(tmp_path, monkeypatch):
    find = pr._claude_files

    def find_inside_fixture(start):
        return [p for p in find(start) if Path(p).is_relative_to(tmp_path)]

    monkeypatch.setattr(pr, "_claude_files", find_inside_fixture)


def test_statuses(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    assert pr.check(str(p))["status"] == "none"
    (p / "AGENTS.md").write_text("# Rules\n" + SHARED, encoding="utf-8")
    r = pr.check(str(p))
    assert r["status"] == "unified" and r["claude_loads"] == "AGENTS.md natively" and r["codex_loads"] == "AGENTS.md"
    (p / "CLAUDE.md").write_text("# Claude entry\n" + SHARED, encoding="utf-8")
    r = pr.check(str(p))
    assert r["status"] == "claude_misses_agents" and r["claude_loads"] == "CLAUDE.md only" and r["identical_lines"] == 1
    (p / "CLAUDE.md").write_text("@AGENTS.md\n\nClaude-only: use the Edit tool for backslashes.\n", encoding="utf-8")
    assert pr.check(str(p))["status"] == "unified"
    (p / "AGENTS.md").unlink()
    r = pr.check(str(p))
    assert r["status"] == "codex_misses_claude_md" and r["codex_loads"].startswith("nothing")


def test_import_parsing_follows_claude_rules():
    assert pr.imports_agents("@AGENTS.md\n")
    assert pr.imports_agents("Shared rules: @./AGENTS.md and more\n")
    assert not pr.imports_agents("Mention `@AGENTS.md` in a code span\n")
    assert not pr.imports_agents("```\n@AGENTS.md\n```\n")
    assert not pr.imports_agents("see @AGENTS.mdx\n")


def test_parent_claude_md_hides_agents_md(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("parent rules\n", encoding="utf-8")
    p = tmp_path / "child"
    p.mkdir()
    (p / "AGENTS.md").write_text(SHARED, encoding="utf-8")
    r = pr.check(str(p))
    assert r["status"] == "claude_misses_agents"
    res = pr.connect(str(p), str(tmp_path / "bk"))
    assert res["changed"] is False and "parent folder" in res["note"]


def test_parent_import_only_satisfies_the_project_it_names(tmp_path):
    parent = tmp_path / "outer"
    child = parent / "middle" / "inner project"
    child.mkdir(parents=True)
    (parent / "AGENTS.md").write_text("# Parent rules\n", encoding="utf-8")
    (child / "AGENTS.md").write_text(SHARED, encoding="utf-8")
    claude = parent / "CLAUDE.md"
    claude.write_text("@AGENTS.md\n", encoding="utf-8")
    assert pr.check(str(parent))["status"] == "unified"
    assert pr.check(str(child))["status"] == "claude_misses_agents"
    assert not pr.check(str(child))["claude_imports_agents"]
    assert pr.card_line(str(child), "claude")
    claude.write_text("@./middle/inner\\ project/AGENTS.md\n", encoding="utf-8")
    assert pr.check(str(child))["status"] == "unified"
    assert pr.check(str(parent))["status"] == "claude_misses_agents"


def test_session_card_considers_claude_files_below_the_project_root(git_project, tmp_path):
    project = git_project
    child = project / "src"
    child.mkdir()
    (project / "AGENTS.md").write_text(SHARED, encoding="utf-8")
    claude = child / "CLAUDE.md"
    claude.write_text("# Local rules\n", encoding="utf-8")
    a = Agent(child)
    out, _ = a.call(a._base("SessionStart"))
    assert "AGENTS.md (what Codex reads)" in context(out)
    assert pr.check(str(project), str(child))["status"] == "claude_misses_agents"
    connect = pr.connect(str(project), str(tmp_path / "backup"), str(child))
    assert not connect["changed"] and connect["status"] == "claude_misses_agents"
    claude.write_text("@../AGENTS.md\n", encoding="utf-8")
    out, _ = a.call(a._base("SessionStart"))
    assert "AGENTS.md (what Codex reads)" not in context(out)


def test_connect_adds_import_keeps_text_and_line_endings(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    (p / "AGENTS.md").write_text(SHARED, encoding="utf-8")
    original = "# Claude entry\r\nClaude-only line.\r\n"
    (p / "CLAUDE.md").write_bytes(original.encode("utf-8"))
    res = pr.connect(str(p), str(tmp_path / "bk"))
    assert res["changed"] and res["status"] == "unified"
    assert (p / "CLAUDE.md").read_bytes() == ("@AGENTS.md\r\n\r\n" + original).encode("utf-8")
    assert Path(res["backup"]).read_bytes() == original.encode("utf-8")
    assert pr.connect(str(p), str(tmp_path / "bk"))["changed"] is False  # idempotent
    q = tmp_path / "q"
    q.mkdir()
    (q / "CLAUDE.md").write_text("only claude\n", encoding="utf-8")
    res = pr.connect(str(q), str(tmp_path / "bk"))
    assert res["changed"] is False and "no AGENTS.md" in res["note"]
    assert (q / "CLAUDE.md").read_text(encoding="utf-8") == "only claude\n"


def test_card_tells_only_the_client_that_misses_rules(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    (p / "AGENTS.md").write_text(SHARED, encoding="utf-8")
    (p / "CLAUDE.md").write_text("Claude entry\n", encoding="utf-8")
    assert "AGENTS.md (what Codex reads) may be missing" in pr.card_line(str(p), "claude")
    assert pr.card_line(str(p), "codex") is None
    (p / "AGENTS.md").unlink()
    assert pr.card_line(str(p), "claude") is None
    assert "Codex does not read CLAUDE.md" in pr.card_line(str(p), "codex")
    a = Agent(p, client="codex")
    out, action = a.call({**a._base("SessionStart"), "source": "startup"})
    assert action == "state" and "Codex does not read CLAUDE.md" in context(out)


def test_rules_cli_refuses_to_connect_unknown_scope(tmp_path, monkeypatch, capsys):
    child = tmp_path / "ambiguous"
    child.mkdir()
    monkeypatch.setattr(fingerprint, "resolve_root", lambda _path: (str(tmp_path), "unknown"))
    monkeypatch.setattr(pr, "connect", lambda *_args: pytest.fail("ambiguous scope can write parent rules"))
    assert cli.main(["rules", "connect", str(child)]) == 2
    assert "project scope is unknown" in capsys.readouterr().err


TASKS_START = "<!-- AIEFFICIENCY tasks: start -->"
TASKS_END = "<!-- AIEFFICIENCY tasks: end -->"
BOM = b"\xef\xbb\xbf"


def _block(nl="\n"):
    return (TASKS_START + "\n" + pr.TASKS_BLOCK + TASKS_END + "\n").replace("\n", nl)


def test_tasks_block_text_is_the_agreed_one():
    assert pr.TASKS_BLOCK.startswith("## AIEFFICIENCY priority tasks\n\nAn `[AIEFFICIENCY] PRIORITY TASK` line names")
    assert pr.TASKS_BLOCK.endswith("`aieff tasks` lists the open tasks.\n")
    assert '`--declined "<why>"` or `--escalated "<what the owner decides>"`' in pr.TASKS_BLOCK


def test_tasks_creates_missing_agents_md(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    res = pr.connect_tasks(str(p), str(tmp_path / "bk"))
    assert res["agents_md"] == "created" and res["backup"] is None and res["changed"] is True
    assert (p / "AGENTS.md").read_bytes() == ("# AGENTS.md\n\n" + _block()).encode("utf-8")
    assert res["status"] == "unified"
    assert not (tmp_path / "bk").exists()


def test_tasks_appends_keeps_text_then_is_idempotent(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    original = "# Rules\n" + SHARED
    (p / "AGENTS.md").write_bytes(original.encode("utf-8"))
    res = pr.connect_tasks(str(p), str(tmp_path / "bk"))
    assert res["agents_md"] == "appended"
    assert (p / "AGENTS.md").read_bytes() == (original + "\n" + _block()).encode("utf-8")
    again = pr.connect_tasks(str(p), str(tmp_path / "bk"))
    assert again["agents_md"] == "unchanged" and again["backup"] is None and again["changed"] is False
    assert (p / "AGENTS.md").read_bytes() == (original + "\n" + _block()).encode("utf-8")


def test_tasks_append_separator_for_files_without_final_newline_or_with_blank_line(tmp_path):
    for i, (start, gap) in enumerate((("no newline", "\n\n"), ("blank end\n\n", ""), ("", ""))):
        p = tmp_path / f"p{i}"
        p.mkdir()
        (p / "AGENTS.md").write_bytes(start.encode("utf-8"))
        pr.connect_tasks(str(p), str(tmp_path / "bk"))
        assert (p / "AGENTS.md").read_bytes() == (start + gap + _block()).encode("utf-8")


def test_tasks_replaces_edited_block_only_between_markers(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    before, after = "# Rules\n" + SHARED + "\n", "\n## Later\nKeep this.\n"
    edited = before + TASKS_START + "\nold text\n" + TASKS_END + "\n" + after
    (p / "AGENTS.md").write_bytes(edited.encode("utf-8"))
    res = pr.connect_tasks(str(p), str(tmp_path / "bk"))
    assert res["agents_md"] == "replaced"
    assert (p / "AGENTS.md").read_bytes() == (before + _block() + after).encode("utf-8")


def test_tasks_keeps_crlf_and_bom(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    original = "# Rules\r\nLine.\r\n"
    (p / "AGENTS.md").write_bytes(BOM + original.encode("utf-8"))
    assert pr.connect_tasks(str(p), str(tmp_path / "bk"))["agents_md"] == "appended"
    expected = BOM + (original + "\r\n" + _block("\r\n")).encode("utf-8")
    assert (p / "AGENTS.md").read_bytes() == expected
    assert pr.connect_tasks(str(p), str(tmp_path / "bk"))["agents_md"] == "unchanged"
    stale = original + "\r\n" + TASKS_START + "\r\nold\r\n" + TASKS_END + "\r\n"
    (p / "AGENTS.md").write_bytes(BOM + stale.encode("utf-8"))
    assert pr.connect_tasks(str(p), str(tmp_path / "bk"))["agents_md"] == "replaced"
    assert (p / "AGENTS.md").read_bytes() == expected


@pytest.mark.parametrize("text, problem", [
    (TASKS_START + "\ntext\n", "start marker without an end"),
    (TASKS_END + "\ntext\n", "end marker without a start"),
    (TASKS_END + "\ntext\n" + TASKS_START + "\n", "end marker before the start"),
    (_block() + "\n" + _block(), "more than one"),
])
def test_tasks_malformed_markers_change_nothing(tmp_path, text, problem):
    p = tmp_path / "p"
    p.mkdir()
    (p / "AGENTS.md").write_bytes(text.encode("utf-8"))
    (p / "CLAUDE.md").write_text("# Claude\n", encoding="utf-8")
    res = pr.connect_tasks(str(p), str(tmp_path / "bk"))
    assert problem in res["error"] and res["changed"] is False
    assert (p / "AGENTS.md").read_bytes() == text.encode("utf-8")
    assert (p / "CLAUDE.md").read_text(encoding="utf-8") == "# Claude\n"
    assert not (tmp_path / "bk").exists()


def test_tasks_dry_run_writes_nothing(tmp_path):
    bk = tmp_path / "bk"
    p = tmp_path / "p"
    p.mkdir()
    (p / "CLAUDE.md").write_text("# Claude\n", encoding="utf-8")
    res = pr.connect_tasks(str(p), str(bk), dry_run=True)
    assert res["agents_md"] == "would create" and res["claude_import"] == "would add import" and res["changed"] is False
    assert sorted(x.name for x in p.iterdir()) == ["CLAUDE.md"] and not bk.exists()
    (p / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    assert pr.connect_tasks(str(p), str(bk), dry_run=True)["agents_md"] == "would append"
    pr.connect_tasks(str(p), str(bk))
    (p / "AGENTS.md").write_text((p / "AGENTS.md").read_text(encoding="utf-8").replace("PRIORITY", "OLD"), encoding="utf-8")
    snapshot = {x.name: x.read_bytes() for x in p.iterdir()}
    n_backups = len(list(bk.iterdir()))
    res = pr.connect_tasks(str(p), str(bk), dry_run=True)
    assert res["agents_md"] == "would replace" and res["backup"] is None
    assert {x.name: x.read_bytes() for x in p.iterdir()} == snapshot and len(list(bk.iterdir())) == n_backups


def test_tasks_adds_claude_import_with_backup(tmp_path):
    p = tmp_path / "p"
    p.mkdir()
    (p / "AGENTS.md").write_bytes(b"# Rules\n")
    (p / "CLAUDE.md").write_bytes(b"# Claude entry\n")
    res = pr.connect_tasks(str(p), str(tmp_path / "bk"))
    assert res["agents_md"] == "appended" and res["claude_import"] == "import added" and res["status"] == "unified"
    assert (p / "CLAUDE.md").read_bytes() == b"@AGENTS.md\n\n# Claude entry\n"
    assert Path(res["claude_backup"]).read_bytes() == b"# Claude entry\n"
    assert Path(res["backup"]).read_bytes() == b"# Rules\n"  # the AGENTS.md copy is made before it is written
    assert Path(res["backup"]).name.endswith("-AGENTS.md") and Path(res["claude_backup"]).name.endswith("-CLAUDE.md")
    again = pr.connect_tasks(str(p), str(tmp_path / "bk"))
    assert again["changed"] is False and again["claude_import"] == "unchanged"


def test_tasks_cli_exit_codes_and_plain_connect_unchanged(git_project, capsys):
    p = git_project
    (p / "AGENTS.md").write_text(SHARED, encoding="utf-8")
    (p / "CLAUDE.md").write_text("# Claude entry\n", encoding="utf-8")
    assert cli.main(["rules", "connect", "--tasks", "--dry-run", str(p)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["agents_md"] == "would append" and out["claude_import"] == "would add import"
    assert (p / "AGENTS.md").read_text(encoding="utf-8") == SHARED
    assert cli.main(["rules", "connect", "--tasks", str(p)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["agents_md"] == "appended" and out["backup"] and out["status"] == "unified"
    assert TASKS_START in (p / "AGENTS.md").read_text(encoding="utf-8")
    (p / "AGENTS.md").write_text(TASKS_START + "\n", encoding="utf-8")
    assert cli.main(["rules", "connect", "--tasks", str(p)]) == 2
    assert "start marker without an end" in capsys.readouterr().err
    assert cli.main(["rules", "check", "--tasks", str(p)]) == 2
    assert cli.main(["rules", "connect", "--dry-run", str(p)]) == 2
    capsys.readouterr()
    # plain connect: no AGENTS.md block is written, the output keeps the old shape
    (p / "AGENTS.md").write_text(SHARED, encoding="utf-8")
    (p / "CLAUDE.md").write_text("# Claude entry\n", encoding="utf-8")
    assert cli.main(["rules", "connect", str(p)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["changed"] is True and out["agents_md"].endswith("AGENTS.md") and "claude_import" not in out
    assert (p / "AGENTS.md").read_text(encoding="utf-8") == SHARED

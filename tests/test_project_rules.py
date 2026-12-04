"""One source of project rules for Claude and Codex (AGENTS.md; CLAUDE.md imports it)."""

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

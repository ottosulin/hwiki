"""Tests for the lint hygiene rules (hygiene.py).

Each rule has its own case on a throwaway vault; the counting rules for
orphans (memory zone, root files, excluded/untrusted paths) are covered
explicitly, and the CLI rendering is checked against the findings model.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

import _hwiki_path  # noqa: F401
from hwiki import config as cfg
from hwiki import hygiene
from hwiki.store import WikiStore

TODAY = date(2026, 12, 31)


def write_page(root: Path, rel: str, frontmatter: str = "", body: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"---\n{frontmatter}---\n\n{body}" if frontmatter else body
    path.write_text(text, encoding="utf-8")
    return path


def frontmatter(**overrides: object) -> str:
    """Complete, valid default frontmatter; overrides replace single fields."""
    fields: dict = {
        "title": "Page",
        "owner": "frank",
        "status": "verified",
        "last_verified": "2026-12-30",
        "source": "test",
        "review_interval_days": "365",
        "tags": "[test]",
    }
    fields.update(overrides)
    return "".join(f"{key}: {value}\n" for key, value in fields.items())


def make_store(tmp_path: Path, **overrides: object):
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    kwargs = {"untrusted_dirs": ("raw",), "memory_dir": "wiki/memory"}
    kwargs.update(overrides)
    return root, WikiStore(root, **kwargs)


def run_lint(store: WikiStore, config: dict | None = None, **kwargs: object) -> list:
    return hygiene.lint(store, config or {}, today=kwargs.pop("today", TODAY), **kwargs)


def by_rule(findings: list, rule_id: str) -> list:
    return [f for f in findings if f["rule_id"] == rule_id]


# ---------------------------------------------------------------------------
# lint/dangling-link
# ---------------------------------------------------------------------------

def test_dangling_link_reports_missing_target(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/a.md", frontmatter(), "# A\n\n[[b]] and [[ghost]]\n")
    write_page(root, "wiki/concepts/b.md", frontmatter(), "# B\n")

    findings = by_rule(run_lint(store), hygiene.RULE_DANGLING_LINK)

    assert len(findings) == 1
    finding = findings[0]
    assert finding["severity"] == "error"
    assert finding["path"] == "wiki/concepts/a.md"
    assert finding["target"] == "ghost"


def test_existing_wikilink_is_not_dangling(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/a.md", frontmatter(), "# A\n\n[[b]]\n")
    write_page(root, "wiki/concepts/b.md", frontmatter(), "# B\n")

    assert by_rule(run_lint(store), hygiene.RULE_DANGLING_LINK) == []


# ---------------------------------------------------------------------------
# lint/slug-collision vs lint/title-collision
# ---------------------------------------------------------------------------

def test_slug_collision_is_an_error_for_every_page(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/a/note.md", frontmatter(), "# Alpha\n")
    write_page(root, "wiki/b/note.md", frontmatter(), "# Beta\n")

    findings = run_lint(store)
    collisions = by_rule(findings, hygiene.RULE_SLUG_COLLISION)

    assert {f["path"] for f in collisions} == {"wiki/a/note.md", "wiki/b/note.md"}
    assert all(f["severity"] == "error" for f in collisions)
    assert all(f["slug"] == "note" for f in collisions)
    # Different H1 titles: no title collision.
    assert by_rule(findings, hygiene.RULE_TITLE_COLLISION) == []


def test_title_collision_is_info_for_same_h1_only(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/one.md", frontmatter(), "# Shared Gamma\n")
    write_page(root, "wiki/entities/two.md", frontmatter(), "# Shared Gamma\n")

    findings = run_lint(store)
    titles = by_rule(findings, hygiene.RULE_TITLE_COLLISION)

    assert {f["path"] for f in titles} == {"wiki/concepts/one.md", "wiki/entities/two.md"}
    assert all(f["severity"] == "info" for f in titles)
    # Different file names: no slug collision.
    assert by_rule(findings, hygiene.RULE_SLUG_COLLISION) == []


# ---------------------------------------------------------------------------
# lint/frontmatter-yaml
# ---------------------------------------------------------------------------

def test_invalid_yaml_from_unquoted_colon_is_reported(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/broken.md",
               "title: Alpha: Beta\n" + frontmatter(title="ignored"), "# Broken\n")
    write_page(root, "wiki/concepts/quoted.md",
               frontmatter(title='"Alpha: Beta"'), "# Quoted\n")

    findings = by_rule(run_lint(store), hygiene.RULE_FRONTMATTER_YAML)

    assert [f["path"] for f in findings] == ["wiki/concepts/broken.md"]
    assert findings[0]["severity"] == "error"
    assert "YAML" in findings[0]["description"]


def test_yaml_fallback_flags_unquoted_colon(tmp_path, monkeypatch):
    raw = "title: Alpha: Beta\nowner: frank\n"
    assert hygiene._yaml_error(raw, None) is not None
    assert hygiene._yaml_error('title: "Alpha: Beta"\n', None) is None

    # Even without PyYAML the rule reports the page.
    monkeypatch.setattr(hygiene, "_load_yaml", lambda: None)
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/broken.md", "title: Alpha: Beta\nowner: frank\n", "# Broken\n")
    findings = by_rule(run_lint(store), hygiene.RULE_FRONTMATTER_YAML)
    assert [f["path"] for f in findings] == ["wiki/concepts/broken.md"]


def test_yaml_with_pyyaml_when_available():
    yaml = pytest.importorskip("yaml")
    assert hygiene._yaml_error("title: Alpha: Beta\n", yaml) is not None
    assert hygiene._yaml_error('title: "Alpha: Beta"\n', yaml) is None
    assert hygiene._yaml_error("- just\n- a list\n", yaml) is not None


# ---------------------------------------------------------------------------
# lint/frontmatter-required
# ---------------------------------------------------------------------------

def test_complete_frontmatter_passes(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/ok.md", frontmatter(), "# OK\n")

    assert by_rule(run_lint(store), hygiene.RULE_FRONTMATTER_REQUIRED) == []


def test_missing_required_fields_are_reported(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/bare.md",
               "title: Bare\nstatus: verified\n", "# Bare\n")

    findings = by_rule(run_lint(store), hygiene.RULE_FRONTMATTER_REQUIRED)

    assert len(findings) == 1
    assert findings[0]["severity"] == "warning"
    assert set(findings[0]["missing"]) == {
        "owner", "last_verified", "source", "review_interval_days", "tags",
    }


@pytest.mark.parametrize("overrides, field", [
    ({"status": "maintained"}, "status"),
    ({"last_verified": "12/31/2026"}, "last_verified"),
    ({"last_verified": "2026-13-40"}, "last_verified"),
    ({"review_interval_days": "0"}, "review_interval_days"),
    ({"review_interval_days": "-5"}, "review_interval_days"),
    ({"review_interval_days": "soon"}, "review_interval_days"),
])
def test_invalid_required_field_values_are_reported(tmp_path, overrides, field):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/page.md", frontmatter(**overrides), "# Page\n")

    findings = by_rule(run_lint(store), hygiene.RULE_FRONTMATTER_REQUIRED)

    assert len(findings) == 1
    assert field in findings[0]["invalid"]
    assert findings[0]["missing"] == []


def test_memory_zone_pages_are_exempt_from_required_fields(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/memory/default.md",
               "title: Default\nstatus: auto\nsource: agent-memory\n", "# Default\n")
    write_page(root, "wiki/concepts/auto-elsewhere.md",
               "title: Auto\nstatus: auto\n", "# Auto\n")

    assert by_rule(run_lint(store), hygiene.RULE_FRONTMATTER_REQUIRED) == []


def test_required_fields_are_configurable(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/minimal.md", "title: Minimal\n", "# Minimal\n")

    assert by_rule(run_lint(store), hygiene.RULE_FRONTMATTER_REQUIRED)
    relaxed = run_lint(store, {"lint_required_fields": ["title"]})
    assert by_rule(relaxed, hygiene.RULE_FRONTMATTER_REQUIRED) == []


def test_status_values_are_configurable(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/page.md", frontmatter(status="maintained"), "# Page\n")

    config = {"lint_status_values": ["verified", "maintained"]}
    assert by_rule(run_lint(store, config), hygiene.RULE_FRONTMATTER_REQUIRED) == []


# ---------------------------------------------------------------------------
# lint/overdue
# ---------------------------------------------------------------------------

def test_due_today_is_not_overdue(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/due-today.md",
               frontmatter(last_verified="2026-12-01", review_interval_days="30"),
               "# Due today\n")

    assert by_rule(run_lint(store), hygiene.RULE_OVERDUE) == []


def test_due_yesterday_is_overdue(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/due-yesterday.md",
               frontmatter(last_verified="2026-11-30", review_interval_days="30"),
               "# Due yesterday\n")
    write_page(root, "wiki/concepts/due-later.md",
               frontmatter(last_verified="2026-12-30", review_interval_days="30"),
               "# Due later\n")

    findings = by_rule(run_lint(store), hygiene.RULE_OVERDUE)

    assert len(findings) == 1
    finding = findings[0]
    assert finding["path"] == "wiki/concepts/due-yesterday.md"
    assert finding["severity"] == "warning"
    assert finding["due_date"] == "2026-12-30"
    assert finding["days_overdue"] == 1


def test_overdue_ignores_pages_without_valid_dates(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/no-date.md", frontmatter(last_verified=""), "# No date\n")

    assert by_rule(run_lint(store), hygiene.RULE_OVERDUE) == []


# ---------------------------------------------------------------------------
# lint/orphan and the counting rules
# ---------------------------------------------------------------------------

def test_orphan_counts_only_curated_pages_without_backlinks(tmp_path):
    root, store = make_store(tmp_path)
    # Technical root file: not an orphan candidate, but its link counts as a backlink.
    write_page(root, "index.md", frontmatter(title="Index"), "# Index\n\n[[linked]]\n")
    write_page(root, "README.md", frontmatter(title="Readme"), "# Readme\n")
    write_page(root, "wiki/concepts/linked.md", frontmatter(title="Linked"), "# Linked\n")
    write_page(root, "wiki/concepts/lonely.md", frontmatter(title="Lonely"), "# Lonely\n")
    write_page(root, "wiki/memory/leaf.md",
               "title: Leaf\nstatus: auto\n", "# Leaf\n")
    write_page(root, "raw/untrusted.md", frontmatter(title="Untrusted"), "# Untrusted\n")

    findings = by_rule(run_lint(store), hygiene.RULE_ORPHAN)

    paths = [f["path"] for f in findings]
    assert paths == ["wiki/concepts/lonely.md"]
    assert findings[0]["severity"] == "info"


def test_self_link_does_not_clear_orphan_status(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/self.md", frontmatter(), "# Self\n\n[[self]]\n")

    findings = by_rule(run_lint(store), hygiene.RULE_ORPHAN)

    assert [f["path"] for f in findings] == ["wiki/concepts/self.md"]


def test_memory_dir_is_taken_from_config(tmp_path):
    root, store = make_store(tmp_path, memory_dir="notes/mem")
    write_page(root, "notes/mem/leaf.md", "title: Leaf\nstatus: auto\n", "# Leaf\n")
    write_page(root, "wiki/memory/still-curated.md", frontmatter(), "# Curated\n")

    findings = by_rule(run_lint(store, {"memory_dir": "notes/mem"}), hygiene.RULE_ORPHAN)

    # The configured memory_dir is exempt; the default path is not magic.
    assert [f["path"] for f in findings] == ["wiki/memory/still-curated.md"]


def test_excluded_and_untrusted_paths_are_not_orphan_candidates(tmp_path):
    root, store = make_store(tmp_path, exclude=("logs/**",), untrusted_dirs=("raw", "vendor"))
    write_page(root, "logs/report.md", frontmatter(), "# Report\n")
    write_page(root, "vendor/drop.md", frontmatter(), "# Drop\n")
    write_page(root, "raw/poison.md", frontmatter(), "# Poison\n")

    assert by_rule(run_lint(store), hygiene.RULE_ORPHAN) == []


def test_orphan_exclude_globs_are_optional_config(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/drafts/wip.md", frontmatter(), "# WIP\n")
    write_page(root, "wiki/concepts/page.md", frontmatter(), "# Page\n")

    findings = by_rule(run_lint(store, {"lint_orphan_exclude": ["wiki/drafts/**"]}),
                       hygiene.RULE_ORPHAN)

    assert [f["path"] for f in findings] == ["wiki/concepts/page.md"]


# ---------------------------------------------------------------------------
# Findings model, config defaults, CLI rendering
# ---------------------------------------------------------------------------

def test_finding_shape_and_summary(tmp_path):
    root, store = make_store(tmp_path)
    write_page(root, "wiki/concepts/a.md", "title: A\n", "# A\n\n[[ghost]]\n")
    write_page(root, "wiki/concepts/b.md", frontmatter(), "# B\n")

    findings = run_lint(store)
    assert findings
    for finding in findings:
        assert {"rule_id", "severity", "path", "description"} <= set(finding)
        assert finding["severity"] in {"error", "warning", "info"}
        assert finding["description"]

    counts = hygiene.summarize(findings)
    assert counts["error"] == 1
    assert counts["warning"] == 1  # a.md lacks the other required fields
    assert counts["info"] == 2     # neither curated page has a backlink


def test_config_defaults_expose_lint_keys():
    assert cfg.DEFAULTS["lint_required_fields"] == list(hygiene.DEFAULT_REQUIRED_FIELDS)
    assert cfg.DEFAULTS["lint_status_values"] == list(hygiene.DEFAULT_STATUS_VALUES)
    assert cfg.DEFAULTS["lint_orphan_exclude"] == []


def test_cli_lint_renders_rule_blocks_from_findings(tmp_path, monkeypatch, capsys):
    for var in list(cfg._ENV_OVERRIDES) + list(cfg._LEGACY_ENV_OVERRIDES):
        monkeypatch.delenv(var, raising=False)

    root = tmp_path / "vault"
    write_page(root, "wiki/concepts/a.md", frontmatter(), "# Alpha\n\n[[ghost]]\n")
    home = tmp_path / "home"
    home.mkdir()
    (home / "hwiki.json").write_text(json.dumps({
        "wiki_path": str(root),
        "backend": "fts5",
        "index_path": str(home / "index.sqlite"),
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    from hwiki import cli
    cli.wiki_command(SimpleNamespace(wiki_command="lint"))
    out = capsys.readouterr().out

    assert "Dangling wikilinks" in out
    for rule_id, severity, _label in hygiene.RULES:
        assert f"[{severity}] {rule_id}" in out
    headers = [line for line in out.splitlines() if line.strip().startswith("[")]
    assert len(headers) == len(hygiene.RULES)

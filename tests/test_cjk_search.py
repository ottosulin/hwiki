"""CJK (Japanese) queries: FTS5 tokens are ASCII-only, so these used to return nothing."""

from __future__ import annotations

import _hwiki_path  # noqa: F401
import pytest

from hwiki.search import Fts5Backend, build_match_query, extract_cjk_terms
from hwiki.store import WikiStore


@pytest.fixture()
def fts(tmp_path):
    root = tmp_path / "vault"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "wiki" / "weather.md").write_text(
        "# 東京の天気\n\n明日の天気は晴れ。週末は雨の予報。\n", encoding="utf-8")
    (root / "wiki" / "minutes.md").write_text(
        "# 議事録の作成手順\n\n会議の議事録は当日中に共有する。バックアップも取る。\n",
        encoding="utf-8")
    (root / "wiki" / "notes.md").write_text(
        "# Release notes\n\nretention policy for old pages.\n", encoding="utf-8")
    # Untrusted zone: must stay invisible to the CJK path as well.
    (root / "raw" / "clip.md").write_text(
        "# 天気の切り抜き\n\n天気 天気 天気\n", encoding="utf-8")
    backend = Fts5Backend(WikiStore(root, untrusted_dirs=("raw",)), tmp_path / "i.sqlite")
    assert backend.sync()["added"] == 3
    return backend


def _paths(hits):
    return [h.path for h in hits]


def test_cjk_only_query_has_no_fts_tokens():
    # The root cause: nothing for FTS5 to match on.
    assert build_match_query("天気") == ""


@pytest.mark.parametrize("query, expected", [
    ("天気", "wiki/weather.md"),
    ("東京の天気", "wiki/weather.md"),
    ("会議の議事録", "wiki/minutes.md"),
    ("議事録作成手順", "wiki/minutes.md"),   # compound without particles
    ("バックアップ", "wiki/minutes.md"),     # katakana
])
def test_cjk_queries_find_the_page(fts, query, expected):
    hits = fts.search(query, limit=5)
    assert hits and hits[0].path == expected
    assert all(not p.startswith("raw/") for p in _paths(hits))


def test_ascii_queries_unchanged(fts):
    assert _paths(fts.search("retention", limit=5)) == ["wiki/notes.md"]


def test_mixed_query_merges_both(fts):
    paths = _paths(fts.search("retention 天気", limit=5))
    assert "wiki/notes.md" in paths and "wiki/weather.md" in paths


def test_spine_filter_applies_to_cjk(fts):
    assert fts.search("天気", limit=5, spine="no-such-spine") == []


@pytest.mark.parametrize("query, terms", [
    ("東京の天気", ["東京", "天気"]),
    ("書き方", ["書き"]),               # okurigana kept, trailing lone kanji dropped
    ("おすすめ", ["おすすめ"]),          # hiragana only when nothing else is there
    ("議事録作成", ["議事録作成", "議事", "事録", "録作", "作成"]),
    ("hello", []),
])
def test_extract_cjk_terms(query, terms):
    assert extract_cjk_terms(query) == terms

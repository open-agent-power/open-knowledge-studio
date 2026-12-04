from __future__ import annotations

from datetime import UTC, datetime
import math
from pathlib import Path

import pytest

from knowledge_studio import store


def _write_page(path: Path, frontmatter: str, body: str = " Curated wiki body text.") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter.strip()}\n---\n\n{body}\n", encoding="utf-8")


def test_list_wiki_pages_isolates_nested_mutable_fields_across_cache_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    page_path = tmp_path / "wiki" / "computing" / "nested-cache-isolation.md"
    _write_page(
        page_path,
        """
title: Nested Cache Isolation
type: strategy
importance: 0.7
created: 2026-12-01T00:00:00+00:00
tags:
  - original
review:
  lesson: original
  nested:
    items:
      - keep
traces:
  - run_id: run-1
""",
    )

    real_parse = store.parse_wiki_file
    parse_calls = 0

    def counting_parse(path: Path, *, strict: bool = False):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(path, strict=strict)

    monkeypatch.setattr(store, "parse_wiki_file", counting_parse)

    pages = store.list_wiki_pages()
    assert len(pages) == 1
    assert parse_calls == 1

    # Mutate top-level and arbitrarily nested lists/dicts in the returned snapshot.
    pages[0]["tags"].append("POISONED")
    pages[0]["review"]["lesson"] = "POISONED"
    pages[0]["review"]["nested"]["items"].append("POISONED")
    pages[0]["traces"][0]["run_id"] = "POISONED"
    pages[0]["score"] = -999.0
    pages.clear()

    again = store.list_wiki_pages()
    assert parse_calls == 1, "expected cached file parse to be reused when files are unchanged"
    assert len(again) == 1
    assert again[0]["tags"] == ["original"]
    assert again[0]["review"] == {"lesson": "original", "nested": {"items": ["keep"]}}
    assert again[0]["traces"] == [{"run_id": "run-1"}]
    assert again[0]["score"] > 0


@pytest.mark.parametrize(
    "created_yaml",
    [
        '"2026-12-01T12:00:00+00:00"',
        "2026-12-01T12:00:00+00:00",
    ],
)
def test_list_wiki_pages_refreshes_decay_score_across_same_utc_day_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, created_yaml: str
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    page_path = tmp_path / "wiki" / "computing" / "intraday-decay.md"
    _write_page(
        page_path,
        f"""
title: Intraday Decay Boundary
type: strategy
importance: 0.5
created: {created_yaml}
""",
    )

    real_parse = store.parse_wiki_file
    parse_calls = 0

    def counting_parse(path: Path, *, strict: bool = False):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(path, strict=strict)

    monkeypatch.setattr(store, "parse_wiki_file", counting_parse)

    current_now = datetime(2026, 12, 2, 11, 59, 0, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current_now if tz is not None else current_now.replace(tzinfo=None)

    monkeypatch.setattr(store, "datetime", FrozenDatetime)

    before = store.list_wiki_pages()
    assert parse_calls == 1
    assert before[0]["score"] == pytest.approx(0.6, abs=1e-15)

    # Advance 2 minutes within the same UTC calendar date (2026-12-02),
    # crossing the page's exact 24h age boundary (0 days -> 1 day).
    current_now = datetime(2026, 12, 2, 12, 1, 0, tzinfo=UTC)
    expected_after = 0.5 * math.exp(-0.014 * 1) * 1.2

    after = store.list_wiki_pages()
    assert parse_calls == 1, "file parse cache should still hit across clock advance"
    assert after[0]["score"] == pytest.approx(expected_after, abs=1e-15)
    assert after[0]["score"] == pytest.approx(0.5916585265577171, abs=1e-15)


def test_list_wiki_pages_updates_tier_and_ranking_across_same_utc_day_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    # At age 0 days: strategy score = 0.585 * 1.2 = 0.702 ("hot") > concept score = 0.583 * 1.2 = 0.6996 ("warm")
    # At age 1 day:  strategy score = 0.585 * exp(-0.014) * 1.2 ≈ 0.69224 ("warm") < concept score = 0.6996 ("warm")
    _write_page(
        tmp_path / "wiki" / "computing" / "decaying-strategy.md",
        """
title: Decaying Strategy
type: strategy
importance: 0.585
created: 2026-12-01T12:00:00+00:00
""",
    )
    _write_page(
        tmp_path / "wiki" / "computing" / "steady-concept.md",
        """
title: Steady Concept
type: concept
importance: 0.583
created: 2026-12-01T12:00:00+00:00
""",
    )

    current_now = datetime(2026, 12, 2, 11, 59, 0, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current_now if tz is not None else current_now.replace(tzinfo=None)

    monkeypatch.setattr(store, "datetime", FrozenDatetime)

    before = store.list_wiki_pages()
    assert [p["slug"] for p in before] == ["decaying-strategy", "steady-concept"]
    assert before[0]["tier"] == "hot"

    current_now = datetime(2026, 12, 2, 12, 1, 0, tzinfo=UTC)
    after = store.list_wiki_pages()
    assert [p["slug"] for p in after] == ["steady-concept", "decaying-strategy"]
    assert after[1]["tier"] == "warm"


def test_list_wiki_pages_invalidates_on_file_edit_and_reflects_access_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    page_path = tmp_path / "wiki" / "computing" / "mutable-file.md"
    _write_page(
        page_path,
        """
title: Original Title
type: concept
importance: 0.5
created: 2026-12-01T00:00:00+00:00
""",
    )

    real_parse = store.parse_wiki_file
    parse_calls = 0

    def counting_parse(path: Path, *, strict: bool = False):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(path, strict=strict)

    monkeypatch.setattr(store, "parse_wiki_file", counting_parse)

    initial = store.list_wiki_pages()
    assert parse_calls == 1
    assert initial[0]["title"] == "Original Title"
    assert initial[0]["access_count"] == 0

    store.record_access("mutable-file")
    after_access = store.list_wiki_pages()
    assert parse_calls == 1, "record_access should not force YAML re-parse"
    assert after_access[0]["access_count"] == 1
    assert after_access[0]["score"] > initial[0]["score"]

    store._atomic_write(
        page_path,
        "---\ntitle: Updated Title\ntype: concept\nimportance: 0.5\ncreated: 2026-12-01T00:00:00+00:00\n---\n\nBody\n",
    )
    after_edit = store.list_wiki_pages()
    assert parse_calls == 2
    assert after_edit[0]["title"] == "Updated Title"

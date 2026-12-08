"""Tests for wiki create --tag, drafts frontmatter fallback, and Raw Bundle episodic dedup."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from knowledge_studio import cli, store
from knowledge_studio.recall import recall_episodic


def _init_min_kb(kb: Path) -> None:
    for rel in ("wiki", "drafts", "raw", "profiles", "settings", "_meta"):
        (kb / rel).mkdir(parents=True, exist_ok=True)
    (kb / "settings" / "decay.yaml").write_text("decay_rates: {}\n", encoding="utf-8")


def test_wiki_create_supports_repeatable_and_comma_tags(tmp_path: Path, monkeypatch) -> None:
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    monkeypatch.setenv("OKS_ROOT", str(kb))

    res = CliRunner().invoke(
        cli.app,
        [
            "wiki", "create",
            "--title", "Tag Support Page",
            "--area", "computing",
            "--type", "concept",
            "--tag", "python,fts5",
            "-t", "sqlite",
            "--content", "Body with tags.",
        ],
    )
    assert res.exit_code == 0, res.output
    pages = store.list_wiki_pages()
    assert len(pages) == 1
    assert pages[0]["tags"] == "python, fts5, sqlite"


def test_drafts_fallback_to_type_and_area_frontmatter(tmp_path: Path, monkeypatch) -> None:
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    monkeypatch.setenv("OKS_ROOT", str(kb))
    (kb / "drafts/20261208-compat-draft.md").write_text(
        "---\ntitle: Compat Draft\ntype: concept\narea: computing\nstatus: draft\n---\n\nReusable takeaway body.\n",
        encoding="utf-8",
    )

    drafts = store.list_drafts()
    assert len(drafts) == 1
    assert drafts[0]["draft_type"] == "concept"
    assert drafts[0]["draft_area"] == "computing"

    # Promotion still enforces explicit draft_area/draft_type unless human review supplies them.
    with pytest.raises(ValueError):
        store.promote_draft("20261208-compat-draft")

    slug = store.promote_draft("20261208-compat-draft", area="computing", wiki_type="concept")
    page = store.get_wiki_page(slug)
    assert page is not None
    assert page["title"] == "Compat Draft"


def test_recall_episodic_deduplicates_raw_bundle_and_prefers_content_md(
    tmp_path: Path, monkeypatch
) -> None:
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    monkeypatch.setenv("OKS_ROOT", str(kb))
    bundle = kb / "raw/2026/12/08/bundle-cache"
    (bundle / "source").mkdir(parents=True)
    (bundle / "bundle.json").write_text('{"schema_version": "oks-raw-bundle/v0.2"}', encoding="utf-8")
    (bundle / "content.md").write_text("cache avalanche mitigation checklist for mysql", encoding="utf-8")
    (bundle / "source/content.md").write_text("cache avalanche mitigation checklist for mysql", encoding="utf-8")
    (bundle / "evidence.jsonl").write_text(
        json.dumps({"text": "cache avalanche mitigation checklist for mysql"}) + "\n",
        encoding="utf-8",
    )

    hits = recall_episodic("cache avalanche mysql", limit=10)
    assert len(hits) == 1
    assert hits[0]["source_path"].endswith("bundle-cache/content.md")
    assert hits[0]["type"] == "raw"

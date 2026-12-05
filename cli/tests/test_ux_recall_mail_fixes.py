from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from knowledge_studio import cli, recall as recall_mod, store


def test_fts5_extracts_real_body_abstract_and_renders_explain_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "wiki",
            "create",
            "--title",
            "SQLite WAL 并发锁死踩坑",
            "--type",
            "anti-pattern",
            "--area",
            "computing",
            "--importance",
            "0.85",
            "--tags",
            "sqlite,wal",
            "--body",
            "## 故障现象\n多线程并发写入抛出 database is locked。\n\n## 修复方案\n启用 PRAGMA journal_mode=WAL。",
        ],
    )
    assert res.exit_code == 0, res.output

    payload = recall_mod.recall("SQLite 并发锁死", explain=True, search_backend="fts5")
    hits = payload["knowledge"]
    assert len(hits) == 1
    assert "多线程并发写入" in hits[0]["body_preview"]
    assert hits[0]["body_preview"] != hits[0]["title"]
    assert hits[0]["tags"] == "sqlite, wal"
    assert any(r.startswith("bm25:") for r in hits[0]["reasons"])
    assert any(r.startswith("soul-boost:") for r in hits[0]["reasons"])

    cli_res = runner.invoke(cli.app, ["recall", "SQLite 并发锁死", "--explain", "--search-backend", "fts5"])
    assert cli_res.exit_code == 0
    assert "why:" in cli_res.output
    assert "多线程并发写入" in cli_res.output


def test_fts5_goal_boost_matches_goal_domains_and_keywords(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    store.write_wiki_page(
        title="Quasar General Notes",
        content="Quasar scheduling details for transport logistics.",
        wiki_type="concepts",
        area="transport",
        enforce_classification=True,
    )
    store.write_wiki_page(
        title="Quasar Computing Playbook",
        content="Quasar scheduling details for distributed clusters.",
        wiki_type="concepts",
        area="computing",
        enforce_classification=True,
    )
    goals_dir = tmp_path / "profiles" / "goals"
    goals_dir.mkdir(parents=True, exist_ok=True)
    (goals_dir / "active-goal.md").write_text(
        "---\ntitle: Computing Reliability\nslug: comp-rel\ntype: goal\nstatus: active\ndomains: [computing]\nkeywords: [clusters]\n---\nFocus on computing.\n",
        encoding="utf-8",
    )

    hits = recall_mod.recall_knowledge("quasar scheduling details", explain=True, search_backend="fts5")
    assert len(hits) == 2
    assert hits[0]["area"] == "computing"
    assert hits[0]["score_components"]["goal_boosted"] is True
    assert "goal-area:computing" in hits[0]["reasons"]


def test_episodic_recall_deduplicates_committed_raw_bundle_and_zero_dep_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    monkeypatch.setattr("knowledge_studio.ingest_cli._capability_already_installed", lambda _name: False)
    note = tmp_path / "incident.md"
    note.write_text("# 缓存雪崩复盘\n热点 Key 同时过期打穿 MySQL，使用随机 Jitter 修复。\n", encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(cli.app, ["ingest", "run", str(note)])
    assert res.exit_code == 0, res.output

    episodic = recall_mod.recall_episodic("缓存雪崩 MySQL", limit=5)
    assert len(episodic) == 1
    assert episodic[0]["source_path"].endswith("/content.md")


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permission semantics")
def test_atomic_write_preserves_mode_and_avoids_0600_lockout(tmp_path: Path) -> None:
    new_file = tmp_path / "readme.md"
    store._atomic_write(new_file, "hello\n")
    mode = stat.S_IMODE(new_file.stat().st_mode)
    assert mode != 0o600
    assert mode & stat.S_IRGRP

    os.chmod(new_file, 0o640)
    store._atomic_write(new_file, "updated\n")
    assert stat.S_IMODE(new_file.stat().st_mode) == 0o640


def test_cross_workspace_hook_install_and_fs_find_default_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = tmp_path / "kb"
    app_repo = tmp_path / "my-app"
    app_repo.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OKS_ROOT", str(kb))

    runner = CliRunner()
    assert runner.invoke(cli.app, ["init", str(kb), "--no-git"]).exit_code == 0

    hook_res = runner.invoke(
        cli.app,
        ["hook", "install", "--editor", "claude", "--path", str(kb), "--workspace", str(app_repo)],
    )
    assert hook_res.exit_code == 0, hook_res.output
    settings = json.loads((app_repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert "UserPromptSubmit" in settings.get("hooks", {})

    store.write_wiki_page(
        title="Bloom Filter Cache Guard",
        content="Use a bloom filter to block cache penetration.",
        wiki_type="strategies",
        area="computing",
        enforce_classification=True,
    )
    find_res = runner.invoke(cli.app, ["fs", "find", "bloom filter", "--format", "json"])
    assert find_res.exit_code == 0, find_res.output
    assert json.loads(find_res.output)["result"]["matches"]


def test_domain_suggestion_and_legacy_draft_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    runner = CliRunner()
    bad_domain = runner.invoke(
        cli.app,
        ["wiki", "create", "--title", "Python Tip", "--area", "python", "--body", "Use pathlib."],
    )
    assert bad_domain.exit_code != 0
    assert "computing" in bad_domain.output

    draft = tmp_path / "drafts" / "legacy-draft.md"
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text("---\ntitle: Legacy\ntype: strategy\narea: computing\n---\nBody text.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="--area computing --type strategy"):
        store.promote_draft("legacy-draft")


def test_mail_panel_defines_receipt_details_without_post() -> None:
    root = Path(__file__).resolve().parents[2] / "assets" / "mail-web"
    app_js = (root / "app.js").read_text(encoding="utf-8")
    assert "function receiptDetails(" in app_js
    assert "POST" not in app_js
    assert "<form" not in app_js
    assert 'href="/mail"' not in (root / "studio.html").read_text(encoding="utf-8")
    redirect_js = (root / "studio-redirect.js").read_text(encoding="utf-8")
    assert "#tab=learning&view=graph" in redirect_js


def test_plain_preserves_identifier_underscores_and_mail_extracts_heading_titles(
    tmp_path: Path,
) -> None:
    from knowledge_studio import document_metadata, mail, studio
    from knowledge_studio.mail_web import md_to_html

    cleaned = document_metadata.plain("调用 `_extract_abstract` 读取 **source_sha256** 与 _italic_ 说明")
    assert "_extract_abstract" in cleaned
    assert "source_sha256" in cleaned
    assert "italic" in cleaned
    assert "*" not in cleaned

    rendered = md_to_html("详见 [[fts5-abstract-dedup]] 与 [[sqlite-wal|WAL 说明]]。")
    assert '<span class="md-ref" title="fts5-abstract-dedup">fts5-abstract-dedup</span>' in rendered
    assert '<span class="md-ref" title="sqlite-wal">WAL 说明</span>' in rendered

    sent = mail.write_message(
        tmp_path,
        sender="reviewer-agent",
        sender_kind="agent",
        recipients=["human"],
        title="",
        body="# 召回与面板体验初审\n\n核对通过。",
    )
    rel = sent["path"].relative_to(tmp_path).as_posix()
    doc = studio.read_file(tmp_path, rel)
    assert doc["title"] == "召回与面板体验初审"
    catalog = studio.context_catalog(tmp_path)
    mail_entry = next(e for e in catalog["entries"] if e["id"] == "mail:" + sent["message_id"])
    assert mail_entry["title"] == "召回与面板体验初审"
    assert not mail_entry["group"].startswith("thr_")

"""Regression tests for Mainline B (zero-friction plain-text ingest, Obsidian image archiving)
and Mainline C backend (Studio query explain/abstention, VFS L2 HTML render, settings min_score).
"""
from __future__ import annotations

import json
import struct
import threading
import zlib
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import yaml
from typer.testing import CliRunner

from knowledge_studio import cli, ingest_cli, ingest_prepare, mail_web, raw_commit, studio, workspace_worker
from oks_connector import raw_bundle_adapter


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


PNG = (
    b"\x89PNG\r\n\x1a\n"
    + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff"))
    + _png_chunk(b"IEND", b"")
)
PNG_ALT = (
    b"\x89PNG\r\n\x1a\n"
    + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
    + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff\xff\xff\xff\x00\xff\xff\xff\xff\xff\xff"))
    + _png_chunk(b"IEND", b"")
)


def _init_min_kb(root: Path) -> None:
    for d in ("wiki/computing/concepts", "raw", "drafts", "mail", "settings", "profiles/goals"):
        (root / d).mkdir(parents=True, exist_ok=True)


def test_ingest_prepare_and_raw_commit_archive_obsidian_and_standard_images(tmp_path):
    kb = tmp_path / "kb"
    _init_min_kb(kb)

    src_dir = tmp_path / "vault"
    (src_dir / "assets").mkdir(parents=True)
    (src_dir / "assets" / "arch.png").write_bytes(PNG)
    (src_dir / "diagram.png").write_bytes(PNG_ALT)

    raw_note = (
        "# Architecture Note\n\n"
        "See Obsidian image: ![[arch.png|420]]\n\n"
        "See standard image: ![flow](diagram.png)\n\n"
        "```markdown\n"
        "![[code-example-ignored.png]]\n"
        "```\n"
    )
    note_path = src_dir / "arch-note.md"
    note_path.write_text(raw_note, encoding="utf-8")

    prepared = ingest_prepare.prepare_ingest(str(note_path), kb_root=kb)
    assert prepared["text_ready"] is True
    assert prepared["status"] == "complete"
    assert prepared["archived_assets_count"] == 2
    assert prepared["missing_assets"] == []
    # Original source file remains unmodified
    assert note_path.read_text(encoding="utf-8") == raw_note

    manifest_dir = Path(prepared["manifest_dir"])
    archived_md = (manifest_dir / "artifacts" / "content.md").read_text(encoding="utf-8")
    assert "![420](assets/arch.png)" not in archived_md  # size pipe treated as bare alt
    assert "![arch.png](assets/arch.png)" in archived_md
    assert "![flow](assets/diagram.png)" in archived_md
    assert "![[code-example-ignored.png]]" in archived_md

    bundle_out = kb / "raw" / "2026" / "12" / "06" / "arch-bundle"
    commit_result = raw_commit.raw_commit(str(manifest_dir), output=str(bundle_out))
    assert commit_result["status"] == "committed"
    assert (bundle_out / "assets" / "arch.png").read_bytes() == PNG
    assert (bundle_out / "assets" / "diagram.png").read_bytes() == PNG_ALT
    assert "![arch.png](assets/arch.png)" in (bundle_out / "content.md").read_text(encoding="utf-8")


def test_ingest_prepare_marks_missing_obsidian_image_partial(tmp_path):
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    note = tmp_path / "broken.md"
    note.write_text("# Broken\n\n![[does-not-exist.png|200]]\n", encoding="utf-8")

    prepared = ingest_prepare.prepare_ingest(str(note), kb_root=kb)
    assert prepared["status"] == "partial"
    assert prepared["missing_assets"] == ["does-not-exist.png"]


def test_oks_ingest_run_plain_text_fallback_without_markitdown(tmp_path, monkeypatch):
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    monkeypatch.setenv("OKS_ROOT", str(kb))

    src_dir = tmp_path / "notes"
    (src_dir / "assets").mkdir(parents=True)
    (src_dir / "assets" / "snap.png").write_bytes(PNG)
    md_file = src_dir / "secret-note.md"
    # Construct token dynamically to avoid static credential signatures in repo source
    fake_secret = "sk-" + "abcdefghij1234567890klmnop"
    md_file.write_text(
        f"# Plain Ingest\n\napi_key = {fake_secret}\n\n![[snap.png|preview]]\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(ingest_cli, "_capability_already_installed", lambda _cap: False)

    def no_doc_env(_extractor):
        raise RuntimeError("missing document venv")

    monkeypatch.setattr(raw_bundle_adapter, "_extractor_python", no_doc_env)

    result = CliRunner().invoke(cli.app, ["ingest", "run", str(md_file), "--no-progress"])
    assert result.exit_code == 0, result.output

    bundles = [p for p in (kb / "raw").iterdir() if p.is_dir()]
    assert len(bundles) == 1
    bundle = bundles[0]
    content = (bundle / "content.md").read_text(encoding="utf-8")
    assert fake_secret not in content
    assert "***REDACTED***" in content
    assert "![preview](assets/local-media/snap.png)" in content
    assert (bundle / "assets" / "local-media" / "snap.png").read_bytes() == PNG

    quality = json.loads((bundle / "quality-report.json").read_text(encoding="utf-8"))
    assert quality["redaction_count"] >= 1
    assert quality["local_media_count"] == 1
    assert any("脱敏" in w for w in quality["warnings"])


def test_workspace_worker_query_returns_explain_and_abstention(tmp_path, monkeypatch):
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    (kb / "wiki/computing/concepts/20261206-alpha.md").write_text(
        "---\ntitle: Alpha Topic\ntype: concept\narea: computing\nstatus: active\n---\n\nAlpha detailed solution content.\n",
        encoding="utf-8",
    )
    (kb / "wiki/computing/concepts/20261206-beta.md").write_text(
        "---\ntitle: Beta Topic\ntype: concept\narea: computing\nstatus: active\n---\n\nBeta database notes.\n",
        encoding="utf-8",
    )
    (kb / "wiki/computing/concepts/20261206-gamma.md").write_text(
        "---\ntitle: Gamma Topic\ntype: concept\narea: computing\nstatus: active\n---\n\nGamma networking notes.\n",
        encoding="utf-8",
    )
    (kb / "settings/recall.yaml").write_text(
        yaml.safe_dump({"search_backend": "fts5", "recall": {"topn": 5, "floor": 0.0, "min_score": 0.0}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("OKS_ROOT", str(kb))

    res = workspace_worker.dispatch("query", {"query": "Alpha", "limit": 8})
    assert res["knowledge"], "expected matching hit"
    assert "score_components" in res["knowledge"][0]
    assert "score_summary" in res["diagnostics"]

    # High min_score triggers abstention cleanly
    (kb / "settings/recall.yaml").write_text(
        yaml.safe_dump({"search_backend": "fts5", "recall": {"topn": 5, "floor": 0.0, "min_score": 999.0}}),
        encoding="utf-8",
    )
    abstained = workspace_worker.dispatch("query", {"query": "Alpha"})
    assert abstained["knowledge"] == []
    assert abstained["diagnostics"]["abstained"] is True


def test_mail_web_fs_read_render_html_and_settings_min_score(tmp_path):
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    (kb / "raw/media").mkdir(parents=True)
    (kb / "raw/media/chart.png").write_bytes(PNG)
    (kb / "wiki/computing/concepts/demo.md").write_text(
        "---\ntitle: Demo Note\ntype: concept\narea: computing\nstatus: active\n---\n\n## Section\n\n![[../../../raw/media/chart.png|360]]\n",
        encoding="utf-8",
    )

    loaded = studio.settings(kb)
    assert "recall_min_score" in loaded["values"]
    saved = studio.save_settings(
        kb,
        {"values": {"recall_min_score": 11.5}, "expected_sha256": loaded["sha256"]},
    )
    assert saved["values"]["recall_min_score"] == 11.5

    assert "/studio/quick-search.js" in mail_web.FILES
    assert "/studio/date-picker.js" in mail_web.FILES
    server = mail_web.create_server(kb, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        qs = urlencode({
            "operation": "read",
            "uri": "oks://wiki/computing/concepts/demo.md",
            "render": "html",
        })
        with urlopen(f"{base}/api/studio/fs?{qs}", timeout=5) as resp:
            payload = json.load(resp)
        assert "rendered_html" in payload
        assert "/api/mail/knowledge-image?" in payload["rendered_html"]
        assert "content" in payload["result"]
        assert payload["trace"]["output_sha256"]

        # Verify /api/studio/view also renders body_html for dated discuss entries
        (kb / "profiles/discuss/2026/12/06").mkdir(parents=True, exist_ok=True)
        (kb / "profiles/discuss/2026/12/06/topic.md").write_text(
            "# Daily Topic\n\n## Decision\n\nRender cleanly.\n",
            encoding="utf-8",
        )
        view_qs = urlencode({"kind": "discuss", "date": "2026-12-06"})
        with urlopen(f"{base}/api/studio/view?{view_qs}", timeout=5) as resp:
            view_payload = json.load(resp)
        d_file = view_payload["files"]["profiles/discuss/2026/12/06/topic.md"]
        assert "<h3>Decision</h3>" in d_file["body_html"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_studio_scopes_include_body_preview_for_calendar_and_cross_day_history(tmp_path):
    kb = tmp_path / "kb"
    _init_min_kb(kb)
    (kb / "profiles/discuss/2026/12/03").mkdir(parents=True)
    (kb / "profiles/discuss/2026/12/03/arch-tradeoff.md").write_text(
        "# Cache Architecture Tradeoff\n\n## Decision\n\nKeep FTS5 as default and measure with eval compare.\n",
        encoding="utf-8",
    )
    (kb / "profiles/goals/2026/12/05").mkdir(parents=True)
    (kb / "profiles/goals/2026/12/05/release-prep.md").write_text(
        "---\ntype: goal\nstatus: active\n---\n\n# PR Release Prep\n\n- [ ] Verify wheel and sdist assets cleanly.\n",
        encoding="utf-8",
    )
    (kb / "profiles/goals/2026/10/12").mkdir(parents=True)
    (kb / "profiles/goals/2026/10/12/old-done.md").write_text(
        "---\ntype: goal\nstatus: completed\n---\n\n# Completed Milestone\n\nShipped earlier release.\n",
        encoding="utf-8",
    )

    discuss_scopes = studio.scopes(kb, "discuss")
    d_files = [f for s in discuss_scopes["scopes"] for f in s["files"]]
    assert len(d_files) == 1
    assert d_files[0]["date"] == "2026-12-03"
    assert "Keep FTS5 as default" in d_files[0]["preview"]
    assert discuss_scopes["total_count"] == 1
    assert discuss_scopes["truncated"] is False

    goal_scopes = studio.scopes(kb, "goal")
    g_files = [f for s in goal_scopes["scopes"] for f in s["files"]]
    assert len(g_files) == 2
    assert g_files[0]["date"] == "2026-12-05"
    assert g_files[0]["status"] == "active"
    assert g_files[1]["date"] == "2026-10-12"
    assert g_files[1]["status"] == "completed"
    assert "Verify wheel and sdist assets cleanly." in g_files[0]["preview"]

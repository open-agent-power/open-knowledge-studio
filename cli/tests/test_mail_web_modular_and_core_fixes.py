"""Regression tests for mail_web modularization, single-pass memory_status, security redaction, distiller, health, and metrics."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import pytest
import yaml

from knowledge_studio import distiller, health, mail_markdown, mail_views, mail_web, metrics, store
from knowledge_studio.security.redaction import (
    redact_mapping,
    redact_text,
    sanitize_remote_artifact,
)
from knowledge_studio.security.sensitive_fields import REDACTED


def test_security_redaction_extra_patterns_headers_and_tuples() -> None:
    text = "Connecting with tok_custom_9876543210abcdef to endpoint"
    assert "tok_custom_" in redact_text(text)
    redacted = redact_text(text, extra_patterns=[r"tok_custom_[0-9a-f]+"])
    assert "tok_custom_" not in redacted
    assert REDACTED in redacted

    nested_tuple = ({"X-Vendor-Token": "vendor-secret", "safe": "ok"},)
    cleaned_tuple = redact_mapping(nested_tuple, extra_sensitive_headers={"x-vendor-token"})
    assert isinstance(cleaned_tuple, tuple)
    assert cleaned_tuple[0]["X-Vendor-Token"] == REDACTED
    assert cleaned_tuple[0]["safe"] == "ok"

    raw_json = json.dumps({"echo_headers": {"X-Custom-Auth": "secret-val", "Accept": "*/*"}}).encode("utf-8")
    sanitized = json.loads(
        sanitize_remote_artifact(
            raw_json,
            content_type="application/json",
            extra_sensitive_headers={"X-Custom-Auth"},
        )
    )
    assert sanitized["echo_headers"]["X-Custom-Auth"] == REDACTED
    assert sanitized["echo_headers"]["Accept"] == "*/*"


def test_distiller_sanitizes_hierarchical_and_multiword_list_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    wiki = tmp_path / "wiki" / "computing" / "concepts"
    wiki.mkdir(parents=True)
    drafts = tmp_path / "drafts"
    drafts.mkdir(parents=True)

    for idx in range(3):
        fm = yaml.safe_dump(
            {
                "title": f"CI Page {idx}",
                "type": "concept",
                "area": "computing",
                "status": "active",
                "importance": 0.9,
                "confidence": 0.9,
                "tags": ["../ci/cd pipeline", "devops"],
            },
            allow_unicode=True,
            sort_keys=False,
        )
        store._atomic_write(wiki / f"ci-{idx}.md", f"---\n{fm}---\n\nBody {idx}.\n")

    res = distiller.evolve_knowledge()
    assert res["drafts"] == 1
    draft_files = list(drafts.glob("*.md"))
    assert len(draft_files) == 1
    assert draft_files[0].parent == drafts
    assert draft_files[0].name == "ci-cd-pipeline.md"


def test_health_check_body_backlinks_and_scalar_frontmatter_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    wiki = tmp_path / "wiki" / "computing" / "concepts"
    wiki.mkdir(parents=True)
    (tmp_path / "raw").mkdir()
    (tmp_path / "settings").mkdir()

    # Page A relates_to Page B; Page B links back via [[page-a]] in its Markdown body.
    fm_a = yaml.safe_dump(
        {
            "title": "Page A",
            "type": "concept",
            "area": "computing",
            "status": "active",
            "tags": "arch",
            "relationship": "enriches",
            "relates_to": "page-b",
        },
        sort_keys=False,
    )
    fm_b = yaml.safe_dump(
        {
            "title": "Page B",
            "type": "concept",
            "area": "computing",
            "status": "active",
            "tags": "arch",
        },
        sort_keys=False,
    )
    store._atomic_write(wiki / "page-a.md", f"---\n{fm_a}---\n\nEnriches B.\n")
    store._atomic_write(wiki / "page-b.md", f"---\n{fm_b}---\n\nSee [[page-a|Page A]] for details.\n")

    # Scalar YAML frontmatter and scalar recall.yaml must warn cleanly instead of raising AttributeError.
    store._atomic_write(wiki / "scalar-fm.md", "---\njust a string\n---\n\nBody.\n")
    store._atomic_write(tmp_path / "settings" / "recall.yaml", "just-a-scalar\n")

    report = health.run_health_check()
    assert report["summary"]["errors"] == 0
    joined_warnings = "\n".join(report["warnings"])
    assert "does not link back to page-a" not in joined_warnings
    assert "scalar-fm.md" in joined_warnings
    assert "recall.yaml malformed" in joined_warnings


def test_metrics_counts_human_reviewed_at_and_handles_null_confidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    wiki = tmp_path / "wiki" / "computing" / "strategies"
    wiki.mkdir(parents=True)

    fm = yaml.safe_dump(
        {
            "title": "Reviewed Strategy",
            "type": "strategy",
            "area": "computing",
            "status": "active",
            "human_reviewed_at": "2026-12-04T10:00:00+00:00",
            "confidence": None,
        },
        sort_keys=False,
    )
    store._atomic_write(wiki / "reviewed-strategy.md", f"---\n{fm}---\n\nBody.\n")

    report = metrics.get_knowledge_report()
    assert report["value"]["wiki_with_review"] == 1
    assert report["credibility"]["review_coverage"] == 1.0
    assert report["credibility"]["avg_confidence"] == 0.5


def test_mail_web_reexports_single_pass_memory_and_malformed_content_length(tmp_path: Path) -> None:
    assert mail_web.md_to_html is mail_markdown.md_to_html
    assert mail_web.render_wiki_page is mail_markdown.render_wiki_page
    assert mail_web.memory_status is mail_views.memory_status
    assert mail_web.connection_status is mail_views.connection_status

    kb = tmp_path / "kb"
    for d in ("wiki/computing/concepts", "drafts", "mail"):
        (kb / d).mkdir(parents=True)
    for idx in range(4):
        store._atomic_write(
            kb / f"wiki/computing/concepts/item-{idx}.md",
            f"---\ntitle: Item {idx}\ntype: concept\narea: computing\nstatus: active\n---\n\nSummary {idx}.\n",
        )

    with patch.object(store, "parse_wiki_file", wraps=store.parse_wiki_file) as spy:
        snap = mail_web.memory_status(kb)
        assert snap["counts"]["wiki"] == 4
        # Single-pass parsing: each of the 4 files is parsed once, not 3x.
        assert spy.call_count == 4

    server = mail_web.create_server(kb, 0)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    host = f"127.0.0.1:{server.server_port}"
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.putrequest("POST", "/api/workspace/query")
        conn.putheader("Host", host)
        conn.putheader("Origin", f"http://{host}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", "invalid-number")
        conn.endheaders()
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 400
        assert "Content-Length" in payload["error"]
        conn.close()

        conn2 = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn2.request("GET", "/api/mail/overview?limit=999999", headers={"Host": host})
        resp2 = conn2.getresponse()
        assert resp2.status == 200
        conn2.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)

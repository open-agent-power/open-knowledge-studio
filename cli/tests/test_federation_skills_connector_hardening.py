from __future__ import annotations

import email.message
import hashlib
import io
import json
import os
import ssl
import subprocess
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
import yaml

from knowledge_studio import (
    capability_commands,
    draft_review,
    library_vfs,
    linked_git,
    linked_sources,
    mail,
    mail_timeline,
    skill_package,
    skills,
    store,
    task_workflow,
    tasks,
)
from knowledge_studio.vfs import VfsError, VfsResolver, VfsService
from oks_connector import network, validator


def _git_cmd(repo: Path, *args: str) -> str:
    return (
        subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)
        .decode("utf-8")
        .strip()
    )


def _commit_all(repo: Path) -> str:
    _git_cmd(repo, "add", ".")
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    return _git_cmd(repo, "rev-parse", "HEAD")


def test_federated_library_batch_git_reads_and_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    linked_sources._snapshot.cache_clear()
    personal = tmp_path / "personal"
    personal.mkdir()
    (personal / "wiki/computing/concepts").mkdir(parents=True)
    (personal / "wiki/computing/concepts/local-hit.md").write_text(
        "---\ntitle: Local alpha\ntype: concept\narea: computing\nstatus: active\n---\n\nLocal alpha body.\n",
        encoding="utf-8",
    )
    (personal / "wiki/computing/concepts/local-hit-2.md").write_text(
        "---\ntitle: Local alpha two\ntype: concept\narea: computing\nstatus: active\n---\n\nSecond alpha body.\n",
        encoding="utf-8",
    )

    team = tmp_path / "team-oks"
    team.mkdir()
    _git_cmd(team, "init", "-q")
    _git_cmd(team, "remote", "add", "origin", "ssh://git@github.com/org/team-oks.git")
    (team / "wiki").mkdir()
    (team / "wiki/INDEX.md").write_text("# Team Wiki Index\n", encoding="utf-8")
    _commit_all(team)
    assert linked_sources.repository_at(team) == "org/team-oks"

    (team / "settings").mkdir()
    (team / "settings/library.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "layout": "oks", "kind": "team", "repository": "org/team-oks"}),
        encoding="utf-8",
    )
    for idx in range(12):
        # Empty `tags:` (YAML null) must normalize to [] rather than failing validation.
        (team / f"wiki/page-{idx:02d}.md").write_text(
            f"---\nid: p{idx:02d}\ntitle: Federated alpha {idx}\ntype: strategy\ntags:\nhuman_reviewed_at: '2026-12-01T00:00:00Z'\n---\n\nShared alpha strategy {idx}.\n",
            encoding="utf-8",
        )
    _commit_all(team)
    linked_sources.link(personal, "team-oks", team, "org/team-oks")

    linked_sources._snapshot.cache_clear()
    git_calls: list[tuple[str, ...]] = []
    real_git = linked_git._git

    def counting_git(path, *args, **kwargs):
        git_calls.append(tuple(str(a) for a in args))
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(linked_git, "_git", counting_git)
    monkeypatch.setattr(linked_sources, "_git", counting_git)

    cat = linked_sources.catalog(personal)
    assert not cat["warnings"]
    assert len(cat["sources"][0]["entries"]) == 13
    # rev-parse + 1 ls-tree + 2 cat-file --batch (manifest + 13 markdown blobs) = 4 calls total (not 3*14 = 42).
    assert len(git_calls) <= 5

    overview = library_vfs.request(personal, "oks://team/team-oks/wiki/", "overview")
    assert overview["index_uri"] == "oks://team/team-oks/wiki/INDEX.md"

    with pytest.raises(VfsError) as exc_info:
        library_vfs.request(personal, "oks://team/team-oks/", "unknown-op")
    assert exc_info.value.code == "INVALID_ARGUMENT"

    # When local matches already fill max_results, VfsService.find must not scan oks://team/.
    monkeypatch.setattr(
        library_vfs,
        "request",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not scan team VFS when already full")),
    )
    fs = VfsService(VfsResolver(personal))
    found = fs.find("alpha", under="oks://", max_results=1)
    assert len(found["matches"]) == 1
    assert found["truncated"] is True


def test_skills_search_filters_non_skill_wiki_and_entries_single_pass_promotions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = tmp_path / "kb"
    for d in ("wiki", "drafts", "raw", "settings"):
        (kb / d).mkdir(parents=True)
    monkeypatch.setenv("OKS_ROOT", str(kb))

    assert skills._unpack is skill_package._unpack
    assert skills.validate_skill_metadata is skill_package.validate_skill_metadata

    skill_src = tmp_path / "demo-skill"
    skill_src.mkdir()
    (skill_src / "SKILL.md").write_text(
        "---\nname: nebula-router\ndescription: Route nebula packets safely\n---\n\nAlways verify nebula checksums.\n",
        encoding="utf-8",
    )
    imported = skills.import_skill(skill_src, category="networking")
    draft_slug = imported["entry"]["slug"]
    promoted_slug = store.promote_draft(draft_slug)
    assert promoted_slug

    # Add an unreviewed/non-skill note under wiki/skills/ matching the exact same query token.
    non_skill = kb / "wiki/skills/concepts/nebula-plain-note.md"
    non_skill.parent.mkdir(parents=True, exist_ok=True)
    non_skill.write_text(
        "---\ntitle: Nebula plain concept\ntype: concept\narea: skills\nstatus: active\n---\n\nNebula background note without skill metadata.\n",
        encoding="utf-8",
    )

    hits = skills.search("nebula", limit=5)
    assert len(hits) == 1
    assert hits[0]["skill_id"] == "nebula-router"

    # Add 4 ordinary non-skill drafts and 2 new skill drafts; promotions() must run at most once.
    for idx in range(4):
        (kb / f"drafts/ordinary-{idx}.md").write_text(
            f"---\ntitle: Ordinary {idx}\ndraft_type: concept\ndraft_area: computing\n---\n\nBody {idx}.\n",
            encoding="utf-8",
        )
    for idx in range(2):
        sdir = tmp_path / f"extra-skill-{idx}"
        sdir.mkdir()
        (sdir / "SKILL.md").write_text(
            f"---\nname: extra-{idx}\ndescription: Extra {idx}\n---\n\nRun step {idx}.\n",
            encoding="utf-8",
        )
        skills.import_skill(sdir, category="general")

    promo_calls = 0
    real_promotions = draft_review.promotions

    def spy_promotions(root: Path):
        nonlocal promo_calls
        promo_calls += 1
        return real_promotions(root)

    monkeypatch.setattr(draft_review, "promotions", spy_promotions)
    listed = skills.entries(include_drafts=True, root=kb)
    assert len(listed) == 3
    assert promo_calls == 1

    # Verify failed host staging cleans up .oks/skill-staging/<uuid>.
    monkeypatch.setattr(skills.os, "rename", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated rename failure")))
    with pytest.raises(OSError, match="simulated rename failure"):
        skills.load("nebula-router", host="agents")
    staging_root = kb / ".oks/skill-staging"
    assert not staging_root.exists() or list(staging_root.iterdir()) == []


def test_tasks_deterministic_overview_workflow_lazy_scan_and_mail_timeline_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = tmp_path / "kb"
    (kb / "profiles/goals").mkdir(parents=True)
    (kb / "wiki").mkdir(parents=True)
    (kb / "mail").mkdir(parents=True)
    (kb / "profiles/goals/g1.md").write_text(
        "---\ntitle: Goal One\ntype: goal\nstatus: active\n---\n\nDeliver deterministic results.\n",
        encoding="utf-8",
    )
    for idx in range(105):
        tasks.start(kb, f"task-{idx:03d}", "profiles/goals/g1.md", [])

    ov = tasks.overview(kb)
    assert ov["truncated"] is True
    assert len(ov["tasks"]) == 100
    assert ov["tasks"][0]["task_id"] == "task-000"
    assert ov["tasks"][-1]["task_id"] == "task-099"

    # task_workflow.overview: lazy promotions() when no draft_paths, finds codex run past 105 claude runs,
    # and tolerates corrupt YAML draft without crashing.
    runs_dir = kb / ".oks/workflow-runs"
    runs_dir.mkdir(parents=True)
    for idx in range(105):
        (runs_dir / f"claude-{idx:040d}.json").write_text(
            json.dumps({"run_id": f"claude-{idx:040d}", "task_id": "other-task", "status": "working"}),
            encoding="utf-8",
        )
    target_run_id = "codex-" + ("f" * 40)
    (runs_dir / f"{target_run_id}.json").write_text(
        json.dumps(
            {
                "run_id": target_run_id,
                "host": "codex",
                "child_id": "main",
                "task_id": "task-001",
                "phase": "returned",
                "status": "returned",
                "updated_at": "2026-12-04T12:00:00Z",
                "return_events": ["ev1"],
                "artifacts": [],
                "draft_paths": [],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        draft_review,
        "promotions",
        lambda _root: (_ for _ in ()).throw(AssertionError("promotions() must stay lazy when no draft_paths exist")),
    )
    wf_ov = task_workflow.overview(kb, "task-001")
    assert [r["run_id"] for r in wf_ov["runs"]] == [target_run_id]

    # Now attach a corrupt YAML learning draft and verify it increments unreadable_records instead of raising YAMLError.
    monkeypatch.undo()
    bad_draft_rel = "drafts/task-learning-" + ("a" * 28) + ".md"
    (kb / "drafts").mkdir(exist_ok=True)
    (kb / bad_draft_rel).write_text("---\ntitle: [unterminated\n---\nbody\n", encoding="utf-8")
    bad_run_id = "codex-" + ("e" * 40)
    (runs_dir / f"{bad_run_id}.json").write_text(
        json.dumps(
            {
                "run_id": bad_run_id,
                "host": "codex",
                "task_id": "task-001",
                "status": "returned",
                "return_events": ["ev2"],
                "draft_paths": [bad_draft_rel],
            }
        ),
        encoding="utf-8",
    )
    wf_ov2 = task_workflow.overview(kb, "task-001")
    assert wf_ov2["unreadable_records"] == 1
    assert {r["run_id"] for r in wf_ov2["runs"]} == {target_run_id, bad_run_id}

    # mail_timeline: archived / custom delivery states must never raise KeyError or produce empty labels.
    msg = mail.write_message(
        kb,
        sender="writer",
        sender_kind="agent",
        recipients=["reviewer", "auditor"],
        title="Check states",
        body="Body text",
    )
    mid = msg["message_id"]
    monkeypatch.setattr(
        mail_timeline,
        "_delivery_evidence",
        lambda *_a, **_kw: {
            mid: [
                {"peer": "@reviewer", "state": "archived", "steps": []},
                {"peer": "@auditor", "state": "custom_future_state", "steps": []},
            ]
        },
    )
    tl = mail_timeline.timeline_data(kb, viewer="writer")
    chip = tl["nodes"][0]["delivery_chip"]["label"]
    assert "已归档" in chip and "custom_future_state" in chip


def test_connector_fetch_url_error_classification_bundle_traversal_and_capability_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(network, "assert_public_network_target", lambda _url: ["93.184.216.34"])

    class DummyOpener:
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        def open(self, _req, timeout=None):
            raise self._exc

    # 1. HTTP 404 in fetch_url -> NOT_FOUND, retryable=False (not NETWORK_FAILED / retryable=True).
    err_404 = HTTPError("https://example.com/a.pdf", 404, "Not Found", email.message.Message(), io.BytesIO(b"missing"))
    r_404 = network.fetch_url("https://example.com/a.pdf", tmp_path / "a.pdf", opener=DummyOpener(err_404))
    assert r_404["status"] == "failed_final"
    assert r_404["http_status"] == 404
    assert r_404["error"]["code"] == "NOT_FOUND"
    assert r_404["error"]["retryable"] is False

    # 2. HTTP 429 in fetch_url -> RATE_LIMITED, retryable=True, retry_after preserved.
    hdrs = email.message.Message()
    hdrs["Retry-After"] = "15"
    err_429 = HTTPError("https://example.com/b.pdf", 429, "Too Many Requests", hdrs, io.BytesIO(b"slow down"))
    r_429 = network.fetch_url("https://example.com/b.pdf", tmp_path / "b.pdf", opener=DummyOpener(err_429))
    assert r_429["status"] == "failed_retryable"
    assert r_429["error"]["code"] == "RATE_LIMITED"
    assert r_429["retry_after"] == "15"

    # 3. URLError wrapping ssl.SSLError -> TLS_FAILED, retryable=False.
    err_tls = URLError(ssl.SSLError("CERTIFICATE_VERIFY_FAILED"))
    r_tls = network.fetch_url("https://example.com/c.pdf", tmp_path / "c.pdf", opener=DummyOpener(err_tls))
    assert r_tls["status"] == "failed_final"
    assert r_tls["error"]["code"] == "TLS_FAILED"
    assert r_tls["error"]["retryable"] is False

    # 4. Raw Bundle validator must reject ../ traversal, absolute paths, and symlinks escaping bundle/.
    outside = tmp_path / "outside-secret.png"
    outside.write_bytes(b"secret")
    outside_sha = hashlib.sha256(b"secret").hexdigest()

    bundle = tmp_path / "bundle"
    for d in ("source", "assets", "derived"):
        (bundle / d).mkdir(parents=True)
    (bundle / "assets/escape.png").symlink_to(outside)
    (bundle / "raw.md").write_text("# Raw\n", encoding="utf-8")
    (bundle / "content.md").write_text("![leak](../outside-secret.png)\n![sym](assets/escape.png)\n", encoding="utf-8")
    (bundle / "metadata.json").write_text(
        json.dumps({"schema_version": "raw-multimodal/v0.1", "processing_status": "complete"}),
        encoding="utf-8",
    )
    (bundle / "evidence.jsonl").write_text(
        json.dumps({"kind": "image", "method": "ocr", "locator": {"asset": str(outside)}}) + "\n",
        encoding="utf-8",
    )
    (bundle / "quality-report.json").write_text(
        json.dumps(
            {
                "evidence_count": 1,
                "coverage_status": "passed",
                "coverage_checks": {"items": {"expected": 1, "observed": 1, "status": "passed"}},
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (bundle / "processing-runs.jsonl").write_text(json.dumps({"capture_id": "cap-1"}) + "\n", encoding="utf-8")
    (bundle / "bundle.json").write_text(
        json.dumps(
            {
                "schema_version": "raw-multimodal/v0.2",
                "bundle_id": "bundle:cap-1:run-1",
                "capture_id": "cap-1",
                "processing_status": "complete",
                "files": {
                    "manifest": "bundle.json",
                    "content": "content.md",
                    "evidence": "evidence.jsonl",
                    "quality_report": "quality-report.json",
                    "processing_runs": "processing-runs.jsonl",
                    "source_dir": "source/",
                    "assets_dir": "assets/",
                    "derived_dir": "derived/",
                },
                "sources": [
                    {
                        "entity_id": "entity:source:1",
                        "path": "../outside-secret.png",
                        "sha256": outside_sha,
                        "primary_source": True,
                    }
                ],
                "provenance": {
                    "relations": [
                        {"type": "used"},
                        {"type": "wasGeneratedBy"},
                        {"type": "wasDerivedFrom"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    rep = validator.validate_bundle(bundle)
    assert rep["valid"] is False
    joined_errors = "\n".join(rep["errors"])
    assert "../outside-secret.png" in joined_errors
    assert "assets/escape.png" in joined_errors
    assert f"missing source entity: ../outside-secret.png" in joined_errors

    # 5. capability_commands normalizes hyphen/specifier python_package and honors python_import override.
    checks = capability_commands._check_provider_health(
        {
            "id": "custom-yaml-tool",
            "execution": "local",
            "requirements": {"python_package": "pyyaml>=6.0", "python_import": "yaml"},
        }
    )
    py_check = next(c for c in checks if c["type"] == "python_import")
    assert py_check["available"] is True
    assert py_check["name"] == "pyyaml"


def test_validator_atomic_write_respects_umask_without_mutating_global_state(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX umask semantics are not available on Windows")
    target = tmp_path / "private.json"
    previous = os.umask(0o077)
    try:
        validator._atomic_write_text(target, "{\"private\": true}\n")
        observed = os.umask(0o077)
        os.umask(observed)
    finally:
        os.umask(previous)
    assert observed == 0o077
    assert target.stat().st_mode & 0o777 == 0o600

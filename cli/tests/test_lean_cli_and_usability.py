"""Regression tests for lean CLI, readable zero-sidecar overview, recall abstention, and EmbeddingBackend hardening."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner


def _make_kb(root: Path) -> None:
    for rel in (
        "wiki/computing/concepts",
        "wiki/computing/strategies",
        "drafts",
        "raw",
        "profiles/goals",
        "settings",
        "mail/inbox",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "settings" / "recall.yaml").write_text(
        "search_backend: fts5\nrecall:\n  floor: 0.0\n  minlen: 1\n",
        encoding="utf-8",
    )


def _snapshot(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


# ── 1. Lean CLI & Help Hierarchy ────────────────────────────────────


def test_cli_help_renders_focused_panels_in_order():
    from knowledge_studio import cli

    result = CliRunner().invoke(cli.app, ["--help"])
    assert result.exit_code == 0

    pos_core = result.stdout.find("Core Loop")
    pos_maint = result.stdout.find("Maintenance & Quality")
    pos_collab = result.stdout.find("Collaboration & Advanced")
    assert 0 <= pos_core < pos_maint < pos_collab

    for core_cmd in ("init", "ingest", "recall", "drafts", "wiki", "fs", "status"):
        assert core_cmd in result.stdout


def test_importing_cli_skips_heavy_optional_modules():
    cli_pkg_root = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-c",
            (
                "import sys, knowledge_studio.cli; "
                "loaded = [m for m in ('rich.markdown', 'pygments', 'knowledge_studio.daily_learning') if m in sys.modules]; "
                "print(','.join(loaded))"
            ),
        ],
        env={**os.environ, "PYTHONPATH": cli_pkg_root},
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == ""


# ── 2. Zero-Sidecar VFS Overview & Table Formatting ─────────────────


def test_vfs_overview_surfaces_fts5_summaries_without_mutating_files(tmp_path):
    from knowledge_studio.search.fts5 import FTS5Backend
    from knowledge_studio.vfs import VfsResolver, VfsService

    _make_kb(tmp_path)
    page_path = tmp_path / "wiki/computing/concepts/20260901-fts-notes.md"
    page_path.write_text(
        "---\n"
        "slug: 20260901-fts-notes\n"
        "title: \"FTS5 Indexing Notes\"\n"
        "abstract: \"Fast local full-text retrieval without external vector servers.\"\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "---\n\n"
        "# FTS5 Indexing Notes\n\nBody details.\n",
        encoding="utf-8",
    )

    backend = FTS5Backend(root=str(tmp_path))
    backend.index([
        {
            "slug": "20260901-fts-notes",
            "title": "FTS5 Indexing Notes",
            "abstract": "Fast local full-text retrieval without external vector servers.",
            "body": "Body details.",
            "tags": ["fts5"],
            "status": "active",
            "area": "computing",
            "type": "concept",
            "archived": False,
        }
    ])
    backend.close()

    before = _snapshot(tmp_path)
    overview = VfsService(VfsResolver(tmp_path)).overview("oks://wiki/computing/concepts/")
    after = _snapshot(tmp_path)

    assert before == after
    assert not (tmp_path / ".oks/fts5.db-wal").exists()
    assert not (tmp_path / ".oks/fts5.db-shm").exists()
    assert len(overview["files"]) == 1
    entry = overview["files"][0]
    assert entry["title"] == "FTS5 Indexing Notes"
    assert entry["abstract"] == "Fast local full-text retrieval without external vector servers."


def test_vfs_overview_markdown_fallback_and_cli_table(tmp_path, monkeypatch):
    from knowledge_studio import cli
    from knowledge_studio.vfs import VfsResolver, VfsService

    _make_kb(tmp_path)
    (tmp_path / "wiki/computing/concepts/20260902-plain-md.md").write_text(
        "# Plain Heading Title\n\nFirst concise body paragraph line.\n",
        encoding="utf-8",
    )
    (tmp_path / "drafts/20260902-draft-item.md").write_text(
        "---\ntitle: 'Pending Draft Title'\n---\n\nDraft abstract preview.\n",
        encoding="utf-8",
    )

    before = _snapshot(tmp_path)
    wiki_overview = VfsService(VfsResolver(tmp_path)).overview("oks://wiki/computing/concepts/")
    draft_overview = VfsService(VfsResolver(tmp_path)).overview("oks://drafts/")
    assert _snapshot(tmp_path) == before

    assert wiki_overview["files"][0]["title"] == "Plain Heading Title"
    assert wiki_overview["files"][0]["abstract"] == "First concise body paragraph line."
    assert draft_overview["files"][0]["title"] == "Pending Draft Title"
    assert draft_overview["files"][0]["abstract"] == "Draft abstract preview."

    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "220")
    cli_res = CliRunner().invoke(cli.app, ["fs", "overview", "oks://wiki/computing/concepts/"])
    assert cli_res.exit_code == 0
    normalized_out = " ".join(cli_res.stdout.split())
    assert "Files" in normalized_out
    assert "Plain Heading" in normalized_out
    assert "Title" in normalized_out
    assert "First concise" in normalized_out
    assert "[{'name'" not in cli_res.stdout


# ── 3. Unified Recall Noise Floor & Abstention Telemetry ────────────


def test_recall_min_score_and_cli_floor_abstention(tmp_path, monkeypatch):
    from knowledge_studio import cli
    from knowledge_studio.recall import recall

    _make_kb(tmp_path)
    (tmp_path / "wiki/computing/strategies/20260901-sqlite-wal.md").write_text(
        "---\n"
        "slug: 20260901-sqlite-wal\n"
        "title: SQLite WAL Locking Strategy\n"
        "type: strategy\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.8\n"
        "---\n\nUse WAL mode and busy_timeout to handle concurrent SQLite readers cleanly.\n",
        encoding="utf-8",
    )
    (tmp_path / "wiki/computing/concepts/20260901-unrelated-cache.md").write_text(
        "---\n"
        "slug: 20260901-unrelated-cache\n"
        "title: Caching Overview\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.6\n"
        "---\n\nLRU cache eviction policies for memory-bounded key-value stores.\n",
        encoding="utf-8",
    )
    (tmp_path / "wiki/computing/concepts/20260901-unrelated-queue.md").write_text(
        "---\n"
        "slug: 20260901-unrelated-queue\n"
        "title: Message Queue Notes\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.5\n"
        "---\n\nDead-letter topics and consumer backoff scheduling.\n",
        encoding="utf-8",
    )
    (tmp_path / "raw/note.md").write_text(
        "# Raw Note\n\nSQLite WAL note mentioning busy_timeout.\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    baseline = recall("SQLite WAL", limit=5)
    assert len(baseline["knowledge"]) == 1
    assert len(baseline["episodic"]) >= 1
    top_rel = float(baseline["knowledge"][0]["relevance"])

    abstained = recall("SQLite WAL", limit=5, min_score=top_rel + 100.0)
    assert abstained["knowledge"] == []
    assert abstained["episodic"] == []
    assert abstained["diagnostics"]["min_score"] == top_rel + 100.0
    assert abstained["diagnostics"]["abstained"] is True
    assert abstained["diagnostics"]["filtered"]["below_min_score"] == 1

    with pytest.raises(ValueError, match="non-negative finite"):
        recall("SQLite WAL", min_score=-0.5)

    cli_res = CliRunner().invoke(
        cli.app,
        [
            "recall",
            "SQLite WAL",
            "--floor",
            str(top_rel + 100.0),
            "--format",
            "json",
            "--explain",
        ],
    )
    assert cli_res.exit_code == 0
    payload = json.loads(cli_res.stdout)
    assert payload["knowledge"] == []
    assert payload["episodic"] == []
    assert payload["diagnostics"]["abstained"] is True

    bad_cli = CliRunner().invoke(cli.app, ["recall", "SQLite WAL", "--floor", "-1"])
    assert bad_cli.exit_code == 2


def test_run_evaluation_min_score_improves_unanswerable_abstention(tmp_path, monkeypatch):
    from knowledge_studio.evaluation import compare_runs, run_evaluation

    _make_kb(tmp_path)
    (tmp_path / "wiki/computing/strategies/20260901-sqlite-wal.md").write_text(
        "---\n"
        "slug: 20260901-sqlite-wal\n"
        "title: SQLite WAL Locking Strategy\n"
        "type: strategy\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.8\n"
        "---\n\nSQLite WAL mode and busy_timeout avoid locking errors on concurrent reads.\n",
        encoding="utf-8",
    )
    (tmp_path / "wiki/computing/concepts/20260901-unrelated-cache.md").write_text(
        "---\n"
        "slug: 20260901-unrelated-cache\n"
        "title: Caching Overview\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.4\n"
        "---\n\nGeneric notes about concurrency and latency.\n",
        encoding="utf-8",
    )

    dataset_path = tmp_path / "eval-v2.yaml"
    dataset = {
        "schema_version": "recall-case/v2",
        "dataset_id": "lean-abstention-smoke",
        "version": "1",
        "provenance": {
            "origin": "Synthetic unit test fixture",
            "license": "CC0-1.0",
            "annotation": "Deterministic labels for min_score abstention test",
        },
        "assets": {
            "20260901-sqlite-wal": {
                "asset_id": "sqlite-wal",
                "version": "1",
                "source_group": "g1",
                "user_scope": "alice",
                "available_at": "2026-01-01T00:00:00Z",
            },
            "20260901-unrelated-cache": {
                "asset_id": "unrelated-cache",
                "version": "1",
                "source_group": "g1",
                "user_scope": "alice",
                "available_at": "2026-01-01T00:00:00Z",
            },
        },
        "cases": [
            {
                "case_id": "c-ans",
                "query": "SQLite WAL busy_timeout",
                "relevant": ["20260901-sqlite-wal"],
                "forbidden": [],
                "answerability": "answerable",
                "user_scope": "alice",
                "as_of": "2026-09-10T00:00:00Z",
                "split": "test",
                "source_group": "g1",
                "expected_versions": {"sqlite-wal": "1"},
            },
            {
                "case_id": "c-unans",
                "query": "SQLite quantum cryptography",
                "relevant": [],
                "forbidden": [],
                "answerability": "unanswerable",
                "user_scope": "alice",
                "as_of": "2026-09-10T00:00:00Z",
                "split": "test",
                "source_group": "g1",
                "expected_versions": {},
            },
        ],
    }
    dataset_path.write_text(yaml.safe_dump(dataset, sort_keys=False), encoding="utf-8")

    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    # Discover boundary between weak false positive on c-unans and strong hit on c-ans.
    base_run = run_evaluation(
        dataset_path, tmp_path / "records/base.json", search_backend="fts5"
    )
    assert base_run["metrics"]["recall_at_1"] == 1
    assert base_run["metrics"]["abstention_correct"] == 0

    from knowledge_studio.recall import recall_knowledge

    ans_rel = recall_knowledge("SQLite WAL busy_timeout", search_backend="fts5", goal="none")[0]["relevance"]
    unans_rel = recall_knowledge("SQLite quantum cryptography", search_backend="fts5", goal="none")[0]["relevance"]
    assert ans_rel > unans_rel
    cutoff = (ans_rel + unans_rel) / 2.0

    tuned_run = run_evaluation(
        dataset_path, tmp_path / "records/tuned.json", search_backend="fts5", min_score=cutoff
    )
    assert tuned_run["metrics"]["recall_at_1"] == 1
    assert tuned_run["metrics"]["abstention_correct"] == 1

    diff = compare_runs(
        tmp_path / "records/base.json",
        tmp_path / "records/tuned.json",
        vary=("parameters",),
    )
    assert diff["deltas"]["abstention_correct"] == 1


# ── 4. Hardened EmbeddingBackend Persistence, Pruning & Scoping ─────


def _install_fake_numpy(monkeypatch):
    class _FakeArray:
        def __init__(self, rows):
            self._rows = [list(r) if isinstance(r, (list, tuple)) else r for r in rows]

        @property
        def ndim(self):
            return 2 if self._rows and isinstance(self._rows[0], list) else 1

        def __len__(self):
            return len(self._rows)

        def __getitem__(self, idx):
            if isinstance(idx, list):
                return _FakeArray([self._rows[i] for i in idx])
            return self._rows[idx]

        def __setitem__(self, idx, val):
            self._rows[idx] = list(val)

        def __matmul__(self, vec):
            v = vec._rows if isinstance(vec, _FakeArray) else list(vec)
            return [sum(float(a) * float(b) for a, b in zip(row, v)) for row in self._rows]

        def tolist(self):
            return list(self._rows)

    class _FakeNpz:
        def __init__(self, payload):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __getitem__(self, key):
            return _FakeArray(self._payload[key])

    fake_np = types.ModuleType("numpy")
    fake_np.float32 = float
    fake_np.load_calls = []

    def asarray(val, dtype=None):
        if isinstance(val, _FakeArray):
            return val
        return _FakeArray(val)

    def array(val, dtype=None):
        return _FakeArray(val)

    def stack(items, axis=0):
        return _FakeArray([x._rows if isinstance(x, _FakeArray) else list(x) for x in items])

    def vstack(items):
        rows = []
        for item in items:
            raw = item._rows if isinstance(item, _FakeArray) else list(item)
            if raw and isinstance(raw[0], list):
                rows.extend(raw)
            else:
                rows.append(raw)
        return _FakeArray(rows)

    def savez(handle, **arrays):
        payload = {k: (v.tolist() if hasattr(v, "tolist") else v) for k, v in arrays.items()}
        handle.write(json.dumps(payload).encode("utf-8"))

    def load(path, allow_pickle=False):
        fake_np.load_calls.append(allow_pickle)
        assert allow_pickle is False
        text = Path(path).read_text(encoding="utf-8")
        return _FakeNpz(json.loads(text))

    fake_np.asarray = asarray
    fake_np.array = array
    fake_np.stack = stack
    fake_np.vstack = vstack
    fake_np.savez = savez
    fake_np.load = load
    monkeypatch.setitem(sys.modules, "numpy", fake_np)
    return fake_np


class _StubModel:
    def encode(self, texts, normalize_embeddings=True, show_progress_bar=False):
        out = []
        for text in texts:
            if "wal" in text.lower():
                out.append([1.0, 0.0])
            elif "fts" in text.lower():
                out.append([0.0, 1.0])
            else:
                out.append([0.7, 0.7])
        return out


def test_embedding_backend_atomic_persist_prunes_ghosts_and_scopes_root(tmp_path, monkeypatch):
    from oks_connector.search.embedding import EmbeddingBackend

    fake_np = _install_fake_numpy(monkeypatch)
    kb_a = tmp_path / "kb-a"
    kb_b = tmp_path / "kb-b"
    _make_kb(kb_a)
    _make_kb(kb_b)

    (kb_a / "wiki/computing/concepts/20260901-wal.md").write_text(
        "---\nslug: computing/20260901-wal\ntitle: WAL\ntype: concept\narea: computing\nstatus: active\n---\n\nwal body\n",
        encoding="utf-8",
    )
    (kb_a / "wiki/computing/concepts/20260901-fts.md").write_text(
        "---\nslug: computing/20260901-fts\ntitle: FTS\ntype: concept\narea: computing\nstatus: active\n---\n\nfts body\n",
        encoding="utf-8",
    )
    (kb_a / "wiki/computing/concepts/20260901-dropped.md").write_text(
        "---\nslug: computing/20260901-dropped\ntitle: Dropped\ntype: concept\narea: computing\nstatus: dropped\n---\n\ndropped body\n",
        encoding="utf-8",
    )
    (kb_b / "wiki/computing/concepts/20260901-wrong-root.md").write_text(
        "---\nslug: computing/20260901-wrong-root\ntitle: Wrong Root\ntype: concept\narea: computing\nstatus: active\n---\n\nwal wrong\n",
        encoding="utf-8",
    )

    # Point OKS_ROOT at kb-b to verify EmbeddingBackend(root=kb_a) ignores it.
    monkeypatch.setenv("OKS_ROOT", str(kb_b))
    backend = EmbeddingBackend(root=str(kb_a))
    backend._model = _StubModel()

    hits = backend.search("wal", limit=5)
    assert [h.slug for h in hits] == ["20260901-wal", "20260901-fts"]
    assert (kb_a / ".oks/embeddings.npz").is_file()
    assert not list((kb_a / ".oks").glob(".embeddings-*.npz"))

    # Cold instance must reload persisted index safely with allow_pickle=False.
    cold = EmbeddingBackend(root=str(kb_a))
    cold._model = _StubModel()
    cold_hits = cold.search("fts", limit=1)
    assert cold_hits[0].slug == "20260901-fts"
    assert fake_np.load_calls and all(flag is False for flag in fake_np.load_calls)

    # complete=True prunes removed pages and removes the persisted file when empty.
    cold.index(
        [{"slug": "20260901-wal", "title": "WAL", "body": "wal body", "tags": []}],
        complete=True,
    )
    assert cold._slugs == ["20260901-wal"]

    cold.index([], complete=True)
    assert cold._slugs == []
    assert cold._vectors is None
    assert not (kb_a / ".oks/embeddings.npz").exists()

    # Corrupt / legacy-pickled file degrades safely without crashing.
    (kb_a / ".oks/embeddings.npz").write_text("not-valid-json", encoding="utf-8")
    cold._load_persisted()
    assert cold._slugs == []
    assert cold._vectors is None


def test_fts5_index_extracts_body_abstract_instead_of_repeating_title(tmp_path):
    from knowledge_studio.search.fts5 import FTS5Backend
    from knowledge_studio.vfs import VfsResolver, VfsService

    _make_kb(tmp_path)
    title = "Unique Title Line"
    body_para = "Distinct first body paragraph summarizing sqlite indexing."
    page_path = tmp_path / "wiki/computing/concepts/20260903-no-front-abstract.md"
    page_path.write_text(
        f"---\nslug: 20260903-no-front-abstract\ntitle: \"{title}\"\ntype: concept\narea: computing\nstatus: active\n---\n\n# {title}\n\n{body_para}\n",
        encoding="utf-8",
    )

    backend = FTS5Backend(root=str(tmp_path))
    backend.index([
        {
            "slug": "20260903-no-front-abstract",
            "title": title,
            "body": f"# {title}\n\n{body_para}\n",
            "tags": ["fts5"],
            "status": "active",
            "area": "computing",
            "type": "concept",
            "archived": False,
        }
    ])
    backend.close()

    before = _snapshot(tmp_path)
    overview = VfsService(VfsResolver(tmp_path)).overview("oks://wiki/computing/concepts/")
    assert _snapshot(tmp_path) == before

    assert len(overview["files"]) == 1
    entry = overview["files"][0]
    assert entry["title"] == title
    assert entry["abstract"] == body_para
    assert entry["abstract"] != entry["title"]


def test_vfs_overview_falls_back_when_legacy_fts5_abstract_equals_title(tmp_path):
    from knowledge_studio.search.fts5 import FTS5Backend
    from knowledge_studio.vfs import VfsResolver, VfsService

    _make_kb(tmp_path)
    title = "Legacy Indexed Heading"
    body_para = "Recovered body summary from disk without writing sidecars."
    slug = "20260903-legacy-db"
    page_path = tmp_path / f"wiki/computing/concepts/{slug}.md"
    page_path.write_text(
        f"---\nslug: {slug}\ntitle: \"{title}\"\ntype: concept\narea: computing\nstatus: active\n---\n\n# {title}\n\n{body_para}\n",
        encoding="utf-8",
    )

    backend = FTS5Backend(root=str(tmp_path))
    backend.index([
        {
            "slug": slug,
            "title": title,
            "body": f"# {title}\n\n{body_para}\n",
            "tags": ["fts5"],
            "status": "active",
            "area": "computing",
            "type": "concept",
            "archived": False,
        }
    ])
    backend.close()

    # Simulate an older .oks/fts5.db where pages.abstract repeated pages.title.
    conn = sqlite3.connect(str(tmp_path / ".oks/fts5.db"))
    conn.execute("UPDATE pages SET abstract = title WHERE slug = ?", (slug,))
    conn.commit()
    conn.close()

    before = _snapshot(tmp_path)
    overview = VfsService(VfsResolver(tmp_path)).overview("oks://wiki/computing/concepts/")
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / ".oks/fts5.db-wal").exists()
    assert not (tmp_path / ".oks/fts5.db-shm").exists()

    entry = overview["files"][0]
    assert entry["title"] == title
    assert entry["abstract"] == body_para


def test_fts5_slug_keywords_boost_generic_titles_without_date_noise(tmp_path):
    from knowledge_studio.search.fts5 import FTS5Backend, _slug_keywords

    assert _slug_keywords("20260901-docs-recall-evaluation", "Recall") == "docs evaluation"
    assert _slug_keywords("20260901-2026-07-vending-ops", "Overview") == "vending ops"

    backend = FTS5Backend(root=str(tmp_path))
    if not backend._use_fts5:
        backend.close()
        pytest.skip("SQLite has no FTS5 support")

    backend.index([
        {
            "slug": "20260901-live-index",
            "title": "Workspace Live Index",
            "body": "Contains pointers to zephyr-telemetry and many other project notes.",
            "tags": [],
            "status": "active",
            "area": "computing",
            "type": "concept",
            "archived": False,
        },
        {
            "slug": "20260901-zephyr-telemetry-ops",
            "title": "Project Overview",
            "body": "Architecture guide for sensor ingestion and alert pipelines.",
            "tags": [],
            "status": "active",
            "area": "computing",
            "type": "concept",
            "archived": False,
        },
    ])

    hits = backend.search("zephyr telemetry ops", limit=2)
    backend.close()
    assert hits and hits[0].slug == "20260901-zephyr-telemetry-ops"


def test_recall_explain_reports_score_summary_and_abstention_details(tmp_path, monkeypatch):
    from knowledge_studio import cli

    _make_kb(tmp_path)
    (tmp_path / "wiki/computing/strategies/20260901-sqlite-wal.md").write_text(
        "---\n"
        "slug: 20260901-sqlite-wal\n"
        "title: SQLite WAL Locking Strategy\n"
        "type: strategy\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.8\n"
        "---\n\nUse WAL mode and busy_timeout to handle concurrent SQLite readers cleanly.\n",
        encoding="utf-8",
    )
    (tmp_path / "wiki/computing/concepts/20260901-unrelated-cache.md").write_text(
        "---\n"
        "slug: 20260901-unrelated-cache\n"
        "title: Caching Overview\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.6\n"
        "---\n\nLRU cache eviction policies for memory-bounded key-value stores.\n",
        encoding="utf-8",
    )
    (tmp_path / "wiki/computing/concepts/20260901-unrelated-queue.md").write_text(
        "---\n"
        "slug: 20260901-unrelated-queue\n"
        "title: Message Queue Notes\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "importance: 0.5\n"
        "---\n\nDead-letter topics and consumer backoff scheduling.\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "220")

    json_res = CliRunner().invoke(
        cli.app,
        ["recall", "SQLite WAL", "--explain", "--format", "json"],
    )
    assert json_res.exit_code == 0
    payload = json.loads(json_res.stdout)
    summary = payload["diagnostics"]["score_summary"]
    assert summary["backend"] == "fts5"
    assert summary["score_scale"] == "bm25_unbounded"
    assert summary["min_score"] == 0.0
    assert summary["candidate_count"] == 1
    assert summary["kept_count"] == 1
    assert summary["top_score"] > 0
    assert summary["min_kept_score"] == summary["top_score"]
    assert summary["max_dropped_score"] is None

    text_res = CliRunner().invoke(cli.app, ["recall", "SQLite WAL", "--explain"])
    assert text_res.exit_code == 0
    normalized_text = " ".join(text_res.stdout.split())
    assert "Explain: backend=fts5 (bm25_unbounded)" in normalized_text
    assert "kept=1/1" in normalized_text
    assert "calibrate --floor / recall.min_score" in normalized_text

    floor_val = round(float(summary["top_score"]) + 100.0, 2)
    abstained_res = CliRunner().invoke(
        cli.app,
        ["recall", "SQLite WAL", "--floor", str(floor_val), "--explain"],
    )
    assert abstained_res.exit_code == 0
    normalized_abstained = " ".join(abstained_res.stdout.split())
    assert f"Abstained: all candidates scored below min_score ({floor_val})." in normalized_abstained
    assert f"max_dropped={summary['top_score']}" in normalized_abstained
    assert "abstained=true" in normalized_abstained
    assert "calibrate --floor" not in normalized_abstained


def test_packaged_recall_yaml_documents_min_score_and_stays_in_sync():
    repo_root = Path(__file__).resolve().parents[2]
    src_yaml = repo_root / "assets/settings/recall.yaml"
    pkg_yaml = repo_root / "cli/knowledge_studio/_assets/settings/recall.yaml"
    assert src_yaml.read_text(encoding="utf-8") == pkg_yaml.read_text(encoding="utf-8")
    loaded = yaml.safe_load(src_yaml.read_text(encoding="utf-8"))
    assert loaded["recall"]["min_score"] == 0.0


def test_fts5_recall_lazy_loads_only_hits_and_applies_goal_boost(tmp_path, monkeypatch):
    from knowledge_studio import store
    from knowledge_studio.recall import recall_knowledge
    from knowledge_studio.search.fts5 import FTS5Backend

    _make_kb(tmp_path)
    (tmp_path / "wiki/computing/concepts/20260901-target-cache.md").write_text(
        "---\n"
        "slug: 20260901-target-cache\n"
        "title: Cache Strategy\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "---\n\nCache eviction policy with redis fallback.\n",
        encoding="utf-8",
    )
    (tmp_path / "wiki/computing/concepts/20260901-goal-match.md").write_text(
        "---\n"
        "slug: 20260901-goal-match\n"
        "title: Telemetry Alert Guide\n"
        "type: concept\n"
        "area: ops\n"
        "status: active\n"
        "tags: [prometheus, alerting]\n"
        "---\n\nCache eviction check for telemetry workers.\n",
        encoding="utf-8",
    )
    for i in range(6):
        (tmp_path / f"wiki/computing/concepts/20260901-unrelated-{i}.md").write_text(
            f"---\nslug: 20260901-unrelated-{i}\ntitle: Unrelated {i}\ntype: concept\narea: computing\nstatus: active\n---\n\nUnrelated topic {i}.\n",
            encoding="utf-8",
        )
    (tmp_path / "profiles/goals/active-ops.md").write_text(
        "---\nslug: active-ops\ntitle: Ops Goal\ntype: goal\nstatus: active\npriority: 1\n"
        "domains: [ops]\nkeywords: [prometheus]\n---\n\nFocus on ops telemetry.\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    # Pre-warm FTS5 index so the test measures lazy recall I/O cleanly.
    backend = FTS5Backend(root=str(tmp_path))
    backend.search("warm", limit=1)
    backend.close()

    parsed_files: list[str] = []
    orig_parse = store.parse_wiki_file

    def tracked_parse(path, **kwargs):
        parsed_files.append(Path(path).stem)
        return orig_parse(path, **kwargs)

    monkeypatch.setattr(store, "parse_wiki_file", tracked_parse)
    hits = recall_knowledge("Cache eviction", limit=2, goal="active", search_backend="fts5")

    assert len(hits) == 2
    # Goal boost matches area/keywords ('ops'/'prometheus') and lifts goal-match first.
    assert hits[0]["slug"] == "20260901-goal-match"
    # On-demand loader touched only the returned hit slugs, skipping unrelated wiki pages.
    wiki_parsed = {s for s in parsed_files if s != "active-ops"}
    assert wiki_parsed == {"20260901-target-cache", "20260901-goal-match"}


def test_fts5_small_corpus_zero_bm25_uses_positive_floor(tmp_path, monkeypatch):
    from knowledge_studio.recall import recall_knowledge

    _make_kb(tmp_path)
    (tmp_path / "wiki/computing/concepts/20260901-solo.md").write_text(
        "---\n"
        "slug: 20260901-solo\n"
        "title: Solo SQLite Note\n"
        "type: concept\n"
        "area: computing\n"
        "status: active\n"
        "---\n\nSQLite WAL solo corpus check.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OKS_ROOT", str(tmp_path))
    hits = recall_knowledge("SQLite WAL", limit=5, search_backend="fts5")
    assert len(hits) == 1
    assert hits[0]["relevance"] >= 0.1
    assert hits[0]["score_components"]["small_corpus_floor"] is True

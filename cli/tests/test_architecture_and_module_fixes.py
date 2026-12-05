"""Regression tests for architecture isolation, atomic persistence, SQLite lifecycle, and cross-platform fixes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from knowledge_studio import (
    cli,
    config,
    hooks,
    store,
    studio_evaluation,
    studio_history,
    studio_libraries,
    workspace,
)
from knowledge_studio.mail_web import create_server
from knowledge_studio.search.fts5 import FTS5Backend
from knowledge_studio.search.fusion import FusionBackend


def _init_kb(root: Path) -> Path:
    for rel in ("wiki/computing/strategies", "wiki/computing/concepts", "mail", "profiles/goals", "drafts", "settings"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    return root.resolve()


def test_metrics_html_cross_platform_headless_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _init_kb(tmp_path / "kb")
    (kb / "wiki/computing/concepts/alpha.md").write_text(
        "---\ntitle: Alpha 中文指标\ntype: concept\narea: computing\nstatus: active\n---\n\n正文 — dash.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OKS_ROOT", str(kb))
    # Never mutate global sys.platform on macOS (breaks stdlib _sysconfigdata__linux_darwin).
    monkeypatch.setattr(cli.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("viewer unavailable")),
    )

    res = CliRunner().invoke(cli.app, ["metrics", "--html"])
    assert res.exit_code == 0, res.output
    out_file = kb / ".oks" / "metrics.html"
    assert out_file.is_file()
    html_content = out_file.read_text(encoding="utf-8")
    assert "OKS 使用记录" in html_content
    assert "<td>1</td>" in html_content
    assert cli._open_in_system_viewer(out_file, platform="linux", os_name="posix") is False
    assert cli._open_in_system_viewer(out_file, platform="darwin", os_name="posix") is False


def test_kb_root_context_and_workspace_invoke_thread_isolation_and_goal_boost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb_a = _init_kb(tmp_path / "kb-a")
    kb_b = _init_kb(tmp_path / "kb-b")

    # KB A has two pages matching "cache", with an active goal boosting the security domain page.
    (kb_a / "profiles/goals/sec-goal.md").write_text(
        "---\ntitle: Security Hardening\ntype: goal\nstatus: active\ndomains: [security]\nkeywords: [hardening]\n---\nFocus on security.\n",
        encoding="utf-8",
    )
    for area, slug, title in (
        ("computing", "cache-general", "Cache strategy"),
        ("security", "cache-sec", "Cache strategy"),
    ):
        d = kb_a / "wiki" / area / "strategies"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{slug}.md").write_text(
            f"---\ntitle: {title}\ntype: strategy\narea: {area}\nstatus: active\nhuman_reviewed_at: '2026-12-01'\n---\n\nShared cache token body.\n",
            encoding="utf-8",
        )

    (kb_b / "wiki/computing/concepts/nebula-only.md").write_text(
        "---\ntitle: Nebula exclusive\ntype: concept\narea: computing\nstatus: active\nhuman_reviewed_at: '2026-12-01'\n---\n\nUnique nebula content.\n",
        encoding="utf-8",
    )

    wrong_env = str(tmp_path / "nonexistent-env-root")
    monkeypatch.setenv("OKS_ROOT", wrong_env)

    # Active goal boosts cache-sec ahead of cache-general by default; explicit goal='none' disables boost.
    res_active = workspace.invoke(kb_a, "query", {"query": "Cache strategy"})
    assert res_active["task_context"]["status"] == "not_requested"
    assert res_active["knowledge"][0]["slug"] == "cache-sec"

    res_none = workspace.invoke(kb_a, "query", {"query": "Cache strategy", "goal": "none"})
    assert {h["slug"] for h in res_none["knowledge"]} == {"cache-general", "cache-sec"}

    # Concurrent threads hitting different KBs must never cross-contaminate or touch os.environ.
    def _worker(idx: int) -> tuple[str, list[str]]:
        target = kb_a if idx % 2 == 0 else kb_b
        q = "Cache strategy" if idx % 2 == 0 else "Nebula exclusive"
        out = workspace.invoke(target, "query", {"query": q})
        return ("a" if idx % 2 == 0 else "b", [h["slug"] for h in out["knowledge"]])

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(18)))

    assert os.environ["OKS_ROOT"] == wrong_env
    for label, slugs in results:
        if label == "a":
            assert "cache-sec" in slugs and "nebula-only" not in slugs
        else:
            assert slugs == ["nebula-only"]

    # Synchronized barrier cold-start: 8 threads opening & indexing a brand-new fts5.db simultaneously.
    import threading
    kb_cold = _init_kb(tmp_path / "kb-cold")
    (kb_cold / "wiki/computing/concepts/cold-start.md").write_text(
        "---\ntitle: Simultaneous WAL init\ntype: concept\narea: computing\nstatus: active\nhuman_reviewed_at: '2026-12-01'\n---\n\nConcurrent中文分词与WAL初始化验证。\n",
        encoding="utf-8",
    )
    barrier = threading.Barrier(8)

    def _cold_worker(_idx: int) -> list[str]:
        barrier.wait(timeout=10)
        out = workspace.invoke(kb_cold, "query", {"query": "Simultaneous WAL"})
        return [h["slug"] for h in out["knowledge"]]

    with ThreadPoolExecutor(max_workers=8) as pool:
        cold_results = list(pool.map(_cold_worker, range(8)))
    assert all(slugs == ["cold-start"] for slugs in cold_results)


def test_switch_personal_rebinds_discussion_agent_and_rolls_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path / "global-cfg")
    kb1 = _init_kb(tmp_path / "kb1")
    kb2 = _init_kb(tmp_path / "kb2")

    created_agents: list[FakeAgent] = []

    class FakeAgent:
        def __init__(self, root: Path, host: str, *, current_root=None) -> None:
            self.root = Path(root).resolve()
            self.host = host
            self.current_root = current_root
            self.started = False
            self.stopped = False
            created_agents.append(self)

        def start(self) -> FakeAgent:
            self.started = True
            return self

        def stop(self) -> None:
            self.stopped = True

    import knowledge_studio.discussion_agent as da_mod

    monkeypatch.setattr(da_mod, "DiscussionAgent", FakeAgent)

    server = create_server(kb1, 0, local_edit=True)
    initial_agent = FakeAgent(kb1, "claude", current_root=lambda: server.kb_root).start()
    server.discussion_agent = initial_agent
    try:
        studio_libraries.switch_personal(
            server, {"expected_knowledge_base": str(kb1), "personal_path": str(kb2)}
        )
        assert server.kb_root == kb2
        assert initial_agent.stopped is True
        assert server.discussion_agent is not initial_agent
        assert server.discussion_agent.root == kb2
        assert server.discussion_agent.started is True
        assert server.discussion_agent.stopped is False

        # Rollback on save_config failure stops the candidate agent and keeps kb2 active.
        kb3 = _init_kb(tmp_path / "kb3")
        active_agent = server.discussion_agent
        monkeypatch.setattr(config, "save_config", lambda _cfg: (_ for _ in ()).throw(OSError("readonly")))
        with pytest.raises(OSError, match="readonly"):
            studio_libraries.switch_personal(
                server, {"expected_knowledge_base": str(kb2), "personal_path": str(kb3)}
            )
        assert server.kb_root == kb2
        assert server.discussion_agent is active_agent
        assert active_agent.stopped is False
        assert created_agents[-1].stopped is True
    finally:
        server.server_close()


def test_studio_history_observe_utf8_and_corrupt_checkpoint_recovery(tmp_path: Path) -> None:
    kb = _init_kb(tmp_path / "kb")
    rel = "discuss/2026/12/04/note.md"
    doc = kb / rel
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("# 中文讨论标题\n\n- [ ] 待办事项一\n", encoding="utf-8")

    studio_history.observe(kb, rel, doc.read_text(encoding="utf-8"))
    obs_dir = kb / ".oks" / "studio-observed"
    obs_files = list(obs_dir.glob("*.json"))
    assert len(obs_files) == 1

    # Corrupt observed checkpoint; next observe should self-heal instead of raising JSONDecodeError.
    from datetime import datetime
    obs_files[0].write_bytes(b"{corrupt\xff")
    studio_history.observe(kb, rel, "# 中文讨论标题\n\n- [x] 待办事项一\n")
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    events = studio_history.events(kb, today, "discuss")
    assert len(events) >= 2


def test_evaluation_recent_files_prefers_newest_mtime(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    for idx in range(5):
        p = runs / f"run-{idx}.json"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, ns=((idx + 1) * 1_000_000_000, (idx + 1) * 1_000_000_000))

    picked = studio_evaluation._recent_json_files(runs, 2)
    assert [p.name for p in picked] == ["run-4.json", "run-3.json"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permission bits")
def test_hook_persistence_preserves_permissions_and_wiki_export_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_hook_persistence_test",
        Path(__file__).resolve().parents[2] / "assets" / "hooks" / "_persistence.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    os.chmod(target, 0o640)
    mod.atomic_write_text(target, '{"ok": true}\n')
    assert stat.S_IMODE(target.stat().st_mode) == 0o640

    kb = _init_kb(tmp_path / "kb")
    (kb / "wiki/computing/concepts/unicode-page.md").write_text(
        "---\ntitle: 中文导出 — 测试\ntype: concept\narea: computing\nstatus: active\n---\n\n内容包含中文与破折号 — OK.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OKS_ROOT", str(kb))
    export_dir = tmp_path / "exported"
    res = CliRunner().invoke(cli.app, ["wiki", "export", "--output", str(export_dir)])
    assert res.exit_code == 0, res.output
    assert "中文导出" in (export_dir / "concept" / "unicode-page.md").read_text(encoding="utf-8")
    assert "One-way snapshot export" in (export_dir / "log.md").read_text(encoding="utf-8")


def test_fts5_and_fusion_busy_timeout_and_context_manager_close(tmp_path: Path) -> None:
    kb = _init_kb(tmp_path / "kb")
    with FTS5Backend(root=str(kb)) as backend:
        timeout = backend._conn.execute("PRAGMA busy_timeout").fetchone()
        assert timeout is not None and int(timeout[0]) == 30000

    with pytest.raises(sqlite3.ProgrammingError):
        backend._conn.execute("SELECT 1")

    with FusionBackend(root=str(kb)) as fusion:
        assert fusion.search("nonexistent") == []

    with pytest.raises(sqlite3.ProgrammingError):
        fusion._fts5._conn.execute("SELECT 1")


def test_hook_recall_script_prefers_live_source_assets() -> None:
    script = hooks._hook_recall_script()
    repo_root = Path(__file__).resolve().parents[2]
    assert script == repo_root / "assets" / "hooks" / "user-prompt-recall.py"

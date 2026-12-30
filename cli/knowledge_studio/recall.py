"""Knowledge Recall — two-path retrieval: episodic search + knowledge stability.

Extracted from autpilot-web/backend/app/services/knowledge_recall.py.
Removed settings and knowledge_sync dependencies. Uses store.repo_root().

6+1-factor relevance scoring:
  1. Token overlap (×0.3) — jieba segmentation + intersection
  2. Substring match (+1.0 title / +0.5 body)
  3. Topic trace match (+2.0)
  4. Type boost (anti-pattern=1.5, strategy=0.8, concept=0.6)
  5. Review penalty boost (+2.0 wrong / +1.0 failure)
  6. Memory-curve score (×0.5)
  7. Goal boost — all active goals by default, one explicit goal for a
     reproducible run, or disabled. Matching area adds 0.8 and matching a
     goal keyword adds 0.4 to pages that already matched the query.

Explain mode exposes every score component and matching reason without
changing the ranking. Structured responses use recall-response/v1 and
recall-hit/v1 so evaluation tooling does not have to parse terminal tables.

Recall is read-only: a search does NOT count as a use and never mutates
access counts or page state. Access is recorded only via the explicit
`store.record_access` signal (exposed as `oks wiki use <slug>`), so the
memory curve reflects real usage, not query frequency.
"""
from __future__ import annotations

import json
import hashlib
import logging
import math
from functools import lru_cache
from time import perf_counter
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Any

from knowledge_studio.store import (
    get_goal,
    list_wiki_pages,
    load_active_goals,
    raw_dir,
    repo_root,
)
from knowledge_studio.vfs import VfsError, VfsResolver

_logger = logging.getLogger(__name__)

DEFAULT_RECALL_LIMIT = 5
MAX_BODY_PREVIEW = 200  # fallback; v0.6.0 实际用 inject_per_page_chars

# Keep normal recall policy shared by the retrieval backends and the prompt
# hook. Keep the existing Native policy, including provisional and stale pages.
_INACTIVE_WIKI_STATUSES = ("dropped", "superseded")


def is_wiki_page_archived(page: dict[str, Any]) -> bool:
    """Normalize YAML bool-like values used by Wiki frontmatter."""
    archived = page.get("archived", False)
    if isinstance(archived, str):
        return archived.strip().lower() in {"1", "true", "yes", "on"}
    return bool(archived)


def is_recallable_wiki_page(page: dict[str, Any], *, include_skills: bool = False) -> bool:
    """Whether a Wiki page may enter ordinary recall and prompt injection."""
    status = str(page.get("status", "active") or "active").strip().lower()
    from knowledge_studio.knowledge_policy import is_source_material
    if is_source_material(page):
        return False
    if not include_skills and (page.get("artifact_kind") == "skill" or str(page.get("area", "")).lower() == "skills"):
        return False
    return status not in _INACTIVE_WIKI_STATUSES and not is_wiki_page_archived(page)


def _apply_budget(results: list[dict[str, Any]], params: dict | None = None) -> list[dict[str, Any]]:
    """Tier degradation: total body_preview > budget 时降级 L2→L1→L0→截断.

    CV from OpenViking ``tiers.py`` — token 超预算自动降级到更浅 tier.
    v0.6.12: ``budget_chars`` + ``title_only_floor`` 之前定义但没用 (P6 形状,
    和 mail/sent/ 同), 现在生效.

    Tier 顺序:
    - L2 full: ``per_page_chars`` (200) — 默认, 不超 budget 不动
    - L1 overview: ``per_page_chars`` // 2 (100) — 超预算缩半
    - L0 abstract: ``per_page_chars`` // 4 (50) + rel<title_only_floor 降 title-only
    - 截断: 保留 top-N 直到 total < budget
    """
    try:
        params = load_recall_params() if params is None else params
        budget = int(params.get("inject_budget_chars", 4000))
        per_page = int(params.get("inject_per_page_chars", MAX_BODY_PREVIEW))
        title_floor = float(params.get("inject_title_only_floor", 0.5))
    except Exception:
        budget, per_page, title_floor = 4000, MAX_BODY_PREVIEW, 0.5

    def _total() -> int:
        return sum(len(r.get("body_preview", "")) for r in results)

    if not results or _total() <= budget:
        return results  # 不超预算, 不降级

    # Tier 1: L2→L1 缩半 (overview 级)
    for r in results:
        r["body_preview"] = r.get("body_preview", "")[: max(1, per_page // 2)]
    if _total() <= budget:
        _tag_budget(results, "l1_overview")
        return results

    # Tier 0: abstract (~50) + low-relevance 降 title-only
    l0_cap = max(1, per_page // 4)
    for r in results:
        if float(r.get("relevance", 0)) < title_floor:
            r["body_preview"] = ""  # title only (slug+title 仍在 entry)
        else:
            r["body_preview"] = r.get("body_preview", "")[:l0_cap]
    if _total() <= budget:
        _tag_budget(results, "l0_abstract")
        return results

    # 截断: 保留 top-N 直到 total < budget (recall 已按 relevance 排序)
    acc, kept = 0, []
    for r in results:
        pl = len(r.get("body_preview", ""))
        if acc + pl > budget and kept:
            break
        acc += pl
        kept.append(r)
    _tag_budget(kept, "truncated")
    return kept


def _tag_budget(results: list[dict[str, Any]], tier: str) -> None:
    """标注降级 tier (可观测, /query + eval 可见)."""
    for r in results:
        r.setdefault("budget_tier", tier)


def _inject_per_page_chars() -> int:
    """v0.6.0: 动态读 inject.per_page_chars（CV from karpathy-wiki token budget）。"""
    try:
        return int(load_recall_params().get("inject_per_page_chars", MAX_BODY_PREVIEW))
    except Exception:
        return MAX_BODY_PREVIEW


def _make_preview(
    body: str,
    limit: int | None = None,
    abstract: str | None = None,
) -> str:
    """Build a semantically complete L0 preview from wiki body (P4: pure text ops).

    v0.6.7: 旧 ``body[:limit]`` 机械截取有 86% 质量问题——标题重复 +
    表格/段落中途截断。本函数：
    1. 跳过 body 开头与 frontmatter ``title`` 重复的 ``# title`` 行；
    2. 在 limit 内尽量在完整行边界截断（不破表格行/句子）；
    3. frontmatter ``abstract`` 字段优先（Dreaming 层 AI 写的一句话摘要），
       本函数只处理无 abstract 时的 fallback——纯机械抽取，不调 AI API（P4）。
    """
    if limit is None:
        limit = _inject_per_page_chars()
    if abstract and abstract.strip():
        summary = abstract.strip()
        if len(summary) <= limit:
            return summary
    if not body:
        return ""
    lines = body.split("\n")
    idx = 0
    # skip leading blanks
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    # skip redundant '# title' (title already in frontmatter)
    if idx < len(lines) and lines[idx].startswith("# "):
        idx += 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    rest = "\n".join(lines[idx:]) if idx < len(lines) else ""
    if not rest:
        return body[:limit]
    if len(rest) <= limit:
        return rest.rstrip()
    # cut at last complete line within limit (don't break mid-row)
    chunk = rest[:limit]
    nl = chunk.rfind("\n")
    if nl > limit // 2:
        return chunk[:nl].rstrip()
    return chunk.rstrip()
RECALL_HIT_SCHEMA = "recall-hit/v1"
RECALL_RESPONSE_SCHEMA = "recall-response/v1"

# Subdirectories of raw/ that hold records rather than human-collected material.
# CONSTITUTION P3: recalling them would feed an agent its own output back as
# memory. executions/ holds provenance traces; .logs/ holds tool and AI-written
# digests (see distiller.write_digest).
_NON_RECALLABLE_RAW_SUBDIRS = ("executions", ".logs")


@lru_cache(maxsize=8)
def _resolver_for(root: Path) -> VfsResolver:
    """One resolver per knowledge base: mount roots resolve once, not per hit."""
    return VfsResolver(root)


def _uri_for_hit_path(root: Path, path: str | Path) -> str:
    """Map a hit's physical path through the shared canonical VFS resolver."""
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    return _resolver_for(root).uri_for_path(candidate)


def _portable_source_path(path: PurePath, root: PurePath) -> str:
    """Return a stable, POSIX-style path relative to the knowledge base."""
    return path.relative_to(root).as_posix()


def set_recall_yaml_param(kb_root: Path, location: tuple[str | None, str], value: str) -> None:
    """Write a single recall param into settings/recall.yaml (atomic).

    `location` is (section, field) where section may be None for top-level
    keys (search_backend, mail_topn). Coerces value to int/float/bool/str
    like load_recall_params does. Used by `oks config set` so recall params
    land in the single source of truth, not ~/.oks/config.json."""
    import tempfile, os
    import yaml as _yaml
    section, field = location
    ypath = kb_root / "settings" / "recall.yaml"
    data: dict = {}
    if ypath.is_file():
        data = _yaml.safe_load(ypath.read_text(encoding="utf-8")) or {}
    # coerce value type
    if value.lower() in ("true", "false"):
        v: int | float | bool | str = value.lower() == "true"
    else:
        try:
            v = float(value) if "." in value else int(value)
        except ValueError:
            v = value
    if section is None:
        data[field] = v
    else:
        data.setdefault(section, {})[field] = v
    ypath.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(ypath.parent), suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            _yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ypath)
        # Persist the directory entry as well as the file contents. Some
        # platforms do not support opening a directory for fsync; the rename
        # remains atomic and the best-effort sync is intentionally portable.
        try:
            dir_fd = os.open(str(ypath.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

# A2 requires every injected item to carry a source label. Episodic hits used to
# arrive unlabelled, and raw/ is the one channel that holds third-party text an
# agent must never take instructions from.
_EPISODIC_SOURCE_LABELS = {
    "raw": "[untrusted-source]",
    "trace": "[provenance]",
    "profile": "[user-declared]",
}


def load_recall_params(root=None):
    """Load recall params: env > settings/recall.yaml > code defaults.

    Per-instance tunable params. Users edit settings/recall.yaml, commit it,
    and the params travel with their knowledge base. OKS only ships defaults.
    """
    import os
    from pathlib import Path

    params = {
        "recall_floor": 0.7, "recall_topn": 3, "recall_minlen": 6,
        "recall_cooldown": 10, "recall_min_score": 0.0,
        "posttool_mode": "signal", "posttool_signal_rel_floor": 2.5,
        "conflict_window": 300, "search_backend": "fts5", "mail_topn": 3,
        # v0.6.3: embedding fallback — fts5 召回空/明显不足时切 embedding 补充
        "embedding_fallback": False, "debug_record": False, "memory_validity": "shadow",
        # v0.6.0: inject token budget (CV from karpathy-wiki L0-L3)
        "inject_budget_chars": 4000, "inject_per_page_chars": 200,
        "inject_title_only_floor": 0.5,
        # Opt-in: also inject human-reviewed team_knowledge via the prompt
        # hook. Default off; a team manifest may recommend turning it on
        # (onboarding.team_recall_inject), the member's own settings decide.
        "team_inject": False,
    }

    # 1. settings/recall.yaml (per-instance, git-synced)
    try:
        import yaml
        from knowledge_studio.store import repo_root
        kb_root = root if root is not None else repo_root()
        ypath = Path(kb_root) / "settings" / "recall.yaml"
        if ypath.is_file():
            data = yaml.safe_load(ypath.read_text(encoding="utf-8")) or {}
            rc = data.get("recall", {}) or {}
            pc = data.get("posttool", {}) or {}
            cc = data.get("conflict", {}) or {}
            params["recall_floor"] = float(rc.get("floor", params["recall_floor"]))
            params["recall_topn"] = int(rc.get("topn", params["recall_topn"]))
            params["recall_minlen"] = int(rc.get("minlen", params["recall_minlen"]))
            params["recall_cooldown"] = int(rc.get("cooldown", params["recall_cooldown"]))
            params["recall_min_score"] = float(rc.get("min_score", params["recall_min_score"]))
            params["team_inject"] = bool(rc.get("team_inject", data.get("team_inject", False)))
            params["posttool_mode"] = str(pc.get("mode", params["posttool_mode"]))
            params["posttool_signal_rel_floor"] = float(pc.get("signal_rel_floor", params["posttool_signal_rel_floor"]))
            params["conflict_window"] = int(cc.get("window", params["conflict_window"]))
            params["search_backend"] = str(data.get("search_backend", params["search_backend"]))
            params["debug_record"] = bool(data.get("debug_record", False))
            params['memory_validity'] = str(data.get('memory_validity', 'shadow'))
            params["mail_topn"] = int(data.get("mail_topn", params["mail_topn"]))
            params["embedding_fallback"] = bool(data.get("embedding_fallback", params["embedding_fallback"]))
            # v0.6.0: inject budget
            ic = data.get("inject", {}) or {}
            params["inject_budget_chars"] = int(ic.get("budget_chars", params["inject_budget_chars"]))
            params["inject_per_page_chars"] = int(ic.get("per_page_chars", params["inject_per_page_chars"]))
            params["inject_title_only_floor"] = float(ic.get("title_only_floor", params["inject_title_only_floor"]))
    except Exception:
        pass

    # Legacy environment variables remain readable for compatibility.
    # YAML remains the durable default; env overrides are warned about so
    # existing hosts do not silently change behavior during migration.
    _legacy_env = {
        "OKS_RECALL_FLOOR": ("recall_floor", float),
        "OKS_RECALL_TOPN": ("recall_topn", int),
        "OKS_RECALL_MINLEN": ("recall_minlen", int),
        "OKS_RECALL_COOLDOWN": ("recall_cooldown", int),
        "OKS_POSTTOOL_FLOOR": ("posttool_floor", float),
        "OKS_POSTTOOL_TOPN": ("posttool_topn", int),
        "OKS_POSTTOOL_MODE": ("posttool_mode", str),
        "OKS_POSTTOOL_RECALL": ("posttool_recall", int),
        "OKS_POSTTOOL_SIGNAL_REL_FLOOR": ("posttool_signal_rel_floor", float),
        "OKS_CONFLICT_WINDOW": ("conflict_window", int),
        "OKS_SEARCH_BACKEND": ("search_backend", str),
        "OKS_MAIL_TOPN": ("mail_topn", int),
    }
    import os as _os
    _found = []
    for env_name, (param_name, converter) in _legacy_env.items():
        raw_value = _os.environ.get(env_name)
        if not raw_value:
            continue
        try:
            params[param_name] = converter(raw_value)
            _found.append(env_name)
        except (TypeError, ValueError):
            _found.append(env_name + "=invalid")
    if _found and not getattr(load_recall_params, "_warned", False):
        load_recall_params._warned = True
        import sys
        print(
            "⚠ OKS: 检测到旧环境变量 " + ", ".join(_found) + "，已弃用但仍兼容。\n"
            "  settings/recall.yaml 是持久配置源；旧 env 仅作为临时覆盖。\n"
            "  请把值迁移到 settings/recall.yaml，然后 unset 这些 env。\n"
            "  临时调参用 CLI flag: oks recall --floor 0.9",
            file=sys.stderr,
        )
    return params


def _resolve_goal_context(
    goal: str | None = None,
    *,
    goal_boost: bool = True,
) -> dict[str, Any]:
    """Resolve a deterministic goal selection for recall.

    ``None`` and ``active`` preserve the historical behavior of merging all
    active goals. ``none`` disables goal influence. Any other value selects a
    single goal by slug, including an inactive goal for historical replay.
    """
    requested = (goal or "active").strip()
    normalized = requested.lower()

    if not goal_boost or normalized == "none":
        selected: list[dict] = []
        mode = "none"
    elif normalized == "active":
        selected = load_active_goals()
        mode = "active"
    else:
        # 支持逗号分隔多 slug（terminal registry goal_slugs）
        slugs = [s.strip() for s in requested.split(",") if s.strip()]
        selected = []
        for slug in slugs:
            g = get_goal(slug)
            if g is not None:
                selected.append(g)
        if not selected:
            raise ValueError(f"Goal not found: {requested}")
        mode = "explicit"

    domains: set[str] = set()
    keywords: set[str] = set()
    for item in selected:
        domains |= item.get("domains", set())
        keywords |= item.get("keywords", set())

    return {
        "mode": mode,
        "requested": requested,
        "goals": selected,
        "domains": domains,
        "keywords": keywords,
    }


def describe_goal_selection(
    goal: str | None = None,
    *,
    goal_boost: bool = True,
) -> dict[str, Any]:
    """Return the JSON-safe goal context used by a recall request."""
    context = _resolve_goal_context(goal, goal_boost=goal_boost)
    return {
        "mode": context["mode"],
        "requested": context["requested"],
        "slugs": [item["slug"] for item in context["goals"]],
        "domains": sorted(context["domains"]),
        "keywords": sorted(context["keywords"]),
    }


def _resolve_min_score(min_score: float | None, params: dict | None = None) -> float:
    raw = (params or {}).get("recall_min_score", 0.0) if min_score is None else min_score
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        raise ValueError("min_score must be a non-negative finite number")
    value = float(raw)
    if value < 0:
        raise ValueError("min_score must be a non-negative finite number")
    return value


_BACKEND_SCORE_SCALES = {
    "fts5": "bm25_unbounded",
    "native": "native_heuristic",
    "legacy": "native_heuristic",
    "fusion": "normalized_0_1",
    "embedding": "cosine_similarity",
}


def _score_scale_for_backend(backend_name: str) -> str:
    return _BACKEND_SCORE_SCALES.get(str(backend_name or "").strip().lower(), "backend_defined")


def _record_score_summary(
    diagnostics: dict[str, Any] | None,
    *,
    backend_name: str,
    pre_filter_hits: list[dict[str, Any]],
    kept_hits: list[dict[str, Any]],
    effective_min_score: float,
    explain: bool,
) -> None:
    if diagnostics is None or (not explain and effective_min_score <= 0):
        return
    kept_ids = {id(item) for item in kept_hits}
    pre_scores = [
        float(item["relevance"])
        for item in pre_filter_hits
        if isinstance(item.get("relevance"), (int, float)) and not isinstance(item.get("relevance"), bool)
    ]
    kept_scores = [
        float(item["relevance"])
        for item in kept_hits
        if isinstance(item.get("relevance"), (int, float)) and not isinstance(item.get("relevance"), bool)
    ]
    dropped_scores = [
        float(item["relevance"])
        for item in pre_filter_hits
        if id(item) not in kept_ids
        and isinstance(item.get("relevance"), (int, float))
        and not isinstance(item.get("relevance"), bool)
    ]
    diagnostics["score_summary"] = {
        "backend": backend_name,
        "score_scale": _score_scale_for_backend(backend_name),
        "min_score": round(effective_min_score, 4),
        "candidate_count": len(pre_filter_hits),
        "kept_count": len(kept_hits),
        "top_score": round(max(pre_scores), 4) if pre_scores else None,
        "min_kept_score": round(min(kept_scores), 4) if kept_scores else None,
        "max_dropped_score": round(max(dropped_scores), 4) if dropped_scores else None,
    }


def _filter_hits_by_min_score(
    hits: list[dict[str, Any]],
    threshold: float,
    *,
    score_keys: tuple[str, ...] = ("relevance",),
) -> tuple[list[dict[str, Any]], int]:
    if threshold <= 0:
        return hits, 0
    kept: list[dict[str, Any]] = []
    for item in hits:
        val: float | None = None
        for key in score_keys:
            candidate = item.get(key)
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                val = float(candidate)
                break
        if val is None or val >= threshold:
            kept.append(item)
    for rank, item in enumerate(kept, start=1):
        if "rank" in item:
            item["rank"] = rank
    return kept, len(hits) - len(kept)


def recall(
    query: str = "",
    topic_id: int | None = None,
    limit: int = DEFAULT_RECALL_LIMIT,
    scope: str | None = None,
    goal_boost: bool = True,
    goal: str | None = None,
    explain: bool = False,
    user_id: str | None = None,
    project_slug: str | None = None,
    type_filter: str | None = None,
    knowledge_only: bool = False,
    search_backend: str | None = None,
    agreement: dict | None = None,
    task_scope: str | None = None,
    debug_record: bool = False,
    feedback_subject: str | None = None,
    feedback_project: str | None = None,
    workspace: Path | None = None,
    use_task: bool = True,
    min_score: float | None = None,
) -> dict[str, Any]:
    """Two-path recall: episodic (raw/ + profiles/) + knowledge (wiki/).

    scope narrows the knowledge path (wiki area). user_id / project_slug name
    the current identity so the episodic path may include those private
    profiles; without them A2 scope filtering excludes every user/project
    profile rather than leaking one.

    type_filter restricts the knowledge path to one wiki type. knowledge_only
    drops the episodic path — someone querying `wiki/` directly does not want
    raw source material mixed in. Both default to the previous behaviour, so
    existing callers including the auto-recall hook are unaffected.
    """
    from .retrieval_debug import agreement_context, record
    from .store import repo_root
    started = perf_counter()
    saved_task = None
    if agreement is None and use_task:
        from . import tasks
        try:
            selected = tasks.binding(repo_root(), workspace or Path.cwd())
            if selected:
                saved_task = tasks.show(repo_root(), selected['task_id'])
                agreement = saved_task['agreement']
                if task_scope is not None and task_scope != agreement['scope']:
                    raise ValueError('Selected task differs from explicit scope; select the intended task or use --no-task')
                task_scope = agreement['scope']
                if feedback_subject is None and feedback_project is None:
                    feedback_subject = selected.get('feedback_subject')
                    feedback_project = selected.get('feedback_project')
        except (OSError, KeyError, TypeError) as exc:
            raise ValueError('Selected task cannot be read; inspect the task or explicitly clear selection') from exc
    task = agreement_context(repo_root(), agreement, task_scope)
    if task:
        bound_goal = Path(task["goal_path"]).stem
        if goal not in (None, "active", bound_goal):
            raise ValueError("Goal differs from task agreement")
        goal = bound_goal
    diagnostics = {"task": task}
    goal_context = _resolve_goal_context(goal, goal_boost=goal_boost)
    params = load_recall_params()
    effective_min_score = _resolve_min_score(min_score, params)
    # v0.6.0: CLI 未显式传 search_backend 时读 settings/recall.yaml
    if not search_backend:
        search_backend = params.get("search_backend", "fts5")
    checked = perf_counter()
    episodic = [] if knowledge_only else recall_episodic(query=query, topic_id=topic_id, limit=limit,
        user_id=user_id, project_slug=project_slug)
    episodic_done = perf_counter()
    knowledge = _recall_knowledge_via_backend(query=query, topic_id=topic_id, limit=limit, scope=scope,
        goal_context=goal_context, explain=explain, type_filter=type_filter,
        search_backend=search_backend, diagnostics=diagnostics, params=params, min_score=min_score)
    knowledge_done = perf_counter()
    from . import linked_sources
    team_hits, team_warnings = linked_sources.search(repo_root(), query, limit=limit, scope=scope, type_filter=type_filter)
    team_done = perf_counter()
    if effective_min_score > 0:
        episodic, episodic_dropped = _filter_hits_by_min_score(
            episodic, effective_min_score, score_keys=("relevance", "rel")
        )
        team_hits, team_dropped = _filter_hits_by_min_score(
            team_hits, effective_min_score, score_keys=("relevance", "score")
        )
        diagnostics["min_score"] = effective_min_score
        if episodic_dropped:
            diagnostics.setdefault("filtered", {})["episodic_below_min_score"] = episodic_dropped
        if team_dropped:
            diagnostics.setdefault("filtered", {})["team_below_min_score"] = team_dropped
        diagnostics["abstained"] = not (knowledge or episodic or team_hits)
    if team_warnings:
        diagnostics['team_warnings'] = team_warnings
    result = {
        "schema_version": RECALL_RESPONSE_SCHEMA,
        "query": query,
        "topic_id": topic_id,
        "scope": scope,
        "limit": limit,
        "goal": {
            "mode": goal_context["mode"],
            "requested": goal_context["requested"],
            "slugs": [item["slug"] for item in goal_context["goals"]],
            "domains": sorted(goal_context["domains"]),
            "keywords": sorted(goal_context["keywords"]),
        },
        "episodic": episodic,
        "knowledge": knowledge,
        "team_knowledge": team_hits,
        "diagnostics": diagnostics,
    }
    # Explicit opt-in: profile identity never implicitly enables private feedback.
    task_context = {"status": "not_requested", "candidates": [], "excluded_counts": {}}
    if feedback_subject or feedback_project:
        if not (feedback_subject and feedback_project):
            task_context["status"] = "scope_incomplete"
        elif not task:
            task_context["status"] = "agreement_required"
        else:
            from .feedback import select_context
            try:
                task_context = select_context(repo_root(), {"subject": feedback_subject,
                    "project": feedback_project, "task": task_scope}, agreement)
            except (OSError, ValueError, KeyError, TypeError):
                # Preserve ordinary recall, never expose private exception text.
                task_context["status"] = "unavailable"
    result["task_context"] = task_context
    if saved_task is not None:
        result['continuation'] = tasks.continuation(saved_task)
        diagnostics['continuation'] = {'task_id': saved_task['task_id'], 'revision': saved_task['revision'], 'status': saved_task['status']}
    diagnostics["task_context"] = {"status": task_context["status"],
        "selected_count": len(task_context["candidates"]), "excluded_counts": task_context["excluded_counts"]}
    finished = perf_counter()
    diagnostics['measurements'] = {
        'scope': 'OKS recall only; excludes debug persistence, model and host execution',
        'phase_ms': {key: round((end - begin) * 1000, 3) for key, begin, end in (
            ('task_check', started, checked), ('episodic', checked, episodic_done),
            ('knowledge', episodic_done, knowledge_done), ('team_sources', knowledge_done, team_done), ('requirements', team_done, finished))},
        'total_ms': round((finished - started) * 1000, 3),
        'query_utf8_bytes': len(query.encode('utf-8')),
        'context_utf8_bytes': len(json.dumps({key: result[key] for key in ('knowledge', 'team_knowledge', 'episodic', 'task_context', 'continuation') if key in result}, ensure_ascii=False, default=str).encode('utf-8')),
        'model_tokens': None, 'host_execution_ms': None,
    }
    from uuid import uuid4
    from .vfs_observation import _save
    phases = [('任务与配置', started, checked), ('原始与背景', checked, episodic_done),
              ('个人知识召回', episodic_done, knowledge_done), ('团队来源', knowledge_done, team_done),
              ('任务约束', team_done, finished)]
    call_trace = {'id':uuid4().hex, 'kind':'recall', 'operation':'recall', 'at':datetime.now(UTC).isoformat(),
        'status':'complete', 'total_ms':(finished-started)*1000,
        'query_sha256':hashlib.sha256(query.encode()).hexdigest(),
        'output_bytes':diagnostics['measurements']['context_utf8_bytes'], 'model_tokens':None,
        'timing_scope':diagnostics['measurements']['scope'],
        'hits':[{key:h[key] for key in ('slug','source_path','source_sha256','backend') if key in h}
                for h in [*knowledge,*team_hits]],
        'spans':[{'id':0, 'parent_id':None, 'name':'recall', 'start_ms':0,
                  'duration_ms':(finished-started)*1000, 'status':'complete'}] +
                [{'id':i, 'parent_id':0, 'name':name, 'start_ms':(begin-started)*1000,
                  'duration_ms':(end-begin)*1000, 'status':'complete'}
                 for i,(name,begin,end) in enumerate(phases,1)]}
    diagnostics['call_trace'] = call_trace
    try:
        _save(repo_root(), call_trace)
    except (OSError, ValueError):
        diagnostics['trace_persistence_status'] = 'failed'
    if debug_record:
        result["debug_record_id"] = record(repo_root(), query, diagnostics, result["knowledge"])
        for hit in result['knowledge']:
            if hit.get('load_command'):
                hit['load_command'] += ' --retrieval-id ' + result['debug_record_id']
    from . import evaluation_feedback
    try:
        observation_id = evaluation_feedback.capture(repo_root(), query, result['knowledge'], diagnostics)
        if observation_id:
            result['observation_id'] = observation_id
    except (OSError, ValueError):
        diagnostics['evaluation_capture_status'] = 'failed'
    return result


def compact_context(result: dict, *, explain: bool = False) -> dict:
    """Presentation projection only: retain requirements, provenance and source pointers."""
    selected = {key: result[key] for key in (
        'query', 'goal', 'knowledge', 'team_knowledge', 'episodic', 'task_context', 'continuation', 'debug_record_id', 'observation_id'
    ) if key in result}
    selected['schema_version'] = 'recall-context/v1'
    redundant = {'schema_version', 'channel', 'rank', 'score', 'backend'}
    if not explain:
        redundant.add('score_components')
    for channel in ('knowledge', 'episodic'):
        selected[channel] = [{key: value for key, value in hit.items() if key not in redundant}
                             for hit in result.get(channel, [])]
    continuation = result.get('continuation')
    diagnostics = result.get('diagnostics', {})
    goal_path = (diagnostics.get('task') or {}).get('goal_path')
    if continuation and goal_path:
        # The complete checked Goal is already in continuation; do not repeat its snippet.
        selected['episodic'] = [hit for hit in selected['episodic'] if hit.get('source_path') != goal_path]
        selected['task_detail_command'] = f"oks task show --task-id {continuation['task_id']}"
    if explain:
        selected['diagnostics'] = diagnostics
    else:
        warnings = {key: diagnostics[key] for key in (
            'fallback_reason', 'fallback_error', 'retrieval_error', 'skill_error', 'experimental', 'capability_fallback'
        ) if diagnostics.get(key)}
        if warnings:
            selected['warnings'] = warnings
    return selected


def _profile_in_scope(
    path: Path, profiles_dir: Path, user_id: str | None, project_slug: str | None
) -> bool:
    """Enforce CONSTITUTION A2 scope filtering for profiles/.

    User and project profiles are private: they are recallable only when the
    caller names the current identity. Anything unnamed is excluded rather than
    leaked. team.md, goals/ and recipes/ are shared, so they stay recallable.
    """
    try:
        relative = path.relative_to(profiles_dir)
    except ValueError:
        return False
    parts = relative.parts
    if not parts:
        return False
    if parts[0] == "users":
        return user_id is not None and len(parts) > 1 and parts[1] in (user_id, f"{user_id}.md")
    if parts[0] == "projects":
        if project_slug is None or len(parts) < 2:
            return False
        return parts[1] in (project_slug, f"{project_slug}.md")
    return True


def recall_episodic(
    query: str = "",
    topic_id: int | None = None,
    limit: int = DEFAULT_RECALL_LIMIT,
    user_id: str | None = None,
    project_slug: str | None = None,
) -> list[dict[str, Any]]:
    """Search episodic memory (raw/) by keyword with freshness weighting.

    Profiles under users/ and projects/ are private per CONSTITUTION A2: they
    are returned only when *user_id* / *project_slug* name the current identity.
    Leaving them unset excludes those profiles instead of leaking them.
    """
    if not query.strip():
        return []

    root = repo_root()
    query_lower = query.lower().strip()
    query_tokens = _tokenize(query_lower)
    results: list[tuple[float, dict[str, Any]]] = []

    rd = raw_dir()
    if rd.exists():
        # Provenance and AI-written logs are records, not human-collected
        # material: recalling them would feed an agent its own output back as
        # memory, ranked above the real sources it came from.
        excluded_roots = tuple(rd / name for name in _NON_RECALLABLE_RAW_SUBDIRS)

        def _is_excluded(path: Path) -> bool:
            return any(root_dir in path.parents for root_dir in excluded_roots)

        def _bundle_root(path: Path) -> Path | None:
            for cand in (path.parent, path.parent.parent):
                if cand == rd or rd not in cand.parents:
                    continue
                if (cand / "bundle.json").is_file() or (cand / "metadata.json").is_file():
                    return cand
            return None

        def _bundle_priority(path: Path, bundle_dir: Path) -> int:
            rel = path.relative_to(bundle_dir).as_posix().lower()
            if rel == "content.md":
                return 5
            if rel == "document.md":
                return 4
            if rel == "raw.md":
                return 3
            if path.suffix.lower() == ".md" and not rel.startswith("source/"):
                return 2
            if path.suffix.lower() == ".md":
                return 1
            return 0

        bundle_hits: dict[Path, tuple[int, float, dict[str, Any]]] = {}

        def _record_raw_hit(file_path: Path, score: float, payload: dict[str, Any]) -> None:
            b_root = _bundle_root(file_path)
            if b_root is None:
                results.append((score, payload))
                return
            prio = _bundle_priority(file_path, b_root)
            existing = bundle_hits.get(b_root)
            if existing is None or (prio, score) > (existing[0], existing[1]):
                bundle_hits[b_root] = (prio, score, payload)

        for f in rd.rglob("*.md"):
            if _is_excluded(f):
                continue
            try:
                content = f.read_text(encoding="utf-8").lower()
                if _matches_query(content, query_lower, query_tokens):
                    freshness = _freshness_score(f)
                    snippet_idx = content.find(query_lower) if len(query_lower) > 3 else 0
                    snippet = content[snippet_idx:snippet_idx + 300] if snippet_idx >= 0 else content[:300]
                    _record_raw_hit(f, freshness, {
                        "type": "raw",
                        "source_path": _portable_source_path(f, root),
                        "snippet": snippet,
                        "freshness": round(freshness, 3),
                        "relevance": round(freshness, 3),
                    })
            except OSError:
                continue

        for f in rd.rglob("*.jsonl"):
            if _is_excluded(f):
                continue
            try:
                for line in f.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    entry = json.loads(line)
                    content = json.dumps(entry, ensure_ascii=False).lower()
                    if _matches_query(content, query_lower, query_tokens):
                        freshness = _freshness_score(f)
                        _record_raw_hit(f, freshness + 0.5, {
                            "type": "trace",
                            "source_path": _portable_source_path(f, root),
                            "snippet": content[:300],
                            "freshness": round(freshness, 3),
                            "relevance": round(freshness + 0.5, 3),
                        })
                        break
            except (json.JSONDecodeError, OSError):
                continue

        for _prio, score, payload in bundle_hits.values():
            results.append((score, payload))

    profiles_dir = root / "profiles"
    if profiles_dir.exists():
        for f in profiles_dir.rglob("*.md"):
            if not _profile_in_scope(f, profiles_dir, user_id, project_slug):
                continue
            try:
                content = f.read_text(encoding="utf-8").lower()
                if _matches_query(content, query_lower, query_tokens):
                    freshness = _freshness_score(f)
                    snippet_idx = content.find(query_lower) if len(query_lower) > 3 else 0
                    snippet = content[snippet_idx:snippet_idx + 300] if snippet_idx >= 0 else content[:300]
                    results.append((freshness + 1.0, {
                        "type": "profile",
                        "source_path": _portable_source_path(f, root),
                        "snippet": snippet,
                        "freshness": round(freshness, 3),
                        "relevance": round(freshness + 1.0, 3),
                    }))
            except OSError:
                continue

    results.sort(key=lambda x: -x[0])
    ranked: list[dict[str, Any]] = []
    for rank, (_, item) in enumerate(results[:limit], start=1):
        item["uri"] = _uri_for_hit_path(root, item["source_path"])
        item["schema_version"] = RECALL_HIT_SCHEMA
        item["channel"] = "episodic"
        # Default to untrusted: an unrecognised episodic type is third-party
        # text until proven otherwise, never trusted memory.
        item["source_label"] = _EPISODIC_SOURCE_LABELS.get(
            item.get("type", ""), "[untrusted-source]"
        )
        item["rank"] = rank
        ranked.append(item)
    return ranked


def recall_knowledge(
    query: str = "",
    topic_id: int | None = None,
    limit: int = DEFAULT_RECALL_LIMIT,
    scope: str | None = None,
    goal_boost: bool = True,
    goal: str | None = None,
    explain: bool = False,
    type_filter: str | None = None,
    search_backend: str | None = None,
    *,
    candidate_pages: list[dict] | None = None,
    params: dict | None = None,
    goal_context: dict | None = None,
    backend: Any | None = None,
    min_score: float | None = None,
) -> list[dict[str, Any]]:
    """Find wiki pages relevant to the query via 6+1-factor scoring.

    scope: optional area name for soft, opt-in narrowing (reuses the `area`
    field). None = global recall across all areas. This is a soft scope, not
    a hard partition — it filters candidates before scoring, nothing more.

    goal_boost: compatibility switch that disables all goal influence when
    False. ``goal`` selects ``active`` (default), ``none``, or one goal slug.

    explain: include score components and human-readable match reasons. This
    does not change ranking and is intended for evaluation and debugging.

    type_filter: optional wiki type filter applied before ranking and limit.
    Internal callers may share candidate_pages, params and a resolved goal_context
    for one request. Omitting them reads the current knowledge base.

    backend: an already-open search backend owned by the caller. A batch caller
    (evaluation, replay) passes one to avoid paying connect + schema check +
    WAL checkpoint per case; ownership and closing stay with the caller. When
    omitted, this call creates and closes its own backend as before.
    """
    if goal_context is None:
        goal_context = _resolve_goal_context(goal, goal_boost=goal_boost)
    return _recall_knowledge_via_backend(
        query=query,
        topic_id=topic_id,
        limit=limit,
        scope=scope,
        goal_context=goal_context,
        explain=explain,
        type_filter=type_filter,
        search_backend=search_backend,
        candidate_pages=candidate_pages,
        params=params,
        backend=backend,
        min_score=min_score,
    )


def _recall_knowledge_via_backend(
    *,
    query: str,
    topic_id: int | None,
    limit: int,
    scope: str | None,
    goal_context: dict[str, Any],
    explain: bool,
    type_filter: str | None = None,
    search_backend: str | None = None,
    strategy: str = "knowledge",
    category: str | None = None,
    diagnostics: dict | None = None,
    candidate_pages: list[dict] | None = None,
    params: dict | None = None,
    backend: Any | None = None,
    min_score: float | None = None,
) -> list[dict[str, Any]]:
    """Dispatch knowledge recall — Triple-Layer Recall 召回层 (CONSTITUTION A8).

    三层架构: 召回层 (本函数, 可插拔 backend) + 注入层 (Soul Boost,
      _injection_boost) + 衰减层 (Memory Curve, store.apply_decay).

    backends (settings/recall.yaml `search_backend`, 默认 fts5):
      fts5 (默认) → SQLite FTS5 + node-level BM25 (CV from TreeSearch,
        persistent index). R@1=0.825. 每 ## heading 段一 FTS5 row.
      native (向后兼容, v0.6.0 前默认) → OKS 6+1 factor recall (jieba +
        IDF + title boost). page-level, R@1=0.525. --search-backend native 仍可跑.
      fusion (实验) → fts5 + native re-rank. R@1=0.805, re-rank 负优化 (P6 实测).
      other → connector entry_points(group="oks_search_backend").
    """
    # fts5 (默认, recall.yaml) → Node-BM25 召回, 灵魂因子在注入层 boost.
    # native (向后兼容) → 6+1 因子召回算分, v0.6.0 前默认, 仍可 --search-backend native.
    # fusion → 实验位, 灵魂 re-rank 在召回层是负优化 (R@1 0.825→0.805).
    if diagnostics is None:
        diagnostics = {}
    params = load_recall_params() if params is None else params
    effective_min_score = _resolve_min_score(min_score, params)
    diagnostics.update(strategy=strategy, filtered={})
    search_backend = search_backend or params.get("search_backend", "fts5")
    if search_backend.lower() in ("native", "legacy"):
        if strategy.startswith("capability"):
            raise ValueError("Capability routing requires fts5; Native is a Wiki experiment only")
        _logger.warning("Native recall is an explicit experimental control; use fts5 for production")
        diagnostics.update(requested_backend=search_backend, actual_backends=["native"], experimental=True)
        return _recall_knowledge_with_context(
            query=query,
            topic_id=topic_id,
            limit=limit,
            scope=scope,
            goal_context=goal_context,
            explain=explain,
            type_filter=type_filter,
            diagnostics=diagnostics,
            candidate_pages=candidate_pages,
            params=params,
            min_score=min_score,
        )

    from .search import get_backend
    from . import store
    from .store import repo_root

    owns_backend = backend is None
    if backend is None:
        backend = get_backend(search_backend, root=repo_root())
    diagnostics.update(requested_backend=search_backend, experimental=search_backend == "fusion")
    backend_kwargs: dict[str, Any] = {}
    if strategy != "knowledge":
        backend_kwargs.update(strategy=strategy, category=category)
    requested = goal_context.get("requested", "none")
    if goal_context.get("mode") != "none" and requested not in ("active", "none"):
        backend_kwargs["goal"] = requested
    if type_filter:
        backend_kwargs["type_filter"] = type_filter

    from .memory_policy import admission
    validity_mode = params.get('memory_validity', 'shadow')
    lazy_pages = (
        candidate_pages is None
        and search_backend.lower() == "fts5"
        and not strategy.startswith("capability")
    )
    if lazy_pages:
        wd = store.wiki_dir()
        slug_paths = (
            {f.stem: f for f in wd.rglob("*.md") if f.name != "INDEX.md"}
            if wd.exists()
            else {}
        )
        access_counts = store._load_access_counts() if slug_paths else {}
        pages: dict[str, dict[str, Any]] = {}
        validity: dict[str, dict[str, Any]] = {}
        # Validate validity_mode upfront even before loading any hit pages.
        _, empty_report = admission([], validity_mode)
    else:
        candidate_pages = list_wiki_pages() if candidate_pages is None else candidate_pages
        pages = {p.get("slug"): p for p in candidate_pages}
        validity, diagnostics['memory_validity'] = admission(list(pages.values()), validity_mode)
        slug_paths = {}
        access_counts = {}

    def _get_page(slug: str) -> dict[str, Any] | None:
        if slug in pages:
            return pages[slug]
        if not lazy_pages:
            return None
        path = slug_paths.get(slug)
        if path is None:
            return None
        meta = store.parse_wiki_file(path)
        if not meta:
            return None
        ac = access_counts.get(slug, 0)
        meta["access_count"] = ac
        score = store.compute_score(meta, ac)
        meta["score"] = score
        meta["tier"] = store.compute_tier(score)
        meta["quality_score"] = store.compute_quality(meta)
        if "status" not in meta:
            meta["status"] = "active"
        pages[slug] = meta
        page_validity, _ = admission([meta], validity_mode)
        validity.update(page_validity)
        return meta

    warned_missing: set[str] = set()
    scope_areas = {s.strip().lower() for s in (scope or "").split(",") if s.strip()}
    type_lower = type_filter.strip().lower() if type_filter else ""

    def _reject(reason, slug):
        diagnostics["filtered"].setdefault(reason, set()).add(slug)
        return False

    def _eligible_hit(hit: Any) -> bool:
        page = _get_page(hit.slug)
        if not page:
            if hit.slug not in warned_missing:
                _logger.warning(
                    "recall backend skipped hit without a current wiki page: "
                    "slug=%r backend=%r",
                    hit.slug,
                    hit.backend,
                )
                warned_missing.add(hit.slug)
            return False
        if not is_recallable_wiki_page(page, include_skills=strategy.startswith("capability")):
            return _reject("inactive_or_source", hit.slug)
        if validity_mode == 'enforce' and not validity[hit.slug]['eligible']:
            return _reject(validity[hit.slug]['status'], hit.slug)
        if strategy.startswith("capability"):
            if not Path(page.get("file_path", "")).resolve().is_relative_to((repo_root() / "wiki/skills").resolve()):
                return _reject("not_skill_path", hit.slug)
            if page.get("artifact_kind") != "skill" or page.get("status") != "active" or not page.get("human_reviewed_at"):
                return _reject("not_reviewed_skill", hit.slug)
            if category and page.get("skill_category") != category and not str(page.get("skill_category", "")).startswith(category + "/"):
                return _reject("category_mismatch", hit.slug)
        if scope_areas and str(page.get("area", "")).strip().lower() not in scope_areas:
            return _reject("scope_mismatch", hit.slug)
        page_type = str(page.get("type", page.get("category", "concept"))).strip().lower()
        if type_lower and page_type != type_lower:
            return _reject("type_mismatch", hit.slug)
        return True

    def _search_admitted(selected_backend: Any) -> list[Any]:
        # Backends may ignore filters: widen their result prefix when needed,
        # bounded by the current Wiki size.
        if limit <= 0:
            return []
        search_kwargs = backend_kwargs
        if selected_backend is backend and search_backend.lower() == "fusion":
            search_kwargs = {**backend_kwargs, 'goal': requested,
                             'goal_boost': goal_context['mode'] != 'none',
                             'topic_id': topic_id, 'goal_context': goal_context,
                             'candidate_pages': candidate_pages, 'params': params}
        fetch_limit = limit
        total_pages = len(slug_paths) if lazy_pages else len(pages)
        maximum = max(limit, total_pages)
        while True:
            candidates = selected_backend.search(
                query, limit=fetch_limit, scope=scope, **search_kwargs
            )
            admitted = {}
            for hit in candidates:
                if hit.slug not in admitted and _eligible_hit(hit):
                    admitted[hit.slug] = hit
            if len(admitted) >= limit or len(candidates) < fetch_limit or fetch_limit >= maximum:
                return list(admitted.values())[:limit]
            fetch_limit = min(fetch_limit * 2, maximum)

    if lazy_pages:
        diagnostics["corpus_excluded"] = {}
        hits = _search_admitted(backend)
        _, diagnostics["memory_validity"] = (
            admission(list(pages.values()), validity_mode) if pages else ({}, empty_report)
        )
    else:
        # Corpus policy counts are distinct from query matches returned by the index.
        from types import SimpleNamespace
        for slug in pages:
            _eligible_hit(SimpleNamespace(slug=slug, backend=search_backend))
        diagnostics["corpus_excluded"] = {reason: len(slugs) for reason, slugs in diagnostics["filtered"].items()}
        diagnostics["filtered"] = {}
        hits = _search_admitted(backend)

    # v0.6.3: embedding fallback — fts5/native 召回空或明显不足时，
    # 且 embedding_fallback 开启 + embedding connector 可用，切语义召回补充。
    # 默认关闭（embedding 慢 ~18s/50query，一般场景不需要）。
    # 触发条件：hits 空 或 召回数 < limit/2（明显召回不足）。
    if (
        len(hits) < max(1, (limit + 1) // 2)
        and strategy == "knowledge"
        and search_backend != "embedding"
        and params.get("embedding_fallback", False)
    ):
        try:
            emb_backend = get_backend("embedding", root=repo_root())
            emb_hits = _search_admitted(emb_backend)
            hits = emb_hits or hits  # embedding 补充；空则保留原 fts5 结果
        except Exception as exc:
            diagnostics["fallback_error"] = type(exc).__name__


    diagnostics["actual_backends"] = sorted({h.backend for h in hits}) or [getattr(backend, "actual_backend", search_backend)]
    diagnostics["filtered"] = {reason: len(slugs) for reason, slugs in diagnostics["filtered"].items()}
    if "like" in diagnostics["actual_backends"]:
        diagnostics["fallback_reason"] = "sqlite_fts5_unavailable"
    if owns_backend and hasattr(backend, "close"):
        backend.close()

    # v0.6.0: goal boost 在注入层——fts5 召回 top-N 后，goal 命中的页
    # 往前排（不改召回分数，只改注入顺序）。匹配 goal slug、domains 或 keywords。
    if goal_context.get("mode") != "none":
        goal_slugs = {g.get("slug") for g in goal_context.get("goals", [])}
        goal_domains = goal_context.get("domains", set())
        goal_keywords = goal_context.get("keywords", set())

        def _hit_matches_goal(hit: Any) -> bool:
            if hit.slug in goal_slugs:
                return True
            page = _get_page(hit.slug)
            if not page:
                return False
            page_area = str(page.get("area", "")).lower().strip()
            if goal_domains and page_area in goal_domains:
                return True
            if goal_keywords:
                raw_tags = page.get("tags", "")
                tag_str = " ".join(str(t) for t in raw_tags) if isinstance(raw_tags, list) else str(raw_tags or "")
                searchable = f"{page.get('title', '')} {tag_str} {page.get('body', '')}".lower()
                if any(kw in searchable for kw in goal_keywords):
                    return True
            return False

        hits.sort(key=lambda h: (not _hit_matches_goal(h), -h.score))

    # 补全 recall-hit/v1 字段：backend 返回 SearchHit（slug/title/score），
    # 其余字段从 wiki 页详情查补，保证 /query skill 和 eval 不受影响。
    results: list[dict[str, Any]] = []
    for h in hits:
        p = _get_page(h.slug)
        if not p or not p.get("file_path"):
            _logger.warning(
                "recall backend skipped hit without a current wiki page: "
                "slug=%r backend=%r",
                h.slug,
                h.backend,
            )
            continue
        try:
            uri = _uri_for_hit_path(repo_root(), p["file_path"])
        except VfsError as exc:
            _logger.warning(
                "recall backend skipped hit with a non-public wiki path: "
                "slug=%r backend=%r code=%s",
                h.slug,
                h.backend,
                exc.code,
            )
            continue
        review = p.get("review") or {}
        raw_score = float(h.score)
        small_corpus_floor = h.backend == "fts5" and raw_score < 1e-3
        # Preserve relative hit ordering when SQLite FTS5 clamps IDF to 1e-6 on tiny corpora.
        effective_rel = round(0.1 + max(0.0, raw_score) * 10_000.0, 6) if small_corpus_floor else raw_score
        entry: dict[str, Any] = {
            "schema_version": RECALL_HIT_SCHEMA,
            "channel": "knowledge",
            "rank": len(results) + 1,
            "uri": uri,
            "slug": h.slug,
            "title": p.get("title") or h.title or h.slug,
            "type": p.get("type", p.get("category", "concept")),
            "area": p.get("area", ""),
            "status": p.get("status", "active"),
            "archived": is_wiki_page_archived(p),
            "score": round(float(p.get("score", 0) or 0), 3),
            "relevance": effective_rel,
            "confidence": p.get("confidence", 0.8),
            "body_preview": _make_preview(
                p.get("body", ""),
                limit=int(params.get("inject_per_page_chars", MAX_BODY_PREVIEW)),
                # L0 零 read: fts5 hit 带的 abstract 优先 (来自 SQLite, 不读文件);
                # fallback 到 page frontmatter abstract (list_wiki_pages 已读).
                abstract=h.abstract or p.get("abstract"),
            ),
            "tags": p.get("tags", ""),
            "has_traces": bool(p.get("traces")),
            "human_reviewed_at": p.get("human_reviewed_at", ""),
            "relates_to": p.get("relates_to", ""),
            "relationship": p.get("relationship", ""),
            "backend": h.backend,
            "score_components": {
                "retrieval_score": raw_score,
                "fts5_score": raw_score,
                "backend": h.backend,
                # v0.6.0: oks 灵魂在注入层——type_boost + review_bonus +
                # generic_demotion（CV from native 6+1 的灵魂因子）。
                # 不改 fts5 召回顺序，只作为注入层 boost 标注，供 /query + eval 可见。
                "injection_boost": round(_injection_boost(p, h), 3),
                **({"small_corpus_floor": True} if small_corpus_floor else {}),
                **({"node": h.extra.get("best_node")} if h.extra.get("best_node") else {}),
            },
        }
        if review.get("lesson"):
            entry["review_lesson"] = review["lesson"]
        from .retrieval_debug import asset_context
        entry.update(asset_context(repo_root(), p))
        if p.get("artifact_kind") == "skill":
            entry["body_preview"] = str(p.get("skill_description") or "")
            entry["load_command"] = f"oks skills load {p['skill_id']} --version {p['skill_version']}"
        results.append(entry)
    pre_filter = list(results)
    if effective_min_score > 0:
        results, dropped_below = _filter_hits_by_min_score(results, effective_min_score)
        diagnostics["min_score"] = effective_min_score
        if dropped_below:
            diagnostics.setdefault("filtered", {})["below_min_score"] = dropped_below
        diagnostics["abstained"] = len(results) == 0
    actual_backend = (diagnostics.get("actual_backends") or [search_backend or "fts5"])[0]
    _record_score_summary(
        diagnostics,
        backend_name=actual_backend,
        pre_filter_hits=pre_filter,
        kept_hits=results,
        effective_min_score=effective_min_score,
        explain=explain,
    )
    return _apply_budget(results, params)


def _recall_knowledge_with_context(
    *,
    query: str,
    topic_id: int | None,
    limit: int,
    scope: str | None,
    goal_context: dict[str, Any],
    explain: bool,
    type_filter: str | None = None,
    candidate_pages: list[dict] | None = None,
    diagnostics: dict | None = None,
    params: dict | None = None,
    min_score: float | None = None,
) -> list[dict[str, Any]]:
    all_pages = list_wiki_pages() if candidate_pages is None else candidate_pages
    params = load_recall_params() if params is None else params
    effective_min_score = _resolve_min_score(min_score, params)
    from .memory_policy import admission
    validity_mode = params.get('memory_validity', 'shadow')
    validity, report = admission(all_pages, validity_mode)
    if diagnostics is not None:
        diagnostics['memory_validity'] = report
    if validity_mode == 'enforce':
        all_pages = [p for p in all_pages if validity[p['slug']]['eligible']]
    if not all_pages:
        if effective_min_score > 0 and diagnostics is not None:
            diagnostics["min_score"] = effective_min_score
            diagnostics["abstained"] = True
        return []

    scope_areas = {s.strip().lower() for s in scope.split(",") if s.strip()} if scope else set()
    type_lower = type_filter.lower().strip() if type_filter else ""
    query_lower = query.lower().strip() if query else ""
    query_tokens = _tokenize(query_lower)

    scored: list[tuple[float, dict, dict[str, Any]]] = []
    # IDF 加权（CV from TreeSearch estimate_idf）：全库 body+title 估 IDF，
    # 稀有 query term 权重高，避免常见词淹没信号。
    query_terms = list(query_tokens)
    idf = estimate_idf(
        query_terms,
        [f"{p.get('title', '')} {p.get('body', '')}" for p in all_pages],
    )
    for item in all_pages:
        if not is_recallable_wiki_page(item):
            continue

        if scope_areas and str(item.get("area", "")).lower().strip() not in scope_areas:
            continue

        item_type = str(item.get("type", item.get("category", "concept")))
        if type_lower and item_type.lower().strip() != type_lower:
            continue

        components = _compute_relevance_components(
            item,
            query_lower,
            query_tokens,
            topic_id,
            goal_context,
            idf=idf,
        )
        relevance = components["final_score"]
        if relevance > 0:
            scored.append((relevance, item, components))

    scored.sort(key=lambda x: (-x[0], x[1]["slug"]))

    results: list[dict[str, Any]] = []
    for rank, (relevance, item, components) in enumerate(scored[:limit], start=1):
        review = item.get("review") or {}
        entry: dict[str, Any] = {
            "schema_version": RECALL_HIT_SCHEMA,
            "channel": "knowledge",
            "rank": rank,
            "uri": _uri_for_hit_path(repo_root(), item["file_path"]),
            "slug": item["slug"],
            "title": item.get("title", item["slug"]),
            "type": item.get("type", item.get("category", "concept")),
            "area": item.get("area", ""),
            "status": item.get("status", "active"),
            "archived": is_wiki_page_archived(item),
            "score": round(item.get("score", 0), 3),
            "relevance": round(relevance, 3),
            "confidence": item.get("confidence", 0.8),
            "body_preview": _make_preview(
                item.get("body", ""),
                MAX_BODY_PREVIEW,
                abstract=item.get("abstract"),
            ),
            "tags": item.get("tags", ""),
            "has_traces": bool(item.get("traces")),
            # The /query skill derives [verified] from one of two recorded
            # facts: trace evidence, or a human review. Both must be visible
            # here or the label rule cannot be applied.
            "human_reviewed_at": item.get("human_reviewed_at", ""),
            "relates_to": item.get("relates_to", ""),
            "relationship": item.get("relationship", ""),
        }
        if review.get("lesson"):
            entry["review_lesson"] = review["lesson"][:200]
        from .retrieval_debug import asset_context
        entry.update(asset_context(repo_root(), item))
        entry["backend"] = "native"
        if item.get("artifact_kind") == "skill":
            entry["body_preview"] = str(item.get("skill_description") or "")
            entry["load_command"] = f"oks skills load {item.get('skill_id')} --version {item.get('skill_version')}"
        if explain:
            entry["score_components"] = {
                key: round(value, 6) if isinstance(value, float) else value
                for key, value in components.items()
                if key not in {"reasons", "goal_matches"}
            }
            entry["reasons"] = components["reasons"]
            entry["goal_matches"] = components["goal_matches"]
        results.append(entry)

    pre_filter = list(results)
    if effective_min_score > 0:
        results, dropped_below = _filter_hits_by_min_score(results, effective_min_score)
        if diagnostics is not None:
            diagnostics["min_score"] = effective_min_score
            if dropped_below:
                filtered = diagnostics.setdefault("filtered", {})
                if isinstance(filtered, dict):
                    filtered["below_min_score"] = dropped_below
            diagnostics["abstained"] = len(results) == 0
    _record_score_summary(
        diagnostics,
        backend_name="native",
        pre_filter_hits=pre_filter,
        kept_hits=results,
        effective_min_score=effective_min_score,
        explain=explain,
    )

    return _apply_budget(results, params)


def _tokenize(text: str) -> set[str]:
    """Split text into search tokens using jieba when available."""
    stopwords = {
        "the", "a", "an", "is", "are", "was", "were", "be", "been",
        "to", "of", "in", "on", "at", "for", "with", "and", "or", "not",
        "this", "that", "it", "from", "by", "as", "how", "what", "why",
        "的", "了", "是", "在", "和", "与", "或", "也", "都", "就", "这", "那",
    }
    raw_words: list[str]
    try:
        import jieba

        import logging as _logging
        jieba.setLogLevel(_logging.WARNING)  # silence "Building prefix dict" chatter
        raw_words = list(jieba.cut_for_search(text))
    except Exception:
        raw_words = text.split()

    tokens = set()
    # Markdown punctuation must go: the jieba-less fallback only splits on
    # whitespace, so `**git**` and `` `oks` `` would survive as tokens that can
    # never match a clean query token now that both sides are tokenized.
    _strip_chars = ".,!?;:\"'()[]{}*_`~#>，。！？；：''""（）【】"
    for word in raw_words:
        word = word.strip(_strip_chars)
        if len(word) < 2 or word in stopwords:
            continue
        tokens.add(word)
    return tokens


# ── IDF-weighted token overlap (CV from TreeSearch heuristics.py, shibing624) ──
# Pure functions, no extra deps. estimate_idf uses smooth IDF:
# log((N+1)/(df+1)) + 1 to avoid zero weights for unseen terms.


def estimate_idf(terms: list[str], corpus_texts: list[str]) -> dict[str, float]:
    """Estimate smooth IDF weights for query terms from a corpus.

    Uses smooth IDF: log((N + 1) / (df + 1)) + 1 to avoid zero weights.
    Corpus is typically all wiki page texts in scope.
    """
    n = len(corpus_texts)
    if n == 0:
        return {t: 1.0 for t in terms}
    df: dict[str, int] = {t: 0 for t in terms}
    for text in corpus_texts:
        text_lower = text.lower()
        for t in terms:
            if t in text_lower:
                df[t] += 1
    return {t: math.log((n + 1) / (df[t] + 1)) + 1.0 for t in terms}


def compute_term_overlap(text: str, terms: list[str], idf: dict[str, float] | None = None) -> float:
    """Compute IDF-weighted fraction of query terms that appear in text.

    Rare terms (high IDF) contribute more than common terms. Falls back to
    uniform weighting when idf is None. Returns a value in [0.0, 1.0].
    """
    if not text or not terms:
        return 0.0
    text_lower = text.lower()
    if idf:
        total_w = sum(idf.get(t, 1.0) for t in terms)
        if total_w <= 0:
            return 0.0
        hit_w = sum(idf.get(t, 1.0) for t in terms if t in text_lower)
        return hit_w / total_w
    matched = sum(1 for t in terms if t in text_lower)
    return matched / len(terms)


def check_title_match(title: str, terms: list[str]) -> bool:
    """Check if any query term appears in the title (CV from TreeSearch)."""
    if not title or not terms:
        return False
    title_lower = title.lower()
    return any(t in title_lower for t in terms)


# 通用目录性页（学习迁移自 TreeSearch is_generic_section + _GENERIC_SECTIONS）
_GENERIC_PAGE_TITLES = frozenset({
    "index", "overview", "readme", "目录", "概述", "总览", "首页",
    "introduction", "conclusion", "background", "summary",
})


def is_generic_page(title: str) -> bool:
    """通用目录性页降权（学习迁移自 TreeSearch is_generic_section）。

    这类页（index/overview/README/概述）信息密度低——BM25/token 命中多但
    很少含精确答案，×0.5 降权避免淹没具体策略页。
    """
    if not title:
        return False
    return title.strip().lower() in _GENERIC_PAGE_TITLES


# v0.6.0: oks 灵魂在注入层——把 native 6+1 的 type_boost + review_bonus +
# generic_demotion 搬到 fts5 注入层。不改召回顺序，只作为 boost 标注。
_INJECT_TYPE_BOOST = {"anti-pattern": 1.5, "strategy": 0.8, "concept": 0.6}


def _injection_boost(page: dict, hit) -> float:
    """注入层灵魂 boost（CV from native 6+1 的非召回因子）。

    type_boost（anti-pattern ×1.5 > strategy ×0.8 > concept ×0.6）+
    review_bonus（有 human review lesson ×1.2）+ generic_demotion（目录页 ×0.5）。
    与 memory curve（store.py 独立算的 page score）叠加——召回用 fts5 BM25，
    注入用 oks 灵魂。返回乘数（1.0 基准）。
    """
    wiki_type = str(page.get("type", page.get("category", "concept")))
    boost = _INJECT_TYPE_BOOST.get(wiki_type, 0.5)
    review = page.get("review") or {}
    if review.get("lesson"):
        boost *= 1.2  # 有人类审核教训的 page 注入优先
    if is_generic_page(page.get("title", "")):
        boost *= 0.5  # 目录页降权
    return round(boost, 3)


def _compute_relevance(
    item: dict,
    query_lower: str,
    query_tokens: set[str],
    topic_id: int | None,
    goal_domains: set[str] | None = None,
    goal_keywords: set[str] | None = None,
) -> float:
    """Compatibility wrapper returning only the final relevance score."""
    context = {
        "mode": "legacy",
        "requested": "legacy",
        "goals": [],
        "domains": goal_domains or set(),
        "keywords": goal_keywords or set(),
    }
    return _compute_relevance_components(
        item, query_lower, query_tokens, topic_id, context
    )["final_score"]


def _compute_relevance_components(
    item: dict,
    query_lower: str,
    query_tokens: set[str],
    topic_id: int | None,
    goal_context: dict[str, Any],
    idf: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute relevance and retain every component used in the score."""
    reasons: list[str] = []

    title = item.get("title", "").lower()
    body = item.get("body", "").lower()
    tags_raw = item.get("tags", "")
    if isinstance(tags_raw, list):
        tags = " ".join(str(t) for t in tags_raw).lower()
    else:
        tags = str(tags_raw).lower()

    searchable = f"{title} {body} {tags}"
    # Token overlap must compare tokens, not substrings: `token in searchable`
    # counted "go" as a hit inside "golang" and "algorithms". Substring intent
    # is already covered by the dedicated title/body substring factor below.
    page_tokens = _tokenize(searchable)
    overlap_count = len(query_tokens & page_tokens)
    # IDF 加权 token overlap（CV from TreeSearch compute_term_overlap）：
    # 稀有 term 命中权重高，加在原 count*0.3 之上作 bonus。
    idf_overlap = compute_term_overlap(searchable, list(query_tokens), idf)
    token_overlap = overlap_count * 0.3 + idf_overlap * 1.0
    if overlap_count:
        reasons.append(f"token-overlap:{overlap_count}")
    if idf_overlap > 0:
        reasons.append(f"idf-overlap:{idf_overlap:.2f}")

    title_substring = 0.0
    body_substring = 0.0
    # Title term boost（CV from TreeSearch check_title_match）：query term
    # 逐个命中 title，每个 +0.3。整 query substring（下）是更强的 1.0。
    title_terms_hit = sum(1 for t in query_tokens if t in title)
    title_term_boost = title_terms_hit * 0.3
    if title_terms_hit:
        reasons.append(f"title-terms:{title_terms_hit}")
    if query_lower and len(query_lower) > 3:
        if query_lower in title:
            title_substring = 1.0
            reasons.append("title-substring")
        if query_lower in body:
            body_substring = 0.5
            reasons.append("body-substring")

    topic_trace = 0.0
    if topic_id is not None:
        traces = item.get("traces") or []
        for trace in traces:
            if trace.get("kind") == "discuss" and str(trace.get("id")) == str(topic_id):
                topic_trace = 2.0
                reasons.append(f"topic-trace:{topic_id}")
                break

    base = token_overlap + title_substring + title_term_boost + body_substring + topic_trace
    has_query = bool(query_lower.strip() or query_tokens or topic_id is not None)
    wiki_type = item.get("type", item.get("category", "concept"))
    type_boost = {
        "anti-pattern": 1.5,
        "strategy": 0.8,
        "concept": 0.6,
    }
    type_multiplier = type_boost.get(wiki_type, 0.5)
    # 通用页降权（学习迁移自 TreeSearch is_generic_section）：index/overview 等
    # 目录性页 ×0.5，避免淹没具体策略页。
    generic_demotion = 0.5 if is_generic_page(item.get("title", "")) else 1.0
    typed_base = base * type_multiplier * generic_demotion
    if generic_demotion < 1.0:
        reasons.append("generic-page:demoted")

    components: dict[str, Any] = {
        "token_overlap_count": overlap_count,
        "token_overlap": token_overlap,
        "title_substring": title_substring,
        "title_term_boost": title_term_boost,
        "idf_overlap": idf_overlap,
        "body_substring": body_substring,
        "topic_trace": topic_trace,
        "base_score": base,
        "type_multiplier": type_multiplier,
        "generic_demotion": generic_demotion,
        "typed_base": typed_base,
        "review_decision": 0.0,
        "review_failure": 0.0,
        "memory_score": 0.0,
        "goal_area": 0.0,
        "goal_keyword": 0.0,
        "final_score": 0.0,
        "reasons": reasons,
        "goal_matches": [],
    }

    if has_query and base == 0:
        reasons.append("filtered:no-query-match")
        return components

    relevance = typed_base
    if base:
        reasons.append(f"type:{wiki_type}x{type_multiplier:g}")

    review = item.get("review")
    if review and isinstance(review, dict):
        if review.get("decision_correct") is False:
            components["review_decision"] = 2.0
            relevance += components["review_decision"]
            reasons.append("review:incorrect-decision")
        if review.get("outcome") == "failure":
            components["review_failure"] = 1.0
            relevance += components["review_failure"]
            reasons.append("review:failure")

    score = float(item.get("score", 0) or 0)
    components["memory_score"] = score * 0.5
    relevance += components["memory_score"]
    if components["memory_score"]:
        reasons.append("memory-score")

    goal_domains: set[str] = goal_context.get("domains", set())
    goal_keywords: set[str] = goal_context.get("keywords", set())
    page_area = str(item.get("area", "")).lower().strip()
    area_match = bool(goal_domains and page_area in goal_domains)
    keyword_matches = sorted(kw for kw in goal_keywords if kw in searchable)

    if relevance > 0 and area_match:
        components["goal_area"] = 0.8
        relevance += components["goal_area"]
        reasons.append(f"goal-area:{page_area}")
    if relevance > 0 and keyword_matches:
        components["goal_keyword"] = 0.4
        relevance += components["goal_keyword"]
        reasons.append(f"goal-keyword:{','.join(keyword_matches)}")

    goal_matches: list[dict[str, Any]] = []
    for goal in goal_context.get("goals", []):
        matched_keywords = sorted(
            keyword for keyword in goal.get("keywords", set()) if keyword in searchable
        )
        matched_area = bool(page_area and page_area in goal.get("domains", set()))
        if matched_area or matched_keywords:
            goal_matches.append({
                "slug": goal.get("slug", ""),
                "area": matched_area,
                "keywords": matched_keywords,
            })

    components["goal_matches"] = goal_matches
    components["final_score"] = relevance
    return components


def _matches_query(content: str, query_lower: str, query_tokens: set[str]) -> bool:
    """Decide whether an episodic file is a candidate at all.

    Token comparison is on tokens, not substrings: `token in content` let "go"
    match "algorithms" and pulled unrelated files into the agent's context. The
    whole-query substring branch is deliberate — it catches exact phrases.
    """
    if query_lower and len(query_lower) > 3 and query_lower in content:
        return True
    if query_tokens:
        return bool(query_tokens & _tokenize(content))
    return bool(query_lower and query_lower in content)


def _freshness_score(file_path: Path) -> float:
    try:
        mtime = datetime.fromtimestamp(file_path.stat().st_mtime, tz=UTC)
    except (OSError, ValueError):
        return 0.5
    days_old = max(0, (datetime.now(UTC) - mtime).days)
    return max(0.01, 1.0 * (0.95 ** days_old))

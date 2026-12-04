"""Knowledge health check — validates wiki integrity.

Extracted from autpilot-web/backend/app/services/knowledge_health.py.
Removed KnowledgeStore dependency. Uses store.repo_root().
"""
from __future__ import annotations

import logging
from pathlib import Path
import re

import yaml

from knowledge_studio.store import repo_root, wiki_dir, drafts_dir, raw_dir

_logger = logging.getLogger(__name__)

WIKI_TYPES = {"concept", "strategy", "anti-pattern"}
# ``published`` was used by older KB instances. Keep accepting it so lint is
# compatible with existing files; new writes continue to use ``active``.
WIKI_STATUSES = {"provisional", "active", "stale", "dropped", "superseded", "published"}
RELATIONSHIPS = {"supersedes", "enriches", "confirms", "challenges"}


def run_health_check() -> dict:
    """Run all health checks. Returns {errors, warnings, info, summary}."""

    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    wd = wiki_dir()
    total_pages = 0
    orphan_pages = 0
    dropped_pages = 0
    # v0.6.0: backlink audit — 收集所有 page 的 relates_to，检查双向链接
    # A.relates_to=B 时 B 应有反向引用（relates_to=A 或 body 含 [[A]]/[A](.) 链接）
    relates_map: dict[str, list[tuple[str, str]]] = {}  # slug -> [(target, relationship)]
    body_links_map: dict[str, set[str]] = {}  # slug -> {linked_target_slugs}
    slug_set: set[str] = set()
    if wd.is_dir():
        for md in sorted(wd.rglob("*.md")):
            if md.name.lower() in {"index.md", "readme.md"}:
                continue
            total_pages += 1
            result, meta, body = _check_wiki_page(md, errors, warnings)
            if result == "orphan":
                orphan_pages += 1
            elif result == "dropped":
                dropped_pages += 1
            if isinstance(meta, dict):
                slug = str(meta.get("slug") or md.stem).strip() or md.stem
                slug_set.add(slug)
                rt = meta.get("relates_to")
                if rt:
                    rel = str(meta.get("relationship") or "see-also")
                    items = [rt] if isinstance(rt, str) else (rt if isinstance(rt, list) else [])
                    for t in items:
                        if isinstance(t, str) and t.strip():
                            relates_map.setdefault(slug, []).append((t.strip(), rel))
                if body:
                    body_links_map[slug] = _extract_body_slug_links(body)

    # backlink audit: A→B 时检查 B 是否反向引用 A（relates_to 或正文 [[A]] / [...](A) 链接）
    for src, targets in relates_map.items():
        for target, rel in targets:
            if target not in slug_set:
                warnings.append(f"Backlink: {src} relates_to '{target}' but no such page exists")
                continue
            reverse = relates_map.get(target, [])
            reverse_targets = {t for t, _ in reverse} | body_links_map.get(target, set())
            if src not in reverse_targets:
                warnings.append(
                    f"Backlink: {src} →{rel}→ {target} but {target} does not link back to {src}"
                )

    dd = drafts_dir()
    total_drafts = 0
    if dd.is_dir():
        for md in sorted(dd.glob("*.md")):
            total_drafts += 1
            try:
                text = md.read_text(encoding="utf-8")
                if not text.startswith("---"):
                    warnings.append(f"Draft missing frontmatter: {md.name}")
            except Exception as e:
                errors.append(f"Draft unreadable: {md.name} — {e}")

    rd = raw_dir()
    if not rd.exists():
        warnings.append("raw/ directory not found")
    info.append(f"Wiki pages: {total_pages} (dropped: {dropped_pages}, orphan: {orphan_pages})")
    info.append(f"Drafts: {total_drafts}")

    active_pages = total_pages - dropped_pages
    coverage = (active_pages / total_pages * 100) if total_pages > 0 else 0
    info.append(f"Active coverage: {coverage:.0f}%")

    _check_recall_params_audit(errors, warnings)

    return {
        "errors": errors,
        "warnings": warnings,
        "info": info,
        "summary": {
            "errors": len(errors),
            "warnings": len(warnings),
            "info": len(info),
            "total_wiki_pages": total_pages,
            "dropped": dropped_pages,
            "orphan": orphan_pages,
            "total_drafts": total_drafts,
            "coverage_pct": round(coverage, 1),
        },
    }


_WIKILINK_RE = re.compile(r"(?<!\\)\[\[([^\]|#\n]+)(?:[#|][^\]]*)?\]\]")
_MDLINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)#\s]+)(?:#[^)]*)?\)")


def _extract_body_slug_links(body: str) -> set[str]:
    linked: set[str] = set()
    for m in _WIKILINK_RE.finditer(body):
        raw = m.group(1).strip()
        if raw:
            linked.add(Path(raw).stem)
    for m in _MDLINK_RE.finditer(body):
        raw = m.group(1).strip()
        if raw and not raw.startswith(("http://", "https://", "mailto:")):
            linked.add(Path(raw).stem)
    return linked


def _check_wiki_page(md: Path, errors: list, warnings: list) -> tuple[str, dict | None, str]:
    try:
        text = md.read_text(encoding="utf-8")
        if not text.startswith("---"):
            warnings.append(f"Wiki page missing frontmatter: {md.name}")
            return "orphan", None, text
        parts = text.split("---", 2)
        if len(parts) < 3:
            warnings.append(f"Wiki page malformed frontmatter: {md.name}")
            return "orphan", None, ""
        loaded = yaml.safe_load(parts[1].strip())
        if loaded is None:
            meta: dict = {}
        elif isinstance(loaded, dict):
            meta = loaded
        else:
            warnings.append(f"Wiki page malformed frontmatter (expected mapping): {md.name}")
            return "orphan", None, parts[2]
        body = parts[2]
        for field in ("title", "type", "area"):
            if not meta.get(field):
                warnings.append(f"Wiki page {md.name} missing '{field}'")

        if meta.get("type") and meta["type"] not in WIKI_TYPES:
            warnings.append(f"Wiki page {md.name} has invalid 'type': {meta['type']}")
        if meta.get("status", "active") not in WIKI_STATUSES:
            warnings.append(f"Wiki page {md.name} has invalid 'status': {meta.get('status')}")
        for field in ("importance", "confidence"):
            if field in meta:
                value = meta[field]
                if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
                    warnings.append(f"Wiki page {md.name} has invalid '{field}': expected 0..1")
        for field in ("pinned", "archived"):
            if field in meta and not isinstance(meta[field], bool):
                warnings.append(f"Wiki page {md.name} has invalid '{field}': expected boolean")
        if "traces" in meta and not isinstance(meta["traces"], list):
            warnings.append(f"Wiki page {md.name} has invalid 'traces': expected list")
        relationship = meta.get("relationship")
        relates_to = meta.get("relates_to")
        if bool(relationship) != bool(relates_to):
            warnings.append(f"Wiki page {md.name} must pair 'relationship' with 'relates_to'")
        if relationship and relationship not in RELATIONSHIPS:
            warnings.append(f"Wiki page {md.name} has invalid 'relationship': {relationship}")
        if meta.get("status") == "superseded" and not meta.get("superseded_by"):
            warnings.append(f"Wiki page {md.name} is superseded but missing 'superseded_by'")

        status = meta.get("status", "active")
        if status == "dropped":
            return "dropped", meta, body

        tags = meta.get("tags", "")
        traces = meta.get("traces")
        if not tags and not traces:
            return "orphan", meta, body

        return "ok", meta, body
    except Exception as e:
        errors.append(f"Wiki page unreadable: {md.name} — {e}")
        return "orphan", None, ""


def _check_recall_params_audit(errors: list[str], warnings: list[str]) -> None:
    """P6 audit: recall.yaml 每个 section/key 必须被 load_recall_params 读取.

    抓'定义参数但不实现'的 P6 形状 (mail/sent + budget_chars + title_only_floor
    + userprompt section 同类). v0.6.0 budget_chars 定义 6 版本后才实现 —
    本 audit 能在 v0.6.0 就抓到. v0.6.13: 抓到 userprompt section 未被读取.
    """
    ypath = Path(repo_root()) / "settings" / "recall.yaml"
    if not ypath.is_file():
        return  # 无 recall.yaml, 用 default, 不审

    try:
        data = yaml.safe_load(ypath.read_text(encoding="utf-8")) or {}
    except Exception as e:
        warnings.append(f"recall.yaml unreadable: {e}")
        return
    if not isinstance(data, dict):
        warnings.append("recall.yaml malformed: root must be a mapping")
        return

    # 读 load_recall_params 源码, 找所有 data.get("section") 读取
    import inspect
    try:
        from knowledge_studio import recall
        src = inspect.getsource(recall.load_recall_params)
    except Exception:
        return  # 源码不可读, 跳过

    def _section_read(section: str) -> bool:
        return f'data.get("{section}"' in src or f"data.get('{section}'" in src

    def _topkey_read(key: str) -> bool:
        return f'.get("{key}"' in src or f".get('{key}'" in src

    for key, val in data.items():
        if isinstance(val, dict):
            # nested section: 检查 section 是否被 load 读
            if not _section_read(key):
                warnings.append(
                    f"P6: recall.yaml section '{key}' 定义但 load_recall_params 未读取 "
                    f"(参数无效果, 应实现或删 section)"
                )
        else:
            # 顶层 key
            if not _topkey_read(key):
                warnings.append(
                    f"P6: recall.yaml key '{key}' 定义但 load_recall_params 未读取 "
                    f"(参数无效果, 应实现或删 key)"
                )

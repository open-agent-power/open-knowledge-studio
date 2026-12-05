"""FTS5 backend — CV from TreeSearch (shibing624) FTS5Index, node-level version.

SQLite FTS5 + jieba 中文分词 + node-level BM25 + column weights + 增量 diff。
每 `##` heading 段一 FTS5 row，slug 聚合多 node 命中。持久化索引。

v0.6.0 升级: flat page → node-level（每 ## 段一 row），50-case R@1
0.525(native) → 0.825(node-level)。v0.6.0+ 默认 search backend。

CV source: github.com/shibing624/TreeSearch treesearch/fts.py
Adapted: tree-node → markdown-node（## heading 切分, column weights).

为何 CV（用户决策）：
- 不假设数据少——大数据下 native 每次遍历 wiki + 实时算 IDF/title 越来越慢，
  FTS5 持久化索引 + BM25 是大数据标配
- jieba 已是 OKS 依赖，FTS5 用 stdlib sqlite3，无新依赖
- 作为 fusion 的补盲 backend + connector 扩展的参照实现
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

from . import SearchHit

_db_lock_guard = threading.Lock()
_db_locks: dict[str, threading.RLock] = {}


@contextlib.contextmanager
def _db_thread_lock(db_path: str):
    """Serialize same-process WAL/schema init and writes per SQLite file."""
    if not db_path or db_path == ":memory:":
        yield
        return
    key = os.path.normcase(os.path.abspath(db_path))
    with _db_lock_guard:
        lock = _db_locks.setdefault(key, threading.RLock())
    with lock:
        yield

# ── Markdown 解析（CV from TreeSearch parse_md_node_text）──

_RE_FRONT_MATTER = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)
_RE_CODE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_RE_HAS_CJK = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_RE_FTS5_SPECIAL = re.compile(r"[^\w\u4e00-\u9fff\u3400-\u4dbf]")
_FTS5_OPERATORS = {"AND", "OR", "NOT", "NEAR"}

# BM25 column weights: title 最重（5x），tags 次之（3x），body 基准（1x），code 轻（0.5x）
_DEFAULT_WEIGHTS = {"title": 5.0, "body": 1.0, "tags": 3.0, "code_blocks": 0.5}


@functools.lru_cache(maxsize=1)
def _check_fts5() -> bool:
    """检测当前 SQLite 是否支持 FTS5（CPython 多数发行版自带，但部分精简版没有）。"""
    try:
        with contextlib.closing(sqlite3.connect(":memory:")) as c:
            c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False


def _tokenize_for_fts(text: str) -> str:
    """FTS5 索引分词：CJK 用 jieba（复用 OKS recall._tokenize），英文靠 FTS5 unicode61。

    返回空格分隔的 token 串（FTS5 unicode61 会二次切英文）。
    """
    if not text or not text.strip():
        return ""
    if _RE_HAS_CJK.search(text):
        from ..recall import _tokenize

        # _tokenize 返回 set（含 jieba cut_for_search + stopwords），FTS5 要 list 串
        return " ".join(sorted(_tokenize(text)))
    return text  # 纯英文：FTS5 unicode61 自己切


def _parse_md(text: str) -> tuple[str, str, str]:
    """Markdown → (front_matter, body, code_blocks)。

    CV from TreeSearch ``parse_md_node_text``。code_blocks 从 body 抽出单独索引
    （代码 query 不污染正文 BM25）。
    """
    if not text:
        return "", "", ""
    front_matter = ""
    remaining = text
    m = _RE_FRONT_MATTER.match(text)
    if m:
        front_matter = m.group(1).strip()
        remaining = text[m.end():]

    code_parts: list[str] = []

    def _grab(mm: re.Match) -> str:
        code_parts.append(mm.group(1).strip())
        return ""  # 从 body 移除

    body = _RE_CODE_BLOCK.sub(_grab, remaining)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return front_matter, body, "\n".join(code_parts)


def _extract_abstract(body: str, abstract: str | None = None) -> str:
    """L0 abstract: frontmatter ``abstract`` 优先, 无则机械抽首段 (~200 字符).

    CV from OpenViking ``tiers.py`` L0 — abstract 存 SQLite 元数据, 召回 +
    body_preview 零 read body 文件. P4: 纯文本操作, 不调 AI (Dreaming 层
    可写 AI abstract 到 frontmatter, 本函数只处理无 abstract fallback).
    abstract 进 content_hash → frontmatter abstract 变了会触发重 index.
    """
    if abstract and abstract.strip():
        return abstract.strip()[:200]
    if not body:
        return ""
    lines = body.split("\n")
    idx = 0
    while idx < len(lines) and (
        not lines[idx].strip() or lines[idx].lstrip().startswith("#")
    ):
        idx += 1
    return (lines[idx].strip()[:200] if idx < len(lines) else "")


# v0.6.0: 吸收 TreeSearch 的 markdown tree parser（node-level 拆分）。
# CV source: TreeSearch `_extract_md_headings` + `_cut_md_text`。
# 把 body 按 `#` heading 切成 nodes；每个 node = heading + 该段正文。
# 无 heading 的 body 作为单一 node。code fence 内的假 heading 跳过。
_RE_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_RE_CODE_FENCE = re.compile(r"^```")


def _split_md_nodes(title: str, body: str) -> list[tuple[int, str]]:
    """title + body → [(node_idx, node_text), ...]（node-level, CV from TreeSearch）。

    - 首个 node 是 page title + title 下的引言段（第一个 heading 前的文本）
    - 后续每个 `#`/`##` heading 开一个新 node：heading 行 + 该 heading 到下一 heading 间的正文
    - code fence 内的假 heading 跳过（防误切）
    """
    if not body and not title:
        return [(0, "")]
    full = f"# {title}\n\n{body}" if title else body
    lines = full.split("\n")
    markers: list[dict] = []
    in_code = False
    for num, line in enumerate(lines, 1):
        stripped = line.strip()
        if _RE_CODE_FENCE.match(stripped):
            in_code = not in_code
            continue
        if in_code or not stripped:
            continue
        m = _RE_HEADING.match(stripped)
        if m:
            markers.append({"line_num": num})
    if not markers:
        return [(0, full.strip())]
    nodes: list[tuple[int, str]] = []
    for i, mk in enumerate(markers):
        start = mk["line_num"] - 1
        end = markers[i + 1]["line_num"] - 1 if i + 1 < len(markers) else len(lines)
        nodes.append((i, "\n".join(lines[start:end]).strip()))
    return nodes


class FTS5Backend:
    """SQLite FTS5 全文检索 backend（CV from TreeSearch FTS5Index, 平铺版）。

    每页元数据 1 行；FTS 按 Markdown node 建行。
    - BM25 + column weights（title 5x > tags 3x > body 1x > code 0.5x）
    - 增量 diff（content_hash），未变页跳过
    - 持久化（db_path）或 in-memory（None）

    FTS5 不可用时降级 LIKE（保证可用性）。
    """

    def __init__(
        self,
        root: str | None = None,
        db_path: str | None = None,
        weights: dict[str, float] | None = None,
    ) -> None:
        self._root = root
        if db_path is None and root:
            db_path = os.path.join(root, ".oks", "fts5.db")
        self._db_path = db_path or ":memory:"
        if self._db_path != ":memory:":
            # sqlite3.connect() does not create missing parent directories.
            # Create only the local derived-state directory before opening it.
            os.makedirs(os.path.dirname(os.path.abspath(self._db_path)), exist_ok=True)
        self._weights = {**_DEFAULT_WEIGHTS, **(weights or {})}
        self._use_fts5 = _check_fts5()
        with _db_thread_lock(self._db_path):
            self._conn = sqlite3.connect(self._db_path, timeout=30.0)
            try:
                self._conn.execute("PRAGMA busy_timeout=30000")
                if self._db_path != ":memory:":
                    mode_row = self._conn.execute("PRAGMA journal_mode").fetchone()
                    if not mode_row or str(mode_row[0]).lower() != "wal":
                        self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._init_db()
            except BaseException:
                with contextlib.suppress(Exception):
                    self._conn.close()
                raise
        # Explicit overrides apply to this instance while its source is unchanged.
        self._source_fingerprint: str | None = None

    def _schema_ready(self) -> bool:
        """True when the persisted schema already matches this build.

        The full path below takes a write lock (``BEGIN IMMEDIATE``) plus DDL
        parsing on every recall, which costs ~70 ms on Windows. A read-only
        probe of the same invariants lets steady-state recalls skip it.
        """
        engine = "fts5" if self._use_fts5 else "like"
        required = {"pages", "wiki_fts", "skill_fts"} if self._use_fts5 else {"pages"}
        try:
            version = self._conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            if not version or version[0] != "node-v4":
                return False
            prior_engine = self._conn.execute(
                "SELECT value FROM meta WHERE key='index_engine'"
            ).fetchone()
            if not prior_engine or prior_engine[0] != engine:
                return False
            tables = {
                row[0]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        except sqlite3.Error:
            return False
        return required.issubset(tables)

    def _init_db(self) -> None:
        if self._schema_ready():
            return
        # Serialize schema inspection and ALTERs across simultaneous Hook starts.
        # DDL must share the transaction so a failed upgrade rolls back cleanly.
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            tables = {row[0] for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            # node-v2 text rows are compatible; add only metadata columns in place.
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
            )
            cur = self._conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            if cur and cur[0] not in {"node-v2", "node-v3", "node-v4"}:
                # 旧 schema（flat page-level），DROP 重建
                self._conn.execute("DROP TABLE IF EXISTS wiki_fts")
                self._conn.execute("DROP TABLE IF EXISTS pages")
                self._conn.execute("DELETE FROM meta WHERE key='schema_version'")
            # pages 表存 content_hash 做 diff（不存全文，全文在 fts 表）
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS pages ("
                "slug TEXT PRIMARY KEY, content_hash TEXT, abstract TEXT, "
                "status TEXT NOT NULL DEFAULT 'active', "
                "archived INTEGER NOT NULL DEFAULT 0, area TEXT NOT NULL DEFAULT '', "
                "wiki_type TEXT NOT NULL DEFAULT 'concept')"
            )
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(pages)")}
            for name, definition in (
                ("title", "TEXT NOT NULL DEFAULT ''"),
                ("capability", "TEXT NOT NULL DEFAULT ''"),
                ("reviewed", "INTEGER NOT NULL DEFAULT 0"),
                ("skill_category", "TEXT NOT NULL DEFAULT ''"),
                ("status", "TEXT NOT NULL DEFAULT 'active'"),
                ("archived", "INTEGER NOT NULL DEFAULT 0"),
                ("area", "TEXT NOT NULL DEFAULT ''"),
                ("wiki_type", "TEXT NOT NULL DEFAULT 'concept'"),
            ):
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE pages ADD COLUMN {name} {definition}")
            if not cur or cur[0] != "node-v4":
                # Derived state only: force a complete source refresh after migration.
                self._conn.execute("DELETE FROM meta WHERE key='wiki_fingerprint'")
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', 'node-v4')"
            )
            if self._use_fts5:
                self._conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS wiki_fts USING fts5("
                    "slug UNINDEXED, node_idx UNINDEXED, title, body, tags, code_blocks)"
                )

            if self._use_fts5:
                self._conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS skill_fts USING fts5("
                    "slug UNINDEXED, node_idx UNINDEXED, title, body, tags, code_blocks)"
                )
            engine = "fts5" if self._use_fts5 else "like"
            prior_engine = self._conn.execute("SELECT value FROM meta WHERE key='index_engine'").fetchone()
            required = {"pages", "wiki_fts", "skill_fts"} if self._use_fts5 else {"pages"}
            missing_tables = not required.issubset(tables) and self._conn.execute(
                "SELECT 1 FROM meta WHERE key='wiki_fingerprint'"
            ).fetchone()
            if missing_tables or (prior_engine and prior_engine[0] != engine):
                # Recreated tables and an engine switch invalidate persisted
                # freshness. Replace text rows when rebuilding from the source.
                self._conn.execute("UPDATE pages SET content_hash=''")
                if self._use_fts5:
                    self._conn.execute("DELETE FROM wiki_fts")
                    self._conn.execute("DELETE FROM skill_fts")
                self._conn.execute("DELETE FROM meta WHERE key='wiki_fingerprint'")
            self._conn.execute("INSERT OR REPLACE INTO meta VALUES ('index_engine', ?)", (engine,))

    def index(self, pages: list[dict[str, Any]], *, complete: bool = False) -> None:
        """Incrementally index pages, optionally reconciling a complete Wiki snapshot.

        Content changes replace FTS rows. State/classification changes update
        only the metadata row. Complete snapshots remove absent pages.
        """
        with _db_thread_lock(self._db_path):
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                source_snapshot = self._conn.execute(
                    "SELECT value FROM meta WHERE key='wiki_fingerprint'"
                ).fetchone()
                self._index_pages(pages, complete=complete)
                # Keep this override local to this instance while its source is unchanged.
                self._conn.execute("UPDATE meta SET value='' WHERE key='wiki_fingerprint'")
        if source_snapshot and source_snapshot[0]:
            self._source_fingerprint = source_snapshot[0]

    def _index_pages(self, pages: list[dict[str, Any]], *, complete: bool) -> None:
        """Write index rows within the caller's transaction."""
        from ..recall import is_wiki_page_archived

        seen_slugs: set[str] = set()
        for page in pages:
            slug = page.get("slug") or page.get("path", "").replace(".md", "")
            if not slug:
                continue
            from knowledge_studio.knowledge_policy import is_source_material
            if is_source_material(page):
                self._conn.execute("DELETE FROM pages WHERE slug=?", (slug,))
                if self._use_fts5:
                    self._conn.execute("DELETE FROM wiki_fts WHERE slug=?", (slug,))
                continue
            seen_slugs.add(slug)
            title = str(page.get("title", ""))
            status = str(page.get("status", "active") or "active").strip().lower()
            archived = int(is_wiki_page_archived(page))
            area = str(page.get("area", "")).strip().lower()
            wiki_type = str(page.get("type", page.get("category", "concept"))).strip().lower()
            body = str(page.get("body", ""))
            tags = page.get("tags", "")
            if isinstance(tags, list):
                tags = " ".join(str(t) for t in tags)

            front, md_body, code = _parse_md(body)
            abstract = _extract_abstract(md_body, page.get("abstract"))
            capability = " ".join(str(page.get(k) or "") for k in
                                  ("skill_id", "skill_description", "skill_category")) if page.get("artifact_kind") == "skill" else ""
            reviewed = int(bool(page.get("human_reviewed_at")))
            skill_category = str(page.get("skill_category") or "")
            content = f"{title}\n{body}\n{tags}\n{code}\n{abstract}\n{capability}\n{reviewed}"
            content_hash = hashlib.md5(content.encode()).hexdigest()[:16]

            row = self._conn.execute(
                "SELECT content_hash, status, archived, area, wiki_type "
                "FROM pages WHERE slug=?", (slug,)
            ).fetchone()
            if row and row[0] == content_hash:
                metadata = (status, archived, area, wiki_type)
                if tuple(row[1:]) != metadata:
                    self._conn.execute(
                        "UPDATE pages SET status=?, archived=?, area=?, wiki_type=? "
                        "WHERE slug=?",
                        (*metadata, slug),
                    )
                continue  # 未变，跳过（增量 diff 核心）

            if row:
                self._conn.execute("DELETE FROM pages WHERE slug=?", (slug,))
                if self._use_fts5:
                    self._conn.execute("DELETE FROM wiki_fts WHERE slug=?", (slug,))

            self._conn.execute(
                "INSERT OR REPLACE INTO pages "
                "(slug, content_hash, abstract, status, archived, area, wiki_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (slug, content_hash, abstract, status, archived, area, wiki_type),
            )
            self._conn.execute("UPDATE pages SET title=?, capability=?, reviewed=?, skill_category=? WHERE slug=?",
                               (title, capability, reviewed, skill_category, slug))
            if self._use_fts5:
                self._conn.execute("DELETE FROM skill_fts WHERE slug=?", (slug,))
                if capability:
                    self._conn.execute("INSERT INTO skill_fts VALUES (?, 0, ?, ?, '', '')",
                                       (slug, _tokenize_for_fts(title), _tokenize_for_fts(capability)))
            if self._use_fts5:
                # v0.6.0: node-level 索引——吸收 TreeSearch tree parser，
                # 每个 `##` heading 段落一个 FTS5 row，多词同段出现 BM25 高分。
                nodes = _split_md_nodes(title, md_body)
                tok_title = _tokenize_for_fts(title)
                tok_tags = _tokenize_for_fts(str(tags))
                tok_code = _tokenize_for_fts(code)
                for node_idx, node_text in nodes:
                    self._conn.execute(
                        "INSERT INTO wiki_fts "
                        "(slug, node_idx, title, body, tags, code_blocks) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            slug, node_idx, tok_title,
                            _tokenize_for_fts(node_text),
                            tok_tags, tok_code,
                        ),
                    )
        if complete:
            stale_slugs = [
                row[0]
                for row in self._conn.execute("SELECT slug FROM pages")
                if row[0] not in seen_slugs
            ]
            for stale_slug in stale_slugs:
                self._conn.execute("DELETE FROM pages WHERE slug=?", (stale_slug,))
                if self._use_fts5:
                    self._conn.execute("DELETE FROM wiki_fts WHERE slug=?", (stale_slug,))
        if self._use_fts5:
            self._conn.execute("DELETE FROM skill_fts WHERE slug NOT IN (SELECT slug FROM pages)")

    def _wiki_fingerprint(self) -> str:
        """所有 wiki 文件 path+mtime+size 的 hash——变了就 stale。

        粗粒度但够用：遍历 wiki/**/*.md，只 stat（不读内容），比逐页
        content_hash 快。index() 再逐页 content_hash 做增量 diff。
        """
        import hashlib

        root = self._root
        if not root:
            from ..store import repo_root

            root = repo_root()
        wiki_dir = os.path.join(root or ".", "wiki")
        if not os.path.isdir(wiki_dir):
            return hashlib.md5().hexdigest()
        h = hashlib.md5(b"abstract-v2\n")
        for dirpath, _, filenames in os.walk(wiki_dir):
            for fn in sorted(filenames):
                if not fn.endswith(".md"):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                    h.update(f"{p}:{st.st_mtime_ns}:{st.st_size}\n".encode())
                except OSError:
                    continue
        return h.hexdigest()

    def _maybe_reindex(self) -> None:
        """lazy watch：recall 前调——fingerprint 变了才 index()。

        无后台守护进程，recall 时自动保证索引新鲜。index() 已有 content_hash
        逐页 diff，未变页跳过，所以"重索引"只处理变页，快（61 页 < 50ms）。
        """
        root = self._root
        if not root:
            from ..store import repo_root

            root = repo_root()
        if not os.path.isdir(os.path.join(root or ".", "wiki")) and not self._conn.execute(
            "SELECT 1 FROM meta WHERE key='wiki_fingerprint'"
        ).fetchone():
            # A backend with an explicitly supplied root is also useful for
            # indexing caller-provided pages without a Wiki directory.
            return
        current = self._wiki_fingerprint()
        if not current:
            return
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key='wiki_fingerprint'"
        ).fetchone()
        stored = row[0] if row else ""
        if current == stored or current == self._source_fingerprint:
            return  # 新鲜，跳过
        from ..store import parse_wiki_file

        with _db_thread_lock(self._db_path):
            with self._conn:
                # Serialize refreshes before reading source files, then recheck after waiting.
                self._conn.execute("BEGIN IMMEDIATE")
                current = self._wiki_fingerprint()
                row = self._conn.execute(
                    "SELECT value FROM meta WHERE key='wiki_fingerprint'"
                ).fetchone()
                if current == (row[0] if row else "") or current == self._source_fingerprint:
                    return
                pages, complete = [], True
                for path in (Path(root) / "wiki").rglob("*.md"):
                    if path.name == "INDEX.md":
                        continue
                    try:
                        page = parse_wiki_file(path, strict=True)
                    except OSError:
                        complete = False
                        continue
                    if page:
                        pages.append(page)
                self._index_pages(pages, complete=True)
                # Source edits during the read leave the cache stale for the next recall.
                marker = current if complete and current == self._wiki_fingerprint() else ""
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("wiki_fingerprint", marker),
                )
        self._source_fingerprint = None

    def _build_match_expr(self, query: str) -> str | None:
        """query → FTS5 MATCH 表达式（token OR 连接）。"""
        tokens = _tokenize_for_fts(query)
        if not tokens.strip():
            return None
        tokens = _RE_FTS5_SPECIAL.sub(" ", tokens)
        words = [
            w.strip()
            for w in tokens.split()
            if w and w.upper() not in _FTS5_OPERATORS
        ]
        words = [w for w in words if w]
        if not words:
            return None
        return " OR ".join(words) if len(words) > 1 else words[0]

    def search(
        self, query: str, *, limit: int = 10, scope: str | None = None, **kwargs: Any
    ) -> list[SearchHit]:
        self._maybe_reindex()  # lazy watch：stale 就增量重索引
        if limit <= 0:
            return []
        if not self._use_fts5:
            return self._search_like(query, limit=limit, scope=scope, **kwargs)

        match_expr = self._build_match_expr(query)
        if match_expr is None:
            return []

        from ..recall import _INACTIVE_WIKI_STATUSES

        strategy = kwargs.get("strategy", "knowledge")
        if strategy not in {"knowledge", "capability", "capability_body"}:
            raise ValueError("Unknown retrieval strategy")
        table = "skill_fts" if strategy == "capability" else "wiki_fts"
        w = self._weights
        # FTS5 rank is mapped to the same weighted BM25 expression. Ordering
        # through the virtual table avoids a temporary sort for broad terms.
        # Columns: slug, node_idx, title, body, tags, code_blocks.
        rank_spec = (
            f"bm25(0, 0, {w['title']}, {w['body']}, {w['tags']}, {w['code_blocks']})"
        )
        sql = (
            "SELECT f.slug, p.title, p.abstract, f.rank, f.node_idx "
            f"FROM {table} f JOIN pages p ON f.slug = p.slug "
            f"WHERE {table} MATCH ? AND f.rank MATCH ? "
            f"AND COALESCE(LOWER(TRIM(p.status)), 'active') NOT IN "
            f"({', '.join('?' for _ in _INACTIVE_WIKI_STATUSES)}) "
            f"AND COALESCE(p.archived, 0) = 0"
        )
        params: list[Any] = [match_expr, rank_spec, *_INACTIVE_WIKI_STATUSES]
        scope_set = [s.strip().lower() for s in (scope or "").split(",") if s.strip()]
        if scope_set:
            sql += f" AND LOWER(TRIM(COALESCE(p.area, ''))) IN ({', '.join('?' for _ in scope_set)})"
            params.extend(scope_set)
        type_filter = str(kwargs.get("type_filter", "") or "").strip().lower()
        if type_filter:
            sql += " AND LOWER(TRIM(COALESCE(p.wiki_type, 'concept'))) = ?"
            params.append(type_filter)
        if strategy.startswith("capability"):
            sql += " AND p.reviewed=1 AND p.status='active' AND p.capability != ''"
        category = kwargs.get("category")
        if category:
            sql += " AND (p.skill_category=? OR substr(p.skill_category, 1, ?)=?)"
            params.extend((category, len(category) + 1, category + "/"))
        sql += " ORDER BY f.rank, f.slug"
        # Each page's first ranked node is its best one. Stream until enough
        # distinct pages are found instead of repeatedly sorting wider prefixes.
        hits: list[SearchHit] = []
        seen: set[str] = set()
        cursor = self._conn.execute(sql, params)
        try:
            for slug, title, abstract, rank, node_idx in cursor:
                if slug in seen:
                    continue
                seen.add(slug)
                hits.append(SearchHit(
                    slug=slug, title=title or slug, score=float(-rank),
                    abstract=abstract or None, backend="fts5",
                    extra={"best_node": {"index": node_idx}, "strategy": strategy},
                ))
                if len(hits) >= limit:
                    break
        finally:
            cursor.close()
        return hits

    @property
    def actual_backend(self) -> str:
        return "fts5" if self._use_fts5 else "like"

    def _search_like(self, query: str, limit: int = 10, scope=None, **kwargs) -> list[SearchHit]:
        """Explicitly labelled, filtered lexical degradation; not BM25."""
        from ..recall import _INACTIVE_WIKI_STATUSES
        terms = _tokenize_for_fts(query).lower().split()
        if not terms:
            return []
        rows = self._conn.execute("SELECT slug,title,abstract,status,archived,area,wiki_type,capability,reviewed,skill_category FROM pages ORDER BY slug")
        scopes = {s.strip().lower() for s in (scope or "").split(",") if s.strip()}
        hits = []
        for slug,title,abstract,status,archived,area,kind,capability,reviewed,category in rows:
            if status in _INACTIVE_WIKI_STATUSES or archived or (scopes and area not in scopes):
                continue
            if kwargs.get("type_filter") and kind != kwargs["type_filter"]:
                continue
            wanted = kwargs.get("category")
            if wanted and category != wanted and not category.startswith(wanted + "/"):
                continue
            if str(kwargs.get("strategy", "")).startswith("capability") and (not capability or not reviewed or status != "active"):
                continue
            text = f"{title} {slug} {capability if kwargs.get('strategy') == 'capability' else abstract}".lower()
            if any(term in text for term in terms):
                hits.append(SearchHit(slug=slug,title=title or slug,score=0.1,abstract=abstract,backend="like",
                                      extra={"fallback_reason": "sqlite_fts5_unavailable"}))
                if len(hits) >= limit:
                    break
        return hits

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self) -> FTS5Backend:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def __del__(self):
        try:
            self._conn.close()
        except Exception:
            pass


__all__ = ["FTS5Backend"]

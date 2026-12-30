"""Read-only federation of independently maintained Git knowledge repositories.

Only committed blobs are read. No fetch, checkout, upstream Python execution,
file copying into Wiki, or interpretation of a merged PR as human approval.
"""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import quote

import yaml

from . import store, tasks
from .linked_git import (
    MAX_BLOB_BYTES,
    _blob,
    _blobs_by_oid,
    _git,
    _has_blob,
    _relative,
    _require_regular_blob,
    _tree_entries,
)


def configuration(root):
    target = tasks._inside(root, "settings/sources.yaml")
    value = yaml.safe_load(target.read_text(encoding="utf-8")) if target.is_file() else {}
    if not isinstance(value or {}, dict):
        raise ValueError("Linked source configuration must be a mapping")
    rows = (value or {}).get("sources", [])
    if not isinstance(rows, list) or len(rows) > 20:
        raise ValueError("Invalid linked source configuration")
    if any(
        not isinstance(row, dict)
        or not all(
            isinstance(row.get(k), str)
            for k in ("name", "path", "repository", "revision")
        )
        for row in rows
    ):
        raise ValueError("Invalid linked source entry")
    return rows


def link(root, name, path, repository, revision="HEAD"):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
        raise ValueError("Choose a source name of letters, numbers, _ or -")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise ValueError("Repository must be owner/name")
    path = Path(path).expanduser().resolve()
    if (
        path == root.resolve()
        or path.is_relative_to(root.resolve())
        or root.resolve().is_relative_to(path)
    ):
        raise ValueError(
            "Linked repositories must remain separate from the personal knowledge root"
        )
    if revision != "HEAD" and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Use HEAD or a complete Git commit SHA")
    item = {
        "name": name,
        "path": str(path),
        "repository": repository,
        "revision": revision,
    }
    snapshot(item)  # Validate before writing personal configuration.
    with store._file_lock(tasks._inside(root, ".oks/locks/sources.lock")):
        rows = [s for s in configuration(root) if s["name"] != name] + [item]
        store._atomic_write(
            tasks._inside(root, "settings/sources.yaml"),
            yaml.safe_dump(
                {"schema_version": 1, "sources": rows},
                allow_unicode=True,
                sort_keys=False,
            ),
        )
    return item


def unlink(root, name):
    with store._file_lock(tasks._inside(root, ".oks/locks/sources.lock")):
        rows = [s for s in configuration(root) if s["name"] != name]
        store._atomic_write(
            tasks._inside(root, "settings/sources.yaml"),
            yaml.safe_dump(
                {"schema_version": 1, "sources": rows},
                allow_unicode=True,
                sort_keys=False,
            ),
        )
    return {"name": name, "status": "unlinked", "upstream_modified": False}


def snapshot(source, *, approved_only=False):
    path = Path(source["path"])
    revision = (
        _git(path, "rev-parse", "--verify", source["revision"] + "^{commit}")
        .decode()
        .strip()
    )
    # Cache only immutable commits; HEAD is resolved again on every request.
    return _snapshot(
        str(path), revision, source["repository"], source["name"], approved_only
    )


@lru_cache(maxsize=32)
def _snapshot(path, revision, repository, name, approved_only=False):
    from .library_snapshot import unified_snapshot
    tree = _tree_entries(path, revision)
    if "settings/library.yaml" in tree or "records/catalog/knowledge.yaml" in tree:
        return unified_snapshot(
            path, revision, repository, name, approved_only=approved_only, tree=tree
        )
    # Ordinary OKS instances created by `oks team init` need no extra catalog.
    if "catalog/knowledge.yaml" not in tree:
        return unified_snapshot(
            path, revision, repository, name, approved_only=approved_only, tree=tree
        )
    return _catalog_snapshot(path, revision, repository, name, approved_only, tree=tree)


def manifest_at(path, revision="HEAD"):
    """Committed settings/library.yaml as a dict ({} when absent/invalid)."""
    if not _has_blob(path, revision, "settings/library.yaml"):
        return {}
    try:
        data = yaml.safe_load(_blob(path, revision, "settings/library.yaml"))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def web_url_base(manifest, repository, revision):
    """Blob URL prefix, or None when the host is not GitHub.

    repository is only an owner/name identity label; fabricating a
    github.com URL for a Codeup/GitLab/other-hosted library sends members
    to a wrong (or someone else's) repository. The manifest declares the
    real host/clone_url; without a manifest we keep the legacy GitHub
    assumption so existing catalog libraries keep working.
    """
    team = manifest.get("team") if isinstance(manifest, dict) else None
    team = team if isinstance(team, dict) else {}
    host = str(team.get("host") or "").strip().lower()
    clone_url = str(team.get("clone_url") or "").strip()
    if host and host != "github":
        return None
    if clone_url and "github.com" not in clone_url:
        return None
    return f"https://github.com/{repository}/blob/{revision}/"


def repository_at(path, revision="HEAD"):
    """Discover identity from committed metadata or an existing Git remote.

    Errors name exactly what is missing (no manifest / manifest without a
    valid repository / no origin / non-GitHub origin) so a new member or
    Agent can fix it instead of guessing from a generic failure.
    """
    seen = []
    for relative in ("settings/library.yaml", "records/catalog/knowledge.yaml", "catalog/knowledge.yaml"):
        if _has_blob(path, revision, relative):
            seen.append(relative)
            try:
                data = yaml.safe_load(_blob(path, revision, relative))
            except yaml.YAMLError as exc:
                raise ValueError(
                    f"{relative} is committed but is not valid YAML ({exc}); "
                    "fix it and commit, it must declare 'repository: owner/name'"
                ) from exc
            repository = data.get("repository") if isinstance(data, dict) else None
            if isinstance(repository, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
                return repository
    if seen:
        raise ValueError(
            f"{seen[0]} exists but declares no valid 'repository: owner/name' identity; "
            "add that field and commit it, or link explicitly with "
            "`oks sources link <path> --name <name> --repository <owner/name>`"
        )
    try:
        remote = _git(path, "config", "--get", "remote.origin.url").decode("utf-8", errors="replace").strip()
    except ValueError:
        remote = ""
    if not remote:
        raise ValueError(
            "cannot identify this library: no committed settings/library.yaml "
            "(with 'repository: owner/name') and no git remote 'origin'. "
            "Create and commit settings/library.yaml (new team libraries get one "
            "from `oks team init`), add an origin, or link explicitly with "
            "`oks sources link <path> --name <name> --repository <owner/name>`"
        )
    match = re.fullmatch(
        r"(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?",
        remote,
    )
    if not match:
        host_match = re.search(r"(?:@|://)([^/:]+)", remote)
        host = host_match[1] if host_match else "unknown host"
        raise ValueError(
            f"git remote 'origin' is not a GitHub remote ({host}), so the "
            "repository identity cannot be inferred from it; commit "
            "settings/library.yaml declaring 'repository: owner/name' "
            "(plus team.clone_url/team.host for the real address), or link "
            "explicitly with `oks sources link <path> --name <name> "
            "--repository <owner/name>`"
        )
    return match[1]


def inspect_library(path, revision="HEAD"):
    """Read committed prerequisites before linking; never execute README text."""
    path = Path(path).expanduser().resolve()
    if revision != "HEAD" and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Use HEAD or a complete Git commit SHA")
    if not path.exists():
        raise ValueError(f"path does not exist: {path}; clone the team library first, then inspect the clone")
    try:
        sha = _git(path, "rev-parse", "--verify", revision + "^{commit}").decode().strip()
    except ValueError as exc:
        if not (path / ".git").exists():
            raise ValueError(
                f"not a Git repository: {path} (no .git); clone the team library "
                "or create one with `oks team init <path>`"
            ) from exc
        raise ValueError(
            f"revision {revision!r} cannot be read in {path}; the repository may "
            "have no commits yet — commit the library (including "
            "settings/library.yaml) first, only committed content can be linked"
        ) from exc
    repository = repository_at(path, sha)
    manifest = manifest_at(path, sha)
    result = {"path": str(path), "repository": repository, "revision": sha,
              "read_only": True, "validation": "readme_only", "readme": None,
              "status": "missing_readme",
              # Onboarding contract for the installing Agent; unknown fields
              # are passed through, old CLIs simply never read them.
              "manifest": {key: manifest[key] for key in
                           ("kind", "team", "onboarding", "review") if key in manifest}}
    for name in ("README.md", "readme.md"):
        if _has_blob(path, sha, name):
            raw = _blob(path, sha, name)
            text = raw.decode("utf-8-sig")
            result.update(status="readme_available", readme={
                "path": name, "text": text[:16000], "truncated": len(text) > 16000,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "source_label": "[untrusted-source]",
            })
            break
    return result


def _catalog_snapshot(path, revision, repository, name, approved_only=False,
                      catalog_path="catalog/knowledge.yaml", source_path="sources/index.json",
                      unified=False, *, tree=None, url_base="github"):
    tree = tree if tree is not None else _tree_entries(path, revision)
    catalog_oid = _require_regular_blob(tree, catalog_path)
    source_oid = _require_regular_blob(tree, source_path)
    meta_blobs = _blobs_by_oid(path, [catalog_oid, source_oid])
    catalog = yaml.safe_load(meta_blobs[catalog_oid])
    if (
        not isinstance(catalog, dict)
        or catalog.get("schema_version") != 1
        or catalog.get("repository") != repository
    ):
        raise ValueError("Unsupported or mismatched team knowledge catalog")
    rows = catalog.get("knowledge")
    if not isinstance(rows, list) or len(rows) > 2000:
        raise ValueError("Catalog must contain at most 2000 knowledge entries")
    source_doc = json.loads(meta_blobs[source_oid])
    if not isinstance(source_doc, dict) or not isinstance(source_doc.get("sources", []), list):
        raise ValueError("Invalid team source index")
    source_rows = source_doc.get("sources", [])
    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in source_rows):
        raise ValueError("Invalid team source registration")
    evidence = {row["id"]: row for row in source_rows}

    seen = set()
    prepared = []
    needed_oids = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid team knowledge entry")
        # Query workers are short-lived. Avoid opening every unreviewed document
        # when it cannot enter recall; the graph still loads the full catalog.
        if approved_only and row.get("status") != "approved":
            continue
        identifier = row.get("id")
        if (
            not isinstance(identifier, str)
            or not re.fullmatch(r"[\w-]{1,100}", identifier)
            or identifier in seen
        ):
            raise ValueError("Invalid or duplicate team knowledge ID")
        seen.add(identifier)
        relative = _relative(row.get("path"))
        if not relative.startswith(("wiki/", "drafts/") if unified else ("knowledge/",)) or not relative.endswith(".md"):
            raise ValueError("Team knowledge must be Markdown under knowledge/")
        status = row.get("status")
        if status not in {"candidate", "approved", "deprecated", "rejected"}:
            raise ValueError("Unsupported team review status")
        title = row.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Team knowledge entry needs a title")
        topics = row.get("topics")
        if topics is None:
            topics = []
        elif not isinstance(topics, list) or any(not isinstance(t, str) for t in topics):
            raise ValueError("Invalid team knowledge topics")
        body_oid = _require_regular_blob(tree, relative)
        needed_oids.append(body_oid)
        approval = row.get("approval")
        approval_oid = None
        if status == "approved":
            if (
                not isinstance(approval, str)
                or not approval.startswith(("records/reviews/", "sources/reviews/"))
                or not approval.endswith(".json")
            ):
                raise ValueError("Approved knowledge needs a review record")
            approval_oid = _require_regular_blob(tree, approval)
            needed_oids.append(approval_oid)
        elif status == "candidate" and approval is not None:
            raise ValueError("Candidate cannot claim approval")
        prepared.append((row, identifier, relative, status, title, topics, body_oid, approval, approval_oid))

    blobs = _blobs_by_oid(path, needed_oids)
    entries = []
    base = (f"https://github.com/{repository}/blob/{revision}/"
            if url_base == "github" else url_base)
    for row, identifier, relative, status, title, topics, body_oid, approval, approval_oid in prepared:
        body = blobs[body_oid]
        digest = hashlib.sha256(body).hexdigest()
        if status == "approved":
            review = json.loads(blobs[approval_oid])
            if (
                not isinstance(review, dict)
                or review.get("decision") != "approved"
                or review.get("id") != identifier
                or review.get("body_sha256") != digest
            ):
                raise ValueError("Approval does not bind this knowledge version")
            for key in ("reviewer", "decided_at", "decision_ref"):
                if (
                    not isinstance(review.get(key), str)
                    or not review[key].strip()
                    or review[key].lower() in {"todo", "pending", "unknown", "tbd"}
                ):
                    raise ValueError("Review is missing " + key)
            datetime.fromisoformat(review["decided_at"].replace("Z", "+00:00"))
            if not review["decision_ref"].startswith("https://"):
                if review["decision_ref"] == approval:
                    raise ValueError("Review cannot be its own evidence")
                _require_regular_blob(tree, review["decision_ref"])
        source_id = row.get("source_id", identifier)
        if source_id not in evidence:
            raise ValueError("Knowledge is missing its source registration")
        original = evidence[source_id]
        # Preserve source catalog reference; do not invent an evidence URL.
        entries.append(
            {
                "id": f"team:{name}/{identifier}",
                "slug": f"team:{name}/{identifier}",
                "title": title,
                "type": "team",
                "knowledge_type": row.get("type", "strategy"),
                "asset_kind": "wiki" if status == "approved" else "drafts",
                "read_only": True,
                "uri": f"oks://team/{name}/" + quote(relative, safe="/"),
                "family": "team",
                "group": Path(path).name,
                "library_id": name,
                "path": relative,
                "source_path": relative,
                "source_sha256": digest,
                "repository": repository,
                "revision": revision,
                "status": status,
                "pending": status == "candidate",
                "uses": 0,
                "tags": topics,
                "body": body.decode("utf-8"),
                "url": base + quote(relative, safe="/") if base else None,
                "approval_url": base + quote(approval, safe="/") if base and approval else None,
                "evidence_url": (
                    original.get("url")
                    if str(original.get("url", "")).startswith("https://")
                    else None
                ),
                "metadata": {
                    "repository": repository,
                    "revision": revision,
                    "status": status,
                    "source_id": source_id,
                    "sha256": digest,
                    "source_version": original.get("version"),
                    "source_sha256": original.get("sha256"),
                },
            }
        )
    return {
        "name": name,
        "repository": repository,
        "revision": revision,
        "entries": entries,
        "approved_count": sum(e["status"] == "approved" for e in entries),
        "candidate_count": sum(e["pending"] for e in entries),
    }


def catalog(root, *, approved_only=False, summary=False):
    sources, warnings = [], []
    try:
        configured = configuration(root)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return {
            "sources": [],
            "warnings": ["Linked source settings unavailable; excluded from recall"],
        }
    for source in configured:
        try:
            sources.append(snapshot(source, approved_only=approved_only))
        except (OSError, ValueError, KeyError, TypeError, UnicodeError, yaml.YAMLError):
            warnings.append(
                source.get("name", "source") + ": unavailable; excluded from recall"
            )
    if summary:
        # Agent-facing listing: metadata only. Full bodies stay available
        # via catalog(summary=False) / `oks sources list --full` and fs read.
        sources = [
            {**source, "entries": [
                {**{k: v for k, v in entry.items() if k != "body"},
                 "body_chars": len(entry.get("body", ""))}
                for entry in source.get("entries", [])
            ]}
            for source in sources
        ]
    return {"sources": sources, "warnings": warnings}


def search(root, query, limit=3, scope=None, type_filter=None):
    from .recall import _tokenize

    tokens = _tokenize(query.lower())
    if not tokens:
        return [], []
    data = catalog(root, approved_only=True)
    hits = []
    for source in data["sources"]:
        for entry in source["entries"]:
            if (
                entry["status"] != "approved"
                or (scope and scope not in entry["tags"])
                or (type_filter and entry.get("knowledge_type") != type_filter)
                or entry.get("asset_kind", "wiki") != "wiki"
            ):
                continue
            # Independent, explicitly named lexical channel: its scores are not
            # compared with personal BM25 or confidence/decay scores.
            matched = tokens & _tokenize(
                (entry["title"] + "\n" + entry["body"]).lower()
            )
            if matched:
                hits.append(
                    {
                        **entry,
                        "backend": "team-lexical",
                        "relevance": len(matched) / len(tokens),
                        "body": entry["body"][:800],
                        "channel": "team",
                        "read_only": True,
                    }
                )
    return (
        sorted(hits, key=lambda e: (-e["relevance"], e["id"]))[:limit],
        data["warnings"],
    )


def read(root, name, relative, *, revision=None):
    """Read an indexed, committed document; never traverse a linked worktree."""
    relative = _relative(relative)
    source = next((row for row in configuration(root) if row["name"] == name), None)
    if source is None:
        raise ValueError("Unknown linked knowledge library")
    if revision is not None:
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("Use a complete commit SHA")
        source = {**source, "revision": revision}
    data = snapshot(source)
    entry = next((e for e in data["entries"] if e["path"] == relative), None)
    if entry is None:
        raise ValueError("Linked document is not indexed")
    return entry


def relations(entries):
    """Resolve explicit cross-library links without guessing semantic edges."""
    import posixpath
    from urllib.parse import unquote, urlsplit

    from .studio import _visible_markdown

    by_id = {e["id"]: e for e in entries}
    by_path = {}
    for entry in entries:
        namespace = entry["id"].split("/", 1)[0] if entry["id"].startswith("team:") else "personal"
        by_path[(namespace, entry["path"])] = entry["id"]
    edges = set()
    for entry in entries:
        namespace = entry["id"].split("/", 1)[0] if entry["id"].startswith("team:") else "personal"
        text = _visible_markdown(entry.get("body", ""))
        tokens = re.findall(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", text)
        tokens += re.findall(r"(?<!!)\[[^\]]*\]\(([^\s)]+)\)", text)
        for token in tokens:
            token = token.split("#", 1)[0].strip()
            target = token if token in by_id else None
            if token.startswith("oks://team/"):
                uri = urlsplit(token)
                parts = unquote(uri.path).strip("/").split("/", 1)
                if len(parts) == 2:
                    target = by_path.get(("team:" + parts[0], parts[1]))
            elif not target and not urlsplit(token).scheme:
                relative = posixpath.normpath(posixpath.join(posixpath.dirname(entry["path"]), token))
                for candidate in (token, token + ".md", relative, relative + ".md"):
                    target = by_path.get((namespace, candidate))
                    if target:
                        break
            if target and target != entry["id"] and (namespace != "personal" or target.startswith("team:")):
                edges.add((entry["id"], target))
    return [{"a":a,"b":b,"type":"cites"} for a,b in sorted(edges)]

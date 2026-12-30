"""Project standard OKS buckets from an immutable, independently owned library.

No checkout or linked code imports. Catalog-backed libraries retain their exact
review receipts; ordinary OKS Wiki uses the same review metadata as local Wiki.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from datetime import datetime
import hashlib
import re
from urllib.parse import quote

import yaml

BUCKETS = ("raw", "drafts", "wiki", "skills", "profiles", "records", "mail")
TYPES = {"concept", "strategy", "anti-pattern"}


class _MetadataLoader(yaml.SafeLoader):
    """Keep YAML timestamps as source strings for JSON-facing library metadata."""


_MetadataLoader.add_constructor(
    'tag:yaml.org,2002:timestamp',
    lambda loader, node: loader.construct_scalar(node),
)


def _metadata(text):
    match = re.match(r"\A\ufeff?---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.S)
    try:
        meta = yaml.load(match[1], Loader=_MetadataLoader) if match else {}
    except yaml.YAMLError as exc:
        raise ValueError("Invalid library frontmatter") from exc
    if not isinstance(meta or {}, dict):
        raise ValueError("Library frontmatter must be a mapping")
    return meta or {}


def unified_snapshot(path, revision, repository, name, *, approved_only=False, tree=None):
    from .linked_git import MAX_BLOB_BYTES, _blobs_by_oid, _require_regular_blob, _tree_entries
    from .linked_sources import _catalog_snapshot

    tree = tree if tree is not None else _tree_entries(path, revision)
    manifest = {}
    if "settings/library.yaml" in tree:
        manifest_oid = _require_regular_blob(tree, "settings/library.yaml")
        manifest = yaml.safe_load(_blobs_by_oid(path, [manifest_oid])[manifest_oid])
        declared = manifest.get("repository") if isinstance(manifest, dict) else None
        # `oks team init` writes a `local/<folder>` placeholder identity so a
        # fresh library passes its own inspect before it has a real remote.
        # That placeholder is unclaimed: an explicit --repository at link time
        # (the documented bypass) must win instead of mismatching it.
        placeholder = isinstance(declared, str) and declared.startswith("local/")
        if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
                or manifest.get("layout") != "oks"
                or (declared != repository and not placeholder)):
            raise ValueError(
                f"Invalid or mismatched library identity: settings/library.yaml "
                f"declares repository {declared!r} but linking as {repository!r}; "
                "align the manifest repository with the real owner/name and commit, "
                "or link with the declared identity"
            )
    from .linked_sources import web_url_base
    url_base = web_url_base(manifest, repository, revision)
    entries = []
    cataloged = "records/catalog/knowledge.yaml" in tree
    if cataloged:
        entries = _catalog_snapshot(
            path, revision, repository, name, approved_only,
            catalog_path="records/catalog/knowledge.yaml",
            source_path=manifest.get("source_index", "raw/sources/index.json"),
            unified=True, tree=tree, url_base=url_base,
        )["entries"]
    indexed = {e["path"] for e in entries}
    regular: list[tuple[str, str]] = []
    for relative, (mode, kind, oid, size) in tree.items():
        if kind == b"tree":
            continue
        parts = PurePosixPath(relative).parts
        if not parts or (parts[0] not in BUCKETS and relative not in {"README.md", "readme.md"}) or not relative.endswith(".md"):
            continue
        if parts[0] == 'mail' and (len(parts) != 3 or parts[1] != 'messages'):
            continue  # Only shared canonical messages, never inbox/session state.
        if any(part.startswith(".") for part in parts):
            continue
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError("Linked content must be a regular committed blob")
        if size > MAX_BLOB_BYTES:
            raise ValueError("Linked file exceeds 2 MiB")
        regular.append((relative, oid))
    if len(regular) > 2000:
        raise ValueError("Library exceeds 2000 Markdown entries")
    # A random repository is not a knowledge library.
    if not cataloged and "wiki" not in tree:
        raise ValueError("Linked repository has no standard Wiki")

    selected: list[tuple[str, str, str]] = []
    for relative, oid in sorted(regular):
        bucket = "reference" if relative in {"README.md", "readme.md"} else relative.split("/")[0]
        if relative in indexed or (cataloged and bucket in {"wiki", "drafts"}):
            continue
        if approved_only and bucket != "wiki":
            continue
        selected.append((relative, bucket, oid))

    blobs = _blobs_by_oid(path, [oid for _, _, oid in selected])
    used_ids = {e["id"] for e in entries}
    for relative, bucket, oid in selected:
        text = blobs[oid].decode("utf-8")
        message = None
        if bucket == 'mail':
            from .mail import parse_message_text
            message = parse_message_text(Path(relative), text)
            meta = message['meta']
        else:
            meta = _metadata(text)
        # Executable packages never enter knowledge recall as instructions.
        kind = "skills" if bucket == "wiki" and meta.get("skill_id") else bucket
        status = "candidate" if bucket == "drafts" else "reference"
        if bucket == "wiki":
            reviewed = meta.get("human_reviewed_at")
            if reviewed:
                datetime.fromisoformat(str(reviewed).replace("Z", "+00:00"))
            status = "approved" if reviewed else "candidate"
            if PurePosixPath(relative).name == "README.md" and not reviewed:
                status = "reference"
            if meta.get("archived") or meta.get("status") in {"archived", "deprecated", "rejected"}:
                status = "deprecated"
        if approved_only and (status != "approved" or kind != "wiki"):
            continue
        identifier = meta.get("id") or relative
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("Invalid library document identity")
        identifier = f"team:{name}/{identifier}"
        if identifier in used_ids:
            raise ValueError("Duplicate library document identity")
        used_ids.add(identifier)
        title = message['title'] if message else meta.get("title")
        if not isinstance(title, str) or not title.strip():
            heading = re.search(r"^#\s+(.+)$", text, re.M)
            title = heading[1] if heading else PurePosixPath(relative).stem
        raw_tags = meta.get("tags")
        if raw_tags is None:
            raw_tags = meta.get("topics")
        tags = [] if raw_tags is None else raw_tags
        if isinstance(tags, str):
            tags = [part.strip() for part in tags.split(",") if part.strip()]
        if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
            raise ValueError("Invalid library tags")
        digest = hashlib.sha256(text.encode()).hexdigest()
        knowledge_type = meta.get("type", meta.get("draft_type", "concept"))
        entries.append({
            "id": identifier, "slug": identifier, "title": title,
            "type": "team", "family": "team", "group": Path(path).name, "library_id": name,
            "asset_kind": kind, "knowledge_type": knowledge_type if knowledge_type in TYPES else "concept",
            "path": relative, "source_path": relative, "source_sha256": digest,
            "repository": repository, "revision": revision, "status": status,
            "pending": status == "candidate", "uses": 0, "tags": tags,
            "body": text, "read_only": True,
            "uri": f"oks://team/{name}/" + quote(relative, safe="/"),
            "url": url_base + quote(relative, safe="/") if url_base else None,
            "approval_url": None, "evidence_url": None,
            "metadata": {**meta, "repository": repository, "revision": revision,
                         "status": status, "sha256": digest, "library": name},
        })
    team = manifest.get("team") if isinstance(manifest.get("team"), dict) else {}
    return {"name": name, "repository": repository, "revision": revision,
            "layout": "oks", "host": team.get("host"), "clone_url": team.get("clone_url"),
            "entries": entries,
            "approved_count": sum(e["status"] == "approved" for e in entries),
            "candidate_count": sum(e["pending"] for e in entries)}

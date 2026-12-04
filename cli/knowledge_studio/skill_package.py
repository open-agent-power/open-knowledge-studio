"""Immutable Skill package scanning, validation, and archive unpacking.

Extracted from ``skills.py`` so package integrity, portable path rules, lineage
schemas, and exact instruction-body verification stay isolated from Wiki/Draft
CRUD, search routing, and host directory installation.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import zipfile

import yaml

from knowledge_studio import store

TYPE_DIRS = {"strategy": "strategies", "anti-pattern": "anti-patterns", "concept": "concepts"}
HOSTS = {"agents": ".agents", "claude": ".claude", "qoder": ".qoder", "codebuddy": ".codebuddy"}
SKILL_FIELDS = (
    "artifact_kind", "skill_id", "skill_version", "skill_category", "skill_description",
    "skill_package", "skill_package_sha256", "skill_manifest", "skill_manifest_sha256",
    "skill_dependencies", "raw_bundle", "skill_lineage", "skill_instruction_format",
)
MAX_FILES = 1024
MAX_BYTES = 64 * 1024 * 1024
MAX_DIFF_FILE_BYTES = 64 * 1024
MAX_DIFF_TOTAL_BYTES = 256 * 1024
MAX_DIFF_FILES = 512
MAX_DIFF_LINES = 2000
_IGNORED = {".git", "__pycache__", "node_modules", ".venv", ".DS_Store", "Thumbs.db"}
_DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _identifier(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value) or value in _DEVICES:
        raise ValueError(f"Invalid Skill identifier: {value!r}")
    return value


def validate_skill_lineage(lineage: object, *, skill_id: str | None = None,
                           skill_version: str | None = None) -> dict:
    if not isinstance(lineage, dict) or set(lineage) != {
            "schema_version", "derived_from", "upstream_base", "parents"}:
        raise ValueError("Invalid Skill lineage shape")
    if lineage.get("schema_version") != "skill-lineage/v1":
        raise ValueError("Unsupported Skill lineage schema")

    def validate_ref(ref):
        if not isinstance(ref, dict) or set(ref) != {
                "id", "version", "package_sha256", "manifest_sha256"}:
            raise ValueError("Invalid Skill lineage reference")
        identity = _identifier(ref.get("id") if isinstance(ref.get("id"), str) else "")
        for field in ("version", "package_sha256", "manifest_sha256"):
            if not isinstance(ref.get(field), str) or not re.fullmatch(r"[0-9a-f]{64}", ref[field]):
                raise ValueError("Invalid Skill lineage reference digest")
        if skill_id == identity and skill_version == ref["version"]:
            raise ValueError("Skill lineage cannot refer to itself")
        return (identity, ref["version"], ref["package_sha256"], ref["manifest_sha256"])

    validate_ref(lineage["derived_from"])
    validate_ref(lineage["upstream_base"])
    parents = lineage["parents"]
    if not isinstance(parents, list) or not 1 <= len(parents) <= 2:
        raise ValueError("Skill lineage requires one or two parent references")
    normalized = [validate_ref(parent) for parent in parents]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Skill lineage contains duplicate parents")
    return lineage


def _relative(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("Expected a portable relative path")
    parts = value.split("/")
    if any(p in {"", ".", ".."} or re.search(r'[\x00-\x1f:*?"<>|]', p)
           or p.rstrip(" .") != p or p.split(".")[0].lower() in _DEVICES for p in parts):
        raise ValueError(f"Unsafe relative path: {value!r}")
    return value


def validate_category(value: str) -> str:
    _relative(value)
    if not all(re.fullmatch(r"[a-z0-9\u4e00-\u9fff][a-z0-9\u4e00-\u9fff-]*", p) for p in value.split("/")):
        raise ValueError("Skill category must contain portable lowercase or Chinese path components")
    return value


def _inside(root: Path, relative: str) -> Path:
    relative = _relative(relative)
    target = root / relative
    current = root
    for part in PurePosixPath(relative).parts:
        current /= part
        if current.is_symlink() or current.is_junction():
            raise ValueError(f"Symlink or junction is not allowed: {relative}")
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("Path escapes the knowledge instance")
    return target


def _root(explicit: Path | str | None = None) -> Path:
    root = Path(explicit).expanduser().resolve() if explicit is not None else store.repo_root().resolve()
    if not (root / "wiki").is_dir():
        raise ValueError("Select an OKS knowledge instance before managing Skills")
    return root


def _scan(directory: Path, *, ignore: bool = False, runtime_bytecode: bool = False) -> tuple[dict[str, bytes], list[str]]:
    if directory.is_symlink() or directory.is_junction():
        raise ValueError("Skill source/target cannot be a symlink or junction")
    files: dict[str, bytes] = {}
    skipped: list[str] = []
    total = 0
    for parent, dirs, names in os.walk(directory, followlinks=False):
        for name in list(dirs):
            child = Path(parent) / name
            if child.is_symlink() or child.is_junction():
                raise ValueError(f"Symlink or junction in Skill: {child.name}")
            if ignore and name in _IGNORED:
                skipped.append(child.relative_to(directory).as_posix())
                dirs.remove(name)
        for name in names:
            child = Path(parent) / name
            relative = _relative(child.relative_to(directory).as_posix())
            if child.is_symlink() or not child.is_file():
                raise ValueError(f"Only regular files may be imported: {relative}")
            # Python may create derived bytecode when cached helpers are run.
            # Ignore only these files, not arbitrary new files or source edits.
            if runtime_bytecode and "__pycache__" in PurePosixPath(relative).parts and child.suffix == ".pyc":
                skipped.append(relative)
                continue
            if ignore and name in _IGNORED:
                skipped.append(relative)
                continue
            total += child.stat().st_size
            if total > MAX_BYTES or len(files) >= MAX_FILES:
                raise ValueError("Skill package exceeds the file or byte limit")
            files[relative] = child.read_bytes()
    _portable_names(files)
    return files, sorted(skipped)


def _hashes(files: dict[str, bytes]) -> dict[str, str]:
    return {name: _digest(data) for name, data in sorted(files.items())}


def _portable_names(names) -> None:
    """Reject paths that collide on case-insensitive hosts or with directories."""
    identities = {}
    file_names = set(names)
    for name in file_names:
        path = PurePosixPath(_relative(name))
        for component in (path, *path.parents):
            if str(component) == ".":
                continue
            value = str(component)
            previous = identities.setdefault(value.casefold(), value)
            if previous != value:
                raise ValueError("Skill paths collide on a case-insensitive host")
        if any(str(parent) in file_names for parent in path.parents):
            raise ValueError("A Skill path is both a file and a directory")


def _unpack(meta: dict, root: Path | str | None = None) -> dict[str, bytes]:
    root = _root(root)
    package_path = _inside(root, str(meta.get("skill_package", "")))
    manifest_path = _inside(root, str(meta.get("skill_manifest", "")))
    if not package_path.is_relative_to(root / "raw") or not manifest_path.is_relative_to(root / "raw"):
        raise ValueError("Skill assets must be captured under raw/")
    if package_path.stat().st_size > MAX_BYTES or manifest_path.stat().st_size > 1024 * 1024:
        raise ValueError("Skill snapshot exceeds size limits")
    payload, manifest_bytes = package_path.read_bytes(), manifest_path.read_bytes()
    if _digest(payload) != meta.get("skill_package_sha256") or _digest(manifest_bytes) != meta.get("skill_manifest_sha256"):
        raise ValueError("Skill snapshot was modified after import")
    manifest = json.loads(manifest_bytes)
    if not isinstance(manifest, dict):
        raise ValueError("Invalid Skill package manifest")
    if manifest.get("skill_id") != meta.get("skill_id") or manifest.get("version") != meta.get("skill_version"):
        raise ValueError("Skill manifest does not match the reviewed identity/version")
    if manifest.get('instruction_card_format') != meta.get('skill_instruction_format'):
        raise ValueError('Skill instruction format does not match its immutable manifest')
    if ("lineage" in manifest) != ("skill_lineage" in meta):
        raise ValueError("Skill lineage does not match its immutable package manifest")
    if "lineage" in manifest:
        if manifest["lineage"] != meta["skill_lineage"]:
            raise ValueError("Skill lineage does not match its immutable package manifest")
        validate_skill_lineage(manifest["lineage"], skill_id=meta.get("skill_id"),
                               skill_version=meta.get("skill_version"))
    files = {}
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if len(members) > MAX_FILES or sum(m.file_size for m in members) > MAX_BYTES:
                raise ValueError("Skill archive exceeds size limits")
            for member in members:
                name = _relative(member.filename)
                if member.is_dir() or name in files or ((member.external_attr >> 16) & 0o170000) == 0o120000:
                    raise ValueError("Invalid or duplicate Skill archive member")
                files[name] = archive.read(member)
    except (zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError(f"Invalid Skill archive: {exc}") from exc
    if "SKILL.md" not in files or _hashes(files) != manifest.get("files"):
        raise ValueError("Skill assets do not match their manifest")
    if _digest(_json(manifest["files"]).encode()) != manifest["version"]:
        raise ValueError("Skill version does not identify the captured files")
    return files


def _instruction_text(raw: bytes) -> str:
    try:
        text = raw.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
    except UnicodeError as exc:
        raise ValueError('Skill instruction body is not valid UTF-8') from exc
    if text.startswith('---\n'):
        parts = text.split('---', 2)
        if len(parts) < 3:
            raise ValueError('Skill instruction frontmatter is invalid')
        frontmatter = yaml.safe_load(parts[1]) or {}
        if not isinstance(frontmatter, dict):
            raise ValueError('Skill instruction frontmatter is invalid')
        text = parts[2]
    return text.strip()


def _legacy_instruction_body_matches(meta: dict, actual: str, raw: bytes, root: Path) -> bool:
    """Accept exact historical Windows bytes, never a normalized blank-line edit."""
    path = meta.get('file_path')
    if not isinstance(path, str):
        return False
    try:
        card = _inside(root, Path(path).resolve().relative_to(root).as_posix()).read_bytes()
        text = card.decode('utf-8-sig')
        starts = list(re.finditer(r'(?m)^## Skill instructions[ \t]*\r*\n', text))
        ends = list(re.finditer(r'(?m)^## Asset provenance[ \t]*\r*$', text))
        if not starts or not ends or ends[-1].start() <= starts[0].end():
            return False
        captured = text[starts[0].end():ends[-1].start()].strip()
        source = raw.decode('utf-8-sig')
        if source.startswith(('---\n', '---\r\n')):
            source = source.split('---', 2)[2]
        old_draft = source.strip().replace('\n', '\r\n')
        old_wiki = old_draft.replace('\n', '\r\n')
        candidates = {old_draft, old_wiki} if '\r\r\n' in captured else set()
        # Old reviewed cards could also be read with universal newlines and
        # rewritten while superseding or updating metadata. They have no format
        # marker. Do not extend this lossy compatibility to new review candidates.
        if meta.get('human_reviewed_at') and not meta.get('skill_instruction_format'):
            for old in (old_draft, old_wiki):
                normalized_old = old.replace('\r\n', '\n').replace('\r', '\n')
                candidates.update((normalized_old, normalized_old.replace('\n', '\r\n')))
        normalized = captured.replace('\r\n', '\n').replace('\r', '\n')
        return captured in candidates and normalized == actual
    except (OSError, ValueError, UnicodeError, IndexError):
        return False


def validate_skill_instruction_body(meta: dict, body: str, *, root: Path | str | None = None,
                                    files: dict[str, bytes] | None = None) -> None:
    """Check the captured Skill wrapper, allowing only line-ending/edge whitespace changes."""
    root = _root(root)
    files = files if files is not None else _unpack(meta, root)
    if 'skill_instruction_format' in meta and meta['skill_instruction_format'] != 'exact/v1':
        raise ValueError('Unsupported Skill instruction card format')
    if not isinstance(body, str) or 'SKILL.md' not in files:
        raise ValueError('Skill instructions are unavailable for comparison')
    expected = _instruction_text(files['SKILL.md'])
    lines = body.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    starts = [i for i, line in enumerate(lines) if re.fullmatch(r'## Skill instructions[ \t]*', line)]
    if not starts:
        raise ValueError('Skill instructions differ from immutable package; re-import source as a new package')
    start = starts[0]
    ends = [i for i, line in enumerate(lines) if i > start and re.fullmatch(r'## Asset provenance[ \t]*', line)]
    if not ends:
        raise ValueError('Skill instructions differ from immutable package; re-import source as a new package')
    actual = '\n'.join(lines[start + 1:ends[-1]]).strip()
    if actual != expected:
        if meta.get('skill_instruction_format') or not _legacy_instruction_body_matches(meta, actual, files['SKILL.md'], root):
            raise ValueError('Skill instructions differ from immutable package; re-import source as a new package')


def validate_skill_metadata(meta: dict, *, root: Path | str | None = None) -> None:
    _identifier(str(meta.get("skill_id", "")))
    if 'skill_instruction_format' in meta and meta['skill_instruction_format'] != 'exact/v1':
        raise ValueError('Unsupported Skill instruction card format')
    validate_category(str(meta.get("skill_category", "")))
    if not re.fullmatch(r"[0-9a-f]{64}", str(meta.get("skill_version", ""))):
        raise ValueError("Skill version must be a SHA256 digest")
    if "skill_lineage" in meta:
        validate_skill_lineage(meta["skill_lineage"], skill_id=meta.get("skill_id"),
                               skill_version=meta.get("skill_version"))
    _unpack(meta, root)

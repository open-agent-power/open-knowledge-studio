"""Read-only Git object primitives for federated knowledge libraries.

Only committed objects are inspected; worktrees, hooks, filters, and upstream
code are never executed. Batch helpers avoid spawning 3*N git subprocesses when
loading large team repositories.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
import subprocess

MAX_BLOB_BYTES = 2 * 1024 * 1024
_REGULAR_MODES = {b"100644", b"100755"}


def _git(path: str | Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    try:
        return subprocess.check_output(
            [
                "git",
                "--no-optional-locks",
                "--no-replace-objects",
                "-C",
                str(path),
                *args,
            ],
            input=input_bytes,
            stderr=subprocess.PIPE,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(
            "Linked repository is unavailable or revision cannot be read"
        ) from exc


def _relative(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected a repository-relative path")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or any(p in {"..", ".git"} for p in path.parts)
        or "\\" in value
        or "\x00" in value
    ):
        raise ValueError("Unsafe linked path")
    return path.as_posix()


def _has_blob(path: str | Path, revision: str, relative: str) -> bool:
    return bool(_git(path, "ls-tree", "-z", revision, "--", _relative(relative)))


def _blob(path: str | Path, revision: str, relative: str) -> bytes:
    relative = _relative(relative)
    record = _git(path, "ls-tree", "-z", revision, "--", relative)
    if not record or len(record.rstrip(b"\0").split(b"\0")) != 1:
        raise ValueError("Linked file is missing: " + relative)
    header, name = record.rstrip(b"\0").split(b"\t", 1)
    mode, kind, oid = header.split()
    if (
        mode not in _REGULAR_MODES
        or kind != b"blob"
        or name.decode("utf-8", errors="strict") != relative
    ):
        raise ValueError("Linked file must be a regular committed blob")
    size = int(_git(path, "cat-file", "-s", oid.decode("ascii")))
    if size > MAX_BLOB_BYTES:
        raise ValueError("Linked file exceeds 2 MiB")
    return _git(path, "cat-file", "blob", oid.decode("ascii"))


def _tree_entries(
    path: str | Path, revision: str
) -> dict[str, tuple[bytes, bytes, str, int]]:
    """Return all committed tree/blob entries in one ``git ls-tree`` pass."""
    listing = _git(path, "ls-tree", "-r", "-t", "-l", "-z", "--full-tree", revision)
    entries: dict[str, tuple[bytes, bytes, str, int]] = {}
    for record in filter(None, listing.split(b"\0")):
        header, raw_path = record.split(b"\t", 1)
        mode, kind, oid_bytes, raw_size = header.split()
        relative = raw_path.decode("utf-8", errors="strict")
        size = 0 if raw_size == b"-" else int(raw_size)
        entries[relative] = (mode, kind, oid_bytes.decode("ascii"), size)
    return entries


def _require_regular_blob(
    tree: dict[str, tuple[bytes, bytes, str, int]],
    relative: str,
    *,
    non_regular_message: str = "Linked file must be a regular committed blob",
) -> str:
    """Validate ``relative`` in ``tree`` and return its Git object SHA."""
    relative = _relative(relative)
    entry = tree.get(relative)
    if entry is None:
        raise ValueError("Linked file is missing: " + relative)
    mode, kind, oid, size = entry
    if mode not in _REGULAR_MODES or kind != b"blob":
        raise ValueError(non_regular_message)
    if size > MAX_BLOB_BYTES:
        raise ValueError("Linked file exceeds 2 MiB")
    return oid


def _blobs_by_oid(path: str | Path, oids: list[str]) -> dict[str, bytes]:
    """Read multiple regular blobs in a single ``git cat-file --batch`` call."""
    unique_oids = list(dict.fromkeys(oid for oid in oids if oid))
    if not unique_oids:
        return {}
    payload = "".join(f"{oid}\n" for oid in unique_oids).encode("ascii")
    raw = _git(path, "cat-file", "--batch", input_bytes=payload)
    out: dict[str, bytes] = {}
    cursor = 0
    total = len(raw)
    for expected_oid in unique_oids:
        newline = raw.find(b"\n", cursor)
        if newline < 0:
            raise ValueError("Truncated git cat-file --batch header")
        header_parts = raw[cursor:newline].split()
        if len(header_parts) < 3 or header_parts[1] != b"blob":
            raise ValueError("Linked file must be a regular committed blob")
        oid = header_parts[0].decode("ascii", errors="strict")
        size = int(header_parts[2])
        if size > MAX_BLOB_BYTES:
            raise ValueError("Linked file exceeds 2 MiB")
        start = newline + 1
        end = start + size
        if end > total or raw[end : end + 1] != b"\n":
            raise ValueError("Corrupt git cat-file --batch stream")
        out[oid if oid == expected_oid else expected_oid] = raw[start:end]
        cursor = end + 1
    return out

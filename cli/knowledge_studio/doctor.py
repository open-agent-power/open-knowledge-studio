"""`oks doctor` — one-shot, read-only onboarding preflight.

A new member (or their Agent) runs this before/after install instead of
discovering each missing piece from a different command's failure. It only
reports; every check carries the exact fix command. Nothing is written.
"""
from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from pathlib import Path


def _check(name, state, detail, fix=None):
    row = {"name": name, "state": state, "detail": detail}
    if fix:
        row["fix"] = fix
    return row


def doctor_report() -> dict:
    checks = []

    version = sys.version_info
    checks.append(_check(
        "python",
        "ok" if version >= (3, 12) else "error",
        f"Python {platform.python_version()} ({sys.executable})",
        None if version >= (3, 12) else "Install Python 3.12+ and reinstall OKS with it (pipx install open-knowledge-studio)",
    ))

    git = shutil.which("git")
    git_detail = "git not found on PATH"
    if git:
        try:
            git_detail = subprocess.run(
                [git, "--version"], capture_output=True, text=True, timeout=5,
            ).stdout.strip() or git
        except (OSError, subprocess.SubprocessError):
            git_detail = git
    checks.append(_check(
        "git", "ok" if git else "error", git_detail,
        None if git else "Install Git; team libraries are cloned/linked as Git repositories",
    ))

    oks = shutil.which("oks")
    checks.append(_check(
        "oks_on_path",
        "ok" if oks else "warning",
        oks or "oks is not on PATH (hooks bake an interpreter path and may silently not fire)",
        None if oks else "pipx ensurepath, or run `oks hook install` so hooks bake a working interpreter",
    ))

    from .config import config_path, get_kb_root, load_config

    configured = ""
    try:
        configured = str(load_config().get("knowledge_base_path") or "")
    except Exception as exc:  # corrupt config must be reported, not raised
        checks.append(_check("config", "error", f"{config_path()}: {exc}",
                             "Fix the JSON or delete it and re-run `oks config init --kb-path <path>`"))
    if configured:
        checks.append(_check("config", "ok", f"default KB: {configured}"))
    elif not any(c["name"] == "config" for c in checks):
        checks.append(_check(
            "config", "warning", "no default knowledge base configured",
            "oks init <path>  (new)  or  oks config init --kb-path <path>  (existing)",
        ))

    root = get_kb_root()
    initialized = (root / "wiki").is_dir()
    checks.append(_check(
        "knowledge_base",
        "ok" if initialized else "error",
        f"{root}" + ("" if initialized else " — not initialized (no wiki/)"),
        None if initialized else "oks init <path> to create a personal KB, then re-run oks doctor",
    ))

    if initialized:
        from . import linked_sources

        try:
            rows = linked_sources.configuration(root)
        except Exception as exc:
            checks.append(_check("team_sources", "error", f"settings/sources.yaml unreadable: {exc}",
                                 "Fix settings/sources.yaml or re-link with `oks sources link`"))
            rows = None
        if rows is not None:
            if not rows:
                checks.append(_check(
                    "team_sources", "warning", "no team library linked",
                    "oks sources inspect <team-clone> then oks sources link <team-clone> --name team --repository <owner/name>",
                ))
            else:
                warnings = linked_sources.catalog(root, summary=True)["warnings"]
                checks.append(_check(
                    "team_sources",
                    "warning" if warnings else "ok",
                    f"{len(rows)} linked: " + ", ".join(r["name"] for r in rows)
                    + (("; " + "; ".join(warnings)) if warnings else ""),
                    "Check the clone exists and its committed settings/library.yaml matches" if warnings else None,
                ))

        wired = []
        for relative in (".claude/settings.json", ".codex/hooks.json", ".qoder/settings.json"):
            target = root / relative
            try:
                if target.is_file() and "user-prompt-recall" in target.read_text(encoding="utf-8", errors="replace"):
                    wired.append(relative)
            except OSError:
                continue
        checks.append(_check(
            "hook",
            "ok" if wired else "warning",
            ("auto-recall wired in " + ", ".join(wired)) if wired
            else "auto-recall hook not wired (explicit `oks recall` still works)",
            None if wired else "oks hook install --editor <host>, then oks hook status",
        ))

    states = {c["state"] for c in checks}
    return {
        "status": "error" if "error" in states else "warning" if "warning" in states else "ok",
        "root": str(root),
        "checks": checks,
    }

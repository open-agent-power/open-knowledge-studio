"""Shared CLI output helpers.

Command modules and the CLI entry point both import from here. Keeping the
implementation out of ``cli.py`` removes the reverse dependency that used to
re-import ``knowledge_studio.cli`` while a command was running.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import typer
from rich.console import Console

console = Console()


def validate_output_format(value: str) -> str:
    normalized = value.lower().strip()
    if normalized not in {"table", "json"}:
        console.print("[red]--format must be one of: table, json[/red]")
        raise typer.Exit(2)
    return normalized


def json_default(value):
    """Serialize YAML-native values that json cannot represent.

    Frontmatter timestamps load as datetime/date (e.g. an unquoted
    ``human_reviewed_at: 2026-12-30T10:00:00+08:00``); without this, every
    JSON/compact recall containing such a page crashed with TypeError.
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def emit_json(data) -> None:
    """Write machine-readable JSON without Rich markup or ANSI styling."""
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=json_default))

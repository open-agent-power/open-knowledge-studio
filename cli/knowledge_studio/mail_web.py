"""Packaged loopback Mail & Studio HTTP server; projections live in mail_views / mail_markdown."""
from __future__ import annotations

import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import json
from pathlib import Path
import re
from socketserver import TCPServer
import subprocess
from threading import Lock, RLock
from urllib.parse import parse_qs, urlsplit

from knowledge_studio import identity, mail, mail_knowledge, mail_media, mail_observation, mail_timeline, team_sync
from knowledge_studio.mail_activity import activity_data, delivery_records
from knowledge_studio.mail_markdown import WIKI_PAGE_CSP, _human_time, md_to_html, render_wiki_page
from knowledge_studio.mail_setup import agent_id, asset_root, validate_root
from knowledge_studio.mail_views import (
    UI_AGENT,
    _json_safe,
    _mail_verification,
    _memory_item,
    _memory_meta,
    _memory_summary,
    _verification_state,
    connection_guide,
    connection_status,
    json_bytes,
    library_document,
    member_profiles,
    memory_status,
    reply_recipients,
    visible_message,
)

ROOT = asset_root() / "mail-web"
FILES = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/mail": ("index.html", "text/html"),
    "/layout.css": ("layout.css", "text/css"),
    "/wiki-page.css": ("wiki-page.css", "text/css"),
    "/debug": ("debug.html", "text/html"),
    "/debug.js": ("debug.js", "text/javascript"),
    "/debug.css": ("debug.css", "text/css"),
    "/tasks": ("tasks.html", "text/html"),
    "/tasks.js": ("tasks.js", "text/javascript"),
    "/tasks.css": ("tasks.css", "text/css"),
    "/workspace-ui.js": ("workspace-ui.js", "text/javascript"),
    "/workspace-shell.js": ("workspace-shell.js", "text/javascript"),
    "/workspace-shell.css": ("workspace-shell.css", "text/css"),
    "/knowledge-heatmap.js": ("knowledge-heatmap.js", "text/javascript"),
    "/studio-theme.css": ("studio-theme.css", "text/css"),
    "/studio/draft-reader.js": ("studio/draft-reader.js", "text/javascript"),
    "/studio/draft-discussion.css": ("studio/draft-discussion.css", "text/css"),
    "/studio-redirect.js": ("studio-redirect.js", "text/javascript"),
}
for _asset in (
    "force-layout.js",
    "graph-labels.js",
    "tag-graph.js",
    "mail-view-model.js",
    "knowledge-browser.js",
    "knowledge-navigation.js",
):
    FILES["/" + _asset] = (_asset, "text/javascript")
for _asset in ("tag-graph.css", "knowledge-browser.css", "knowledge-reading.css", "knowledge-workspace.css"):
    FILES["/" + _asset] = (_asset, "text/css")
for _page in ("start", "review", "versions"):
    FILES["/" + _page] = (_page + ".html", "text/html")
    if _page == "review":
        FILES["/" + _page + ".js"] = (_page + ".js", "text/javascript")
        FILES["/" + _page + ".css"] = (_page + ".css", "text/css")
for _asset in ("studio.html", "studio.js", "studio-model.js", "studio.css"):
    FILES["/" + _asset] = (
        _asset,
        "text/html" if _asset.endswith(".html") else "text/css" if _asset.endswith(".css") else "text/javascript",
    )
for _module in (
    "api",
    "dom",
    "state",
    "discussion",
    "graph",
    "goals",
    "learning",
    "settings",
    "formulas",
    "knowledge",
    "knowledge-model",
    "workflow",
    "evaluation",
    "evaluation-charts",
    "files",
    "evaluation-review",
    "call-trace",
    "timeline",
    "mindmap",
    "onboarding",
    "libraries",
    "quick-search",
    "date-picker",
    "learning-graph",
    "graph-text",
    "graph-camera",
    "graph-3d",
):
    FILES[f"/studio/{_module}.js"] = (f"studio/{_module}.js", "text/javascript")
for _style in ("graph", "goals", "learning", "evaluation"):
    FILES[f"/studio/{_style}.css"] = (f"studio/{_style}.css", "text/css")
for _module in ("position-smoothing", "graph-3d.worker"):
    FILES[f"/vendor/graph-engine/{_module}.js"] = (f"vendor/graph-engine/{_module}.js", "text/javascript")
for _asset in ("katex.min.js", "katex.min.css"):
    FILES["/vendor/katex/" + _asset] = (
        "vendor/katex/" + _asset,
        "text/javascript" if _asset.endswith(".js") else "text/css",
    )
for _font in (ROOT / "vendor/katex/fonts").glob("*.woff2"):
    FILES["/vendor/katex/fonts/" + _font.name] = ("vendor/katex/fonts/" + _font.name, "font/woff2")

_WORKSPACE_TASK_GET_ROUTES = frozenset({
    "/api/workspace",
    "/api/tasks/work-review",
    "/api/tasks/workflow",
    "/api/tasks/source",
    "/api/tasks/artifact",
    "/api/tasks/options",
    "/api/tasks/goal",
    "/api/tasks/reminders",
    "/api/tasks/overview",
    "/api/tasks/review",
    "/api/tasks/handoff",
    "/api/tasks/sources",
    "/api/learning/draft",
    "/api/skills/versions",
    "/api/skills/diff",
    "/api/skills/bundled-diff",
    "/api/skills/catalog",
    "/api/skills/source",
    "/api/skills/merge-preview",
})
_EVALUATION_POST_ROUTES = frozenset({
    "/api/evaluation/import",
    "/api/evaluation/start",
    "/api/evaluation/compare",
    "/api/evaluation/review",
    "/api/evaluation/export",
    "/api/evaluation/preferences",
})
_STUDIO_POST_ROUTES = frozenset({
    "/api/studio/file",
    "/api/studio/settings",
    "/api/studio/discussion-review/request",
    "/api/studio/discussion-comments",
    "/api/studio/onboarding",
})
_TASK_SKILL_POST_ROUTES = frozenset({
    "/api/tasks/create",
    "/api/skills/import-bundled",
    "/api/skills/derive",
    "/api/skills/merge-prepare",
    "/api/tasks/reminders",
    "/api/tasks/lifecycle",
    "/api/tasks/accept-sources",
    "/api/tasks/progress",
    "/api/tasks/correction",
})
_REVIEW_POST_ROUTES = frozenset({
    "/api/feedback/review",
    "/api/feedback/withdraw-candidate",
    "/api/feedback/export",
    "/api/learning/promote",
    "/api/learning/reject",
})
_COLLAB_POST_ROUTES = frozenset({
    "/api/mail/send",
    "/api/mail/reply",
    "/api/mail/invite",
    "/api/mail/read",
    "/api/mail/archive",
    "/api/mail/unarchive",
    "/api/mail/team/sync",
})
_STATIC_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'; form-action 'self'"
)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.kb_root = getattr(self.server, "kb_root", None)
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.send_json(403, {"error": "loopback Host required"})
            return
        route = self.path.split("?", 1)[0]
        query = parse_qs(urlsplit(self.path).query)
        if route.startswith("/api/evaluation/"):
            return self._get_evaluation(route, query)
        if route.startswith("/api/studio/"):
            return self._get_studio(route, query)
        if route in {"/api/daily/overview", "/api/daily/entry"}:
            return self._get_daily(route, query)
        if route in {"/api/workspace/overview", "/api/workspace/retrieval"}:
            return self._get_workspace_overview(route)
        if route in _WORKSPACE_TASK_GET_ROUTES:
            return self._get_workspace_and_tasks(route, query)
        if route in {"/api/tasks", "/api/tasks/show"}:
            return self._get_tasks_show(route, query)
        if route == "/api/retrieval/debug":
            return self._get_retrieval_debug(query)
        if self._get_mail_or_memory(route, query):
            return
        self._serve_static_asset(route, query)

    def _get_evaluation(self, route: str, query: dict[str, list[str]]) -> None:
        from . import studio_evaluation as ev

        try:
            if route == "/api/evaluation/catalog":
                result = ev.catalog(self.kb_root)
            elif route == "/api/evaluation/run":
                result = ev.run(self.kb_root, query.get("id", [""])[0])
            elif route == "/api/evaluation/job":
                result = ev.read(self.kb_root, "jobs/" + ev.identifier(query.get("id", [""])[0]) + ".json")
            elif route == "/api/evaluation/candidates":
                from .evaluation_feedback import candidates

                result = candidates(self.kb_root)
            else:
                self.send_json(404, {"error": "Unknown evaluation view"})
                return
            self.send_json(200, result)
        except (OSError, ValueError, KeyError) as exc:
            self.send_json(400, {"error": str(exc)})

    def _get_studio(self, route: str, query: dict[str, list[str]]) -> None:
        from . import studio
        import yaml

        try:
            if route == "/api/studio/library-document":
                result = library_document(
                    self.kb_root,
                    query.get("library", [""])[0],
                    query.get("path", [""])[0],
                    query.get("revision", [""])[0],
                )
            elif route == "/api/studio/drafts":
                from .draft_discussion import graph

                result = graph(self.kb_root)
            elif route == "/api/studio/draft-reader":
                from .draft_discussion import reader

                result = reader(self.kb_root, query.get("path", [""])[0])
                if result["format"] == "text":
                    body = result["text"]
                    result["body_html"] = "<pre>" + html.escape(body) + "</pre>"
                else:
                    meta, body, _ = studio._markdown(result["text"])
                    document = result.get("body_path", result["path"])
                    result["body_html"] = mail_media.render_body(self.kb_root, document, meta, body, md_to_html)
                result["body"] = body
                if "discussion" in result:
                    result["discussion"] = self.discussion_projection(result["discussion"])
                for step in result["steps"]:
                    for artifact in step.get("inputs", []) + step.get("outputs", []):
                        if isinstance(artifact.get("text"), str):
                            artifact["html"] = md_to_html(artifact["text"])
            elif route == "/api/studio/scopes":
                result = studio.scopes(self.kb_root, query.get("kind", ["goal"])[0])
            elif route == "/api/studio/view":
                result = (
                    studio.day_view(self.kb_root, query.get("kind", ["goal"])[0], query["date"][0])
                    if "date" in query
                    else studio.view(self.kb_root, query.get("scope", [""])[0])
                )
                for item in result.get("files", {}).values():
                    if item.get("kind") == "discuss" and isinstance(item.get("text"), str):
                        meta, body, _ = studio._markdown(item["text"])
                        item["body_html"] = (mail_media.render_body(self.kb_root, item["path"], meta, body, md_to_html)
                                             if item.get("path") else md_to_html(body))
            elif route == "/api/studio/revision":
                result = studio.revision_view(self.kb_root, query.get("id", [""])[0])
                for item in result["files"].values():
                    if item.get("kind") == "discuss":
                        _, body, _ = studio._markdown(item["text"])
                        item["body_html"] = md_to_html(body)
            elif route == "/api/studio/onboarding":
                from .studio_history import onboarding

                result = onboarding(self.kb_root)
            elif route == "/api/studio/activity":
                result = studio.activity(self.kb_root, query.get("date", [""])[0])
            elif route == "/api/studio/file":
                relative = query.get("path", [""])[0]
                if relative.startswith("raw/") and Path(relative).suffix.lower() == ".txt":
                    from . import workspace

                    path = studio._path(self.kb_root, relative)
                    result = workspace._text_file(
                        self.kb_root, path.relative_to(self.kb_root.resolve()).as_posix(), {".txt"}
                    )
                    result.update(
                        title=path.stem,
                        kind="raw",
                        outline=[],
                        body=result["text"],
                        body_html="<pre>" + html.escape(result["text"]) + "</pre>",
                    )
                else:
                    result, meta, body, offset = studio._read_document(self.kb_root, relative)
                    result["outline"] = studio._outline(body, offset)
                    result["body"] = body
                    result["body_html"] = mail_media.render_body(self.kb_root, result["path"], meta, body, md_to_html)
            elif route == "/api/studio/workflow":
                from .studio_workflow import workflow

                result = workflow(self.kb_root, query.get("path", [""])[0])
            elif route == "/api/studio/discussion-workflow":
                from .studio_workflow import discussion_workflow

                result = discussion_workflow(self.kb_root, query.get("path", [""])[0])
            elif route == "/api/studio/contexts":
                result = studio.context_catalog(self.kb_root)
            elif route == "/api/studio/discussion-review":
                from . import discussion_review

                result = self.review_projection(discussion_review.read(self.kb_root, query.get("path", [""])[0]))
            elif route in {"/api/studio/discussion-document", "/api/studio/discussion-comments"}:
                from . import discussion_comments

                path = query.get("path", [""])[0]
                result = (
                    discussion_comments.document(self.kb_root, path)
                    if route.endswith("/discussion-document")
                    else discussion_comments.read(self.kb_root, path)
                )
                result = self.discussion_projection(result)
            elif route == "/api/studio/discussion-comments/image":
                from . import discussion_comments

                data, mime = discussion_comments.read_image(
                    self.kb_root, query.get("message_id", [""])[0], int(query.get("index", ["0"])[0])
                )
                self._send_bytes(200, mime, data)
                return
            elif route == "/api/studio/fs":
                from .vfs import OksUri, VfsResolver
                from .vfs_observation import execute

                operation = query.get("operation", ["ls"])[0]
                target_uri = query.get("uri", ["oks://"])[0]
                offset = int(query.get("offset", ["0"])[0])
                result = execute(
                    self.kb_root,
                    operation,
                    target_uri,
                    query=query.get("query", [""])[0],
                    offset=offset,
                    limit=int(query.get("limit", ["20000"])[0]),
                )
                if operation == "read" and query.get("render", [""])[0] == "html":
                    content = result.get("result", {}).get("content")
                    if isinstance(content, str):
                        uri = OksUri.parse(target_uri)
                        rendered = None
                        if uri.scope == "team":
                            if target_uri.lower().endswith(".md"):
                                _, body, _ = studio._markdown(content) if offset == 0 else ({}, content, 0)
                                rendered = md_to_html(body)
                        else:
                            node = VfsResolver(self.kb_root).resolve(target_uri)
                            if node.path is not None and node.path.suffix.lower() == ".md":
                                meta, body, _ = studio._markdown(content) if offset == 0 else ({}, content, 0)
                                relative = node.path.resolve().relative_to(self.kb_root.resolve()).as_posix()
                                parts = relative.split("/")
                                rendered = (mail_media.render_body(self.kb_root, relative, meta, body, md_to_html)
                                            if parts[0] in studio.READ_ROOTS and not any(x.startswith(".") for x in parts)
                                            else md_to_html(body))
                        if rendered is not None:
                            result = {**result, "rendered_html": rendered}
            elif route == "/api/studio/fs-history":
                from .vfs_observation import history

                result = history(self.kb_root)
            elif route == "/api/studio/calls":
                from .vfs_observation import history

                result = history(self.kb_root, query.get("kind", ["recall"])[0])
            elif route == "/api/studio/skills":
                result = studio.local_skills(self.kb_root)
            elif route == "/api/studio/usage":
                result = studio.usage(self.kb_root)
            elif route == "/api/studio/libraries":
                from .studio_libraries import libraries

                result = libraries(self.kb_root)
            elif route == "/api/studio/settings":
                result = studio.settings(self.kb_root)
            else:
                self.send_json(404, {"error": "Unknown workspace view"})
                return
            self.send_json(200, result)
        except (OSError, ValueError, TypeError, UnicodeError, yaml.YAMLError) as exc:
            self.send_json(400, {"error": str(exc) if isinstance(exc, ValueError) else "无法读取所选文件，原记录保留。"})

    def _get_daily(self, route: str, query: dict[str, list[str]]) -> None:
        try:
            from . import daily_capture, daily_learning

            result = (
                daily_learning.overview(self.kb_root)
                if route.endswith("/overview")
                else daily_capture.entry(self.kb_root, query.get("id", [""])[0])
            )
            self.send_json(200, result)
        except (OSError, ValueError, KeyError, TypeError, UnicodeError):
            self.send_json(400, {"error": "来源记录暂时无法读取；原文保留。"})

    def _get_workspace_overview(self, route: str) -> None:
        try:
            if route.endswith("/overview"):
                from .workspace_home import build

                result = build(self.kb_root)
            else:
                from .retrieval_audit import report

                result = report(self.kb_root)
            self.send_json(200, result)
        except (OSError, ValueError, KeyError, TypeError, UnicodeError):
            self.send_json(400, {"error": "无法完整读取工作区；原记录保留。"})

    def _get_workspace_and_tasks(self, route: str, query: dict[str, list[str]]) -> None:
        from . import workspace

        try:
            if route == "/api/workspace":
                result = workspace.diagnostics(
                    self.kb_root,
                    port=self.server.server_port,
                    local_review=self.server.local_review,
                    local_edit=self.server.local_edit,
                )
            elif route.startswith("/api/skills/") and route.rsplit("/", 1)[-1] in ("catalog", "source", "merge-preview"):
                action = route.rsplit("/", 1)[-1]
                payload = (
                    {}
                    if action == "catalog"
                    else {"ref": {"id": query.get("id", [""])[0], "version": query.get("version", [""])[0]}}
                    if action == "source"
                    else {
                        "ours": {"id": query.get("id", [""])[0], "version": query.get("version", [""])[0]},
                        "theirs": {
                            "id": query.get("upstream_id", [""])[0],
                            "version": query.get("upstream_version", [""])[0],
                        },
                    }
                )
                result = workspace.invoke(
                    self.kb_root,
                    {"catalog": "skill-catalog", "source": "skill-detail", "merge-preview": "skill-merge-preview"}[
                        action
                    ],
                    payload,
                )
            elif route == "/api/tasks/work-review":
                from .work_review import build

                result = build(self.kb_root, period=query.get("period", ["week"])[0], date=query.get("date", [None])[0])
            elif route == "/api/tasks/workflow":
                from .task_workflow import overview

                result = overview(self.kb_root, query.get("id", [""])[0])
            elif route == "/api/tasks/options":
                result = workspace.task_options(self.kb_root)
            elif route == "/api/tasks/goal":
                result = workspace.goal(self.kb_root, query.get("path", [""])[0])
            elif route == "/api/tasks/reminders":
                from .reminders import listing

                result = listing(self.kb_root, query.get("id", [""])[0])
            elif route == "/api/tasks/overview":
                from .tasks import overview

                result = overview(self.kb_root)
            elif route == "/api/tasks/review":
                result = workspace.task_review(self.kb_root, query.get("id", [""])[0])
            elif route == "/api/tasks/handoff":
                result = workspace.task_handoff(
                    self.kb_root, query.get("id", [""])[0], int(query.get("revision", ["0"])[0])
                )
            elif route == "/api/tasks/sources":
                result = workspace.task_sources(
                    self.kb_root, query.get("id", [""])[0], int(query.get("revision", ["0"])[0])
                )
            elif route == "/api/tasks/source":
                result = workspace.artifact_source(
                    self.kb_root,
                    query.get("id", [""])[0],
                    query.get("path", [""])[0],
                    int(query.get("revision", ["0"])[0]),
                    query.get("source", [""])[0],
                )
                reading = re.sub(r"^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)", "", result["text"], count=1)
                result["body_html"] = (
                    md_to_html(reading) if result["format"] == "markdown" else "<pre>" + html.escape(result["text"]) + "</pre>"
                )
            elif route == "/api/tasks/artifact":
                result = workspace.artifact(
                    self.kb_root,
                    query.get("id", [""])[0],
                    query.get("path", [""])[0],
                    int(query.get("revision", ["0"])[0]),
                )
                result["source_links"] = workspace.artifact_source_links(self.kb_root, result["path"], result["text"])
                result["body_html"] = (
                    md_to_html(result["text"])
                    if result["format"] == "markdown"
                    else "<pre>" + html.escape(result["text"]) + "</pre>"
                )
            elif route == "/api/learning/draft":
                result = workspace.draft(self.kb_root, query.get("path", [""])[0], query.get("revision", [None])[0])
                result["knowledge_base"] = str(self.kb_root)
                raw = result["text"].lstrip("\ufeff")
                front = re.match(r"^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)", raw)
                body = raw[front.end():] if front else raw
                if result.get("workflow_context") and "\n## 本次依据\n" in body.replace("\r\n", "\n"):
                    body, evidence = body.replace("\r\n", "\n").rsplit("\n## 本次依据\n", 1)
                    result["evidence_html"] = md_to_html(evidence)
                result["body_html"] = md_to_html(body)
            else:
                operation = (
                    "bundled-diff" if route.endswith("/bundled-diff") else "diff" if route.endswith("/diff") else "versions"
                )
                result = workspace.invoke(
                    self.kb_root, operation, {key: query.get(key, [""])[0] for key in ("id", "from", "to", "version")}
                )
            self.send_json(200, result)
        except (OSError, ValueError, KeyError, TypeError, UnicodeError):
            self.send_json(400, {"error": "无法读取。请核对实例、文件或修订；原记录保留。"})

    def _get_tasks_show(self, route: str, query: dict[str, list[str]]) -> None:
        from knowledge_studio import tasks

        try:
            identifier = query.get("id", [""])[0]
            self.send_json(
                200,
                {"tasks": tasks.list_tasks(self.kb_root)}
                if route == "/api/tasks"
                else {**tasks.show(self.kb_root, identifier), "knowledge_base": str(self.kb_root)},
            )
        except (OSError, ValueError, KeyError, TypeError):
            self.send_json(400, {"error": "Cannot read task; existing records preserved"})

    def _get_retrieval_debug(self, query: dict[str, list[str]]) -> None:
        from knowledge_studio.retrieval_debug import overview

        try:
            task_id = query.get("task", [None])[0]
            if task_id is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", task_id):
                raise ValueError("Invalid task filter")
            self.send_json(200, overview(self.kb_root, task_id=task_id))
        except (OSError, ValueError):
            self.send_json(400, {"error": "Cannot read local debug storage"})

    def _get_mail_or_memory(self, route: str, query: dict[str, list[str]]) -> bool:
        if route == "/api/mail/capabilities":
            self.send_json(
                200,
                {
                    "mode": self.server.mode,
                    "read_only": self.server.mode == "reader",
                    "local_review": bool(getattr(self.server, "local_review", False)),
                    "local_edit": bool(getattr(self.server, "local_edit", False)),
                    "discussion_agent": self.discussion_projection({})["agent"],
                    "viewer": "@human",
                    "knowledge_base": str(self.kb_root),
                    "knowledge_base_name": self.kb_root.name,
                    "wake_supported": False,
                    "server_id": getattr(self.server, "background_id", ""),
                    "server_pid": getattr(self.server, "background_pid", None),
                },
            )
            return True
        if route == "/api/mail/overview":
            try:
                limit = max(1, min(int(query.get("limit", ["50"])[0]), 500))
                result = mail_observation.overview_data(
                    self.kb_root,
                    UI_AGENT,
                    filter_kind=query.get("filter", ["all"])[0],
                    query=query.get("q", [""])[0],
                    limit=limit,
                    cursor=query.get("cursor", [""])[0],
                )
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
                return True
            self.send_json(200, result)
            return True
        if route == "/api/mail/knowledge-image":
            try:
                data, mime = mail_media.read_image(
                    self.kb_root, query.get("path", [""])[0], query.get("asset", [""])[0]
                )
            except (OSError, ValueError, IndexError):
                self.send_json(404, {"error": "Referenced knowledge image unavailable"})
                return True
            self._send_bytes(200, mime, data, csp="default-src 'none'; sandbox")
            return True
        if route == "/api/mail/activity":
            self.send_json(200, activity_data(self.kb_root, UI_AGENT))
            return True
        if route == "/api/mail/thread":
            from . import discussion_comments, discussion_review

            thread_id = query.get("id", [""])[0]
            rows = mail.thread_messages(self.kb_root, thread_id, UI_AGENT)
            if not rows:
                self.send_json(404, {"error": "thread not found"})
                return True
            deliveries = delivery_records(self.kb_root, rows)
            messages = []
            for row in rows:
                meta = row["meta"]
                state = row.get("state") or {}
                message = {
                    **meta,
                    "title": row.get("title", ""),
                    "body": row["body"],
                    "body_html": md_to_html(row["body"]),
                    "read_at": state.get("read_at"),
                    "deliveries": deliveries.get(str(meta.get("message_id")), []),
                }
                display_body = discussion_review.message_text(row, rows)
                comment_projection = discussion_comments.message_projection(self.kb_root, row)
                if comment_projection is not None:
                    display_body = comment_projection["text"]
                    message["images"] = comment_projection["images"]
                if display_body is not None:
                    message["display_body"] = display_body
                messages.append(message)
            self.send_json(
                200,
                {
                    "thread_id": thread_id,
                    "messages": messages,
                    "title": rows[0].get("title", "未命名对话"),
                    "observation": mail_observation.thread_observation(self.kb_root, rows),
                    "state": "archived"
                    if all((row.get("state") or {}).get("archived_at") for row in rows)
                    else "open",
                },
            )
            return True
        if route == "/api/mail/status":
            self.send_json(200, connection_status(self.kb_root, UI_AGENT))
            return True
        if route == "/api/mail/team":
            self.send_json(200, team_sync.status(self.kb_root))
            return True
        if route in {"/api/mail/members", "/api/members"}:
            self.send_json(200, member_profiles(self.kb_root))
            return True
        if route in {"/api/memory", "/api/mail/memory"}:
            self.send_json(200, memory_status(self.kb_root))
            return True
        if route in {"/api/memory/item", "/api/mail/memory/item"}:
            relative = query.get("path", [""])[0]
            try:
                self.send_json(
                    200, _memory_item(self.kb_root, relative, full=query.get("full", [""])[0] in {"1", "true"})
                )
            except FileNotFoundError as exc:
                self.send_json(404, {"error": str(exc)})
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
            return True
        if route == "/api/mail/snapshot":
            self.send_json(200, mail.snapshot_data(self.kb_root, UI_AGENT))
            return True
        if route == "/api/mail/timeline":
            raw_limit = query.get("limit", [None])[0]
            try:
                limit = int(raw_limit) if raw_limit not in (None, "") else mail_timeline.DEFAULT_LIMIT
            except (TypeError, ValueError):
                limit = mail_timeline.DEFAULT_LIMIT
            self.send_json(200, mail_timeline.timeline_data(self.kb_root, UI_AGENT, limit))
            return True
        if route == "/api/mail/knowledge-map":
            source = self.server.knowledge_source
            snapshot = source.snapshot(force=query.get("refresh", [""])[0] == "1") if source is not None else None
            self.send_json(200, mail_knowledge.knowledge_map(self.kb_root, worker_snapshot=snapshot))
            return True
        if route in {"/api/mail/wiki-page", "/wiki-page"}:
            relative = query.get("path", [""])[0]
            embed = query.get("embed", ["0"])[0] in {"1", "true", "yes"}
            try:
                item = _memory_item(self.kb_root, relative, full=not embed)
            except FileNotFoundError as exc:
                self.send_html(404, f"<p>{html.escape(str(exc))}</p>")
                return True
            except ValueError as exc:
                self.send_html(400, f"<p>{html.escape(str(exc))}</p>")
                return True
            self.send_html(200, render_wiki_page(item, embed=embed, return_to=query.get("return_to", ["/#view=knowledge"])[0]))
            return True
        if route == "/api/connection-guide":
            self.send_json(
                200,
                {
                    "knowledge_base": str(self.kb_root),
                    "guide": connection_guide(self.kb_root),
                },
            )
            return True
        return False

    def _serve_static_asset(self, route: str, query: dict[str, list[str]]) -> None:
        entry = FILES.get(route)
        panel = query.get("panel") == ["1"]
        if route == "/" and not panel:
            entry = ("studio.html", "text/html")
        if not entry:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.send_error(404)
            return
        data = (ROOT / entry[0]).read_bytes()
        self._send_bytes(200, entry[1] + "; charset=utf-8", data, csp=_STATIC_CSP)

    def discussion_projection(self, result):
        for item in result.get("comments", []):
            item["html"] = md_to_html(item["text"])
            for reply in item.get("replies", []):
                reply["html"] = md_to_html(reply["text"])
        receiver = getattr(self.server, "discussion_agent", None)
        result["agent"] = (
            receiver.status(self.kb_root)
            if receiver
            else {"id": "", "label": "", "connected": False, "state": "stopped"}
        )
        for comment in result.get("comments", []):
            comment["processing"] = bool(
                receiver and result["agent"]["connected"] and receiver.current_message_id == comment["message_id"]
            )
        return result

    def review_projection(self, result):
        for item in result.get("items", []):
            item["html"] = md_to_html(item["text"])
        return result

    def _send_bytes(self, status: int, content_type: str, data: bytes, *, csp: str | None = None) -> None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if csp is not None:
                self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            self.wfile.write(data)

    def send_json(self, status, value):
        self._send_bytes(status, "application/json; charset=utf-8", json_bytes(value))

    def send_html(self, status, markup):
        self._send_bytes(status, "text/html; charset=utf-8", markup.encode("utf-8"), csp=WIKI_PAGE_CSP)

    def _drain_post_body(self, length: int, limit: int = 12 * 1024 * 1024) -> None:
        if length <= 0:
            return
        self.connection.settimeout(1)
        remaining = min(length, limit)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def read_json(self, max_bytes=65536):
        raw_length = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("invalid Content-Length header") from exc
        if length <= 0 or length > max_bytes:
            if length > 0:
                with contextlib.suppress(OSError):
                    self._drain_post_body(length)
            raise ValueError(f"request body must be between 1 and {max_bytes} bytes")
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("request body must be an object")
        return value

    def _reject_post(self, status, message, *, max_drain: int = 65536, **details):
        """Consume a bounded request body before sending a JSON rejection."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
            self.connection.settimeout(1)
            if 0 < length <= max_drain:
                self._drain_post_body(length, limit=max_drain)
        except (ValueError, OSError):
            pass
        self.send_json(status, {"error": message, **details})

    def do_POST(self):
        self.kb_root = getattr(self.server, "kb_root", None)
        allowed_origin = f"http://127.0.0.1:{self.server.server_port}"
        if (
            self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
            or self.headers.get("Origin", allowed_origin) != allowed_origin
            or self.headers.get("Content-Type", "").split(";")[0] != "application/json"
        ):
            self._reject_post(403, "same-origin JSON requests required")
            return
        route = self.path.split("?", 1)[0]
        if route == "/api/studio/libraries":
            return self._post_libraries(allowed_origin)
        if route in _EVALUATION_POST_ROUTES:
            return self._post_evaluation(route, allowed_origin)
        if route in _STUDIO_POST_ROUTES:
            return self._post_studio(route, allowed_origin)
        if route in _TASK_SKILL_POST_ROUTES:
            return self._post_tasks_and_skills(route, allowed_origin)
        if route == "/api/workspace/query":
            return self._post_workspace_query()
        if route == "/api/feedback/inspect":
            return self._post_feedback_inspect()
        if route in _REVIEW_POST_ROUTES:
            return self._post_review(route, allowed_origin)
        self._post_collaboration(route)

    def _post_libraries(self, allowed_origin: str) -> None:
        if not getattr(self.server, "local_edit", False) or self.headers.get("Origin") != allowed_origin:
            self._reject_post(403, "Local editing and an explicit same-origin request are required")
            return
        from . import studio_libraries
        import yaml

        try:
            payload = self.read_json()
            with self.server.library_lock:
                if payload.get("expected_knowledge_base") != str(self.server.kb_root):
                    self.send_json(409, {"error": "知识库已切换，请重新打开。", "code": "instance_changed"})
                    return
            if payload.get("action") == "choose_folder":
                if not self.server.folder_picker_lock.acquire(blocking=False):
                    raise ValueError("文件夹选择器已打开，请先完成或取消选择")
                try:
                    result = studio_libraries.choose_folder()
                finally:
                    self.server.folder_picker_lock.release()
                with self.server.library_lock:
                    if payload.get("expected_knowledge_base") != str(self.server.kb_root):
                        self.send_json(409, {"error": "知识库已切换，请重新打开。", "code": "instance_changed"})
                        return
            else:
                with self.server.library_lock:
                    if payload.get("expected_knowledge_base") != str(self.server.kb_root):
                        self.send_json(409, {"error": "知识库已切换，请重新打开。", "code": "instance_changed"})
                        return
                    if payload.get("action") == "switch":
                        result = studio_libraries.switch_personal(self.server, payload)
                    elif payload.get("action") == "sources":
                        result = studio_libraries.save_sources(self.kb_root, payload)
                    else:
                        raise ValueError("Unknown library configuration action")
            self.send_json(200, result)
        except (OSError, ValueError, TypeError, UnicodeError, yaml.YAMLError) as exc:
            self.send_json(400, {"error": str(exc)})

    def _post_evaluation(self, route: str, allowed_origin: str) -> None:
        from . import studio_evaluation as ev
        import yaml

        try:
            max_body = ev.MAX_UPLOAD + 65536 if route.endswith("/import") else 65536
            if route != "/api/evaluation/compare":
                if not self.server.local_edit or self.headers.get("Origin") != allowed_origin:
                    self._reject_post(
                        403,
                        "Local editing and explicit same-origin requests are required",
                        max_drain=max_body,
                    )
                    return
            payload = self.read_json(max_bytes=max_body)
            if payload.get("expected_knowledge_base") != str(self.kb_root):
                raise ValueError("Knowledge base changed; reload before continuing")
            from . import evaluation_feedback as feedback

            operation = {
                "import": ev.import_dataset,
                "start": ev.start,
                "compare": ev.compare,
                "review": feedback.review,
                "export": feedback.export,
                "preferences": feedback.configure,
            }[route.rsplit("/", 1)[1]]
            self.send_json(200, operation(self.kb_root, payload))
        except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
            self.send_json(400, {"error": str(exc)})

    def _post_studio(self, route: str, allowed_origin: str) -> None:
        max_studio_body = 12 * 1024 * 1024 if route.endswith("/discussion-comments") else 65536
        if not getattr(self.server, "local_edit", False):
            self._reject_post(
                403,
                "Local editing is disabled; use oks mail serve --local-edit",
                max_drain=max_studio_body,
            )
            return
        if self.headers.get("Origin") != allowed_origin:
            self._reject_post(
                403,
                "An explicit same-origin request is required for local editing",
                max_drain=max_studio_body,
            )
            return
        from . import studio
        import yaml

        try:
            request = self.read_json(max_bytes=max_studio_body)
            if request.get("expected_knowledge_base") != str(self.kb_root):
                self.send_json(409, {"error": "知识库已切换，请重新读取。", "code": "instance_changed"})
                return
            if route.endswith("/discussion-comments"):
                from . import discussion_comments

                result = discussion_comments.send(
                    self.kb_root,
                    request,
                    requester=UI_AGENT,
                    session_id=f"studio-comment-{self.server.server_port}",
                )
                result = self.discussion_projection(result)
            elif route.endswith("/discussion-review/request"):
                from . import discussion_review

                result = discussion_review.request_review(
                    self.kb_root,
                    request,
                    requester=UI_AGENT,
                    session_id=f"studio-review-{self.server.server_port}",
                )
                result = self.review_projection(result)
            else:
                from .studio_history import onboarding

                operation = (
                    studio.save_file
                    if route.endswith("/file")
                    else onboarding
                    if route.endswith("/onboarding")
                    else studio.save_settings
                )
                result = operation(self.kb_root, request)
            self.send_json(200, result)
        except (OSError, ValueError, KeyError, TypeError, UnicodeError, yaml.YAMLError) as exc:
            self.send_json(409, {"error": str(exc) if isinstance(exc, ValueError) else "保存失败，原文件保留。"})

    def _post_tasks_and_skills(self, route: str, allowed_origin: str) -> None:
        if not getattr(self.server, "local_edit", False):
            self._reject_post(403, "Local editing is disabled; use oks mail serve --local-edit")
            return
        if self.headers.get("Origin") != allowed_origin:
            self._reject_post(403, "An explicit same-origin request is required for local editing")
            return
        from . import workspace

        try:
            request = self.read_json()
            if request.get("expected_knowledge_base") != str(self.kb_root):
                self.send_json(409, {"error": "知识库已切换，请重试连接后重新查看。", "code": "instance_changed"})
                return
            if route in ("/api/skills/derive", "/api/skills/merge-prepare"):
                result = workspace.invoke(
                    self.kb_root, "skill-derive" if route.endswith("/derive") else "skill-merge-prepare", request
                )
            elif route == "/api/tasks/correction":
                result = workspace.propose_task_correction(self.kb_root, request)
            elif route == "/api/tasks/accept-sources":
                result = workspace.accept_task_sources(self.kb_root, request)
            elif route == "/api/tasks/progress":
                result = workspace.save_task_progress(self.kb_root, request)
            elif route == "/api/tasks/lifecycle":
                from .tasks import transition

                result = transition(
                    self.kb_root,
                    request.get("task_id"),
                    request.get("expected_revision"),
                    request.get("action"),
                    request.get("reason"),
                )
            elif route == "/api/tasks/reminders":
                from . import reminders

                result = reminders.add(self.kb_root, request) if request.get("action") == "add" else reminders.update(self.kb_root, request)
            else:
                result = (
                    workspace.create_task(self.kb_root, request)
                    if route.endswith("/create")
                    else workspace.invoke(self.kb_root, "import-bundled", request)
                )
            if isinstance(result, dict) and "agreement" in result:
                result = {**result, "knowledge_base": str(self.kb_root)}
            self.send_json(201, result)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.send_json(
                409,
                {"error": str(exc) if isinstance(exc, ValueError) else "Cannot save; inspect the current state before retrying"},
            )

    def _post_workspace_query(self) -> None:
        from . import workspace

        try:
            self.send_json(200, workspace.invoke(self.kb_root, "query", self.read_json()))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.send_json(400, {"error": str(exc)})

    def _post_feedback_inspect(self) -> None:
        # Read-only POST avoids placing private scope labels in URL/history.
        from knowledge_studio.feedback import inspect

        try:
            request = self.read_json()
            self.send_json(200, inspect(self.kb_root, request.get("scope")))
        except (OSError, ValueError, KeyError, TypeError):
            self.send_json(400, {"error": "Cannot read this exact private scope; data preserved"})

    def _post_review(self, route: str, allowed_origin: str) -> None:
        if not getattr(self.server, "local_review", False):
            self._reject_post(403, "Local review is disabled; use oks mail serve --local-review")
            return
        if self.headers.get("Origin") != allowed_origin:
            self._reject_post(403, "An explicit same-origin request is required for local review")
            return
        from . import feedback, workspace

        try:
            request = self.read_json()
            if route in {"/api/learning/promote", "/api/learning/reject"} and request.get("expected_knowledge_base") != str(self.kb_root):
                self.send_json(409, {"error": "知识库已切换，请重新读取。", "code": "instance_changed"})
                return
            if route == "/api/learning/promote":
                result = workspace.invoke(self.kb_root, "promote", request)
            elif route == "/api/learning/reject":
                result = workspace.invoke(self.kb_root, "reject", request)
            elif route == "/api/feedback/export":
                result = feedback.export(self.kb_root, request, confirm_share=request.get("confirm_share") is True)
            elif route == "/api/feedback/withdraw-candidate":
                result = feedback.withdraw_candidate(self.kb_root, request)
            else:
                result = feedback.review(self.kb_root, request)
            self.send_json(200, result)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.send_json(
                409,
                {"error": str(exc) if isinstance(exc, ValueError) else "Operation failed; inspect current state before retrying"},
            )

    def _post_collaboration(self, route: str) -> None:
        if route not in _COLLAB_POST_ROUTES:
            self._reject_post(404, "unknown POST route")
            return
        if self.server.mode == "reader":
            self._reject_post(403, "reader mode does not permit writes", mode="reader")
            return
        try:
            payload = self.read_json()
            if "expected_knowledge_base" in payload and payload["expected_knowledge_base"] != str(self.kb_root):
                self._reject_post(409, "Knowledge base changed. Reconnect before writing")
                return
            if route == "/api/mail/team/sync":
                result = team_sync.sync(
                    self.kb_root,
                    push=bool(payload.get("push", False)),
                    message=str(payload.get("message", "同步 OKS 团队资料")),
                )
                self.send_json(200, result)
                return
            if route == "/api/mail/send":
                title = str(payload.get("title", "")).strip()
                body = str(payload.get("body", "")).strip()
                recipient = str(payload.get("to", "")).strip()
                if not title or not body or not recipient:
                    raise ValueError("title, body and recipient are required")
                recipient = ["@" + agent_id(value) for value in recipient.split(",")]
                if len(title) > 120 or len(body) > 12000:
                    raise ValueError("title/body too long")
                record_kind = mail.normalise_record_kind(payload.get("record_kind", "message"))
                delivery_reason = str(payload.get("delivery_reason", "direct") or "direct").strip().lower()
                if delivery_reason not in mail.REASONS:
                    raise ValueError("unsupported delivery reason")
                evidence_refs = mail.normalise_evidence_refs(payload.get("evidence_refs", []))
                result = mail.write_message(
                    self.kb_root,
                    body=body,
                    sender=UI_AGENT,
                    sender_kind="human",
                    recipients=recipient,
                    title=title,
                    origin_session_id=self.server.session_id,
                    origin_machine_id=identity.normalise_machine_id(),
                    delivery_reason=delivery_reason,
                    record_kind=record_kind,
                    evidence_refs=evidence_refs,
                    session_policy="next_prompt",
                )
                self.send_json(
                    201,
                    {
                        "status": "saved",
                        "message_id": result["message_id"],
                        "thread_id": result["thread_id"],
                        "record_kind": record_kind,
                        "evidence_refs": evidence_refs,
                    },
                )
                return
            if route == "/api/mail/reply":
                thread_id = str(payload.get("thread_id", "")).strip()
                body = str(payload.get("body", "")).strip()
                if not thread_id or not body:
                    raise ValueError("thread_id and body are required")
                recipients, latest = reply_recipients(self.kb_root, thread_id)
                result = mail.write_message(
                    self.kb_root,
                    body=body,
                    sender=UI_AGENT,
                    sender_kind="human",
                    recipients=recipients,
                    title=f"Re: {latest['title']}",
                    thread_id=thread_id,
                    reply_to=str(latest["meta"].get("message_id", "")),
                    origin_session_id=self.server.session_id,
                    origin_machine_id=identity.normalise_machine_id(),
                    delivery_reason="thread_reply",
                    record_kind="note",
                    session_policy="next_prompt",
                )
                self.send_json(201, {"status": "saved", "message_id": result["message_id"], "thread_id": thread_id})
                return
            if route == "/api/mail/invite":
                thread_id = str(payload.get("thread_id", "")).strip()
                recipient = agent_id(str(payload.get("to", "")).strip())
                body = str(payload.get("body", "")).strip()
                if not thread_id or not body:
                    raise ValueError("thread_id, recipient and body are required")
                if recipient.lower() in {"human", "all", "unknown"}:
                    raise ValueError("Invite a named Agent, not human, all or unknown")
                messages = mail.thread_messages(self.kb_root, thread_id, UI_AGENT)
                if not messages:
                    raise ValueError("thread not found")
                latest = messages[-1]
                invited = "@" + recipient
                participants = {
                    "@" + value.lstrip("@").strip()
                    for message in messages
                    for value in ({str(message["meta"].get("from", ""))} | set(message["meta"].get("to", [])))
                    if value and value.lstrip("@").strip().lower() not in {"human", "all", "unknown"}
                }
                if invited.casefold() in {value.casefold() for value in participants}:
                    raise ValueError("Agent is already in this Thread")
                recipients = sorted(participants)
                result = mail.write_message(
                    self.kb_root,
                    body=body,
                    sender=UI_AGENT,
                    sender_kind="human",
                    recipients=sorted(set(recipients + [invited])),
                    title=f"邀请 {recipient} 加入对话",
                    thread_id=thread_id,
                    reply_to=str(latest["meta"].get("message_id", "")),
                    origin_session_id=self.server.session_id,
                    origin_machine_id=identity.normalise_machine_id(),
                    delivery_reason="direct",
                    record_kind="note",
                    session_policy="next_prompt",
                )
                self.send_json(
                    201,
                    {
                        "status": "saved",
                        "message_id": result["message_id"],
                        "thread_id": thread_id,
                        "recipients": result["recipients"],
                    },
                )
                return
            if route == "/api/mail/archive":
                thread_id = str(payload.get("thread_id", "")).strip()
                message_id = str(payload.get("message_id", "")).strip()
                target = thread_id or message_id
                if not target:
                    raise ValueError("thread_id or message_id is required")
                selected = [
                    item
                    for item in mail.iter_messages(self.kb_root, UI_AGENT)
                    if item["meta"].get("thread_id") == target or item["meta"].get("message_id") == target
                ]
                if not selected:
                    raise ValueError("mail or thread not found")
                archived_at = mail.iso_now()
                for message in selected:
                    msg_id = str(message["meta"].get("message_id"))
                    changes = {"archived_at": archived_at, "thread_state": "closed"}
                    if message["path"].parent != mail.messages_dir(self.kb_root):
                        state_path = mail.recipient_state_path(self.kb_root, UI_AGENT, msg_id)
                        if not state_path.is_file() and str(message["meta"].get("read", "false")).lower() == "true":
                            changes["read_at"] = (
                                message["meta"].get("read_at")
                                or message["meta"].get("timestamp")
                                or mail.iso_now()
                            )
                    mail.update_recipient_state(self.kb_root, UI_AGENT, msg_id, **changes)
                self.send_json(200, {"status": "archived", "target": target, "count": len(selected)})
                return
            if route == "/api/mail/unarchive":
                thread_id = str(payload.get("thread_id", "")).strip()
                message_id = str(payload.get("message_id", "")).strip()
                target = thread_id or message_id
                if not target:
                    raise ValueError("thread_id or message_id is required")
                selected = [
                    item
                    for item in mail.iter_messages(self.kb_root, UI_AGENT)
                    if item["meta"].get("thread_id") == target or item["meta"].get("message_id") == target
                ]
                if not selected:
                    raise ValueError("mail or thread not found")
                for message in selected:
                    msg_id = str(message["meta"].get("message_id"))
                    mail.update_recipient_state(
                        self.kb_root, UI_AGENT, msg_id, archived_at=None, thread_state="open"
                    )
                self.send_json(200, {"status": "unarchived", "target": target, "count": len(selected)})
                return
            if route == "/api/mail/read":
                message = visible_message(self.kb_root, str(payload.get("message_id", "")).strip())
                if not message:
                    raise ValueError("message not found")
                msg_id = str(message["meta"].get("message_id", ""))
                state = mail.update_recipient_state(self.kb_root, UI_AGENT, msg_id, read_at=mail.iso_now())
                self.send_json(200, {"status": "read", "message_id": msg_id, "state": state})
                return
            self._reject_post(404, "unknown POST route")
        except team_sync.TeamSyncError as exc:
            self.send_json(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_json(400, {"error": str(exc)})


class _LoopbackHTTPServer(ThreadingHTTPServer):
    def server_close(self):
        receiver = getattr(self, "discussion_agent", None)
        if receiver is not None:
            receiver.stop()
        history_service = getattr(self, "history_service", None)
        if history_service is not None:
            history_service.stop()
        service = getattr(self, "daily_service", None)
        if service is not None:
            service.stop()
        super().server_close()

    def server_bind(self):
        # HTTPServer's reverse DNS can block macOS detached startup. This
        # service only binds loopback and needs no externally resolved name.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def create_server(
    root: Path,
    port: int = 3182,
    *,
    mode: str = "reader",
    knowledge_source=None,
    local_review: bool = False,
    local_edit: bool = False,
    discussion_agent: str = "",
) -> ThreadingHTTPServer:
    if mode not in {"reader", "collaboration"}:
        raise ValueError("Mail mode must be reader or collaboration")
    if (local_review or local_edit) and mode != "reader":
        raise ValueError("Use --local-review with reader mode; collaboration writes are a separate capability")
    if discussion_agent and (not local_edit or mode != "reader"):
        raise ValueError("The discussion Agent requires --local-edit in reader mode")
    root = validate_root(root)
    server = _LoopbackHTTPServer(("127.0.0.1", port), Handler)
    server.kb_root = root
    server.library_lock = RLock()
    server.folder_picker_lock = Lock()
    server.mode = mode
    server.local_review = bool(local_review or local_edit)
    server.local_edit = bool(local_edit)
    server.knowledge_source = knowledge_source
    server.session_id = None
    try:
        if discussion_agent:
            from .discussion_agent import DiscussionAgent

            server.discussion_agent = DiscussionAgent(
                root, discussion_agent, current_root=lambda: server.kb_root
            ).start()
        if local_edit:
            from .studio_history import Watcher

            server.history_service = Watcher(root).start()
        if local_edit and (root / "settings/daily-capture.json").is_file():
            from .daily_learning import CaptureService

            server.daily_service = CaptureService(root).start()
    except (OSError, ValueError, subprocess.SubprocessError):
        server.server_close()
        raise
    if mode == "reader":
        return server
    machine_id = identity.normalise_machine_id()
    machine_token = hashlib.sha256(machine_id.encode("utf-8")).hexdigest()[:12]
    server.session_id = f"mail-ui-{server.server_port}-{machine_token}"
    mail.register_session(
        root,
        server.session_id,
        UI_AGENT,
        scope="mail-web",
        machine_id=machine_id,
    )
    return server

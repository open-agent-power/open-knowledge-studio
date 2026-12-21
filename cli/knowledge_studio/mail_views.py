"""Read-only Mail, connection verification, memory lifecycle, and linked-library projections."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from knowledge_studio import (
    document_metadata,
    draft_review,
    identity,
    mail,
    mail_knowledge,
    mail_media,
    store,
)
from knowledge_studio.mail_activity import delivery_records
from knowledge_studio.mail_markdown import md_to_html
from knowledge_studio.mail_setup import asset_root

UI_AGENT = "human"


def connection_guide(kb_root: Path) -> str:
    """Text the page copies so the user can hand onboarding to a host Agent."""
    reference = asset_root() / "skills" / "oks-mail" / "references" / "connection.md"
    try:
        body = reference.read_text(encoding="utf-8").strip()
    except OSError:
        body = ""
    header = (
        "OKS Mail 接入说明\n"
        f"知识库：{kb_root}\n"
        "把上面的知识库路径交给宿主对话区里的 Agent，让它在对话区完成接入；"
        "本面板只复制说明，不安装 Skill、不改宿主配置、不宣称已连接。\n"
    )
    return header + ("\n---\n\n" + body if body else "")


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def visible_message(root, message_id):
    return next(
        (
            item
            for item in mail.iter_messages(root, UI_AGENT)
            if str(item["meta"].get("message_id", "")) == str(message_id)
        ),
        None,
    )


def reply_recipients(root, thread_id):
    messages = mail.thread_messages(root, thread_id, UI_AGENT)
    if not messages:
        raise ValueError("thread not found")
    latest = messages[-1]
    recipients = sorted(
        {
            value
            for value in ({str(latest["meta"].get("from", ""))} | set(latest["meta"].get("to", [])))
            if value not in {"@human", "@all", "human", "all", ""}
        }
    )
    if not recipients:
        raise ValueError("thread has no reply recipient")
    return recipients, latest


def _mail_verification(root, viewer=None):
    """Derive Mail verification only from an observed lifecycle, never a heartbeat."""
    messages = list(mail.iter_messages(root, viewer))
    by_id = {str(row["meta"]["message_id"]): row for row in messages}
    deliveries = delivery_records(root, messages)
    verified = {}
    for row in messages:
        meta = row["meta"]
        message_id = str(meta.get("message_id", ""))
        sender = mail._normalise_agent(str(meta.get("from", "")))
        if mail.visible_reply_parent(row, by_id) and sender not in {"@human", "@unknown"}:
            verified.setdefault(
                sender,
                {
                    "message_id": message_id,
                    "thread_id": meta.get("thread_id") or message_id,
                    "evidence": "reply",
                },
            )
        for recipient in meta.get("to", []):
            agent = mail._normalise_agent(str(recipient))
            if agent in {"@human", "@all", "@unknown"}:
                continue
            recipient_delivery = next(
                (item for item in deliveries.get(message_id, []) if item.get("agent_id") == agent),
                None,
            )
            sessions = recipient_delivery.get("sessions", []) if recipient_delivery else []
            ack = next((session for session in sessions if session.get("acknowledged_at")), None)
            if ack:
                verified[agent] = {
                    "message_id": message_id,
                    "thread_id": meta.get("thread_id") or message_id,
                    "session_id": ack.get("session_id"),
                    "evidence": "acknowledged",
                }
    return verified


def _verification_state(agent, verification, traced):
    if agent in verification:
        return "verified"
    return "observed" if agent in traced else "unverified"


def connection_status(root, viewer=None):
    """Return observed provenance plus explicit Mail lifecycle verification."""
    sessions = []
    agents = {}
    machines = set()
    verification = _mail_verification(root, viewer)
    visible_rows = list(mail.iter_messages(root, viewer))
    visible_sessions = set()
    visible_times = {}
    visible_machines = {}
    if viewer is not None:
        for row in visible_rows:
            meta = row["meta"]
            session_id = str(meta.get("origin_session_id") or "")
            if session_id:
                pair = (mail._normalise_agent(str(meta.get("from") or "")), session_id)
                visible_sessions.add(pair)
                visible_times[pair] = max(visible_times.get(pair, ""), str(meta.get("timestamp") or ""))
                machine = str(meta.get("origin_machine_id") or "")
                if machine and machine != "unknown":
                    visible_machines[pair] = machine
        for deliveries in delivery_records(root, visible_rows).values():
            for delivery in deliveries:
                for receipt in delivery["sessions"]:
                    session_id = str(receipt.get("session_id") or "")
                    pair = (delivery["agent_id"], session_id)
                    visible_sessions.add(pair)
                    visible_times[pair] = max(
                        visible_times.get(pair, ""),
                        *(str(receipt.get(key) or "") for key in ("injected_at", "delivered_at", "acknowledged_at")),
                    )
                    machine = str(receipt.get("machine_id") or "")
                    if machine and machine != "unknown":
                        visible_machines[pair] = machine
                        machines.add(machine)

    traced: set[str] = set()
    for message in visible_rows:
        sender = mail._normalise_agent(str(message["meta"].get("from", "")))
        if sender not in {"@human", "@unknown"}:
            traced.add(sender)
            summary = agents.setdefault(
                sender,
                {
                    "agent_id": sender,
                    "session_count": 0,
                    "machine_ids": set(),
                    "last_observed_at": "",
                },
            )
            timestamp = str(message["meta"].get("timestamp", "") or "")
            if timestamp > summary["last_observed_at"]:
                summary["last_observed_at"] = timestamp
        for recipient in message["meta"].get("to", []) or []:
            peer = mail._normalise_agent(str(recipient))
            if peer not in {"@human", "@all", "@unknown"}:
                traced.add(peer)
                if viewer is not None:
                    agents.setdefault(
                        peer,
                        {
                            "agent_id": peer,
                            "session_count": 0,
                            "machine_ids": set(),
                            "last_observed_at": "",
                        },
                    )
        machine = str(message["meta"].get("origin_machine_id", "") or "")
        if machine and machine != "unknown":
            machines.add(machine)

    if viewer is not None:
        for (agent, _session_id), machine in visible_machines.items():
            summary = agents.get(agent)
            if summary:
                summary["machine_ids"].add(machine)

    directory = mail.sessions_dir(root)
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            agent = mail._normalise_agent(str(record.get("agent_id", "@unknown")))
            session_id = str(record.get("session_id", path.stem))
            if viewer is not None and (agent, session_id) not in visible_sessions:
                continue
            machine = str(record.get("machine_id", "unknown") or "unknown")
            last_seen = str(record.get("last_seen_at", "") or "")
            if viewer is not None:
                last_seen = visible_times.get((agent, session_id), "")
                machine = visible_machines.get((agent, session_id), "unknown")
            item = {
                "session_id": session_id,
                "agent_id": agent,
                "machine_id": machine,
                "verification_status": _verification_state(agent, verification, traced),
                "last_observed_at": last_seen,
                "scope": "" if viewer is not None else str(record.get("scope", "") or ""),
            }
            if agent in verification:
                item["verification_evidence"] = verification[agent]
            sessions.append(item)
            if machine != "unknown":
                machines.add(machine)
            if agent != "@human":
                summary = agents.setdefault(
                    agent,
                    {
                        "agent_id": agent,
                        "session_count": 0,
                        "machine_ids": set(),
                        "last_observed_at": "",
                    },
                )
                summary["session_count"] += 1
                summary["machine_ids"].add(machine)
                if last_seen > summary["last_observed_at"]:
                    summary["last_observed_at"] = last_seen

    serialised_agents = []
    for summary in sorted(agents.values(), key=lambda item: item["agent_id"]):
        summary = dict(summary)
        summary["machine_ids"] = sorted(summary["machine_ids"])
        summary["verification_status"] = _verification_state(summary["agent_id"], verification, traced)
        if summary["agent_id"] in verification:
            summary["verification_evidence"] = verification[summary["agent_id"]]
        serialised_agents.append(summary)
    return {
        "schema": "mail.connection-status.v1",
        "knowledge_base": str(root),
        "current_machine_id": identity.normalise_machine_id(),
        "sessions": sessions,
        "agents": serialised_agents,
        "machines": sorted(machines),
        "machine_count": len(machines),
        "sync": {
            "transport": "git",
            "state": "local-files",
            "message": "Mail 文件通过团队 Git 流程交换；观察面板不执行同步。",
        },
    }


def _memory_meta(path: Path) -> tuple[dict, str]:
    parsed = store.parse_wiki_file(path) or {}
    body = str(parsed.pop("body", "") or "")
    return parsed, body


def memory_status(root):
    """Return a read-only, bounded projection of the knowledge lifecycle (single parse per file)."""
    def files_under(relative, *, exclude=()):
        base = root / relative
        if not base.is_dir():
            return []
        return [
            path
            for path in base.rglob("*")
            if path.is_file()
            and path.suffix.lower() == ".md"
            and not any(part in exclude for part in path.relative_to(base).parts)
        ]

    raw = files_under("raw", exclude={"executions", ".logs"})
    drafts = files_under("drafts")
    if drafts:
        from .draft_review import disposition as ordinary_review
        from .task_workflow import _rejections, candidate_disposition

        promotions, rejections = draft_review.promotions(root), _rejections(root)
        drafts = [
            path
            for path in drafts
            if not candidate_disposition(
                root, path.relative_to(root).as_posix(), promotions=promotions, rejections=rejections
            )
        ]
        drafts = [
            path
            for path in drafts
            if not ordinary_review(
                root,
                path.relative_to(root).as_posix(),
                hashlib.sha256(path.read_bytes()).hexdigest(),
                promotions=promotions,
            )
        ]
    wiki = files_under("wiki")
    knowledge = wiki + drafts
    visible: list[Path] = []
    parsed_by_path: dict[Path, tuple[dict, str]] = {}
    excluded = 0
    for path in knowledge:
        meta, body = _memory_meta(path)
        if document_metadata.is_visible(meta):
            visible.append(path)
            parsed_by_path[path] = (dict(meta), body)
        else:
            excluded += 1

    visible_set = set(visible)
    latest_set = set(
        sorted(
            visible,
            key=lambda p: document_metadata.event_time(parsed_by_path[p][0], p)[0],
            reverse=True,
        )[:12]
    )
    recent = []
    facets = {"areas": {}, "types": {}}
    for path in visible:
        meta, body = parsed_by_path[path]
        item = _memory_summary(meta, body, path)
        for facet_name, value in (("areas", item["area"]), ("types", item["type"])):
            facets[facet_name][value] = facets[facet_name].get(value, 0) + 1
        if path in latest_set:
            item["path"] = path.relative_to(root).as_posix()
            recent.append(item)
    recent.sort(key=lambda item: item["updated_at"], reverse=True)
    return {
        "schema": "memory.snapshot.v1",
        "counts": {
            "raw": len(raw),
            "drafts": sum(1 for path in drafts if path in visible_set),
            "wiki": sum(1 for path in wiki if path in visible_set),
            "drafts_total": len(drafts),
            "wiki_total": len(wiki),
            "excluded": excluded,
        },
        "lifecycle": ["raw", "candidate", "human_review", "wiki", "recall", "explicit_feedback"],
        "recent": recent,
        "facets": facets,
    }


def _memory_summary(meta: dict, body: str, path: Path) -> dict:
    summary = document_metadata.summary(meta, body) or document_metadata.summary({}, body)
    kind = "wiki" if "wiki" in path.parts else "candidate"
    area = str(meta.get("area") or meta.get("domain") or meta.get("draft_area") or "未分类").strip() or "未分类"
    memory_type = (
        str(meta.get("type") or ("wiki" if kind == "wiki" else "candidate")).strip()
        or ("wiki" if kind == "wiki" else "candidate")
    )
    tags = meta.get("tags", [])
    if isinstance(tags, str):
        tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
    elif not isinstance(tags, list):
        tags = []
    event_time, event_source = document_metadata.event_time(meta, path)
    status = str(meta.get("status", "active" if kind == "wiki" else "pending")).strip() or (
        "active" if kind == "wiki" else "pending"
    )
    status_label = {
        "active": "当前条目",
        "pending": "待审核",
        "provisional": "待确认",
        "stale": "需要更新",
    }.get(status, status)
    area_label = mail_knowledge.DOMAIN_LABELS.get(area)
    governance = mail_knowledge.GOVERNANCE_TYPES.get(memory_type)
    return {
        "path": str(path),
        "kind": kind,
        "kind_label": mail_knowledge.review_summary(meta, kind)["kind_label"],
        "review": mail_knowledge.review_summary(meta, kind),
        "title": document_metadata.title(meta, body, path),
        "summary": summary,
        "area": area,
        "area_label": area_label or area,
        "type": memory_type,
        "type_label": governance[0] if governance else "",
        "tags": [str(tag) for tag in tags[:12]],
        "tag_labels": [label for label in (mail_knowledge.tag_label(tag) for tag in tags[:12]) if label],
        "status": status,
        "status_label": status_label,
        "updated_at": event_time.isoformat(),
        "timestamp_source": event_source,
    }


def _json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _memory_item(root: Path, relative: str, *, full: bool = False) -> dict:
    """Read one Markdown knowledge item, refusing paths outside wiki/drafts."""
    if not relative or Path(relative).is_absolute():
        raise ValueError("memory path must be a relative wiki/ or drafts/ path")
    candidate = (root / relative).resolve()
    allowed = [(root / "wiki").resolve(), (root / "drafts").resolve()]
    if relative.startswith("drafts/") and candidate.is_file():
        from .ingest_workflow import _inside

        bounded = _inside(root.resolve(), relative, "drafts")
        ordinary = draft_review.disposition(root, relative, hashlib.sha256(bounded.read_bytes()).hexdigest())
        if ordinary and ordinary["decision"] == "promoted":
            wiki = _inside(root.resolve(), ordinary["wiki_path"], "wiki")
            reviewed_meta = store.parse_wiki_file(wiki) if wiki.is_file() else None
            if (
                not reviewed_meta
                or reviewed_meta.get("status") != "active"
                or not reviewed_meta.get("human_reviewed_at")
                or reviewed_meta.get("archived")
                or not isinstance(reviewed_meta.get("source_candidates"), list)
                or relative not in reviewed_meta["source_candidates"]
            ):
                raise FileNotFoundError("Reviewed knowledge is unavailable")
            candidate = wiki
    from .task_workflow import candidate_disposition

    retained = relative.startswith("drafts/") and candidate.exists() and candidate_disposition(root, relative) == "promoted"
    if retained:
        from .task_workflow import reviewed_candidate

        exact = reviewed_candidate(root, relative, sha256=hashlib.sha256(candidate.read_bytes()).hexdigest())
        if exact:
            candidate = (root / exact["wiki_path"]).resolve()
            retained = False
    if (not candidate.exists() or retained) and relative.startswith("drafts/"):
        from knowledge_studio.ingest_workflow import _inside

        _inside(root.resolve(), relative, "drafts")
        matches = []
        for parent, dirs, names in os.walk(root / "wiki", followlinks=False):
            dirs[:] = [
                name
                for name in dirs
                if not (Path(parent) / name).is_symlink() and not (Path(parent) / name).is_junction()
            ]
            for name in names:
                if not name.endswith(".md"):
                    continue
                path = Path(parent) / name
                if path.is_symlink() or path.is_junction():
                    continue
                try:
                    _inside(root.resolve(), path.relative_to(root).as_posix(), "wiki")
                except ValueError:
                    continue
                meta = store.parse_wiki_file(path) or {}
                origins = meta.get("source_candidates", [])
                if (
                    isinstance(origins, list)
                    and relative in origins
                    and meta.get("human_reviewed_at")
                    and meta.get("status") == "active"
                    and not meta.get("archived")
                ):
                    matches.append(path.resolve())
        if len(matches) == 1:
            candidate = matches[0]
    if (
        not candidate.is_relative_to(root.resolve())
        or candidate.suffix.lower() != ".md"
        or not candidate.is_file()
        or not any(candidate.is_relative_to(base) for base in allowed)
    ):
        raise FileNotFoundError("memory item not found")
    meta, body = _memory_meta(candidate)
    summary = _memory_summary(meta, body, candidate)
    summary["path"] = candidate.relative_to(root).as_posix()
    from knowledge_studio.knowledge_policy import is_source_material

    summary["content_role"] = "source_material" if is_source_material(meta) else "knowledge"
    if is_source_material(meta):
        summary["kind_label"] = "来源资料 · 机器提取"
    body_limit = 1_000_000 if full else 12000
    summary["body"] = body[:body_limit]
    summary["body_html"] = mail_media.render_body(root, summary["path"], meta, summary["body"], md_to_html)
    origins = meta.get("source_candidates")
    if meta.get("human_reviewed_at") and isinstance(origins, list):
        managed = next(
            (
                value
                for value in origins
                if isinstance(value, str) and re.fullmatch(r"drafts/task-learning-[0-9a-f]{28}\.md", value)
            ),
            None,
        )
        if managed:
            from .task_workflow import reviewed_candidate

            revision = (
                (meta.get("reviewed_source") or {}).get("sha256")
                if isinstance(meta.get("reviewed_source"), dict)
                else None
            )
            reviewed = reviewed_candidate(root, managed, sha256=revision)
            if reviewed:
                summary["learning_review"] = {
                    key: reviewed.get(key)
                    for key in ("review_status", "reviewed_at", "original_available", "snapshot_status")
                }
                summary["learning_review"]["candidate_path"] = managed
                summary["learning_review"]["revision"] = revision
                source = reviewed.get("workflow_source")
                summary["learning_review"]["task_id"] = source.get("task_id") if isinstance(source, dict) else None
    original = candidate.read_text(encoding="utf-8")
    summary["markdown"] = original[:body_limit]
    summary["markdown_truncated"] = len(original) > body_limit
    summary["truncated"] = len(body) > body_limit
    summary["metadata"] = {
        key: _json_safe(value) for key, value in meta.items() if key not in {"file_path", "slug"}
    }
    summary["id"] = summary["path"]
    mail_knowledge.worker_knowledge.project(root, [summary], {summary["id"]: meta})
    return summary


def member_profiles(root: Path) -> dict:
    """Project shared Agent role profiles without exposing private user files."""
    base = root / "profiles"
    paths = []
    team_path = base / "team.md"
    if team_path.is_file():
        paths.append((team_path, "team"))
    agents_dir = base / "agents"
    if agents_dir.is_dir():
        paths.extend(
            (path, "assistant")
            for path in sorted(agents_dir.glob("*.md"))
            if not path.name.startswith("_")
        )
    profiles = []
    for path, kind in paths:
        try:
            meta, body = _memory_meta(path)
            stat = path.stat()
        except (OSError, ValueError):
            continue
        title = document_metadata.title(meta, body, path)
        summary = _memory_summary(meta, body, path)["summary"]
        role = meta.get("role") or meta.get("responsibility") or meta.get("responsibilities") or ""
        scope = meta.get("scope") or meta.get("areas") or meta.get("area") or ""
        if isinstance(scope, (list, tuple)):
            scope = "、".join(str(item) for item in scope)
        profiles.append(
            {
                "id": str(meta.get("id") or path.stem),
                "kind": kind,
                "title": title,
                "summary": summary,
                "role": str(role),
                "scope": str(scope),
                "status": str(meta.get("status") or "active"),
                "profile_kind": str(meta.get("profile_kind") or ("agent" if kind == "assistant" else "team")),
                "path": path.relative_to(root).as_posix(),
                "updated_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            }
        )
    return {"schema": "oks.members.v1", "profiles": profiles}


def library_document(root, library, relative, revision):
    """Read one configured library document at the exact selected Git revision."""
    from . import linked_sources

    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Choose the document revision recorded by the graph")
    source = next((row for row in linked_sources.configuration(root) if row["name"] == library), None)
    if source is None:
        raise ValueError("The selected library is not linked to this knowledge base")
    snapshot = linked_sources.snapshot({**source, "revision": revision})
    entry = next((item for item in snapshot["entries"] if item["path"] == relative), None)
    if entry is None:
        raise ValueError("The selected document is unavailable in this library revision")
    return {
        **entry,
        "knowledge_base": str(root),
        "read_only": True,
        "body_html": md_to_html(entry["body"]),
    }

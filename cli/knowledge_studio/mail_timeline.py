"""Read-only human timeline projection over Mail facts.

Mail is the collaboration fact sidecar. Its canonical records are machine-shaped
(``delivery_reason``, ``record_kind``, ``receipt`` events). This module is the
single place where those protocol fields become plain language, so the serve
UI, the CLI and any future adapter cannot drift apart in wording.

Design rules enforced here (see ``.agent/DESIGN.md`` D3/D5):

* Nothing is written back; the canonical message schema is untouched.
* Lifecycle facts (presented / injected / acknowledged) are **evidence attached
  to a node**, never separate top level entries.
* ``acknowledged`` means "confirmed received inside one Session". It is never
  allowed to read as "done".
* The projection is bounded and one-recipient. When it truncates, it says so.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from knowledge_studio import mail
from knowledge_studio.mail_activity import delivery_records

SCHEMA = "mail.timeline.v1"

#: How many nodes a caller may ask for in one projection.
MAX_LIMIT = 500
DEFAULT_LIMIT = 200

# Lifecycle vocabulary.  ``acknowledged`` deliberately carries its own caveat so
# no caller has to remember the rule.
STEP_LABELS = {
    "presented": "已呈现给该 Session",
    "injected": "已注入该 Session 的上下文",
    "acknowledged": "该 Session 已确认收到",
}

# Lifecycle order of one recipient's steps. Same-instant steps used to fall back
# to alphabetical order, which puts "acknowledged" before "presented" and so
# renders the confirmation above the event it confirms.
STEP_ORDER = {"injected": 0, "presented": 1, "acknowledged": 2}

STATE_LABELS = {
    "created": "未观察到呈现",
    "notified": "已呈现，尚未确认",
    "injected": "已注入上下文，尚未确认",
    "read": "已标记已读",
    "acknowledged": "已确认收到（不代表完成）",
    "archived": "已归档",
}

REASON_LABELS = {
    "direct": "直接投递",
    "mention": "被提到",
    "conflict": "冲突提醒",
    "review_request": "请求审核",
    "thread_reply": "同一段对话的回复",
    "system": "系统记录",
    "handoff": "交接",
}

RECORD_KIND_LABELS = {
    "message": "留下一条记录",
    "goal": "记录目标",
    "review_request": "请求审核",
    "acknowledgement": "记录确认",
    "handoff": "交接一项工作",
    "result": "报告结果",
    "blocked": "报告当前阻塞",
    "note": "补充说明",
    "knowledge_ref": "引用一条知识",
}

# Compatibility fields remain in mail.timeline.v1, but Mail facts do not
# establish extraction, review, or execution progress.
STAGE_LADDER_NOTE = "阶段推断已停用；这里只展示可见的协作事实。"
STAGE_LADDER_WHY = (
    "Mail 消息和回执不能证明提取、审核或执行完成。"
    "相关进度应查看明确关联的执行记录或知识审核记录。"
)


def _plain_excerpt(value: str, limit: int = 140) -> str:
    """Keep a short single-line excerpt; the full value stays available."""
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _display(agent: str) -> str:
    value = str(agent or "").strip().removeprefix("@")
    if not value or value == "unknown":
        return "未知成员"
    if value == "human":
        return "你"
    if value == "all":
        return "全体成员"
    return value


def _peers(values) -> str:
    """Render recipients inside a Chinese sentence.

    Pure-Chinese labels ("你", "全体成员") sit flush; Latin Agent IDs get one
    space of breathing room so the sentence stays readable.
    """
    labels = [_display(item) for item in values if str(item).strip() not in {"", "@all", "all"}]
    if not labels:
        return "全体成员"
    text = "、".join(dict.fromkeys(labels))
    return f" {text} " if re.search(r"[A-Za-z0-9@._-]", text) else text


def _title(meta: dict, row: dict) -> str:
    return str(row.get("title") or meta.get("title") or "未命名对话").strip()


def classify(meta: dict) -> tuple[str, bool, str]:
    """Translate one message into (action sentence, is_key_action, icon key).

    Order matters: an explicit conflict notice outranks the handoff it describes.
    """
    reason = str(meta.get("delivery_reason") or "direct").strip().lower()
    record_kind = str(meta.get("record_kind") or "message").strip().lower()
    reply_to = str(meta.get("reply_to") or "").strip()
    peers = _peers(meta.get("to") or [])

    if reason == "conflict":
        return (f"发现文件冲突，提醒{peers}一起确认", True, "conflict")
    if reason == "handoff" or record_kind == "handoff":
        return (f"把这件事交给{peers}继续", True, "handoff")
    if reason == "review_request" or record_kind == "review_request":
        return (f"请{peers}查看并审核", True, "review")
    if record_kind == "knowledge_ref":
        return ("引用了一条知识", True, "knowledge_ref")
    if record_kind == "goal":
        return ("记录了一项目标", True, "goal")
    if record_kind == "acknowledgement":
        return ("留下了一条确认记录（不代表完成）", True, "acknowledgement")
    if record_kind == "result":
        return ("报告了一项结果", True, "result")
    if record_kind == "blocked":
        return ("报告当前被阻塞", True, "blocked")
    if reason == "system":
        return ("系统记录了这次协作的事实", True, "system")
    if reply_to:
        return ("在同一段对话里回复", True, "reply")
    if reason == "mention":
        return (f"在这一段对话里提到{peers}", False, "mention")
    return ("留下一条协作记录", False, "record")


def _delivery_evidence(root: Path, rows: list, deliveries: dict) -> dict:
    """Attach per-recipient lifecycle facts to each message id."""
    evidence = {}
    for row in rows:
        meta = row["meta"]
        message_id = str(meta.get("message_id", ""))
        recipients = []
        for recipient in deliveries.get(message_id, []):
            agent = str(recipient.get("agent_id", ""))
            sessions = recipient.get("sessions") or []
            steps = []
            for session in sessions:
                injected_at = str(session.get("injected_at") or "")
                delivered_at = str(session.get("delivered_at") or "")
                acknowledged_at = str(session.get("acknowledged_at") or "")
                # `record_delivery` stamps injected and delivered together for a
                # delivered message. Showing two lines for one instant is noise,
                # so the stronger fact wins and says what it absorbed.
                if injected_at and (not delivered_at or injected_at < delivered_at):
                    steps.append({
                        "step": "injected",
                        "label": STEP_LABELS["injected"],
                        "at": injected_at,
                        "session_id": str(session.get("session_id") or ""),
                        "machine_id": str(session.get("machine_id") or ""),
                    })
                if delivered_at:
                    steps.append({
                        "step": "presented",
                        "label": STEP_LABELS["presented"],
                        "at": delivered_at,
                        "session_id": str(session.get("session_id") or ""),
                        "machine_id": str(session.get("machine_id") or ""),
                        "supersedes": "injected" if injected_at == delivered_at else "",
                    })
                if acknowledged_at:
                    steps.append({
                        "step": "acknowledged",
                        "label": STEP_LABELS["acknowledged"],
                        "at": acknowledged_at,
                        "session_id": str(session.get("session_id") or ""),
                        "machine_id": str(session.get("machine_id") or ""),
                    })
            steps.sort(key=lambda item: (item["at"], STEP_ORDER.get(item["step"], len(STEP_ORDER))))
            acknowledged = any(step["step"] == "acknowledged" for step in steps)
            read_at = recipient.get("read_at")
            if acknowledged:
                state = "acknowledged"
            elif read_at:
                state = "read"
            elif any(step["step"] == "presented" for step in steps):
                state = "notified"
            elif steps:
                state = "injected"
            else:
                state = "created"
            recipients.append({
                "peer": agent,
                "peer_label": _display(agent),
                "state": state,
                "state_label": STATE_LABELS[state],
                "read_at": read_at,
                "steps": steps,
                "sessions": len({step["session_id"] for step in steps if step["session_id"]}),
            })
        evidence[message_id] = recipients
    return evidence


def _evidence_refs(meta: dict) -> list[dict]:
    raw = meta.get("evidence_refs")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = []
    if not isinstance(raw, (list, tuple)):
        return []
    refs = []
    for item in raw:
        if isinstance(item, dict):
            refs.append({str(key): str(value) for key, value in item.items()})
        elif item:
            refs.append({"id": str(item)})
    return refs


def timeline_data(root: Path, viewer: str = "human", limit: int = DEFAULT_LIMIT) -> dict:
    """Project visible Mail records into a bounded, human-readable timeline.

    The caller receives newest-first nodes plus one ``latest`` summary. Every
    node keeps its protocol fields under ``protocol`` so an expanded view can be
    honest without putting machine names in the default reading path.
    """
    limit = DEFAULT_LIMIT if limit is None else int(limit)
    limit = max(1, min(limit, MAX_LIMIT))
    rows = sorted(
        mail.iter_messages(root, viewer),
        key=lambda row: (str(row["meta"].get("timestamp", "")), str(row["meta"].get("message_id", ""))),
    )
    deliveries = delivery_records(root, rows)
    evidence = _delivery_evidence(root, rows, deliveries)

    thread_titles = {}
    for row in rows:
        meta = row["meta"]
        thread_titles[str(meta.get("thread_id") or meta.get("message_id"))] = _title(meta, row)

    # A reply whose author changed Session in the same Thread is real
    # cross-Session continuation: that is exactly the fact Mail exists to keep.
    last_session_by_thread_actor = {}
    cross_session_ids = set()
    for row in rows:
        meta = row["meta"]
        thread_id = str(meta.get("thread_id") or meta.get("message_id"))
        actor = mail._normalise_agent(str(meta.get("from", "")))
        session_id = str(meta.get("origin_session_id") or "")
        key = (thread_id, actor)
        previous = last_session_by_thread_actor.get(key)
        if previous and session_id and previous != session_id:
            cross_session_ids.add(str(meta.get("message_id", "")))
        if session_id:
            last_session_by_thread_actor[key] = session_id

    nodes = []
    for row in rows:
        meta = row["meta"]
        message_id = str(meta.get("message_id", ""))
        actor = mail._normalise_agent(str(meta.get("from", "")))
        action, key_action, icon = classify(meta)
        thread_id = str(meta.get("thread_id") or message_id)
        if message_id in cross_session_ids:
            action = "换了一个 Session 继续这段协作"
            key_action = True
            icon = "session"
        title = _title(meta, row)
        delivery = evidence.get(message_id, [])
        sessions = sorted({step["session_id"] for item in delivery for step in item["steps"] if step["session_id"]})
        machines = sorted({step["machine_id"] for item in delivery for step in item["steps"] if step["machine_id"]})
        origin_machine = str(meta.get("origin_machine_id") or "")
        if origin_machine and origin_machine != "unknown" and origin_machine not in machines:
            machines.append(origin_machine)
        nodes.append({
            "id": message_id,
            "time": str(meta.get("timestamp") or ""),
            "actor": actor,
            "actor_label": _display(actor),
            "actor_kind": str(meta.get("sender_kind") or ("human" if actor == "@human" else "agent")),
            "action": action,
            "action_key": icon,
            "key_action": key_action,
            "result": title,
            "excerpt": _plain_excerpt(row.get("body", "")),
            "thread": {"id": thread_id, "title": thread_titles.get(thread_id, title)},
            "cross_session": message_id in cross_session_ids,
            "evidence_refs": _evidence_refs(meta),
            "delivery": delivery,
            "sessions": sessions,
            "machines": machines,
            "protocol": {
                "message_id": message_id,
                "thread_id": thread_id,
                "reply_to": str(meta.get("reply_to") or ""),
                "delivery_reason": str(meta.get("delivery_reason") or ""),
                "delivery_reason_label": REASON_LABELS.get(str(meta.get("delivery_reason") or ""), ""),
                "record_kind": str(meta.get("record_kind") or ""),
                "record_kind_label": RECORD_KIND_LABELS.get(str(meta.get("record_kind") or ""), ""),
                "origin_session_id": str(meta.get("origin_session_id") or ""),
                "origin_machine_id": origin_machine,
            },
        })

    # A real receipt-level acknowledgement becomes its own timeline node (D5):
    # "已确认收到" is the fact; it never claims the underlying work is done.
    ack_nodes = []
    seen_acks = set()
    for node in nodes:
        for item in node["delivery"]:
            if item.get("state") != "acknowledged":
                continue
            at = next(
                (step.get("at") for step in item.get("steps", []) if step.get("step") == "acknowledged"),
                "",
            )
            peer = str(item.get("peer") or "")
            key = (node["id"], peer, str(at))
            if key in seen_acks:
                continue
            seen_acks.add(key)
            ack_nodes.append({
                "id": f"{node['id']}::ack::{peer}",
                "time": str(at) or node["time"],
                "actor": peer,
                "actor_label": _display(peer) if peer else "对方",
                "actor_kind": "agent" if peer and not peer.startswith("@human") else "human",
                "action": "已确认收到",
                "action_key": "ack",
                # 回执是「送到了」的凭据，不是推进了协作的事实。设计包 02 列的
                # 「进入时间线」清单（交接 / 请求审核 / 回复结果 / 冲突 / Wiki 更新 /
                # 跨 Session）不含回执。把它们算成关键，首屏就会被成片的
                # 「已确认收到」淹没 —— 这正是它们该待在「已确认收到」筛选里的原因。
                "key_action": False,
                "result": f"确认读到了「{node['result']}」这条记录；确认收到不等于事情已办妥。",
                "excerpt": "",
                "thread": node["thread"],
                "cross_session": False,
                "evidence_refs": [],
                "delivery": [],
                # One Session contributes several steps, so the id would repeat.
                # This module already treats the roster as a set elsewhere; the
                # ack node was the one place that did not.
                "sessions": sorted({step["session_id"] for step in item.get("steps", []) if step.get("session_id")}),
                "machines": sorted({step["machine_id"] for step in item.get("steps", []) if step.get("machine_id")}),
                "protocol": {"ack_of": node["id"], "ack_peer": peer},
            })
    nodes.extend(ack_nodes)

    # 节点级投递口径：多个收件人的状态要收拢成一句话，由后端给，前端不再自造。
    # 回执只证明「送到了」，所以确认类文案一律带「不代表完成」的限定——
    # 前端曾经自己拼过一版并把限定吞掉了，而测试断言的是带限定的版本，
    # 两边各写一套时谁都不会知道另一套改了。
    for node in nodes:
        recipients = node.get("delivery") or []
        if node.get("action_key") == "ack":
            node["delivery_chip"] = {"label": "已确认收到", "tone": "ok"}
        elif recipients:
            states = [str(item.get("state") or "created") for item in recipients]
            if len(recipients) == 1:
                label = STATE_LABELS.get(states[0], states[0])
            else:
                ordered = ("acknowledged", "read", "notified", "injected", "created", "archived")
                extras = tuple(dict.fromkeys(s for s in states if s not in ordered))
                label = "；".join(
                    f"{states.count(state)}/{len(states)} 位收件人：{STATE_LABELS.get(state, state)}"
                    for state in (*ordered, *extras)
                    if state in states
                )
            node["delivery_chip"] = {
                "label": label or "已留在知识库",
                "tone": "ok" if all(state == "acknowledged" for state in states) else "wait",
            }
        else:
            node["delivery_chip"] = {"label": "已留在知识库", "tone": "wait"}

    nodes.sort(key=lambda node: (node["time"], node["id"]), reverse=True)
    truncated = len(nodes) > limit
    visible = nodes[:limit]
    acknowledged = sum(
        1 for node in nodes for item in node["delivery"] if item["state"] == "acknowledged"
    )
    return {
        "schema": SCHEMA,
        "scope": {
            "viewer": viewer,
            "knowledge_base": str(root),
            "visible_messages": len(nodes),
            "returned_nodes": len(visible),
            "limit": limit,
            "truncated": truncated,
            "note": "只看你有权看到的协作事实，最新在前。记录在，不等于事情已经办妥。",
            "why": (
                "只投影对该身份可见的 Mail 记录，最新在前；不含 Agent 内部执行过程、"
                "工具调用与 Recall。这里只说「留下了什么协作事实」，不等于对方已办妥。"
            ),
        },
        "latest": visible[0] if visible else None,
        "counts": {
            "primary": sum(1 for node in nodes if node["key_action"]),
            "supporting": sum(1 for node in nodes if not node["key_action"]),
            "cross_session": len(cross_session_ids),
            "acknowledged": acknowledged,
            "participants": len({node["actor"] for node in nodes}),
        },
        "nodes": visible,
        "stages": [],
        "stages_coherent": None,
        "stages_deprecated": True,
        "stages_note": STAGE_LADDER_NOTE,
        "stages_why": STAGE_LADDER_WHY,
    }

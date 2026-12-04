"""Safe server-side Markdown subset and standalone read-only Wiki HTML renderer."""
from __future__ import annotations

from datetime import datetime
import html
import re

from knowledge_studio import mail_knowledge, mail_media

#: Self-contained page shown for "在完整 Wiki 中打开" (new tab) and embedded in
#: the detail drawer. No scripts at all, so the strict CSP below is enough.
WIKI_PAGE_CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self' data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)

# ── Wiki 原文页：把一篇 Markdown 知识渲染成可独立打开的只读页面 ──────────
#
# 「在完整 Wiki 中打开」必须真的打开这篇知识，而不是只把路径复制到剪贴板。
# 渲染在服务端完成，页面零脚本，因此可以用很严的 CSP（default-src 'none'）。
# 正文一律先转义再套用一小撮 Markdown 规则 —— 知识正文是数据，不是可执行内容。

_MD_INLINE_CODE = re.compile(r"`([^`]+)`")
_MD_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_MD_EM = re.compile(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_UL = re.compile(r"^[-*+]\s+(.*)$")
_MD_OL = re.compile(r"^\d+[.)]\s+(.*)$")
_MD_TABLE_RULE = re.compile(r"^\s*\|?[\s:\-|]*-[\s:\-|]*\|?\s*$")


def _md_link(match):
    label = match.group(1) or match.group(2)
    target = match.group(2)
    if target.startswith(("http://", "https://")):
        return f'<a href="{target}" rel="noreferrer noopener" target="_blank">{label}</a>'
    if re.fullmatch(r"/#collaboration&amp;entry=capture-[0-9a-f]{32}", target):
        return f'<a href="{target}">{label}</a>'
    # 相对路径指向知识库里的其他文件，本页面不代理它们，所以只标出引用目标。
    return f'<span class="md-ref" title="{target}">{label}</span>'


def _md_inline(escaped: str) -> str:
    stash: list[str] = []

    def keep(match):
        stash.append(match.group(1))
        return f"\x00{len(stash) - 1}\x00"

    escaped = _MD_INLINE_CODE.sub(keep, escaped)
    escaped = _MD_BOLD.sub(r"<strong>\1</strong>", escaped)
    escaped = _MD_EM.sub(r"<em>\1</em>", escaped)
    escaped = _MD_LINK.sub(_md_link, escaped)
    for index, code in enumerate(stash):
        escaped = escaped.replace(f"\x00{index}\x00", f"<code>{code}</code>")
    return escaped


def md_to_html(body: str, *, image_renderer=None) -> str:
    """Render a deliberately small Markdown subset of an already-trusted file."""
    body = str(body or "").replace("\r\n", "\n")
    images: list[str] = []
    if image_renderer is not None:
        # Use the same prose boundary as the image endpoint. Extract before
        # block parsing so multiline comments/code cannot become resources.
        matches = list(mail_media.IMAGE.finditer(mail_media.prose_only(body)))
        for match in reversed(matches):
            images.append(image_renderer(html.unescape(match.group(2)), html.unescape(match.group(1))))
            body = body[:match.start()] + f"\x02image{len(images) - 1}\x03" + body[match.end():]
    lines = body.split("\n")
    out: list[str] = []
    paragraph: list[str] = []
    quote: list[str] = []
    items: list[str] = []
    list_kind = ""
    index = 0

    def close_paragraph():
        if paragraph:
            out.append(f"<p>{_md_inline(html.escape(' '.join(paragraph)))}</p>")
            paragraph.clear()

    def close_quote():
        if quote:
            inner = "".join(f"<p>{_md_inline(html.escape(line))}</p>" for line in quote)
            out.append(f"<blockquote>{inner}</blockquote>")
            quote.clear()

    def close_list():
        nonlocal list_kind
        if items:
            rows = []
            for item in items:
                task = re.match(r"^\[([ xX])\]\s+(.*)$", item)
                if task:
                    checked = " checked" if task[1].lower() == "x" else ""
                    rows.append(
                        f'<li class="task-list-item"><input type="checkbox" disabled{checked}> '
                        + _md_inline(html.escape(task[2]))
                        + "</li>"
                    )
                else:
                    rows.append(f"<li>{_md_inline(html.escape(item))}</li>")
            out.append(f"<{list_kind}>{''.join(rows)}</{list_kind}>")
            items.clear()
        list_kind = ""

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()

        fence = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence:
            close_paragraph()
            close_quote()
            close_list()
            index += 1
            code: list[str] = []
            closing = re.compile(re.escape(fence.group(1)[0]) + "{" + str(len(fence.group(1))) + r",}\s*")
            while index < len(lines) and not closing.fullmatch(lines[index].strip()):
                code.append(lines[index])
                index += 1
            index += 1
            out.append(f"<pre><code>{html.escape(chr(10).join(code))}</code></pre>")
            continue

        if not stripped:
            close_paragraph()
            close_quote()
            close_list()
            index += 1
            continue

        heading = _MD_HEADING.match(stripped)
        if heading:
            close_paragraph()
            close_quote()
            close_list()
            level = min(len(heading.group(1)) + 1, 6)
            out.append(f"<h{level}>{_md_inline(html.escape(heading.group(2)))}</h{level}>")
            index += 1
            continue

        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            close_paragraph()
            close_quote()
            close_list()
            out.append("<hr>")
            index += 1
            continue

        if stripped.startswith("> "):
            close_paragraph()
            close_list()
            quote.append(stripped[2:].strip())
            index += 1
            continue

        # 简易表格：本行含 |，下一行是分隔行
        if (
            "|" in stripped
            and index + 1 < len(lines)
            and "|" in lines[index + 1]
            and _MD_TABLE_RULE.match(lines[index + 1])
        ):
            close_paragraph()
            close_quote()
            close_list()
            header = [cell.strip() for cell in stripped.strip("|").split("|")]
            out.append(
                "<table><thead><tr>"
                + "".join(f"<th>{_md_inline(html.escape(cell))}</th>" for cell in header)
                + "</tr></thead><tbody>"
            )
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                cells = [cell.strip() for cell in lines[index].strip().strip("|").split("|")]
                out.append(
                    "<tr>" + "".join(f"<td>{_md_inline(html.escape(cell))}</td>" for cell in cells) + "</tr>"
                )
                index += 1
            out.append("</tbody></table>")
            continue

        unordered = _MD_UL.match(stripped)
        ordered = _MD_OL.match(stripped)
        if unordered or ordered:
            close_paragraph()
            close_quote()
            want = "ul" if unordered else "ol"
            if list_kind and list_kind != want:
                close_list()
            list_kind = want
            items.append((unordered or ordered).group(1))
            index += 1
            continue

        close_quote()
        close_list()
        paragraph.append(stripped)
        index += 1

    close_paragraph()
    close_quote()
    close_list()
    rendered = "\n".join(out)
    for index, image in enumerate(images):
        rendered = rendered.replace(f"\x02image{index}\x03", image)
    return rendered


def _human_time(value) -> str:
    """ISO 时间 → 人看的「2026-09-19 00:00」。解析不了就原样返回，不吞掉信息。"""
    text = str(value or "").strip()
    if not text:
        return "—"
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text


def render_wiki_page(item: dict, embed: bool = False, return_to: str = "/#view=knowledge") -> str:
    """Build the standalone page for one knowledge entry (no scripts)."""
    relations = mail_knowledge._relations(item.get("metadata") or {})
    badges = [item.get("kind_label") or "", item.get("status_label") or ""]
    if item.get("is_skill") and item.get("type_label"):
        badges.append(str(item["type_label"]))
    if item.get("truncated"):
        badges.append("正文在投影中截断")

    tag_names = list(item.get("tag_labels") or [])
    if not tag_names:
        tag_names = [mail_knowledge.tag_label(t) for t in (item.get("tags") or [])]
    tag_names = [name for name in tag_names if name]
    rows = [
        ("知识域", item.get("area_label") or item.get("area") or "—"),
    ]
    if item.get("is_skill") and item.get("type_label"):
        rows.append(("治理类型", str(item["type_label"])))
    rows += [
        ("条目状态", item.get("status_label") or "—"),
        (
            "资料校对" if item.get("content_role") == "source_material" else "人审证据",
            (
                "未经校对"
                if (item.get("metadata") or {}).get("ocr_review_status") == "unreviewed"
                else "以原文记录为准"
            )
            if item.get("content_role") == "source_material"
            else (item.get("review") or {}).get("label") or "审核记录未知",
        ),
        ("最近更新", _human_time(item.get("updated_at"))),
        ("标签", "、".join(tag_names) or "—"),
    ]
    meta_html = "".join(
        f"<dt>{html.escape(str(key))}</dt><dd>{html.escape(str(value))}</dd>" for key, value in rows
    )
    if relations:
        rel_rows = "".join(
            f'<li><span class="rel-kind">{html.escape(r.get("type_label") or r.get("type") or "")}</span>'
            f'<span class="rel-target">{html.escape(str(r.get("target_title") or r.get("target") or ""))}</span>'
            f'<span class="rel-src">{html.escape(str(r.get("source_label") or r.get("source") or ""))}</span></li>'
            for r in relations
        )
        rel_html = f'<h2>关系（{len(relations)}）</h2><ul class="wiki-rel">{rel_rows}</ul>'
    else:
        rel_html = '<h2>关系</h2><p class="wiki-none">这条知识没有声明关系，也没有与其他条目共享标签。</p>'

    title = html.escape(str(item.get("title") or "未命名知识"))
    summary = html.escape(str(item.get("summary") or ""))
    body_html = item.get("body_html") if isinstance(item.get("body_html"), str) else md_to_html(item.get("body") or "")
    first_heading = re.match(r"^<h[2-6]>(.*?)</h[2-6]>\s*", body_html, re.S)
    if first_heading and re.sub(r"<[^>]+>", "", first_heading.group(1)) == title:
        body_html = body_html[first_heading.end():]
    truncated = (
        '<p class="wiki-cut">正文在本页中被截断，完整内容以知识库文件为准。</p>'
        if item.get("truncated")
        else ""
    )
    if return_to != "/" and not return_to.startswith("/#"):
        return_to = "/#view=knowledge"
    chrome = (
        ""
        if embed
        else (
            '<nav class="wiki-crumbs">'
            f'<a class="wiki-back" href="{html.escape(return_to, quote=True)}">← 返回面板</a>'
            '<span class="sep">|</span>'
            '<span>知识工作区</span><span class="sep">›</span>'
            f'<span class="cur">{title}</span></nav>'
        )
    )
    detail_bits = [f"文件：{html.escape(str(item.get('path') or '—'))}"]
    source = str(item.get("timestamp_source") or "").strip()
    if source:
        detail_bits.append(f"时间来源：{html.escape(mail_knowledge.time_source_label(source))}")
    footer = (
        ""
        if embed
        else (
            '<footer class="wiki-foot">本页是 OKS Mail 观察面板打开的只读投影；'
            "写入与审核仍在知识库与人的流程里完成。"
            f'<details class="why"><summary>这份信息从哪来？</summary>'
            f'<p>{" · ".join(detail_bits)}</p></details></footer>'
        )
    )
    if embed:
        head = ""
    else:
        head = (
            f"<h1>{title}</h1>\n"
            f'<p class="wiki-badges">{"".join(f"<span class=\"chip\">{html.escape(str(b))}</span>" for b in badges if b)}</p>\n'
            + (f'<p class="wiki-summary">{summary}</p>\n' if summary else "")
            + f'<dl class="wiki-meta">{meta_html}</dl>\n'
        )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · OKS Wiki</title>
<link rel="stylesheet" href="/wiki-page.css">
<link rel="stylesheet" href="/knowledge-reading.css?v=8">
<link rel="stylesheet" href="/studio-theme.css">
</head>
<body class="{'embed' if embed else 'full'}">
<main class="wiki">
{chrome}
{head}<section class="wiki-body markdown-body">
{body_html}
</section>
{truncated}
{rel_html}
{footer}
</main>
</body>
</html>
"""

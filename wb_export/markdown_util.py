"""Zero-dependency Markdown-to-HTML renderer for offline standalone HTML exports."""

from __future__ import annotations

import html
import re


_RE_FENCE = re.compile(r"^(`{3,}|~{3,})([^\n]*)$")
_RE_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_RE_HR = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_RE_UL = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_RE_OL = re.compile(r"^(\s*)\d+\.\s+(.*)$")
_RE_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


def _render_inline(text: str) -> str:
    """Render inline markdown: code spans, links, bold, italic, strikethrough."""
    # 1. Extract inline code spans into placeholders so their contents aren't parsed
    code_spans: list[str] = []

    def _save_code(m: re.Match) -> str:
        code_spans.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{len(code_spans) - 1}\x00"

    s = re.sub(r"`([^`\n]+)`", _save_code, text)
    s = html.escape(s)

    # 2. Markdown links [label](url)
    def _link(m: re.Match) -> str:
        label = m.group(1)
        url = m.group(2).strip()
        if url.lower().startswith(("javascript:", "vbscript:", "data:text/html")):
            return f"{label} ({url})"
        return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{label}</a>'

    s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _link, s)

    # 3. Bold + Italic, Bold, Italic, Strikethrough
    s = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"__(.+?)__", r"<strong>\1</strong>", s)
    s = re.sub(r"~~(.+?)~~", r"<del>\1</del>", s)
    s = re.sub(r"(?<!\*)\*([^\s*][^*]*?[^\s*]|[^\s*])\*(?!\*)", r"<em>\1</em>", s)

    # 4. Bare http(s) URLs not already inside an anchor tag
    def _autolink(m: re.Match) -> str:
        prefix = m.group(1)
        url = m.group(2)
        return f'{prefix}<a href="{url}" target="_blank" rel="noopener noreferrer">{url}</a>'

    s = re.sub(r'(^|[\s(])(https?://[^\s<>"\')]+)', _autolink, s)

    # 5. Restore inline code spans
    for idx, span in enumerate(code_spans):
        s = s.replace(f"\x00CODE{idx}\x00", span)

    return s


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def markdown_to_html(md: str) -> str:
    """Convert common Markdown syntax into clean, safe HTML."""
    if not md:
        return ""
    lines = md.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        # Blank line
        if not line.strip():
            i += 1
            continue

        # Fenced code block
        m_fence = _RE_FENCE.match(line)
        if m_fence:
            fence_char = m_fence.group(1)[0]
            fence_len = len(m_fence.group(1))
            lang = m_fence.group(2).strip().split()[0] if m_fence.group(2).strip() else ""
            code_lines: list[str] = []
            i += 1
            while i < n:
                if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", lines[i]):
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            code_text = html.escape("\n".join(code_lines))
            lang_badge = f'<span class="code-lang">{html.escape(lang)}</span>' if lang else ""
            out.append(
                f'<div class="code-block"><div class="code-bar">{lang_badge}'
                f'<button type="button" class="copy-code-btn" onclick="copyCode(this)">复制</button></div>'
                f'<pre><code class="lang-{html.escape(lang)}">{code_text}</code></pre></div>'
            )
            continue

        # Heading
        m_head = _RE_HEADING.match(line)
        if m_head:
            lvl = len(m_head.group(1))
            out.append(f"<h{lvl}>{_render_inline(m_head.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # Horizontal rule
        if _RE_HR.match(line):
            out.append("<hr>")
            i += 1
            continue

        # Table (header + separator row)
        if "|" in line and i + 1 < n and _RE_TABLE_SEP.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_html = "".join(f"<th>{_render_inline(c)}</th>" for c in headers)
            body_html = "".join(
                "<tr>" + "".join(f"<td>{_render_inline(c)}</td>" for c in r) + "</tr>"
                for r in rows
            )
            out.append(f'<div class="table-wrap"><table><thead><tr>{th_html}</tr></thead><tbody>{body_html}</tbody></table></div>')
            continue

        # Blockquote
        if line.lstrip().startswith(">"):
            bq_lines: list[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                bq_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            inner = markdown_to_html("\n".join(bq_lines))
            out.append(f"<blockquote>{inner}</blockquote>")
            continue

        # Unordered list
        if _RE_UL.match(line):
            li_items: list[str] = []
            while i < n:
                m_ul = _RE_UL.match(lines[i])
                if not m_ul:
                    break
                li_items.append(f"<li>{_render_inline(m_ul.group(2))}</li>")
                i += 1
            out.append("<ul>" + "".join(li_items) + "</ul>")
            continue

        # Ordered list
        if _RE_OL.match(line):
            li_items = []
            while i < n:
                m_ol = _RE_OL.match(lines[i])
                if not m_ol:
                    break
                li_items.append(f"<li>{_render_inline(m_ol.group(2))}</li>")
                i += 1
            out.append("<ol>" + "".join(li_items) + "</ol>")
            continue

        # Paragraph
        para_lines: list[str] = [line]
        i += 1
        while i < n:
            nxt = lines[i]
            if (
                not nxt.strip()
                or _RE_FENCE.match(nxt)
                or _RE_HEADING.match(nxt)
                or _RE_HR.match(nxt)
                or nxt.lstrip().startswith(">")
                or _RE_UL.match(nxt)
                or _RE_OL.match(nxt)
                or ("|" in nxt and i + 1 < n and _RE_TABLE_SEP.match(lines[i + 1]))
            ):
                break
            para_lines.append(nxt)
            i += 1
        rendered = "<br>".join(_render_inline(pl) for pl in para_lines)
        out.append(f"<p>{rendered}</p>")

    return "\n".join(out)

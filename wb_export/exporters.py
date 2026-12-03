"""Export parsed WorkBuddy / CodeBuddy conversations to Markdown, HTML, JSON, and ZIP."""

from __future__ import annotations

import base64
import datetime
import html
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Optional

from .markdown_util import markdown_to_html
from .models import SOURCE_LABELS, ExportOptions, ParsedConversation, TimelineItem
from .parser import resolve_image_bytes

_ILLEGAL_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def format_timestamp(ms: Optional[int], fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if ms is None:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(ms / 1000.0)
        return dt.strftime(fmt)
    except (OSError, ValueError, OverflowError):
        return ""


def safe_filename(title: str, fallback: str = "conversation", max_len: int = 80) -> str:
    cleaned = _ILLEGAL_FILENAME_CHARS.sub("_", (title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned


def default_export_filename(conv: ParsedConversation, ext: str) -> str:
    date_part = format_timestamp(conv.created_at or conv.updated_at, "%Y%m%d")
    base = safe_filename(conv.title, fallback=conv.id[:8] or "conversation")
    prefix = f"{date_part}_" if date_part else ""
    return f"{prefix}{base}.{ext.lstrip('.')}"


def _make_fence(content: str, lang: str = "") -> str:
    """Create a Markdown fenced code block with enough backticks to avoid collisions."""
    max_run = 2
    for m in re.finditer(r"`+", content):
        if len(m.group(0)) > max_run:
            max_run = len(m.group(0))
    fence = "`" * (max_run + 1)
    return f"{fence}{lang}\n{content}\n{fence}"


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}\n\n... (已截断，省略 {omitted:,} 字符)", True


def _pretty_json_if_possible(raw: str) -> tuple[str, str]:
    """Return (formatted_text, lang_hint)."""
    s = (raw or "").strip()
    if not s:
        return "", ""
    try:
        parsed = json.loads(s)
        return json.dumps(parsed, ensure_ascii=False, indent=2), "json"
    except json.JSONDecodeError:
        return s, ""


def _resolve_tool_result_display(item: TimelineItem, options: ExportOptions) -> str:
    if options.expand_persisted_outputs and item.persisted_output_text:
        raw = item.persisted_output_text
    else:
        raw = item.result_text or ""
    text, _ = _truncate(raw, options.max_tool_result_chars)
    return text


# ---------------------------------------------------------------------------
# 1. Markdown Exporter
# ---------------------------------------------------------------------------

def export_markdown(
    conv: ParsedConversation,
    options: Optional[ExportOptions] = None,
    assets_dir: Optional[Path] = None,
    assets_rel_prefix: str = "assets",
) -> str:
    """Render a conversation as clean, readable GitHub-flavored Markdown."""
    opts = options or ExportOptions()
    stats = conv.stats
    lines: list[str] = []

    if opts.include_metadata:
        lines.append("---")
        lines.append(f'title: "{conv.title.replace(chr(34), chr(39))}"')
        lines.append(f"session_id: {conv.id}")
        lines.append(f"source: {conv.source}")
        if conv.cwd:
            lines.append(f'workspace: "{conv.cwd}"')
        if conv.models:
            lines.append(f'models: [{", ".join(conv.models)}]')
        if conv.created_at:
            lines.append(f'created_at: "{format_timestamp(conv.created_at)}"')
        if conv.updated_at:
            lines.append(f'updated_at: "{format_timestamp(conv.updated_at)}"')
        lines.append(f"user_turns: {stats['user_turns']}")
        lines.append(f"assistant_messages: {stats['assistant_messages']}")
        lines.append(f"tool_calls: {stats['tool_calls']}")
        lines.append("---")
        lines.append("")

    lines.append(f"# {conv.title}")
    lines.append("")

    if opts.include_metadata:
        meta_parts: list[str] = [f"- **会话 ID**: `{conv.id}`"]
        if conv.cwd:
            meta_parts.append(f"- **工作区**: `{conv.cwd}`")
        if conv.created_at or conv.updated_at:
            t_start = format_timestamp(conv.created_at) or "?"
            t_end = format_timestamp(conv.updated_at) or "?"
            meta_parts.append(f"- **时间范围**: {t_start} ~ {t_end}")
        if conv.models:
            meta_parts.append(f"- **模型**: {', '.join(conv.models)}")
        if conv.expert_id:
            meta_parts.append(f"- **专家模式**: `{conv.expert_id}`")
        meta_parts.append(
            f"- **统计**: {stats['user_turns']} 轮提问 / {stats['assistant_messages']} 条回复 / "
            f"{stats['tool_calls']} 次工具调用 / {stats['reasoning_blocks']} 段思考"
        )
        lines.extend(meta_parts)
        lines.append("")
        lines.append("---")
        lines.append("")

    turn_num = 0
    img_counter = 0

    for item in conv.items:
        ts_suffix = f"  <sub>{format_timestamp(item.timestamp)}</sub>" if (opts.include_timestamps and item.timestamp) else ""

        if item.kind == "user":
            turn_num += 1
            lines.append(f"## 👤 用户 #{turn_num}{ts_suffix}")
            lines.append("")
            if item.text:
                lines.append(item.text)
                lines.append("")
            if item.images:
                for img in item.images:
                    img_counter += 1
                    saved_rel = None
                    if opts.embed_images and assets_dir is not None:
                        raw_bytes = resolve_image_bytes(img)
                        if raw_bytes:
                            assets_dir.mkdir(parents=True, exist_ok=True)
                            ext = Path(img.original_filename).suffix or ".png"
                            fname = f"{safe_filename(conv.id[:8])}_img_{img_counter}{ext}"
                            (assets_dir / fname).write_bytes(raw_bytes)
                            saved_rel = f"{assets_rel_prefix}/{fname}"
                    if saved_rel:
                        lines.append(f"![{img.original_filename}]({saved_rel})")
                    else:
                        lines.append(f"> 🖼️ 附件图片: `{img.original_filename}` ({img.mime}, {img.size:,} bytes)")
                lines.append("")
            if opts.include_system_reminders and item.system_reminders:
                lines.append("<details>")
                lines.append(f"<summary>⚙️ 系统注入上下文 ({len(item.system_reminders)} 段)</summary>")
                lines.append("")
                for rem in item.system_reminders:
                    lines.append(_make_fence(rem, "xml"))
                    lines.append("")
                lines.append("</details>")
                lines.append("")

        elif item.kind == "assistant":
            model_tag = f" `{item.model}`" if item.model else ""
            lines.append(f"### 🤖 助手{model_tag}{ts_suffix}")
            lines.append("")
            lines.append(item.text)
            lines.append("")

        elif item.kind == "reasoning":
            if not opts.include_reasoning:
                continue
            lines.append("<details>")
            lines.append(f"<summary>💭 思考过程{ts_suffix}</summary>")
            lines.append("")
            lines.append(item.text)
            lines.append("")
            lines.append("</details>")
            lines.append("")

        elif item.kind == "tool_call":
            if not opts.include_tool_calls:
                continue
            disp = f" — `{item.arguments_display[:100]}`" if item.arguments_display else ""
            status_icon = "✅" if item.result_status in ("completed", "success", "") else "⚠️"
            lines.append("<details>")
            lines.append(f"<summary>🔧 工具调用 {status_icon} <code>{html.escape(item.tool_name)}</code>{disp}</summary>")
            lines.append("")
            if item.arguments_raw:
                pretty_args, lang = _pretty_json_if_possible(item.arguments_raw)
                pretty_args, _ = _truncate(pretty_args, opts.max_tool_args_chars)
                lines.append("**参数**")
                lines.append("")
                lines.append(_make_fence(pretty_args, lang))
                lines.append("")
            if opts.include_tool_results:
                res_txt = _resolve_tool_result_display(item, opts)
                if res_txt:
                    title_note = f" ({item.result_title})" if item.result_title else ""
                    lines.append(f"**返回结果**{title_note}")
                    lines.append("")
                    lines.append(_make_fence(res_txt, ""))
                    lines.append("")
                if item.persisted_output_file and not opts.expand_persisted_outputs:
                    lines.append(f"> 📎 完整输出归档文件: `tool-results/{item.persisted_output_file}`")
                    lines.append("")
            lines.append("</details>")
            lines.append("")

        elif item.kind == "system_event":
            if not opts.include_system_events:
                continue
            lines.append("<details>")
            lines.append(f"<summary>📌 系统事件: {html.escape(item.event_label)}{ts_suffix}</summary>")
            lines.append("")
            lines.append(item.text)
            lines.append("")
            lines.append("</details>")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# 2. Standalone HTML Exporter (100% Offline, Print/PDF Ready)
# ---------------------------------------------------------------------------

def export_html(
    conv: ParsedConversation,
    options: Optional[ExportOptions] = None,
) -> str:
    """Render a self-contained, richly styled single-file HTML document."""
    opts = options or ExportOptions()
    stats = conv.stats
    toc_entries: list[tuple[str, str, str]] = []
    body_chunks: list[str] = []
    turn_num = 0

    for item in conv.items:
        ts_str = format_timestamp(item.timestamp) if (opts.include_timestamps and item.timestamp) else ""
        ts_html = f'<span class="ts">{html.escape(ts_str)}</span>' if ts_str else ""

        if item.kind == "user":
            turn_num += 1
            anchor = f"turn-{turn_num}"
            preview_txt = (item.text or "[图片]").strip().splitlines()[0][:50]
            toc_entries.append((anchor, f"#{turn_num}", preview_txt))

            imgs_html = ""
            if item.images:
                img_tags: list[str] = []
                for img in item.images:
                    b64_uri = None
                    if opts.embed_images:
                        raw_bytes = resolve_image_bytes(img)
                        if raw_bytes:
                            b64 = base64.b64encode(raw_bytes).decode("ascii")
                            b64_uri = f"data:{img.mime};base64,{b64}"
                    if b64_uri:
                        img_tags.append(
                            f'<figure class="img-fig"><img src="{b64_uri}" alt="{html.escape(img.original_filename)}">'
                            f'<figcaption>{html.escape(img.original_filename)}</figcaption></figure>'
                        )
                    else:
                        img_tags.append(
                            f'<div class="img-missing">🖼️ {html.escape(img.original_filename)} '
                            f'({html.escape(img.mime)}, {img.size:,} bytes)</div>'
                        )
                imgs_html = f'<div class="img-gallery">{"".join(img_tags)}</div>'

            rem_html = ""
            if opts.include_system_reminders and item.system_reminders:
                rem_blocks = "".join(
                    f"<pre><code>{html.escape(r)}</code></pre>" for r in item.system_reminders
                )
                rem_html = (
                    f'<details class="fold fold-sys"><summary>⚙️ 系统注入上下文 ({len(item.system_reminders)} 段)</summary>'
                    f'<div class="fold-body">{rem_blocks}</div></details>'
                )

            user_body = markdown_to_html(item.text) if item.text else ""
            body_chunks.append(
                f'<section class="card card-user" id="{anchor}">'
                f'<div class="card-head"><span class="badge badge-user">👤 用户 #{turn_num}</span>{ts_html}</div>'
                f'<div class="card-body md">{user_body}{imgs_html}{rem_html}</div>'
                f'</section>'
            )

        elif item.kind == "assistant":
            model_badge = f'<span class="badge badge-model">{html.escape(item.model)}</span>' if item.model else ""
            body_chunks.append(
                f'<section class="card card-assistant">'
                f'<div class="card-head"><span class="badge badge-ai">🤖 助手</span>{model_badge}{ts_html}</div>'
                f'<div class="card-body md">{markdown_to_html(item.text)}</div>'
                f'</section>'
            )

        elif item.kind == "reasoning":
            if not opts.include_reasoning:
                continue
            body_chunks.append(
                f'<details class="fold fold-reason">'
                f'<summary><span class="fold-icon">💭</span> 思考过程 {ts_html}</summary>'
                f'<div class="fold-body md">{markdown_to_html(item.text)}</div>'
                f'</details>'
            )

        elif item.kind == "tool_call":
            if not opts.include_tool_calls:
                continue
            disp = f'<span class="tool-disp">{html.escape(item.arguments_display[:120])}</span>' if item.arguments_display else ""
            ok = item.result_status in ("completed", "success", "")
            st_cls = "status-ok" if ok else "status-warn"
            st_lbl = "完成" if ok else html.escape(item.result_status)

            inner_parts: list[str] = []
            if item.arguments_raw:
                pretty_args, _ = _pretty_json_if_possible(item.arguments_raw)
                pretty_args, _ = _truncate(pretty_args, opts.max_tool_args_chars)
                inner_parts.append(
                    f'<div class="tool-sec"><div class="tool-sec-title">参数</div>'
                    f'<pre><code>{html.escape(pretty_args)}</code></pre></div>'
                )
            if opts.include_tool_results:
                res_txt = _resolve_tool_result_display(item, opts)
                if res_txt:
                    title_note = f" — {html.escape(item.result_title)}" if item.result_title else ""
                    inner_parts.append(
                        f'<div class="tool-sec"><div class="tool-sec-title">返回结果{title_note}</div>'
                        f'<pre><code>{html.escape(res_txt)}</code></pre></div>'
                    )
                if item.persisted_output_file and not opts.expand_persisted_outputs:
                    inner_parts.append(
                        f'<div class="tool-note">📎 完整输出归档文件: <code>tool-results/{html.escape(item.persisted_output_file)}</code></div>'
                    )

            body_chunks.append(
                f'<details class="fold fold-tool">'
                f'<summary><span class="fold-icon">🔧</span> <code class="tool-name">{html.escape(item.tool_name)}</code> '
                f'<span class="status-pill {st_cls}">{st_lbl}</span> {disp} {ts_html}</summary>'
                f'<div class="fold-body">{"".join(inner_parts)}</div>'
                f'</details>'
            )

        elif item.kind == "system_event":
            if not opts.include_system_events:
                continue
            body_chunks.append(
                f'<details class="fold fold-sys">'
                f'<summary><span class="fold-icon">📌</span> {html.escape(item.event_label)} {ts_html}</summary>'
                f'<div class="fold-body md">{markdown_to_html(item.text)}</div>'
                f'</details>'
            )

    toc_html = "".join(
        f'<a class="toc-item" href="#{a}"><span class="toc-num">{num}</span><span class="toc-txt">{html.escape(txt)}</span></a>'
        for a, num, txt in toc_entries
    )

    meta_html = ""
    if opts.include_metadata:
        t_start = format_timestamp(conv.created_at) or "—"
        t_end = format_timestamp(conv.updated_at) or "—"
        models_str = ", ".join(conv.models) if conv.models else "—"
        meta_html = f"""
        <div class="meta-grid">
          <div class="meta-item"><span class="meta-k">会话 ID</span><span class="meta-v"><code>{html.escape(conv.id)}</code></span></div>
          <div class="meta-item"><span class="meta-k">来源</span><span class="meta-v">{html.escape(SOURCE_LABELS.get(conv.source, conv.source))}</span></div>
          <div class="meta-item"><span class="meta-k">时间范围</span><span class="meta-v">{html.escape(t_start)} ~ {html.escape(t_end)}</span></div>
          <div class="meta-item"><span class="meta-k">模型</span><span class="meta-v">{html.escape(models_str)}</span></div>
          <div class="meta-item meta-wide"><span class="meta-k">工作区</span><span class="meta-v"><code>{html.escape(conv.cwd or '—')}</code></span></div>
          <div class="meta-item meta-wide"><span class="meta-k">统计</span><span class="meta-v">{stats['user_turns']} 轮提问 · {stats['assistant_messages']} 条助手回复 · {stats['tool_calls']} 次工具调用 · {stats['reasoning_blocks']} 段思考</span></div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(conv.title)} — WorkBuddy 对话导出</title>
<style>
:root {{
  --bg: #f6f8fb;
  --surface: #ffffff;
  --surface-alt: #f1f5f9;
  --border: #e2e8f0;
  --text: #0f172a;
  --muted: #64748b;
  --accent: #2563eb;
  --accent-soft: #eff6ff;
  --user-bg: #f0f7ff;
  --user-border: #bfdbfe;
  --code-bg: #1e293b;
  --code-text: #e2e8f0;
  --inline-code-bg: #eef2f6;
  --reason-bg: #faf5ff;
  --reason-border: #e9d5ff;
  --tool-bg: #f8fafc;
  --tool-border: #cbd5e1;
}}
[data-theme="dark"] {{
  --bg: #0b1120;
  --surface: #111827;
  --surface-alt: #1e293b;
  --border: #263247;
  --text: #e5e7eb;
  --muted: #94a3b8;
  --accent: #60a5fa;
  --accent-soft: #172554;
  --user-bg: #13223b;
  --user-border: #1e3a5f;
  --code-bg: #090d16;
  --code-text: #e2e8f0;
  --inline-code-bg: #1f2937;
  --reason-bg: #1d152b;
  --reason-border: #3b2a57;
  --tool-bg: #141c2c;
  --tool-border: #2a364c;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.65;
}}
.topbar {{
  position: sticky;
  top: 0;
  z-index: 20;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 24px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  backdrop-filter: blur(8px);
}}
.topbar-title {{
  font-size: 16px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.topbar-actions {{
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}}
.btn {{
  padding: 6px 12px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  color: var(--text);
  font-size: 13px;
  cursor: pointer;
}}
.btn:hover {{ border-color: var(--accent); color: var(--accent); }}
.layout {{
  display: flex;
  max-width: 1280px;
  margin: 0 auto;
  padding: 20px 20px 60px;
  gap: 24px;
}}
.sidebar {{
  width: 250px;
  flex-shrink: 0;
  position: sticky;
  top: 68px;
  align-self: flex-start;
  max-height: calc(100vh - 88px);
  overflow-y: auto;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px;
}}
.sidebar h3 {{
  margin: 0 0 10px;
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: .05em;
  color: var(--muted);
}}
.toc-item {{
  display: flex;
  gap: 8px;
  padding: 6px 8px;
  border-radius: 6px;
  text-decoration: none;
  color: var(--text);
  font-size: 13px;
}}
.toc-item:hover {{ background: var(--accent-soft); color: var(--accent); }}
.toc-num {{ color: var(--muted); font-variant-numeric: tabular-nums; flex-shrink: 0; }}
.toc-txt {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.main {{ flex: 1; min-width: 0; }}
.hero {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 22px 24px;
  margin-bottom: 18px;
}}
.hero h1 {{ margin: 0 0 14px; font-size: 24px; line-height: 1.3; }}
.meta-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px 16px;
  font-size: 13px;
}}
.meta-item {{ display: flex; flex-direction: column; gap: 2px; }}
.meta-wide {{ grid-column: 1 / -1; }}
.meta-k {{ color: var(--muted); font-size: 12px; }}
.meta-v code {{
  background: var(--inline-code-bg);
  padding: 1px 6px;
  border-radius: 5px;
  word-break: break-all;
}}
.card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 16px 20px;
  margin-bottom: 14px;
}}
.card-user {{
  background: var(--user-bg);
  border-color: var(--user-border);
}}
.card-head {{
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}}
.badge {{
  display: inline-flex;
  align-items: center;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
}}
.badge-user {{ background: #2563eb; color: #fff; }}
.badge-ai {{ background: #0f766e; color: #fff; }}
.badge-model {{ background: var(--surface-alt); color: var(--muted); border: 1px solid var(--border); font-weight: 500; }}
.ts {{ margin-left: auto; font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }}
.fold {{
  border-radius: 10px;
  border: 1px solid var(--tool-border);
  background: var(--tool-bg);
  margin-bottom: 10px;
  overflow: hidden;
}}
.fold-reason {{ background: var(--reason-bg); border-color: var(--reason-border); }}
.fold > summary {{
  padding: 9px 14px;
  cursor: pointer;
  font-size: 13px;
  display: flex;
  align-items: center;
  gap: 8px;
  list-style: none;
  user-select: none;
}}
.fold > summary::-webkit-details-marker {{ display: none; }}
.fold-body {{
  padding: 12px 16px;
  border-top: 1px solid var(--border);
  font-size: 14px;
}}
.tool-name {{
  background: var(--inline-code-bg);
  padding: 1px 6px;
  border-radius: 5px;
  font-weight: 600;
}}
.tool-disp {{
  color: var(--muted);
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 420px;
}}
.status-pill {{
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  font-weight: 600;
}}
.status-ok {{ background: #dcfce7; color: #166534; }}
.status-warn {{ background: #fef3c7; color: #92400e; }}
.tool-sec {{ margin-bottom: 10px; }}
.tool-sec-title {{ font-size: 12px; font-weight: 600; color: var(--muted); margin-bottom: 4px; }}
.tool-note {{ font-size: 12px; color: var(--muted); }}
.md h1,.md h2,.md h3,.md h4 {{ margin: 16px 0 8px; line-height: 1.35; }}
.md p {{ margin: 0 0 10px; }}
.md ul,.md ol {{ margin: 0 0 10px; padding-left: 22px; }}
.md blockquote {{
  margin: 8px 0;
  padding: 8px 14px;
  border-left: 3px solid var(--accent);
  background: var(--surface-alt);
  border-radius: 0 8px 8px 0;
}}
.md code {{
  font-family: ui-monospace, SFMono-Regular, Consolas, "Cascadia Code", monospace;
  font-size: 0.88em;
  background: var(--inline-code-bg);
  padding: 1px 5px;
  border-radius: 4px;
}}
.code-block {{
  margin: 10px 0;
  border-radius: 10px;
  overflow: hidden;
  background: var(--code-bg);
}}
.code-bar {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 12px;
  background: rgba(255,255,255,0.06);
  color: #94a3b8;
  font-size: 12px;
}}
.copy-code-btn {{
  background: transparent;
  color: #cbd5e1;
  border: 1px solid rgba(255,255,255,0.2);
  border-radius: 5px;
  padding: 2px 8px;
  font-size: 11px;
  cursor: pointer;
}}
.copy-code-btn:hover {{ background: rgba(255,255,255,0.12); }}
pre {{
  margin: 0;
  padding: 12px 14px;
  overflow-x: auto;
  background: var(--code-bg);
  color: var(--code-text);
  border-radius: 8px;
  font-size: 13px;
  line-height: 1.5;
}}
.code-block pre {{ border-radius: 0; }}
pre code {{ background: transparent !important; padding: 0 !important; color: inherit; }}
.table-wrap {{ overflow-x: auto; margin: 10px 0; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13.5px; }}
th, td {{ border: 1px solid var(--border); padding: 7px 10px; text-align: left; }}
th {{ background: var(--surface-alt); font-weight: 600; }}
.img-gallery {{ display: flex; flex-wrap: wrap; gap: 12px; margin-top: 10px; }}
.img-fig {{ margin: 0; border: 1px solid var(--border); border-radius: 8px; padding: 6px; background: var(--surface); }}
.img-fig img {{ max-width: 360px; max-height: 280px; display: block; border-radius: 4px; }}
.img-fig figcaption {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}
.img-missing {{ font-size: 13px; color: var(--muted); padding: 6px 10px; border: 1px dashed var(--border); border-radius: 6px; }}
@media (max-width: 900px) {{
  .sidebar {{ display: none; }}
  .layout {{ padding: 12px; }}
}}
@media print {{
  .topbar, .sidebar {{ display: none !important; }}
  .layout {{ display: block; padding: 0; }}
  .card, .hero, .fold {{ break-inside: avoid; }}
}}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-title">{html.escape(conv.title)}</div>
  <div class="topbar-actions">
    <button class="btn" onclick="toggleAllDetails()">展开/折叠详情</button>
    <button class="btn" onclick="toggleTheme()">切换深浅色</button>
    <button class="btn" onclick="window.print()">打印 / 存为 PDF</button>
  </div>
</header>
<div class="layout">
  <aside class="sidebar">
    <h3>对话目录 ({len(toc_entries)})</h3>
    {toc_html or '<div style="color:var(--muted);font-size:13px;">无用户提问</div>'}
  </aside>
  <main class="main">
    <div class="hero">
      <h1>{html.escape(conv.title)}</h1>
      {meta_html}
    </div>
    {"".join(body_chunks)}
  </main>
</div>
<script>
let allOpen = false;
function toggleAllDetails() {{
  allOpen = !allOpen;
  document.querySelectorAll('details.fold').forEach(d => d.open = allOpen);
}}
function toggleTheme() {{
  const cur = document.documentElement.getAttribute('data-theme');
  document.documentElement.setAttribute('data-theme', cur === 'dark' ? 'light' : 'dark');
}}
function copyCode(btn) {{
  const code = btn.closest('.code-block').querySelector('code').innerText;
  navigator.clipboard.writeText(code).then(() => {{
    const old = btn.innerText;
    btn.innerText = '已复制';
    setTimeout(() => btn.innerText = old, 1400);
  }});
}}
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 3. Structured JSON Exporter
# ---------------------------------------------------------------------------

def export_json(
    conv: ParsedConversation,
    options: Optional[ExportOptions] = None,
) -> str:
    """Export conversation as clean, normalized structured JSON."""
    opts = options or ExportOptions()
    filtered_items = []
    for it in conv.items:
        if it.kind == "reasoning" and not opts.include_reasoning:
            continue
        if it.kind == "tool_call" and not opts.include_tool_calls:
            continue
        if it.kind == "system_event" and not opts.include_system_events:
            continue
        d = it.to_dict()
        if it.kind == "user" and opts.include_system_reminders and it.system_reminders:
            d["system_reminders"] = it.system_reminders
        if it.kind == "tool_call":
            if not opts.include_tool_results:
                d.pop("result_text", None)
                d.pop("persisted_output_file", None)
            elif opts.expand_persisted_outputs and it.persisted_output_text:
                d["result_text"] = it.persisted_output_text
        filtered_items.append(d)

    payload = {
        "schema_version": 1,
        "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "conversation": {
            "id": conv.id,
            "title": conv.title,
            "source": conv.source,
            "cwd": conv.cwd,
            "models": conv.models,
            "expert_id": conv.expert_id,
            "created_at": conv.created_at,
            "updated_at": conv.updated_at,
            "created_at_iso": format_timestamp(conv.created_at),
            "updated_at_iso": format_timestamp(conv.updated_at),
            "stats": conv.stats,
            "last_context_usage": conv.last_context_usage,
        },
        "items": filtered_items,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 4. Raw Official-Compatible ZIP Exporter & Batch ZIP Exporter
# ---------------------------------------------------------------------------

def export_raw_zip_bytes(conv: ParsedConversation) -> bytes:
    """Package raw conversation file (+ tool-results/ & subagents/ if present) with manifest.json."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        manifest = {
            "version": 1,
            "source": conv.source,
            "exportedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "conversations": [{"id": conv.id, "name": conv.title}],
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        if conv.jsonl_path and Path(conv.jsonl_path).is_file():
            jp = Path(conv.jsonl_path)
            if jp.name.endswith(".zstd") or jp.name.endswith(".zst"):
                arc_main = f"{conv.id}/{jp.name}"
            elif conv.source == "antigravity":
                arc_main = f"{conv.id}/{jp.name}"
            else:
                arc_main = f"{conv.id}.jsonl"
            zf.write(jp, arcname=arc_main)
            sibling = jp.with_suffix("")
            tr_dir = sibling / "tool-results"
            if tr_dir.is_dir():
                for f in tr_dir.iterdir():
                    if f.is_file():
                        zf.write(f, arcname=f"{conv.id}/tool-results/{f.name}")
            sub_dir = sibling / "subagents"
            if sub_dir.is_dir():
                for f in sub_dir.iterdir():
                    if f.is_file():
                        zf.write(f, arcname=f"{conv.id}/subagents/{f.name}")
    return buf.getvalue()


def export_batch_zip_bytes(
    conversations: list[ParsedConversation],
    fmt: str = "md",
    options: Optional[ExportOptions] = None,
) -> bytes:
    """Export multiple conversations in the chosen format into a single downloadable ZIP."""
    opts = options or ExportOptions()
    buf = io.BytesIO()
    used_names: set[str] = set()

    def _unique_name(name: str) -> str:
        if name not in used_names:
            used_names.add(name)
            return name
        stem = Path(name).stem
        ext = Path(name).suffix
        idx = 2
        while f"{stem}_{idx}{ext}" in used_names:
            idx += 1
        final = f"{stem}_{idx}{ext}"
        used_names.add(final)
        return final

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        index_rows: list[dict] = []
        for conv in conversations:
            if fmt == "html":
                fname = _unique_name(default_export_filename(conv, "html"))
                zf.writestr(fname, export_html(conv, opts).encode("utf-8"))
            elif fmt == "json":
                fname = _unique_name(default_export_filename(conv, "json"))
                zf.writestr(fname, export_json(conv, opts).encode("utf-8"))
            elif fmt == "raw":
                fname = _unique_name(default_export_filename(conv, "zip"))
                zf.writestr(fname, export_raw_zip_bytes(conv))
            else:  # md
                fname = _unique_name(default_export_filename(conv, "md"))
                # Collect any images into assets/ inside zip
                md_text = export_markdown(conv, opts)
                zf.writestr(fname, md_text.encode("utf-8"))
            index_rows.append(
                {
                    "file": fname,
                    "id": conv.id,
                    "title": conv.title,
                    "source": conv.source,
                    "cwd": conv.cwd,
                    "created_at": format_timestamp(conv.created_at),
                    "updated_at": format_timestamp(conv.updated_at),
                    "stats": conv.stats,
                }
            )
        zf.writestr("export_index.json", json.dumps(index_rows, ensure_ascii=False, indent=2).encode("utf-8"))
    return buf.getvalue()

"""Parse WorkBuddy / CodeBuddy JSONL conversations and official export ZIP archives."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from typing import Any, Optional

from .models import ImageAttachment, ParsedConversation, SessionSummary, TimelineItem
from .scanner import default_codebuddy_home, default_workbuddy_home

_RE_SYSTEM_REMINDER = re.compile(
    r"<system-reminder\b[^>]*>.*?</system-reminder>", re.DOTALL | re.IGNORECASE
)
_RE_IMAGE_LOCAL_PATH = re.compile(
    r"<image_local_path\b[^>]*>(.*?)</image_local_path>", re.DOTALL | re.IGNORECASE
)
_RE_PERSISTED_PATH = re.compile(
    r"<persisted-output>.*?Full output saved to:\s*([^\r\n<]+).*?</persisted-output>",
    re.DOTALL | re.IGNORECASE,
)
_RE_SPECIAL_TAG = re.compile(
    r"^\s*<(task-notification|cb_summary|conversation_history_summary)\b[^>]*>(.*?)</\1>\s*$",
    re.DOTALL | re.IGNORECASE,
)

_SPECIAL_TAG_LABELS = {
    "task-notification": "后台任务通知",
    "cb_summary": "上下文压缩摘要",
    "conversation_history_summary": "历史对话摘要",
}


def _extract_model(obj: dict[str, Any]) -> str:
    pd = obj.get("providerData")
    if isinstance(pd, dict):
        return str(pd.get("requestModelName") or pd.get("model") or pd.get("requestModelId") or "").strip()
    return ""


def _extract_tool_output_text(output: Any) -> str:
    """Normalize function_call_result.output across text dict, list of parts, or string."""
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        if "text" in output and isinstance(output["text"], str):
            return output["text"]
        if "content" in output and isinstance(output["content"], str):
            return output["content"]
        return json.dumps(output, ensure_ascii=False, indent=2)
    if isinstance(output, list):
        parts: list[str] = []
        for item in output:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif item.get("type") in ("image", "image_url", "input_image"):
                    parts.append("[图片输出]")
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts)
    return str(output)


def _extract_persisted_filename(obj: dict[str, Any]) -> tuple[str, str]:
    """Return (filename, raw_full_path) if toolResult references a persisted-output file."""
    pd = obj.get("providerData")
    if not isinstance(pd, dict):
        return "", ""
    tr = pd.get("toolResult")
    if not isinstance(tr, dict):
        return "", ""
    candidates: list[str] = []
    if isinstance(tr.get("content"), str):
        candidates.append(tr["content"])
    renderer = tr.get("renderer")
    if isinstance(renderer, dict) and isinstance(renderer.get("value"), str):
        candidates.append(renderer["value"])
    for text in candidates:
        m = _RE_PERSISTED_PATH.search(text)
        if m:
            raw_path = m.group(1).strip()
            # Handle both Windows and POSIX separators
            fn = raw_path.replace("\\", "/").rsplit("/", 1)[-1]
            return fn, raw_path
    return "", ""


def resolve_image_bytes(
    attachment: ImageAttachment,
    extra_blob_dirs: Optional[list[Path]] = None,
) -> Optional[bytes]:
    """Locate and read raw bytes for an image attachment if available on disk."""
    candidates: list[Path] = []
    if attachment.blob_path:
        candidates.append(Path(attachment.blob_path))
    if attachment.local_path:
        candidates.append(Path(attachment.local_path))
    if attachment.blob_id:
        prefix = attachment.blob_id[:2]
        roots = list(extra_blob_dirs or [])
        roots.extend([default_workbuddy_home() / "blobs", default_codebuddy_home() / "blobs"])
        for root in roots:
            candidates.append(root / prefix / attachment.blob_id)
            candidates.append(root / attachment.blob_id)
    for p in candidates:
        try:
            if p.is_file():
                return p.read_bytes()
        except OSError:
            continue
    return None


def parse_jsonl_lines(
    lines: list[str],
    *,
    session_id: str = "",
    summary: Optional[SessionSummary] = None,
    source: str = "workbuddy",
    jsonl_path: Optional[Path] = None,
    persisted_files_map: Optional[dict[str, str]] = None,
    title_hint: str = "",
) -> ParsedConversation:
    """Parse raw JSONL lines into a structured ParsedConversation."""
    items: list[TimelineItem] = []
    tool_calls_by_id: dict[str, TimelineItem] = {}
    models_seen: list[str] = []
    ai_title = ""
    cwd = summary.cwd if summary else ""
    first_ts: Optional[int] = summary.created_at if summary else None
    last_ts: Optional[int] = summary.updated_at if summary else None
    last_context_usage: Optional[dict[str, Any]] = None
    sid = session_id or (summary.id if summary else "")

    # Pre-index local disk tool-results directory if jsonl_path exists
    disk_tool_results: dict[str, Path] = {}
    subagent_files: list[str] = []
    if jsonl_path and jsonl_path.exists():
        sibling = jsonl_path.with_suffix("")
        tr_dir = sibling / "tool-results"
        if tr_dir.is_dir():
            for f in tr_dir.iterdir():
                if f.is_file():
                    disk_tool_results[f.name] = f
        sub_dir = sibling / "subagents"
        if sub_dir.is_dir():
            subagent_files = sorted(str(f) for f in sub_dir.glob("*.jsonl"))

    def _remember_model(m: str) -> None:
        if m and m not in models_seen:
            models_seen.append(m)

    def _read_persisted(fn: str, raw_path: str) -> Optional[str]:
        if persisted_files_map and fn in persisted_files_map:
            return persisted_files_map[fn]
        if fn in disk_tool_results:
            try:
                return disk_tool_results[fn].read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        if raw_path:
            p = Path(raw_path)
            if p.is_file():
                try:
                    return p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        return None

    for raw_line in lines:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue

        if not sid and obj.get("sessionId"):
            sid = str(obj["sessionId"])
        if not cwd and obj.get("cwd"):
            cwd = str(obj["cwd"])

        ts = obj.get("timestamp")
        ts_int = int(ts) if isinstance(ts, (int, float)) else None
        if ts_int is not None:
            if first_ts is None or ts_int < first_ts:
                first_ts = ts_int
            if last_ts is None or ts_int > last_ts:
                last_ts = ts_int

        rec_type = obj.get("type")
        model = _extract_model(obj)
        _remember_model(model)

        if rec_type == "ai-title":
            t = str(obj.get("aiTitle") or "").strip()
            if t:
                ai_title = t
            continue

        if rec_type == "context-usage":
            last_context_usage = {
                "contextTokens": obj.get("contextTokens"),
                "usageByCategory": obj.get("usageByCategory"),
            }
            continue

        if rec_type == "resend-fork-notice":
            items.append(
                TimelineItem(
                    kind="system_event",
                    id=str(obj.get("id") or ""),
                    timestamp=ts_int,
                    event_label="消息编辑 / 分支重发",
                    text=f"从消息 `{obj.get('editedUserItemId', '')}` 分支重发",
                )
            )
            continue

        if rec_type == "message":
            role = obj.get("role")
            if role == "user":
                _parse_user_message(obj, ts_int, items)
            elif role == "assistant":
                _parse_assistant_message(obj, ts_int, model, items)
            elif role == "system":
                pd = obj.get("providerData") or {}
                if isinstance(pd, dict) and pd.get("isSessionSeparator"):
                    items.append(
                        TimelineItem(
                            kind="system_event",
                            id=str(obj.get("id") or ""),
                            timestamp=ts_int,
                            event_label="会话分隔线",
                            text="新会话分段",
                        )
                    )
                else:
                    content = obj.get("content")
                    txt = content if isinstance(content, str) else _extract_tool_output_text(content)
                    if txt.strip():
                        items.append(
                            TimelineItem(
                                kind="system_event",
                                id=str(obj.get("id") or ""),
                                timestamp=ts_int,
                                event_label="系统消息",
                                text=txt.strip(),
                            )
                        )
            continue

        if rec_type == "reasoning":
            texts: list[str] = []
            for field_name in ("rawContent", "content"):
                parts = obj.get(field_name)
                if isinstance(parts, list):
                    for p in parts:
                        if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip():
                            texts.append(p["text"])
                elif isinstance(parts, str) and parts.strip():
                    texts.append(parts)
            combined = "\n\n".join(texts).strip()
            if combined:
                items.append(
                    TimelineItem(
                        kind="reasoning",
                        id=str(obj.get("id") or ""),
                        timestamp=ts_int,
                        text=combined,
                        model=model,
                    )
                )
            continue

        if rec_type == "function_call":
            call_id = str(obj.get("callId") or obj.get("id") or "")
            tool_name = str(obj.get("name") or "unknown_tool")
            raw_args = obj.get("arguments")
            if not isinstance(raw_args, str):
                raw_args = json.dumps(raw_args, ensure_ascii=False, indent=2) if raw_args is not None else ""
            pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
            display_args = str(pd.get("argumentsDisplayText") or "").strip()
            tc_item = TimelineItem(
                kind="tool_call",
                id=str(obj.get("id") or ""),
                timestamp=ts_int,
                model=model,
                tool_name=tool_name,
                call_id=call_id,
                arguments_raw=raw_args,
                arguments_display=display_args,
            )
            items.append(tc_item)
            if call_id:
                tool_calls_by_id[call_id] = tc_item
            continue

        if rec_type == "function_call_result":
            call_id = str(obj.get("callId") or "")
            res_text = _extract_tool_output_text(obj.get("output"))
            status = str(obj.get("status") or "completed")
            pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
            tr = pd.get("toolResult") if isinstance(pd.get("toolResult"), dict) else {}
            res_title = str(tr.get("title") or "").strip()
            persisted_fn, persisted_raw = _extract_persisted_filename(obj)
            persisted_text = _read_persisted(persisted_fn, persisted_raw) if persisted_fn else None

            if call_id and call_id in tool_calls_by_id:
                tc = tool_calls_by_id[call_id]
                tc.result_text = res_text
                tc.result_status = status
                tc.result_title = res_title
                tc.persisted_output_file = persisted_fn
                tc.persisted_output_text = persisted_text
                tc.result_timestamp = ts_int
            else:
                # Orphan tool result without preceding call
                items.append(
                    TimelineItem(
                        kind="tool_call",
                        id=str(obj.get("id") or ""),
                        timestamp=ts_int,
                        model=model,
                        tool_name=str(obj.get("name") or "unknown_tool"),
                        call_id=call_id,
                        result_text=res_text,
                        result_status=status,
                        result_title=res_title,
                        persisted_output_file=persisted_fn,
                        persisted_output_text=persisted_text,
                        result_timestamp=ts_int,
                    )
                )
            continue

    # Determine best conversation title
    final_title = ""
    if summary and summary.custom_title:
        final_title = summary.custom_title.strip()
    elif title_hint:
        final_title = title_hint.strip()
    elif ai_title:
        final_title = ai_title
    elif summary and summary.title:
        final_title = summary.title.strip()
    else:
        for it in items:
            if it.kind == "user" and it.text.strip():
                final_title = it.text.strip().splitlines()[0][:80]
                break
    if not final_title:
        final_title = f"未命名会话 ({sid[:8]})" if sid else "未命名会话"

    if summary and summary.model and summary.model != "auto" and not models_seen:
        models_seen.append(summary.model)

    return ParsedConversation(
        id=sid,
        title=final_title,
        source=summary.source if summary else source,
        cwd=cwd,
        models=models_seen,
        expert_id=summary.expert_id if summary else "",
        created_at=first_ts,
        updated_at=last_ts,
        jsonl_path=str(jsonl_path) if jsonl_path else None,
        raw_line_count=len(lines),
        items=items,
        last_context_usage=last_context_usage,
        subagent_files=subagent_files,
        tool_result_files={k: str(v) for k, v in disk_tool_results.items()},
    )


def _parse_user_message(obj: dict[str, Any], ts_int: Optional[int], items: list[TimelineItem]) -> None:
    content = obj.get("content")
    user_parts: list[str] = []
    reminders: list[str] = []
    images: list[ImageAttachment] = []
    local_paths: list[str] = []
    special_events: list[tuple[str, str]] = []

    if isinstance(content, str):
        raw_parts = [{"type": "input_text", "text": content}]
    elif isinstance(content, list):
        raw_parts = content
    else:
        raw_parts = []

    for part in raw_parts:
        if not isinstance(part, dict):
            if isinstance(part, str) and part.strip():
                user_parts.append(part.strip())
            continue
        pt = part.get("type")
        if pt == "image_blob_ref":
            images.append(
                ImageAttachment(
                    original_filename=str(part.get("original_filename") or "image.png"),
                    mime=str(part.get("mime") or "image/png"),
                    blob_id=str(part.get("blob_id") or ""),
                    blob_path=str(part.get("blob_path") or ""),
                    size=int(part.get("size") or 0),
                )
            )
            continue
        if pt in ("input_text", "text"):
            txt = str(part.get("text") or "")
            if not txt.strip():
                continue
            # Check for pure special system events (task-notification / compaction summary)
            m_spec = _RE_SPECIAL_TAG.match(txt)
            if m_spec:
                tag = m_spec.group(1).lower()
                inner = m_spec.group(2).strip()
                special_events.append((_SPECIAL_TAG_LABELS.get(tag, tag), inner))
                continue
            # Extract <system-reminder> blocks
            for m in _RE_SYSTEM_REMINDER.finditer(txt):
                reminders.append(m.group(0).strip())
            cleaned = _RE_SYSTEM_REMINDER.sub("", txt)
            # Extract <image_local_path> blocks
            for m in _RE_IMAGE_LOCAL_PATH.finditer(cleaned):
                local_paths.append(m.group(1).strip())
            cleaned = _RE_IMAGE_LOCAL_PATH.sub("", cleaned)
            cleaned = cleaned.strip()
            if cleaned:
                user_parts.append(cleaned)

    # Attach discovered local_paths onto images in order
    for idx, lp in enumerate(local_paths):
        if idx < len(images):
            images[idx].local_path = lp

    # Emit special events if no normal user text/images
    if special_events and not user_parts and not images:
        for label, inner in special_events:
            items.append(
                TimelineItem(
                    kind="system_event",
                    id=str(obj.get("id") or ""),
                    timestamp=ts_int,
                    event_label=label,
                    text=inner,
                )
            )
        return

    for label, inner in special_events:
        reminders.append(f"[{label}]\n{inner}")

    joined = "\n\n".join(user_parts).strip()
    if joined or images or reminders:
        items.append(
            TimelineItem(
                kind="user",
                id=str(obj.get("id") or ""),
                timestamp=ts_int,
                text=joined,
                system_reminders=reminders,
                images=images,
            )
        )


def _parse_assistant_message(
    obj: dict[str, Any], ts_int: Optional[int], model: str, items: list[TimelineItem]
) -> None:
    content = obj.get("content")
    texts: list[str] = []
    if isinstance(content, str):
        if content.strip():
            texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                t = part.get("text")
                if isinstance(t, str) and t.strip():
                    texts.append(t)
            elif isinstance(part, str) and part.strip():
                texts.append(part)
    joined = "\n\n".join(texts).strip()
    if joined:
        items.append(
            TimelineItem(
                kind="assistant",
                id=str(obj.get("id") or ""),
                timestamp=ts_int,
                text=joined,
                model=model,
            )
        )


def parse_jsonl_file(
    jsonl_path: Path,
    summary: Optional[SessionSummary] = None,
    source: str = "workbuddy",
) -> ParsedConversation:
    """Load and parse a JSONL conversation file from disk."""
    raw = jsonl_path.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    return parse_jsonl_lines(
        lines,
        session_id=summary.id if summary else jsonl_path.stem,
        summary=summary,
        source=source,
        jsonl_path=jsonl_path,
    )


def parse_zip_archive(zip_path: Path) -> list[ParsedConversation]:
    """Parse all conversations inside an official WorkBuddy/CodeBuddy exported ZIP archive."""
    conversations: list[ParsedConversation] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        manifest_names: dict[str, str] = {}
        if "manifest.json" in names:
            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8", errors="replace"))
                for c in manifest.get("conversations", []):
                    if isinstance(c, dict) and c.get("id"):
                        manifest_names[c["id"]] = str(c.get("name") or "")
            except (json.JSONDecodeError, KeyError):
                pass

        # Pre-index tool-results inside the ZIP by session_id -> {filename: text}
        tr_by_session: dict[str, dict[str, str]] = {}
        for name in names:
            norm = name.replace("\\", "/")
            if "/tool-results/" in norm and not norm.endswith("/"):
                sid_part = norm.split("/tool-results/", 1)[0].rsplit("/", 1)[-1]
                fn = norm.rsplit("/", 1)[-1]
                try:
                    tr_by_session.setdefault(sid_part, {})[fn] = zf.read(name).decode("utf-8", errors="replace")
                except KeyError:
                    pass

        for name in names:
            norm = name.replace("\\", "/")
            if norm.endswith(".jsonl") and "/subagents/" not in norm:
                sid = Path(norm).stem
                lines = zf.read(name).decode("utf-8", errors="replace").splitlines()
                conv = parse_jsonl_lines(
                    lines,
                    session_id=sid,
                    source="archive",
                    persisted_files_map=tr_by_session.get(sid, {}),
                    title_hint=manifest_names.get(sid, ""),
                )
                conversations.append(conv)
    return conversations

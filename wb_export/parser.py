"""Parse WorkBuddy, CodeBuddy, Antigravity, and DeepSeek Harness conversation files."""

from __future__ import annotations

import collections
import io
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any, Optional

from .models import ImageAttachment, ParsedConversation, SessionSummary, TimelineItem
from .scanner import (
    _parse_iso_to_ms,
    default_codebuddy_home,
    default_dsh_homes,
    default_dsh_tavern_homes,
    default_workbuddy_home,
)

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

# Antigravity USER_INPUT tags
_RE_AGY_USER_REQUEST = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL | re.IGNORECASE
)
_RE_AGY_META_BLOCK = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)\b[^>]*>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)

_SPECIAL_TAG_LABELS = {
    "task-notification": "后台任务通知",
    "cb_summary": "上下文压缩摘要",
    "conversation_history_summary": "历史对话摘要",
}

_DSH_INJECTED_KINDS = {
    "runtime-context",
    "skill-catalog",
    "skill-invocation",
    "working-directory",
}
_DSH_INJECTED_FORMS = {
    "snapshot",
    "card-memory",
    "synthetic-trajectory",
    "worldbook-snapshot",
    "writing-rules",
    "foreground-frame",
    "variable-changes",
    "catalog",
    "instructions",
}


# ---------------------------------------------------------------------------
# Zstandard decompression helper (for DeepSeek Harness .jsonl.zstd)
# ---------------------------------------------------------------------------

def decompress_zstd_bytes(raw: bytes) -> bytes:
    """Decompress Zstandard bytes using Python stdlib/zstandard/pyzstd/CLI/Node fallback."""
    # 1. Python 3.14+ stdlib compression.zstd
    try:
        from compression import zstd as std_zstd  # type: ignore[import-not-found]
        return std_zstd.decompress(raw)
    except ImportError:
        pass

    # 2. python-zstandard
    try:
        import zstandard  # type: ignore[import-not-found]
        dctx = zstandard.ZstdDecompressor()
        with dctx.stream_reader(io.BytesIO(raw)) as reader:
            return reader.read()
    except ImportError:
        pass

    # 3. pyzstd
    try:
        import pyzstd  # type: ignore[import-not-found]
        return pyzstd.decompress(raw)
    except ImportError:
        pass

    # 4. zstd CLI
    if shutil.which("zstd"):
        proc = subprocess.run(["zstd", "-dc"], input=raw, capture_output=True)
        if proc.returncode == 0:
            return proc.stdout

    # 5. Node.js 22+/24+ built-in zlib.zstdDecompressSync
    if shutil.which("node"):
        js = (
            'const zlib=require("zlib"),fs=require("fs");'
            "const buf=fs.readFileSync(0);"
            "process.stdout.write(zlib.zstdDecompressSync(buf));"
        )
        proc = subprocess.run(["node", "-e", js], input=raw, capture_output=True)
        if proc.returncode == 0:
            return proc.stdout

    raise RuntimeError(
        "无法解压 .zstd 文件：请安装 `pip install zstandard`、系统 `zstd` 命令或 Node.js 22+。"
    )


def _read_lines_from_path(path: Path) -> list[str]:
    if path.suffix.lower() in (".zstd", ".zst"):
        data = decompress_zstd_bytes(path.read_bytes())
        return data.decode("utf-8", errors="replace").splitlines()
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------

def _extract_model(obj: dict[str, Any]) -> str:
    pd = obj.get("providerData")
    if isinstance(pd, dict):
        return str(pd.get("requestModelName") or pd.get("model") or pd.get("requestModelId") or "").strip()
    return ""


def _extract_tool_output_text(output: Any) -> str:
    """Normalize tool output across text dict, list of parts, or string."""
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
        clean_id = attachment.blob_id.split(":", 1)[-1] if ":" in attachment.blob_id else attachment.blob_id
        prefix = clean_id[:2]
        roots = list(extra_blob_dirs or [])
        roots.extend([default_workbuddy_home() / "blobs", default_codebuddy_home() / "blobs"])
        for dsh_root in [*default_dsh_homes(), *default_dsh_tavern_homes()]:
            roots.append(dsh_root / "attachments" / "v1" / "objects")
        for root in roots:
            candidates.append(root / prefix / clean_id)
            candidates.append(root / clean_id)
    for p in candidates:
        try:
            if p.is_file():
                return p.read_bytes()
        except OSError:
            continue
    return None


def detect_jsonl_format(lines: list[str]) -> str:
    """Detect whether JSONL lines belong to 'antigravity', 'dsh', or 'workbuddy'."""
    for raw in lines[:30]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        t = obj.get("type")
        if t in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE") and "step_index" in obj:
            return "antigravity"
        if t in ("session", "user/message", "assistant/message", "turn/start", "step/start", "tool/call"):
            return "dsh"
        if t in ("message", "reasoning", "function_call", "function_call_result", "ai-title", "session-meta"):
            return "workbuddy"
    return "workbuddy"


# ---------------------------------------------------------------------------
# 1. WorkBuddy / CodeBuddy Parser
# ---------------------------------------------------------------------------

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
    """Parse WorkBuddy / CodeBuddy JSONL lines into a ParsedConversation."""
    items: list[TimelineItem] = []
    tool_calls_by_id: dict[str, TimelineItem] = {}
    models_seen: list[str] = []
    ai_title = ""
    cwd = summary.cwd if summary else ""
    first_ts: Optional[int] = summary.created_at if summary else None
    last_ts: Optional[int] = summary.updated_at if summary else None
    last_context_usage: Optional[dict[str, Any]] = None
    sid = session_id or (summary.id if summary else "")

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

    final_title = _pick_title(summary, title_hint, ai_title, items, sid)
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


def _pick_title(
    summary: Optional[SessionSummary],
    title_hint: str,
    extracted_title: str,
    items: list[TimelineItem],
    sid: str,
) -> str:
    if summary and summary.custom_title:
        return summary.custom_title.strip()
    if title_hint.strip():
        return title_hint.strip()
    if summary and summary.title.strip():
        return summary.title.strip()
    if extracted_title.strip():
        return extracted_title.strip()
    for it in items:
        if it.kind == "user" and it.text.strip():
            return it.text.strip().splitlines()[0][:80]
    return f"未命名会话 ({sid[:8]})" if sid else "未命名会话"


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
            m_spec = _RE_SPECIAL_TAG.match(txt)
            if m_spec:
                tag = m_spec.group(1).lower()
                inner = m_spec.group(2).strip()
                special_events.append((_SPECIAL_TAG_LABELS.get(tag, tag), inner))
                continue
            for m in _RE_SYSTEM_REMINDER.finditer(txt):
                reminders.append(m.group(0).strip())
            cleaned = _RE_SYSTEM_REMINDER.sub("", txt)
            for m in _RE_IMAGE_LOCAL_PATH.finditer(cleaned):
                local_paths.append(m.group(1).strip())
            cleaned = _RE_IMAGE_LOCAL_PATH.sub("", cleaned)
            cleaned = cleaned.strip()
            if cleaned:
                user_parts.append(cleaned)

    for idx, lp in enumerate(local_paths):
        if idx < len(images):
            images[idx].local_path = lp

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


# ---------------------------------------------------------------------------
# 2. Antigravity Transcript Parser
# ---------------------------------------------------------------------------

def _summarize_agy_tool_args(name: str, args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("toolSummary", "CommandLine", "Path", "query", "focus", "Role", "Action"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().splitlines()[0][:100]
    return ""


def parse_antigravity_lines(
    lines: list[str],
    *,
    session_id: str = "",
    summary: Optional[SessionSummary] = None,
    source: str = "antigravity",
    jsonl_path: Optional[Path] = None,
    title_hint: str = "",
) -> ParsedConversation:
    """Parse Antigravity transcript.jsonl / transcript_full.jsonl lines."""
    items: list[TimelineItem] = []
    pending_tool_calls: collections.deque[TimelineItem] = collections.deque()
    models_seen: list[str] = []
    sid = session_id or (summary.id if summary else "")
    cwd = summary.cwd if summary else ""
    first_ts: Optional[int] = summary.created_at if summary else None
    last_ts: Optional[int] = summary.updated_at if summary else None
    last_usage: Optional[dict[str, Any]] = None

    for raw_line in lines:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue

        ts_int = _parse_iso_to_ms(obj.get("created_at"))
        if ts_int is not None:
            if first_ts is None or ts_int < first_ts:
                first_ts = ts_int
            if last_ts is None or ts_int > last_ts:
                last_ts = ts_int

        step_id = f"step-{obj.get('step_index', '')}"
        rec_type = obj.get("type")
        model = str(obj.get("model") or "").strip()
        if model and model not in models_seen:
            models_seen.append(model)

        if rec_type == "USER_INPUT":
            pending_tool_calls.clear()
            raw_content = str(obj.get("content") or "")
            reminders = [m.group(0).strip() for m in _RE_AGY_META_BLOCK.finditer(raw_content)]
            m_req = _RE_AGY_USER_REQUEST.search(raw_content)
            if m_req:
                user_text = m_req.group(1).strip()
                # Preserve any trailing uploaded-file annotations outside tags
                rest = _RE_AGY_USER_REQUEST.sub("", raw_content)
                rest = _RE_AGY_META_BLOCK.sub("", rest).strip()
                if rest:
                    user_text = f"{user_text}\n\n{rest}" if user_text else rest
            else:
                user_text = _RE_AGY_META_BLOCK.sub("", raw_content).strip()

            if user_text or reminders:
                items.append(
                    TimelineItem(
                        kind="user",
                        id=step_id,
                        timestamp=ts_int,
                        text=user_text,
                        system_reminders=reminders,
                    )
                )
            continue

        if rec_type == "PLANNER_RESPONSE":
            if obj.get("input_tokens") is not None or obj.get("output_tokens") is not None:
                last_usage = {
                    "inputTokens": obj.get("input_tokens"),
                    "cacheReadTokens": obj.get("cache_read_tokens"),
                    "outputTokens": obj.get("output_tokens"),
                }

            thinking = str(obj.get("thinking") or "").strip()
            if thinking:
                items.append(
                    TimelineItem(
                        kind="reasoning",
                        id=f"{step_id}-think",
                        timestamp=ts_int,
                        text=thinking,
                        model=model,
                    )
                )

            content = str(obj.get("content") or "").strip()
            if content:
                items.append(
                    TimelineItem(
                        kind="assistant",
                        id=step_id,
                        timestamp=ts_int,
                        text=content,
                        model=model,
                    )
                )

            tool_calls = obj.get("tool_calls") or []
            if isinstance(tool_calls, list):
                for idx, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "unknown_tool")
                    args = tc.get("args")
                    args_raw = (
                        args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, indent=2)
                    ) if args is not None else ""
                    tc_item = TimelineItem(
                        kind="tool_call",
                        id=f"{step_id}-tc-{idx}",
                        call_id=f"{step_id}-tc-{idx}",
                        timestamp=ts_int,
                        model=model,
                        tool_name=tname,
                        arguments_raw=args_raw,
                        arguments_display=_summarize_agy_tool_args(tname, args),
                        result_status="completed",
                    )
                    items.append(tc_item)
                    pending_tool_calls.append(tc_item)
            continue

        if rec_type == "GENERIC":
            out_text = str(obj.get("content") or "").strip()
            status = str(obj.get("status") or "DONE").lower()
            mapped_status = "completed" if status in ("done", "completed", "ok") else status
            if pending_tool_calls:
                tc_item = pending_tool_calls.popleft()
                tc_item.result_text = out_text
                tc_item.result_status = mapped_status
                tc_item.result_timestamp = ts_int
            elif out_text:
                items.append(
                    TimelineItem(
                        kind="system_event",
                        id=step_id,
                        timestamp=ts_int,
                        event_label="工具 / 步骤输出",
                        text=out_text,
                    )
                )
            continue

        if rec_type == "SYSTEM_MESSAGE":
            txt = str(obj.get("content") or "").strip()
            if txt:
                items.append(
                    TimelineItem(
                        kind="system_event",
                        id=step_id,
                        timestamp=ts_int,
                        event_label="系统消息",
                        text=txt,
                    )
                )
            continue

    final_title = _pick_title(summary, title_hint, "", items, sid)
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
        last_context_usage=last_usage,
    )


# ---------------------------------------------------------------------------
# 3. DeepSeek Harness (DSH / DSH-Tavern) Session Parser
# ---------------------------------------------------------------------------

def _dsh_extract_attachments(content: Any) -> list[ImageAttachment]:
    images: list[ImageAttachment] = []
    if not isinstance(content, list):
        return images
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "image" and isinstance(part.get("attachment"), dict):
            att = part["attachment"]
            att_id = str(att.get("attachmentId") or "")
            images.append(
                ImageAttachment(
                    original_filename=str(att.get("name") or "image.png"),
                    mime=str(att.get("mediaType") or "image/png"),
                    blob_id=att_id,
                    size=int(att.get("bytes") or 0),
                )
            )
    return images


def parse_dsh_lines(
    lines: list[str],
    *,
    session_id: str = "",
    summary: Optional[SessionSummary] = None,
    source: str = "dsh",
    jsonl_path: Optional[Path] = None,
    title_hint: str = "",
) -> ParsedConversation:
    """Parse DeepSeek Harness session.v4.jsonl(.zstd) lines."""
    items: list[TimelineItem] = []
    tool_calls_by_id: dict[str, TimelineItem] = {}
    models_seen: list[str] = []
    sid = session_id or (summary.id if summary else "")
    cwd = summary.cwd if summary else ""
    dsh_title = ""
    first_ts: Optional[int] = summary.created_at if summary else None
    last_ts: Optional[int] = summary.updated_at if summary else None
    last_usage: Optional[dict[str, Any]] = None
    pending_reminders: list[str] = []

    is_bg_session = sid.startswith("background-")

    def _remember_model(m: str) -> None:
        if m and m not in models_seen:
            models_seen.append(m)

    for raw_line in lines:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue

        rec_type = obj.get("type")
        ts = obj.get("time") or obj.get("createdAt")
        ts_int = int(ts) if isinstance(ts, (int, float)) else None
        if ts_int is not None:
            if first_ts is None or ts_int < first_ts:
                first_ts = ts_int
            if last_ts is None or ts_int > last_ts:
                last_ts = ts_int

        if rec_type == "session":
            if not sid and obj.get("id"):
                sid = str(obj["id"])
                is_bg_session = sid.startswith("background-")
            if not cwd and obj.get("cwd"):
                cwd = str(obj["cwd"])
            continue

        if rec_type == "session/title":
            t = str((obj.get("data") or {}).get("title") or "").strip()
            if t:
                dsh_title = t
            continue

        if rec_type == "request/header":
            cfg = (((obj.get("data") or {}).get("header") or {}).get("config")) or {}
            if isinstance(cfg, dict) and cfg.get("model"):
                _remember_model(str(cfg["model"]))
            continue

        if rec_type == "user/message":
            data = obj.get("data") or {}
            src = data.get("source") if isinstance(data.get("source"), dict) else {}
            src_kind = str(src.get("kind") or "user")
            src_form = src.get("form")
            content = data.get("content") or []
            texts = [
                str(p.get("text") or "")
                for p in (content if isinstance(content, list) else [])
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            combined = "\n\n".join(t for t in texts if t.strip()).strip()
            images = _dsh_extract_attachments(content)

            # Determine whether this user/message is a real user prompt vs injected runtime/plugin context
            is_injected = (
                src_kind in _DSH_INJECTED_KINDS
                or (src_form in _DSH_INJECTED_FORMS)
                or (src_kind == "plugin:dsh-tavern" and not is_bg_session and combined.startswith("<recent_task>"))
            )
            if is_injected:
                if combined:
                    tag = f"{src_kind}" + (f"/{src_form}" if src_form else "")
                    pending_reminders.append(f"[{tag}]\n{combined}")
                continue

            if combined or images:
                # Strip inline <system-reminder> if any
                rems = list(pending_reminders)
                pending_reminders.clear()
                for m in _RE_SYSTEM_REMINDER.finditer(combined):
                    rems.append(m.group(0).strip())
                cleaned = _RE_SYSTEM_REMINDER.sub("", combined).strip()
                items.append(
                    TimelineItem(
                        kind="user",
                        id=str(data.get("id") or f"seq-{obj.get('seq', '')}"),
                        timestamp=ts_int,
                        text=cleaned,
                        system_reminders=rems,
                        images=images,
                    )
                )
            continue

        if rec_type == "assistant/message":
            data = obj.get("data") or {}
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
            model = str(src.get("model") or "").strip()
            _remember_model(model)
            if isinstance(data.get("usage"), dict):
                last_usage = data["usage"]

            msg_id = str(msg.get("id") or f"seq-{obj.get('seq', '')}")
            content = msg.get("content") or []
            if isinstance(content, list):
                for idx, part in enumerate(content):
                    if not isinstance(part, dict):
                        continue
                    pt = part.get("type")
                    if pt == "reasoning":
                        rtxt = str(part.get("text") or "").strip()
                        if rtxt:
                            items.append(
                                TimelineItem(
                                    kind="reasoning",
                                    id=f"{msg_id}-r-{idx}",
                                    timestamp=ts_int,
                                    text=rtxt,
                                    model=model,
                                )
                            )
                    elif pt == "text":
                        atxt = str(part.get("text") or "").strip()
                        if atxt:
                            items.append(
                                TimelineItem(
                                    kind="assistant",
                                    id=f"{msg_id}-t-{idx}",
                                    timestamp=ts_int,
                                    text=atxt,
                                    model=model,
                                )
                            )
                    elif pt == "tool-call":
                        call_id = str(part.get("id") or f"{msg_id}-tc-{idx}")
                        if call_id not in tool_calls_by_id:
                            raw_args = part.get("arguments")
                            if not isinstance(raw_args, str):
                                raw_args = json.dumps(raw_args, ensure_ascii=False, indent=2) if raw_args is not None else ""
                            tc_item = TimelineItem(
                                kind="tool_call",
                                id=call_id,
                                call_id=call_id,
                                timestamp=ts_int,
                                model=model,
                                tool_name=str(part.get("name") or "unknown_tool"),
                                arguments_raw=raw_args,
                            )
                            items.append(tc_item)
                            tool_calls_by_id[call_id] = tc_item
            continue

        if rec_type == "tool/call":
            data = obj.get("data") or {}
            call_id = str(data.get("callId") or f"seq-{obj.get('seq', '')}")
            if call_id not in tool_calls_by_id:
                raw_args = data.get("arguments")
                if not isinstance(raw_args, str):
                    raw_args = json.dumps(raw_args, ensure_ascii=False, indent=2) if raw_args is not None else ""
                tc_item = TimelineItem(
                    kind="tool_call",
                    id=call_id,
                    call_id=call_id,
                    timestamp=ts_int,
                    tool_name=str(data.get("name") or "unknown_tool"),
                    arguments_raw=raw_args,
                )
                items.append(tc_item)
                tool_calls_by_id[call_id] = tc_item
            continue

        if rec_type == "tool/result":
            data = obj.get("data") or {}
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            call_id = str(msg.get("toolCallId") or (msg.get("source") or {}).get("callId") or "")
            res_text = _extract_tool_output_text(msg.get("content"))
            status = "error" if msg.get("isError") else "completed"
            if call_id and call_id in tool_calls_by_id:
                tc = tool_calls_by_id[call_id]
                tc.result_text = res_text
                tc.result_status = status
                tc.result_timestamp = ts_int
            elif res_text:
                items.append(
                    TimelineItem(
                        kind="tool_call",
                        id=str(msg.get("id") or f"seq-{obj.get('seq', '')}"),
                        call_id=call_id,
                        timestamp=ts_int,
                        tool_name="tool_result",
                        result_text=res_text,
                        result_status=status,
                        result_timestamp=ts_int,
                    )
                )
            continue

        if rec_type == "system/message":
            msg = (obj.get("data") or {}).get("message") or {}
            txt = _extract_tool_output_text(msg.get("content")).strip()
            if txt:
                items.append(
                    TimelineItem(
                        kind="system_event",
                        id=str(msg.get("id") or f"seq-{obj.get('seq', '')}"),
                        timestamp=ts_int,
                        event_label="系统提示",
                        text=txt,
                    )
                )
            continue

    final_title = _pick_title(summary, title_hint, dsh_title, items, sid)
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
        last_context_usage=last_usage,
    )


# ---------------------------------------------------------------------------
# Unified File & Archive Entry Points
# ---------------------------------------------------------------------------

def parse_any_jsonl_lines(
    lines: list[str],
    *,
    session_id: str = "",
    summary: Optional[SessionSummary] = None,
    source: str = "",
    jsonl_path: Optional[Path] = None,
    persisted_files_map: Optional[dict[str, str]] = None,
    title_hint: str = "",
) -> ParsedConversation:
    """Auto-detect format (WorkBuddy/CodeBuddy, Antigravity, or DSH) and parse lines."""
    fmt = source if source in ("antigravity", "dsh", "dsh-tavern") else detect_jsonl_format(lines)
    if fmt == "antigravity":
        return parse_antigravity_lines(
            lines,
            session_id=session_id,
            summary=summary,
            source=source or "antigravity",
            jsonl_path=jsonl_path,
            title_hint=title_hint,
        )
    if fmt in ("dsh", "dsh-tavern"):
        return parse_dsh_lines(
            lines,
            session_id=session_id,
            summary=summary,
            source=source or "dsh",
            jsonl_path=jsonl_path,
            title_hint=title_hint,
        )
    return parse_jsonl_lines(
        lines,
        session_id=session_id,
        summary=summary,
        source=source or "workbuddy",
        jsonl_path=jsonl_path,
        persisted_files_map=persisted_files_map,
        title_hint=title_hint,
    )


def parse_jsonl_file(
    jsonl_path: Path,
    summary: Optional[SessionSummary] = None,
    source: str = "",
) -> ParsedConversation:
    """Load and parse a conversation file (.jsonl or .jsonl.zstd) from any supported source."""
    lines = _read_lines_from_path(jsonl_path)
    sid = summary.id if summary else (
        jsonl_path.parent.name if jsonl_path.name.startswith("session.v") else jsonl_path.stem
    )
    return parse_any_jsonl_lines(
        lines,
        session_id=sid,
        summary=summary,
        source=source or (summary.source if summary else ""),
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
            if (norm.endswith(".jsonl") or norm.endswith(".jsonl.zstd")) and "/subagents/" not in norm:
                raw_bytes = zf.read(name)
                if norm.endswith(".zstd"):
                    raw_bytes = decompress_zstd_bytes(raw_bytes)
                lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
                sid = Path(norm).stem.replace(".jsonl", "")
                conv = parse_any_jsonl_lines(
                    lines,
                    session_id=sid,
                    source="archive",
                    persisted_files_map=tr_by_session.get(sid, {}),
                    title_hint=manifest_names.get(sid, ""),
                )
                conversations.append(conv)
    return conversations

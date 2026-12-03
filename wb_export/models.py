"""Data models for WorkBuddy / CodeBuddy / Antigravity / DeepSeek Harness conversations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


SOURCE_LABELS = {
    "workbuddy": "WorkBuddy",
    "codebuddy": "CodeBuddy",
    "antigravity": "Antigravity",
    "dsh": "DeepSeek Harness",
    "dsh-tavern": "DSH-Tavern",
    "uploaded": "已导入",
    "archive": "归档文件",
}


@dataclass
class SessionSummary:
    """Lightweight metadata for a discovered conversation session."""

    id: str
    source: str  # "workbuddy" | "codebuddy" | "antigravity" | "dsh" | "uploaded" | "archive"
    title: str
    custom_title: Optional[str] = None
    cwd: str = ""
    status: str = ""
    model: str = ""
    expert_id: str = ""
    created_at: Optional[int] = None  # epoch ms
    updated_at: Optional[int] = None  # epoch ms
    deleted: bool = False
    is_subagent: bool = False
    parent_id: str = ""
    jsonl_path: Optional[str] = None
    file_size: int = 0
    has_tool_results: bool = False
    has_subagents: bool = False

    @property
    def display_title(self) -> str:
        t = (self.custom_title or self.title or "").strip()
        if t:
            return t
        if self.is_subagent and self.expert_id:
            return f"[{self.expert_id}] ({self.id[:8]})"
        return f"未命名会话 ({self.id[:8]})"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "source_label": SOURCE_LABELS.get(self.source, self.source),
            "title": self.title,
            "custom_title": self.custom_title,
            "display_title": self.display_title,
            "cwd": self.cwd,
            "status": self.status,
            "model": self.model,
            "expert_id": self.expert_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "deleted": self.deleted,
            "is_subagent": self.is_subagent,
            "parent_id": self.parent_id,
            "jsonl_path": self.jsonl_path,
            "file_size": self.file_size,
            "has_tool_results": self.has_tool_results,
            "has_subagents": self.has_subagents,
        }


@dataclass
class ImageAttachment:
    """Image attached to a user message via image_blob_ref or DSH attachment."""

    original_filename: str = "image.png"
    mime: str = "image/png"
    blob_id: str = ""
    blob_path: str = ""
    size: int = 0
    local_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_filename": self.original_filename,
            "mime": self.mime,
            "blob_id": self.blob_id,
            "blob_path": self.blob_path,
            "size": self.size,
            "local_path": self.local_path,
        }


@dataclass
class TimelineItem:
    """A single chronological item in a parsed conversation."""

    kind: str  # "user" | "assistant" | "reasoning" | "tool_call" | "system_event"
    id: str = ""
    timestamp: Optional[int] = None
    # Text payload for user / assistant / reasoning / system_event
    text: str = ""
    # For user messages
    system_reminders: list[str] = field(default_factory=list)
    images: list[ImageAttachment] = field(default_factory=list)
    # For system_event (e.g. task-notification, context-summary, separator, fork-notice)
    event_label: str = ""
    # For assistant / reasoning
    model: str = ""
    # For tool_call (paired with its result if available)
    tool_name: str = ""
    call_id: str = ""
    arguments_raw: str = ""
    arguments_display: str = ""
    result_text: str = ""
    result_status: str = ""
    result_title: str = ""
    persisted_output_file: str = ""
    persisted_output_text: Optional[str] = None
    result_timestamp: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "kind": self.kind,
            "id": self.id,
            "timestamp": self.timestamp,
        }
        if self.kind == "user":
            d["text"] = self.text
            if self.images:
                d["images"] = [img.to_dict() for img in self.images]
            if self.system_reminders:
                d["system_reminders_count"] = len(self.system_reminders)
        elif self.kind in ("assistant", "reasoning"):
            d["text"] = self.text
            if self.model:
                d["model"] = self.model
        elif self.kind == "tool_call":
            d["tool_name"] = self.tool_name
            d["call_id"] = self.call_id
            d["arguments_raw"] = self.arguments_raw
            if self.arguments_display:
                d["arguments_display"] = self.arguments_display
            d["result_status"] = self.result_status
            if self.result_title:
                d["result_title"] = self.result_title
            d["result_text"] = self.result_text
            if self.persisted_output_file:
                d["persisted_output_file"] = self.persisted_output_file
            if self.result_timestamp:
                d["result_timestamp"] = self.result_timestamp
            if self.model:
                d["model"] = self.model
        elif self.kind == "system_event":
            d["event_label"] = self.event_label
            d["text"] = self.text
        return d


@dataclass
class ParsedConversation:
    """Full parsed representation of a conversation from any supported source."""

    id: str
    title: str
    source: str = "workbuddy"
    cwd: str = ""
    models: list[str] = field(default_factory=list)
    expert_id: str = ""
    created_at: Optional[int] = None
    updated_at: Optional[int] = None
    jsonl_path: Optional[str] = None
    raw_line_count: int = 0
    items: list[TimelineItem] = field(default_factory=list)
    last_context_usage: Optional[dict[str, Any]] = None
    subagent_files: list[str] = field(default_factory=list)
    tool_result_files: dict[str, str] = field(default_factory=dict)

    @property
    def stats(self) -> dict[str, int]:
        user_turns = sum(1 for it in self.items if it.kind == "user")
        assistant_msgs = sum(1 for it in self.items if it.kind == "assistant")
        reasoning_blocks = sum(1 for it in self.items if it.kind == "reasoning")
        tool_calls = sum(1 for it in self.items if it.kind == "tool_call")
        system_events = sum(1 for it in self.items if it.kind == "system_event")
        images = sum(len(it.images) for it in self.items if it.kind == "user")
        return {
            "user_turns": user_turns,
            "assistant_messages": assistant_msgs,
            "reasoning_blocks": reasoning_blocks,
            "tool_calls": tool_calls,
            "system_events": system_events,
            "images": images,
            "raw_lines": self.raw_line_count,
        }


@dataclass
class ExportOptions:
    """Configuration options controlling what gets included in exported output."""

    include_reasoning: bool = True
    include_tool_calls: bool = True
    include_tool_results: bool = True
    include_system_reminders: bool = False
    include_system_events: bool = False
    include_metadata: bool = True
    include_timestamps: bool = True
    expand_persisted_outputs: bool = False
    embed_images: bool = True
    max_tool_args_chars: int = 4000  # 0 = unlimited
    max_tool_result_chars: int = 6000  # 0 = unlimited

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ExportOptions":
        if not data:
            return cls()

        def _bool(key: str, default: bool) -> bool:
            v = data.get(key, default)
            if isinstance(v, str):
                return v.lower() in ("1", "true", "yes", "on")
            return bool(v)

        def _int(key: str, default: int) -> int:
            try:
                return max(0, int(data.get(key, default)))
            except (TypeError, ValueError):
                return default

        return cls(
            include_reasoning=_bool("include_reasoning", True),
            include_tool_calls=_bool("include_tool_calls", True),
            include_tool_results=_bool("include_tool_results", True),
            include_system_reminders=_bool("include_system_reminders", False),
            include_system_events=_bool("include_system_events", False),
            include_metadata=_bool("include_metadata", True),
            include_timestamps=_bool("include_timestamps", True),
            expand_persisted_outputs=_bool("expand_persisted_outputs", False),
            embed_images=_bool("embed_images", True),
            max_tool_args_chars=_int("max_tool_args_chars", 4000),
            max_tool_result_chars=_int("max_tool_result_chars", 6000),
        )

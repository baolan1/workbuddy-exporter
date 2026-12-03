"""Local HTTP server and JSON API for the AI Conversation Exporter Web UI."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from .exporters import (
    default_export_filename,
    export_batch_zip_bytes,
    export_html,
    export_json,
    export_markdown,
    export_raw_zip_bytes,
)
from .models import ExportOptions, ParsedConversation, SessionSummary
from .parser import (
    decompress_zstd_bytes,
    parse_any_jsonl_lines,
    parse_jsonl_file,
    parse_zip_archive,
)
from .scanner import (
    default_antigravity_home,
    default_codebuddy_home,
    default_dsh_homes,
    default_dsh_tavern_homes,
    default_workbuddy_home,
    scan_all,
)

WEB_DIR = Path(__file__).parent / "web"


class ExporterState:
    """Thread-safe cache for scanned local sessions and uploaded conversations."""

    def __init__(
        self,
        workbuddy_home: Optional[Path] = None,
        codebuddy_home: Optional[Path] = None,
        antigravity_home: Optional[Path] = None,
        dsh_homes: Optional[list[Path]] = None,
        dsh_tavern_homes: Optional[list[Path]] = None,
    ) -> None:
        self.workbuddy_home = workbuddy_home or default_workbuddy_home()
        self.codebuddy_home = codebuddy_home or default_codebuddy_home()
        self.antigravity_home = antigravity_home or default_antigravity_home()
        self.dsh_homes = dsh_homes if dsh_homes is not None else default_dsh_homes()
        self.dsh_tavern_homes = dsh_tavern_homes if dsh_tavern_homes is not None else default_dsh_tavern_homes()
        self._lock = threading.Lock()
        self._uploaded_convs: dict[str, ParsedConversation] = {}
        self._uploaded_summaries: dict[str, SessionSummary] = {}

    def list_sessions(
        self,
        source: str = "all",
        include_deleted: bool = False,
        include_subagents: bool = False,
        query: str = "",
        workspace: str = "",
    ) -> dict[str, Any]:
        local_all = scan_all(
            source="all",
            workbuddy_home=self.workbuddy_home,
            codebuddy_home=self.codebuddy_home,
            antigravity_home=self.antigravity_home,
            dsh_homes=self.dsh_homes,
            dsh_tavern_homes=self.dsh_tavern_homes,
            include_deleted=include_deleted,
            include_subagents=include_subagents,
            only_with_jsonl=True,
        )
        wb_count = sum(1 for s in local_all if s.source == "workbuddy")
        cb_count = sum(1 for s in local_all if s.source == "codebuddy")
        agy_count = sum(1 for s in local_all if s.source == "antigravity")
        dsh_count = sum(1 for s in local_all if s.source == "dsh")
        tavern_count = sum(1 for s in local_all if s.source == "dsh-tavern")

        with self._lock:
            uploaded = list(self._uploaded_summaries.values())
        up_count = len(uploaded)

        if source in ("workbuddy", "codebuddy", "antigravity", "dsh", "dsh-tavern"):
            pool = [s for s in local_all if s.source == source]
        elif source == "uploaded":
            pool = uploaded
        else:
            pool = uploaded + local_all

        workspaces = sorted({s.cwd for s in pool if s.cwd})

        q_low = query.strip().lower()
        if q_low:
            pool = [
                s for s in pool
                if q_low in s.display_title.lower()
                or q_low in s.id.lower()
                or q_low in (s.cwd or "").lower()
                or q_low in (s.model or "").lower()
                or q_low in (s.expert_id or "").lower()
            ]
        if workspace:
            pool = [s for s in pool if s.cwd == workspace]

        return {
            "sessions": [s.to_dict() for s in pool],
            "workspaces": workspaces,
            "counts": {
                "workbuddy": wb_count,
                "codebuddy": cb_count,
                "antigravity": agy_count,
                "dsh": dsh_count,
                "dsh_tavern": tavern_count,
                "uploaded": up_count,
                "all": wb_count + cb_count + agy_count + dsh_count + tavern_count + up_count,
            },
            "paths": {
                "workbuddy_home": str(self.workbuddy_home),
                "codebuddy_home": str(self.codebuddy_home),
                "antigravity_home": str(self.antigravity_home),
                "dsh_homes": [str(p) for p in self.dsh_homes],
                "dsh_tavern_homes": [str(p) for p in self.dsh_tavern_homes],
                "default_export_dir": str(Path.home() / "Downloads" / "AI-Chat-Exports"),
            },
        }

    def load_conversation(self, session_id: str, source: str = "") -> Optional[ParsedConversation]:
        with self._lock:
            if session_id in self._uploaded_convs and source in ("", "uploaded", "archive", "all"):
                return self._uploaded_convs[session_id]

        scan_src = source if source in ("workbuddy", "codebuddy", "antigravity", "dsh", "dsh-tavern") else "all"
        sessions = scan_all(
            source=scan_src,
            workbuddy_home=self.workbuddy_home,
            codebuddy_home=self.codebuddy_home,
            antigravity_home=self.antigravity_home,
            dsh_homes=self.dsh_homes,
            dsh_tavern_homes=self.dsh_tavern_homes,
            include_deleted=True,
            include_subagents=True,
            only_with_jsonl=True,
        )
        for s in sessions:
            if s.id == session_id and s.jsonl_path:
                return parse_jsonl_file(Path(s.jsonl_path), summary=s, source=s.source)
        return None

    def ingest_upload(self, filename: str, raw_bytes: bytes) -> list[SessionSummary]:
        added: list[SessionSummary] = []
        lower = filename.lower()
        if lower.endswith(".zip"):
            with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
                tmp.write(raw_bytes)
                tmp_path = Path(tmp.name)
            try:
                convs = parse_zip_archive(tmp_path)
            finally:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        else:
            if lower.endswith(".zstd") or lower.endswith(".zst"):
                raw_bytes = decompress_zstd_bytes(raw_bytes)
            lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
            sid = Path(filename).stem.replace(".jsonl", "")
            conv = parse_any_jsonl_lines(lines, session_id=sid, source="uploaded")
            convs = [conv]

        with self._lock:
            for conv in convs:
                conv.source = "uploaded"
                key = conv.id or f"upload-{len(self._uploaded_convs) + 1}"
                conv.id = key
                summary = SessionSummary(
                    id=key,
                    source="uploaded",
                    title=conv.title,
                    cwd=conv.cwd,
                    model=", ".join(conv.models[:2]),
                    created_at=conv.created_at,
                    updated_at=conv.updated_at,
                    file_size=len(raw_bytes),
                    has_tool_results=bool(conv.tool_result_files),
                )
                self._uploaded_convs[key] = conv
                self._uploaded_summaries[key] = summary
                added.append(summary)
        return added


def _content_disposition(filename: str) -> str:
    ascii_fallback = "".join(c if ord(c) < 128 and c not in '"\\;' else "_" for c in filename)
    encoded = urllib.parse.quote(filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _open_in_os_explorer(target: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def make_handler(state: ExporterState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            if os.environ.get("WB_EXPORT_DEBUG"):
                super().log_message(format, *args)

        def _send_json(self, obj: Any, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_bytes(
            self,
            data: bytes,
            content_type: str,
            status: int = 200,
            download_filename: Optional[str] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if download_filename:
                self.send_header("Content-Disposition", _content_disposition(download_filename))
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self, max_bytes: int = 200 * 1024 * 1024) -> bytes:
            length = int(self.headers.get("Content-Length") or "0")
            if length > max_bytes:
                raise ValueError("Payload too large")
            return self.rfile.read(length) if length > 0 else b""

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

            if path == "/" or path == "/index.html":
                html_path = WEB_DIR / "index.html"
                if not html_path.is_file():
                    self._send_json({"error": "Web UI not found"}, 404)
                    return
                self._send_bytes(html_path.read_bytes(), "text/html; charset=utf-8")
                return

            if path == "/api/sessions":
                data = state.list_sessions(
                    source=qs.get("source", "all"),
                    include_deleted=qs.get("include_deleted", "0") in ("1", "true"),
                    include_subagents=qs.get("include_subagents", "0") in ("1", "true"),
                    query=qs.get("q", ""),
                    workspace=qs.get("workspace", ""),
                )
                self._send_json(data)
                return

            if path.startswith("/api/session/"):
                sid = urllib.parse.unquote(path[len("/api/session/"):])
                conv = state.load_conversation(sid, qs.get("source", ""))
                if not conv:
                    self._send_json({"error": "Session not found"}, 404)
                    return
                self._send_json(
                    {
                        "id": conv.id,
                        "title": conv.title,
                        "source": conv.source,
                        "cwd": conv.cwd,
                        "models": conv.models,
                        "expert_id": conv.expert_id,
                        "created_at": conv.created_at,
                        "updated_at": conv.updated_at,
                        "jsonl_path": conv.jsonl_path,
                        "stats": conv.stats,
                        "last_context_usage": conv.last_context_usage,
                    }
                )
                return

            if path.startswith("/api/preview/"):
                sid = urllib.parse.unquote(path[len("/api/preview/"):])
                conv = state.load_conversation(sid, qs.get("source", ""))
                if not conv:
                    self._send_bytes(b"<h3>Session not found</h3>", "text/html; charset=utf-8", 404)
                    return
                opts = ExportOptions.from_dict(qs)
                rendered = export_html(conv, opts).encode("utf-8")
                self._send_bytes(rendered, "text/html; charset=utf-8")
                return

            if path.startswith("/api/export/"):
                sid = urllib.parse.unquote(path[len("/api/export/"):])
                conv = state.load_conversation(sid, qs.get("source", ""))
                if not conv:
                    self._send_json({"error": "Session not found"}, 404)
                    return
                fmt = qs.get("format", "md").lower()
                opts = ExportOptions.from_dict(qs)
                if fmt == "html":
                    data = export_html(conv, opts).encode("utf-8")
                    self._send_bytes(data, "text/html; charset=utf-8", download_filename=default_export_filename(conv, "html"))
                elif fmt == "json":
                    data = export_json(conv, opts).encode("utf-8")
                    self._send_bytes(data, "application/json; charset=utf-8", download_filename=default_export_filename(conv, "json"))
                elif fmt == "raw":
                    data = export_raw_zip_bytes(conv)
                    self._send_bytes(data, "application/zip", download_filename=default_export_filename(conv, "zip"))
                else:
                    data = export_markdown(conv, opts).encode("utf-8")
                    self._send_bytes(data, "text/markdown; charset=utf-8", download_filename=default_export_filename(conv, "md"))
                return

            self._send_json({"error": "Not found"}, 404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/api/upload":
                try:
                    raw = self._read_body()
                    filename = urllib.parse.unquote(self.headers.get("X-Filename") or "uploaded.zip")
                    added = state.ingest_upload(filename, raw)
                    self._send_json({"ok": True, "added": [s.to_dict() for s in added]})
                except Exception as exc:
                    self._send_json({"error": f"解析上传文件失败: {exc}"}, 400)
                return

            if path == "/api/batch-export":
                try:
                    payload = json.loads(self._read_body().decode("utf-8"))
                    req_items = payload.get("items") or []
                    fmt = str(payload.get("format") or "md").lower()
                    opts = ExportOptions.from_dict(payload.get("options"))
                    convs: list[ParsedConversation] = []
                    for it in req_items:
                        c = state.load_conversation(str(it.get("id") or ""), str(it.get("source") or ""))
                        if c:
                            convs.append(c)
                    if not convs:
                        self._send_json({"error": "没有找到可导出的会话"}, 400)
                        return
                    zip_bytes = export_batch_zip_bytes(convs, fmt=fmt, options=opts)
                    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                    self._send_bytes(
                        zip_bytes,
                        "application/zip",
                        download_filename=f"ai_chat_export_{len(convs)}sessions_{stamp}.zip",
                    )
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if path == "/api/save-local":
                try:
                    payload = json.loads(self._read_body().decode("utf-8"))
                    req_items = payload.get("items") or []
                    fmt = str(payload.get("format") or "md").lower()
                    opts = ExportOptions.from_dict(payload.get("options"))
                    out_dir_str = str(payload.get("output_dir") or "").strip()
                    out_dir = Path(out_dir_str) if out_dir_str else (Path.home() / "Downloads" / "AI-Chat-Exports")
                    out_dir.mkdir(parents=True, exist_ok=True)
                    saved_files: list[str] = []
                    for it in req_items:
                        c = state.load_conversation(str(it.get("id") or ""), str(it.get("source") or ""))
                        if not c:
                            continue
                        ext = "zip" if fmt == "raw" else fmt
                        target = out_dir / default_export_filename(c, ext)
                        idx = 2
                        while target.exists():
                            target = out_dir / f"{target.stem}_{idx}{target.suffix}"
                            idx += 1
                        if fmt == "html":
                            target.write_text(export_html(c, opts), encoding="utf-8")
                        elif fmt == "json":
                            target.write_text(export_json(c, opts), encoding="utf-8")
                        elif fmt == "raw":
                            target.write_bytes(export_raw_zip_bytes(c))
                        else:
                            assets_dir = out_dir / "assets" if opts.embed_images else None
                            target.write_text(export_markdown(c, opts, assets_dir=assets_dir), encoding="utf-8")
                        saved_files.append(str(target))
                    self._send_json({"ok": True, "output_dir": str(out_dir), "files": saved_files})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if path == "/api/open-folder":
                try:
                    payload = json.loads(self._read_body().decode("utf-8"))
                    target = Path(str(payload.get("path") or ""))
                    if target.is_file():
                        target = target.parent
                    if not target.exists():
                        self._send_json({"error": f"路径不存在: {target}"}, 404)
                        return
                    _open_in_os_explorer(target)
                    self._send_json({"ok": True})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return Handler


def run_server(
    host: str = "127.0.0.1",
    port: int = 18765,
    open_browser: bool = True,
    workbuddy_home: Optional[Path] = None,
    codebuddy_home: Optional[Path] = None,
    antigravity_home: Optional[Path] = None,
    dsh_homes: Optional[list[Path]] = None,
    dsh_tavern_homes: Optional[list[Path]] = None,
) -> None:
    """Start the local Web UI HTTP server."""
    state = ExporterState(
        workbuddy_home=workbuddy_home,
        codebuddy_home=codebuddy_home,
        antigravity_home=antigravity_home,
        dsh_homes=dsh_homes,
        dsh_tavern_homes=dsh_tavern_homes,
    )
    handler = make_handler(state)
    try:
        httpd = ThreadingHTTPServer((host, port), handler)
    except OSError:
        httpd = ThreadingHTTPServer((host, 0), handler)
    actual_port = httpd.server_address[1]
    url = f"http://{host}:{actual_port}"
    print(f"AI 对话导出工具已启动: {url}")
    print(f"  WorkBuddy:        {state.workbuddy_home}")
    print(f"  CodeBuddy:        {state.codebuddy_home}")
    print(f"  Antigravity:      {state.antigravity_home}")
    print(f"  DeepSeek Harness: {', '.join(str(p) for p in state.dsh_homes)}")
    print(f"  DSH-Tavern:       {', '.join(str(p) for p in state.dsh_tavern_homes)}")
    print("  按 Ctrl+C 停止服务。")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")
    finally:
        httpd.server_close()

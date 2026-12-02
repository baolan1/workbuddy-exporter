"""Automated test suite for WorkBuddy Conversation Exporter."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wb_export.exporters import (
    export_batch_zip_bytes,
    export_html,
    export_json,
    export_markdown,
)
from wb_export.models import ExportOptions
from wb_export.parser import parse_zip_archive
from wb_export.server import ExporterState, make_handler


def _create_sample_export_zip(path: Path) -> None:
    """Create a realistic synthetic WorkBuddy official export ZIP for testing."""
    sid = "11111111-2222-3333-4444-555555555555"
    manifest = {
        "version": 1,
        "exportedAt": "2026-12-01T08:00:00.000Z",
        "conversations": [{"id": sid, "name": "示例对话导出测试"}],
    }
    records = [
        {
            "id": "m-user-1",
            "timestamp": 1796100000000,
            "type": "message",
            "role": "user",
            "sessionId": sid,
            "cwd": "C:\\Workspace\\demo",
            "content": [
                {
                    "type": "input_text",
                    "text": '<system-reminder data-role="user-context">\nInternal context\n</system-reminder>',
                },
                {
                    "type": "input_text",
                    "text": "请帮我总结项目结构并检查 README。",
                },
            ],
        },
        {
            "id": "m-title",
            "timestamp": 1796100001000,
            "type": "ai-title",
            "aiTitle": "示例对话导出测试",
            "sessionId": sid,
        },
        {
            "id": "m-reason-1",
            "timestamp": 1796100002000,
            "type": "reasoning",
            "sessionId": sid,
            "providerData": {"requestModelName": "Demo-Model"},
            "rawContent": [{"type": "reasoning_text", "text": "先读取 README 文件再给出总结。"}],
        },
        {
            "id": "m-call-1",
            "timestamp": 1796100003000,
            "type": "function_call",
            "sessionId": sid,
            "callId": "call-001",
            "name": "ReadFile",
            "arguments": '{"path": "README.md"}',
            "providerData": {"argumentsDisplayText": "README.md", "requestModelName": "Demo-Model"},
        },
        {
            "id": "m-res-1",
            "timestamp": 1796100004000,
            "type": "function_call_result",
            "sessionId": sid,
            "callId": "call-001",
            "name": "ReadFile",
            "status": "completed",
            "output": {"type": "text", "text": "Brief preview of README"},
            "providerData": {
                "toolResult": {
                    "title": "Read README.md",
                    "content": (
                        "<persisted-output>\nOutput too large (12KB). Full output saved to: "
                        f"C:\\Users\\demo\\.workbuddy\\projects\\demo\\{sid}\\tool-results\\call-001-full.txt\n"
                        "</persisted-output>"
                    ),
                }
            },
        },
        {
            "id": "m-asst-1",
            "timestamp": 1796100005000,
            "type": "message",
            "role": "assistant",
            "sessionId": sid,
            "providerData": {"requestModelName": "Demo-Model"},
            "content": [
                {
                    "type": "output_text",
                    "text": "已经检查完毕。\n\n```python\nprint('hello')\n```\n\n| 项目 | 状态 |\n| --- | --- |\n| README | 正常 |",
                }
            ],
        },
    ]
    jsonl_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"
    full_tool_text = "FULL PERSISTED README CONTENT LINE 1\n" + ("Detail line\n" * 50)

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr(f"{sid}.jsonl", jsonl_text)
        zf.writestr(f"{sid}/tool-results/call-001-full.txt", full_tool_text)


class TestWorkBuddyExporter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wb_export_test_")
        self.sample_zip = Path(self._tmpdir.name) / "sample_export.zip"
        _create_sample_export_zip(self.sample_zip)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_parse_zip_and_exporters(self) -> None:
        convs = parse_zip_archive(self.sample_zip)
        self.assertEqual(len(convs), 1)
        conv = convs[0]
        self.assertEqual(conv.id, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(conv.title, "示例对话导出测试")
        st = conv.stats
        self.assertEqual(st["user_turns"], 1)
        self.assertEqual(st["assistant_messages"], 1)
        self.assertEqual(st["tool_calls"], 1)
        self.assertEqual(st["reasoning_blocks"], 1)

        # Persisted tool result should be resolved from ZIP
        tool_items = [it for it in conv.items if it.kind == "tool_call"]
        self.assertIn("FULL PERSISTED README CONTENT", tool_items[0].persisted_output_text or "")

        # 1. Markdown export (default strips system-reminder)
        md = export_markdown(conv, ExportOptions())
        self.assertIn("# 示例对话导出测试", md)
        self.assertIn("请帮我总结项目结构", md)
        self.assertNotIn("<system-reminder", md)
        self.assertIn("💭 思考过程", md)
        self.assertIn("🔧 工具调用", md)

        # Markdown export with reminders + expanded persisted outputs
        md_full = export_markdown(
            conv,
            ExportOptions(include_system_reminders=True, expand_persisted_outputs=True, max_tool_result_chars=0),
        )
        self.assertIn("⚙️ 系统注入上下文", md_full)
        self.assertIn("FULL PERSISTED README CONTENT", md_full)

        # 2. Standalone HTML export
        html_doc = export_html(conv, ExportOptions())
        self.assertTrue(html_doc.startswith("<!DOCTYPE html>"))
        self.assertIn("示例对话导出测试", html_doc)
        self.assertIn("<table>", html_doc)
        self.assertNotIn("<system-reminder", html_doc)

        # 3. Structured JSON export
        parsed_json = json.loads(export_json(conv, ExportOptions()))
        self.assertEqual(parsed_json["conversation"]["id"], conv.id)
        self.assertEqual(parsed_json["conversation"]["stats"]["user_turns"], 1)

        # 4. Batch ZIP export
        zip_bytes = export_batch_zip_bytes(convs, fmt="md")
        out_zip = Path(self._tmpdir.name) / "batch.zip"
        out_zip.write_bytes(zip_bytes)
        with zipfile.ZipFile(out_zip, "r") as zf:
            names = zf.namelist()
            self.assertIn("export_index.json", names)
            self.assertTrue(any(n.endswith(".md") for n in names))

    def test_http_server_endpoints(self) -> None:
        empty_home = Path(self._tmpdir.name) / "empty_home"
        state = ExporterState(workbuddy_home=empty_home, codebuddy_home=empty_home)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/") as r:
                self.assertEqual(r.status, 200)
                self.assertIn("WorkBuddy 对话导出工具", r.read().decode("utf-8"))

            with urllib.request.urlopen(f"{base}/api/sessions?source=all") as r:
                data = json.loads(r.read().decode("utf-8"))
                self.assertIn("sessions", data)

            req = urllib.request.Request(
                f"{base}/api/upload",
                data=self.sample_zip.read_bytes(),
                headers={"X-Filename": urllib.parse.quote("sample_export.zip")},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                up = json.loads(r.read().decode("utf-8"))
                self.assertTrue(up["ok"])
                sid = up["added"][0]["id"]

            with urllib.request.urlopen(f"{base}/api/preview/{sid}?source=uploaded") as r:
                self.assertEqual(r.status, 200)
                self.assertIn("示例对话导出测试", r.read().decode("utf-8"))

            with urllib.request.urlopen(f"{base}/api/export/{sid}?source=uploaded&format=md") as r:
                self.assertEqual(r.status, 200)
                self.assertIn("UTF-8''", r.headers.get("Content-Disposition", ""))
                self.assertIn("# 示例对话导出测试", r.read().decode("utf-8"))

            batch_req = urllib.request.Request(
                f"{base}/api/batch-export",
                data=json.dumps({"items": [{"id": sid, "source": "uploaded"}], "format": "html"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(batch_req) as r:
                self.assertEqual(r.status, 200)
                self.assertGreater(len(r.read()), 500)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

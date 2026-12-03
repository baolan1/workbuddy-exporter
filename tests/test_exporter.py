"""Automated test suite for AI Conversation Exporter (WorkBuddy / CodeBuddy / Antigravity / DSH)."""

from __future__ import annotations

import json
import sqlite3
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
from wb_export.parser import (
    parse_antigravity_lines,
    parse_dsh_lines,
    parse_jsonl_file,
    parse_zip_archive,
)
from wb_export.scanner import scan_antigravity, scan_dsh, scan_dsh_tavern
from wb_export.server import ExporterState, make_handler


def _create_sample_workbuddy_zip(path: Path) -> None:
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
                {"type": "input_text", "text": '<system-reminder data-role="user-context">\nInternal\n</system-reminder>'},
                {"type": "input_text", "text": "请帮我总结项目结构并检查 README。"},
            ],
        },
        {"id": "m-title", "timestamp": 1796100001000, "type": "ai-title", "aiTitle": "示例对话导出测试", "sessionId": sid},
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
                        "<persisted-output>\nOutput too large. Full output saved to: "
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


def _create_sample_antigravity_home(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    sub_cid = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    db = root / "conversation_summaries.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT, preview TEXT, last_modified_time TEXT,
            workspace_uris TEXT, status TEXT, agent_name TEXT,
            parent_conversation_id TEXT, nesting_depth INTEGER,
            last_user_input_time TEXT
        )"""
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?)",
        (cid, "Antigravity 示例对话", "", "2026-12-03 08:00:00+00:00", "file:///C:/Demo/Project", "IDLE", "", "", 0, "2026-12-03 08:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?)",
        (sub_cid, "", "", "2026-12-03 08:01:00+00:00", "", "IDLE", "browser", cid, 1, "0001-01-01 00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    for conv_id, lines in [
        (
            cid,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-03T00:00:00Z",
                    "content": "<USER_REQUEST>\n帮我检查一下项目测试\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nTime: now\n</ADDITIONAL_METADATA>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-03T00:00:02Z",
                    "model": "gemini-4-neon-high",
                    "thinking": "需要运行单元测试确认状态。",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest", "toolSummary": "Run pytest"}}],
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-03T00:00:05Z",
                    "content": "2 passed in 0.5s",
                },
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-03T00:00:06Z",
                    "model": "gemini-4-neon-high",
                    "content": "所有测试均已通过！",
                },
            ],
        ),
        (
            sub_cid,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-03T00:01:00Z", "content": "<USER_REQUEST>\nOpen page\n</USER_REQUEST>"}
            ],
        ),
    ]:
        logs = root / "brain" / conv_id / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "transcript_full.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
            encoding="utf-8",
        )
    return cid


def _create_sample_dsh_home(root: Path) -> str:
    sid = "session-12345678-aaaa-bbbb-cccc-1234567890ab"
    bg_sid = "background-12345678-aaaa-bbbb-cccc-1234567890ab"
    prof = root / "profile-data" / "tavern"
    ws = "--C-Users-demo-workspace--"
    records = [
        {"type": "session", "id": sid, "cwd": "C:\\Users\\demo\\workspace", "createdAt": 1796100000000, "version": 4},
        {"type": "session/title", "seq": 5, "time": 1796100001000, "data": {"title": "DeepSeek Harness 示例对话"}},
        {
            "type": "user/message",
            "seq": 6,
            "time": 1796100001500,
            "data": {"source": {"kind": "runtime-context", "form": "snapshot"}, "content": [{"type": "text", "text": "Current working directory..."}]},
        },
        {
            "type": "user/message",
            "seq": 7,
            "time": 1796100002000,
            "data": {"id": "u1", "source": {"kind": "user"}, "content": [{"type": "text", "text": "写一个快速排序函数"}]},
        },
        {
            "type": "assistant/message",
            "seq": 8,
            "time": 1796100003000,
            "data": {
                "message": {
                    "id": "a1",
                    "role": "assistant",
                    "source": {"kind": "model", "model": "deepseek-flash"},
                    "content": [
                        {"type": "reasoning", "text": "先调用工具确认目标文件，再写出实现。"},
                        {"type": "tool-call", "id": "call_dsh_1", "name": "read_file", "arguments": '{"path": "sort.py"}'},
                    ],
                }
            },
        },
        {
            "type": "tool/result",
            "seq": 9,
            "time": 1796100004000,
            "data": {
                "message": {
                    "id": "tr1",
                    "toolCallId": "call_dsh_1",
                    "isError": False,
                    "content": [{"type": "text", "text": "# empty file"}],
                }
            },
        },
        {
            "type": "assistant/message",
            "seq": 10,
            "time": 1796100005000,
            "data": {
                "message": {
                    "id": "a2",
                    "role": "assistant",
                    "source": {"kind": "model", "model": "deepseek-flash"},
                    "content": [{"type": "text", "text": "这是 Python 快速排序实现。"}],
                }
            },
        },
    ]
    jsonl_bytes = ("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n").encode("utf-8")

    # Save main session as .jsonl (and .zstd if zstandard is available)
    sdir = prof / "sessions" / ws / sid
    sdir.mkdir(parents=True, exist_ok=True)
    try:
        import zstandard  # type: ignore[import-not-found]
        cctx = zstandard.ZstdCompressor()
        (sdir / "session.v4.jsonl.zstd").write_bytes(cctx.compress(jsonl_bytes))
    except ImportError:
        (sdir / "session.v4.jsonl").write_bytes(jsonl_bytes)

    # Background session
    bgdir = prof / "sessions" / ws / bg_sid
    bgdir.mkdir(parents=True, exist_ok=True)
    (bgdir / "session.v4.jsonl").write_bytes(
        json.dumps({"type": "session", "id": bg_sid, "cwd": "C:\\Users\\demo\\workspace", "createdAt": 1796100000000}).encode("utf-8") + b"\n"
    )

    # Projcache metadata
    pc = prof / "storages" / "session_projcache" / "sessions"
    pc.mkdir(parents=True, exist_ok=True)
    (pc / f"{sid}.json").write_text(
        json.dumps(
            {
                "version": 7,
                "record": {
                    "identity": {"createdAt": 1796100000000, "cwd": "C:\\Users\\demo\\workspace"},
                    "rows": {"title": {"val": "DeepSeek Harness 示例对话"}},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return sid


class TestAllExporters(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wb_export_test_")
        self.tmp = Path(self._tmpdir.name)
        self.sample_zip = self.tmp / "sample_export.zip"
        _create_sample_workbuddy_zip(self.sample_zip)
        self.agy_home = self.tmp / "antigravity"
        self.agy_cid = _create_sample_antigravity_home(self.agy_home)
        self.dsh_home = self.tmp / "dsh-tavern"
        self.dsh_sid = _create_sample_dsh_home(self.dsh_home)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_workbuddy_zip_and_exporters(self) -> None:
        convs = parse_zip_archive(self.sample_zip)
        self.assertEqual(len(convs), 1)
        conv = convs[0]
        self.assertEqual(conv.title, "示例对话导出测试")
        md = export_markdown(conv, ExportOptions())
        self.assertNotIn("<system-reminder", md)
        self.assertIn("💭 思考过程", md)
        md_full = export_markdown(conv, ExportOptions(include_system_reminders=True, expand_persisted_outputs=True, max_tool_result_chars=0))
        self.assertIn("FULL PERSISTED README CONTENT", md_full)
        html_doc = export_html(conv, ExportOptions())
        self.assertIn("<table>", html_doc)
        parsed_json = json.loads(export_json(conv, ExportOptions()))
        self.assertEqual(parsed_json["conversation"]["stats"]["tool_calls"], 1)
        zip_bytes = export_batch_zip_bytes(convs, fmt="md")
        self.assertGreater(len(zip_bytes), 200)

    def test_antigravity_scan_and_parse(self) -> None:
        main_only = scan_antigravity(self.agy_home, include_subagents=False)
        self.assertEqual(len(main_only), 1)
        self.assertEqual(main_only[0].id, self.agy_cid)
        self.assertEqual(main_only[0].title, "Antigravity 示例对话")
        self.assertEqual(main_only[0].cwd, "C:\\Demo\\Project")

        with_sub = scan_antigravity(self.agy_home, include_subagents=True)
        self.assertEqual(len(with_sub), 2)

        conv = parse_jsonl_file(Path(main_only[0].jsonl_path), summary=main_only[0], source="antigravity")
        st = conv.stats
        self.assertEqual(st["user_turns"], 1)
        self.assertEqual(st["assistant_messages"], 1)
        self.assertEqual(st["reasoning_blocks"], 1)
        self.assertEqual(st["tool_calls"], 1)

        tc = next(it for it in conv.items if it.kind == "tool_call")
        self.assertEqual(tc.tool_name, "run_command")
        self.assertIn("2 passed in 0.5s", tc.result_text)

        md = export_markdown(conv, ExportOptions())
        self.assertIn("帮我检查一下项目测试", md)
        self.assertNotIn("<ADDITIONAL_METADATA>", md)
        self.assertIn("所有测试均已通过", md)

    def test_dsh_and_tavern_scan_and_parse(self) -> None:
        main_only = scan_dsh([self.dsh_home], include_subagents=False)
        self.assertEqual(len(main_only), 1)
        self.assertEqual(main_only[0].id, self.dsh_sid)
        self.assertEqual(main_only[0].source, "dsh")
        self.assertEqual(main_only[0].title, "DeepSeek Harness 示例对话")

        tavern_only = scan_dsh_tavern([self.dsh_home], include_subagents=False)
        self.assertEqual(len(tavern_only), 1)
        self.assertEqual(tavern_only[0].source, "dsh-tavern")

        with_bg = scan_dsh([self.dsh_home], include_subagents=True)
        self.assertEqual(len(with_bg), 2)

        conv = parse_jsonl_file(Path(main_only[0].jsonl_path), summary=main_only[0], source="dsh")
        st = conv.stats
        self.assertEqual(st["user_turns"], 1)
        self.assertEqual(st["assistant_messages"], 1)
        self.assertEqual(st["reasoning_blocks"], 1)
        self.assertEqual(st["tool_calls"], 1)

        tc = next(it for it in conv.items if it.kind == "tool_call")
        self.assertEqual(tc.tool_name, "read_file")
        self.assertIn("# empty file", tc.result_text)

        md = export_markdown(conv, ExportOptions())
        self.assertIn("写一个快速排序函数", md)
        self.assertNotIn("Current working directory", md)
        self.assertIn("Python 快速排序实现", md)

    def test_http_server_all_sources(self) -> None:
        empty = self.tmp / "empty"
        state = ExporterState(
            workbuddy_home=empty,
            codebuddy_home=empty,
            antigravity_home=self.agy_home,
            dsh_homes=[self.dsh_home],
            dsh_tavern_homes=[self.dsh_home],
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/api/sessions?source=all") as r:
                data = json.loads(r.read().decode("utf-8"))
                self.assertEqual(data["counts"]["antigravity"], 1)
                self.assertEqual(data["counts"]["dsh"], 1)
                self.assertEqual(data["counts"]["dsh_tavern"], 1)

            with urllib.request.urlopen(f"{base}/api/export/{self.agy_cid}?source=antigravity&format=md") as r:
                self.assertIn("Antigravity 示例对话", r.read().decode("utf-8"))

            with urllib.request.urlopen(f"{base}/api/export/{self.dsh_sid}?source=dsh&format=html") as r:
                self.assertIn("DeepSeek Harness 示例对话", r.read().decode("utf-8"))

            with urllib.request.urlopen(f"{base}/api/export/{self.dsh_sid}?source=dsh-tavern&format=md") as r:
                self.assertIn("DeepSeek Harness 示例对话", r.read().decode("utf-8"))
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

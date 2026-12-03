"""Command-line interface for AI Conversation Exporter (WorkBuddy / CodeBuddy / Antigravity / DSH)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

from .exporters import (
    default_export_filename,
    export_html,
    export_json,
    export_markdown,
    export_raw_zip_bytes,
    format_timestamp,
)
from .models import SOURCE_LABELS, ExportOptions, ParsedConversation
from .parser import parse_jsonl_file, parse_zip_archive
from .scanner import scan_all
from .server import run_server

SOURCE_CHOICES = ["all", "workbuddy", "codebuddy", "antigravity", "dsh", "dsh-tavern"]


def _parse_dsh_homes(val: Optional[str]) -> Optional[list[Path]]:
    if not val:
        return None
    parts = [Path(p.strip()) for p in val.split(os.pathsep) if p.strip()]
    return parts or None


def _add_export_option_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-f", "--format",
        choices=["md", "html", "json", "raw"],
        default="md",
        help="导出格式: md (默认), html, json, raw (原件zip)",
    )
    parser.add_argument("-o", "--output", help="输出文件或目录路径")
    parser.add_argument("--no-reasoning", action="store_true", help="不包含思考过程")
    parser.add_argument("--no-tools", action="store_true", help="不包含工具调用和结果")
    parser.add_argument("--no-tool-results", action="store_true", help="保留工具调用，但隐藏工具返回结果")
    parser.add_argument("--expand-persisted", action="store_true", help="展开 tool-results 中的超大完整输出")
    parser.add_argument("--include-system-reminders", action="store_true", help="包含系统注入提示词")
    parser.add_argument("--include-system-events", action="store_true", help="包含系统事件（压缩摘要、任务通知等）")
    parser.add_argument("--no-timestamps", action="store_true", help="不显示时间戳")
    parser.add_argument("--no-metadata", action="store_true", help="不输出头部元信息")
    parser.add_argument("--no-images", action="store_true", help="不提取或内嵌图片")
    parser.add_argument("--max-tool-args", type=int, default=4000, help="工具参数最大字符数 (0 表示不截断，默认 4000)")
    parser.add_argument("--max-tool-result", type=int, default=6000, help="工具结果最大字符数 (0 表示不截断，默认 6000)")


def _options_from_args(args: argparse.Namespace) -> ExportOptions:
    return ExportOptions(
        include_reasoning=not args.no_reasoning,
        include_tool_calls=not args.no_tools,
        include_tool_results=not args.no_tool_results,
        expand_persisted_outputs=args.expand_persisted,
        include_system_reminders=args.include_system_reminders,
        include_system_events=args.include_system_events,
        include_timestamps=not args.no_timestamps,
        include_metadata=not args.no_metadata,
        embed_images=not args.no_images,
        max_tool_args_chars=max(0, args.max_tool_args),
        max_tool_result_chars=max(0, args.max_tool_result),
    )


def _write_single_export(
    conv: ParsedConversation,
    fmt: str,
    opts: ExportOptions,
    output: Optional[str],
    multi: bool = False,
) -> Path:
    ext = "zip" if fmt == "raw" else fmt
    if output:
        out_path = Path(output)
        if multi or out_path.is_dir() or (not out_path.suffix and output.endswith(("/", "\\"))):
            out_path.mkdir(parents=True, exist_ok=True)
            target = out_path / default_export_filename(conv, ext)
        else:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            target = out_path
    else:
        target = Path.cwd() / default_export_filename(conv, ext)

    if multi and target.exists():
        idx = 2
        while target.exists():
            target = target.with_name(f"{target.stem}_{idx}{target.suffix}")
            idx += 1

    if fmt == "html":
        target.write_text(export_html(conv, opts), encoding="utf-8")
    elif fmt == "json":
        target.write_text(export_json(conv, opts), encoding="utf-8")
    elif fmt == "raw":
        target.write_bytes(export_raw_zip_bytes(conv))
    else:
        assets_dir = (target.parent / "assets") if opts.embed_images else None
        target.write_text(export_markdown(conv, opts, assets_dir=assets_dir), encoding="utf-8")
    return target


def _cmd_list(args: argparse.Namespace) -> int:
    sessions = scan_all(
        source=args.source,
        workbuddy_home=Path(args.workbuddy_home) if args.workbuddy_home else None,
        codebuddy_home=Path(args.codebuddy_home) if args.codebuddy_home else None,
        antigravity_home=Path(args.antigravity_home) if args.antigravity_home else None,
        dsh_homes=_parse_dsh_homes(args.dsh_home),
        dsh_tavern_homes=_parse_dsh_homes(args.dsh_tavern_home),
        include_deleted=args.include_deleted,
        include_subagents=args.include_subagents,
    )
    if args.search:
        q = args.search.lower()
        sessions = [
            s for s in sessions
            if q in s.display_title.lower() or q in s.id.lower() or q in (s.cwd or "").lower()
        ]
    total = len(sessions)
    if args.limit > 0:
        sessions = sessions[:args.limit]
    print(f"共找到 {total} 条会话（当前显示 {len(sessions)} 条）：\n")
    for idx, s in enumerate(sessions, 1):
        dt = format_timestamp(s.updated_at or s.created_at, "%Y-%m-%d %H:%M") or "—"
        size_kb = f"{s.file_size / 1024:.1f}KB"
        src_tag = SOURCE_LABELS.get(s.source, s.source)
        flags = (" [子会话]" if s.is_subagent else "") + (" [已删除]" if s.deleted else "")
        print(f"{idx:3d}. [{src_tag}] {s.id}  ({dt}, {size_kb}){flags}")
        print(f"     标题: {s.display_title}")
        if s.cwd:
            print(f"     目录: {s.cwd}")
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    sessions = scan_all(
        source=args.source,
        workbuddy_home=Path(args.workbuddy_home) if args.workbuddy_home else None,
        codebuddy_home=Path(args.codebuddy_home) if args.codebuddy_home else None,
        antigravity_home=Path(args.antigravity_home) if args.antigravity_home else None,
        dsh_homes=_parse_dsh_homes(args.dsh_home),
        dsh_tavern_homes=_parse_dsh_homes(args.dsh_tavern_home),
        include_deleted=args.include_deleted,
        include_subagents=args.include_subagents,
    )
    if args.all:
        matched = sessions
    else:
        if not args.target:
            print("错误：请指定会话 ID / 标题关键词，或使用 --all 批量导出。", file=sys.stderr)
            return 1
        q = args.target.lower()
        exact = [s for s in sessions if s.id.lower() == q or s.id.lower().startswith(q)]
        matched = exact if exact else [
            s for s in sessions if q in s.display_title.lower() or q in (s.cwd or "").lower()
        ]

    if not matched:
        print(f"未找到匹配的会话: {args.target}", file=sys.stderr)
        return 1

    if len(matched) > 1 and not args.all and not args.first:
        print(f"找到 {len(matched)} 条匹配会话，请使用更精确的 ID，或追加 --first / --all：\n")
        for s in matched[:15]:
            dt = format_timestamp(s.updated_at or s.created_at, "%Y-%m-%d %H:%M")
            src_tag = SOURCE_LABELS.get(s.source, s.source)
            print(f"  [{src_tag}] {s.id}  ({dt}, {s.file_size / 1024:.1f}KB)  {s.display_title}")
        return 2

    if args.first:
        matched = matched[:1]

    opts = _options_from_args(args)
    multi = len(matched) > 1
    out_dir = args.output or (str(Path.cwd() / "ai_chat_exports") if multi else None)

    for s in matched:
        if not s.jsonl_path:
            continue
        conv = parse_jsonl_file(Path(s.jsonl_path), summary=s, source=s.source)
        saved = _write_single_export(conv, args.format, opts, out_dir, multi=multi)
        st = conv.stats
        print(f"✓ 已导出: {saved}  ({st['user_turns']} 轮提问 / {st['assistant_messages']} 条回复 / {st['tool_calls']} 次工具调用)")
    return 0


def _cmd_convert(args: argparse.Namespace) -> int:
    in_path = Path(args.input_file)
    if not in_path.is_file():
        print(f"错误：文件不存在: {in_path}", file=sys.stderr)
        return 1
    opts = _options_from_args(args)
    if in_path.suffix.lower() == ".zip":
        convs = parse_zip_archive(in_path)
    else:
        convs = [parse_jsonl_file(in_path)]
    if not convs:
        print("错误：文件中未找到任何对话记录。", file=sys.stderr)
        return 1
    multi = len(convs) > 1
    for conv in convs:
        saved = _write_single_export(conv, args.format, opts, args.output, multi=multi)
        st = conv.stats
        print(f"✓ 已转换: {saved}  ({st['user_turns']} 轮提问 / {st['assistant_messages']} 条回复 / {st['tool_calls']} 次工具调用)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wb-export",
        description="AI 对话导出工具 — 支持 WorkBuddy / CodeBuddy / Antigravity / DeepSeek Harness",
    )
    p.add_argument("--workbuddy-home", help="自定义 .workbuddy 目录路径（默认 ~/.workbuddy）")
    p.add_argument("--codebuddy-home", help="自定义 .codebuddy 目录路径（默认 ~/.codebuddy）")
    p.add_argument("--antigravity-home", help="自定义 Antigravity 目录路径（默认 ~/.gemini/antigravity）")
    p.add_argument("--dsh-home", help="自定义 DeepSeek Harness 目录路径（自动识别 DSH_HOME / runtime-home / ~/.dsh）")
    p.add_argument("--dsh-tavern-home", help="自定义 DSH-Tavern 目录路径（默认 ~/.dsh-tavern）")

    sub = p.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动本地可视化 Web 界面（默认命令）")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=18765, help="监听端口（默认 18765）")
    p_serve.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")

    p_list = sub.add_parser("list", help="列出本机发现的所有对话")
    p_list.add_argument("-s", "--source", choices=SOURCE_CHOICES, default="all", help="数据源（默认 all）")
    p_list.add_argument("-q", "--search", default="", help="按标题、ID 或工作区关键词过滤")
    p_list.add_argument("-n", "--limit", type=int, default=30, help="最多显示条数（0 表示全部）")
    p_list.add_argument("--include-deleted", action="store_true", help="包含已删除会话")
    p_list.add_argument("--include-subagents", action="store_true", help="包含子 Agent / 后台任务会话")

    p_exp = sub.add_parser("export", help="从本机直接导出指定或全部对话")
    p_exp.add_argument("target", nargs="?", default="", help="会话 ID（支持前缀）或标题关键词")
    p_exp.add_argument("-s", "--source", choices=SOURCE_CHOICES, default="all", help="数据源（默认 all）")
    p_exp.add_argument("--all", action="store_true", help="批量导出全部对话")
    p_exp.add_argument("--first", action="store_true", help="若有多条匹配，自动导出最新的一条")
    p_exp.add_argument("--include-deleted", action="store_true", help="允许匹配已删除会话")
    p_exp.add_argument("--include-subagents", action="store_true", help="允许匹配子 Agent / 后台任务会话")
    _add_export_option_flags(p_exp)

    p_conv = sub.add_parser("convert", help="将导出的 .zip / .jsonl / .jsonl.zstd 转为可读文档")
    p_conv.add_argument("input_file", help="输入 .zip、.jsonl 或 .jsonl.zstd 文件路径")
    _add_export_option_flags(p_conv)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command or args.command == "serve":
        run_server(
            host=getattr(args, "host", "127.0.0.1"),
            port=getattr(args, "port", 18765),
            open_browser=not getattr(args, "no_browser", False),
            workbuddy_home=Path(args.workbuddy_home) if args.workbuddy_home else None,
            codebuddy_home=Path(args.codebuddy_home) if args.codebuddy_home else None,
            antigravity_home=Path(args.antigravity_home) if args.antigravity_home else None,
            dsh_homes=_parse_dsh_homes(args.dsh_home),
            dsh_tavern_homes=_parse_dsh_homes(args.dsh_tavern_home),
        )
        return 0

    if args.command == "list":
        return _cmd_list(args)
    if args.command == "export":
        return _cmd_export(args)
    if args.command == "convert":
        return _cmd_convert(args)

    parser.print_help()
    return 1

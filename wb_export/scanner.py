"""Discover WorkBuddy and CodeBuddy sessions from local databases, JSONL directories, or ZIP archives."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from typing import Optional

from .models import SessionSummary


def default_workbuddy_home() -> Path:
    env = os.environ.get("WORKBUDDY_HOME")
    return Path(env) if env else (Path.home() / ".workbuddy")


def default_codebuddy_home() -> Path:
    env = os.environ.get("CODEBUDDY_HOME")
    return Path(env) if env else (Path.home() / ".codebuddy")


def _open_sqlite_readonly(db_path: Path) -> tuple[sqlite3.Connection, Optional[tempfile.TemporaryDirectory]]:
    """Open SQLite DB safely in read-only mode, falling back to a temp copy if locked."""
    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        # Quick smoke query to ensure lock isn't held exclusively
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn, None
    except sqlite3.Error:
        tmpdir = tempfile.TemporaryDirectory(prefix="wb_export_db_")
        dst = Path(tmpdir.name) / db_path.name
        shutil.copy2(db_path, dst)
        for suffix in ("-wal", "-shm"):
            side = Path(str(db_path) + suffix)
            if side.exists():
                try:
                    shutil.copy2(side, Path(str(dst) + suffix))
                except OSError:
                    pass
        conn = sqlite3.connect(str(dst), timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn, tmpdir


def _index_jsonl_files(projects_dir: Path) -> dict[str, Path]:
    """Map session_id -> main JSONL Path inside a projects directory."""
    mapping: dict[str, Path] = {}
    if not projects_dir.exists():
        return mapping
    for root, dirs, files in os.walk(projects_dir):
        # Skip subagents and tool-results directories for top-level session indexing
        dirs[:] = [d for d in dirs if d not in ("subagents", "tool-results")]
        for fn in files:
            if fn.endswith(".jsonl"):
                p = Path(root) / fn
                sid = p.stem
                # If duplicate IDs exist across dirs, prefer larger/newer file
                if sid not in mapping or p.stat().st_size > mapping[sid].stat().st_size:
                    mapping[sid] = p
    return mapping


def _quick_jsonl_meta(jsonl_path: Path) -> dict:
    """Fast scan of a JSONL file to extract title/cwd/timestamps when not in SQLite."""
    title = ""
    cwd = ""
    first_ts = None
    last_ts = None
    model = ""
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fp:
            for idx, line in enumerate(fp):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = obj.get("timestamp")
                if isinstance(ts, (int, float)):
                    ts_int = int(ts)
                    if first_ts is None:
                        first_ts = ts_int
                    last_ts = ts_int
                if not cwd and obj.get("cwd"):
                    cwd = str(obj["cwd"])
                if obj.get("type") == "ai-title" and obj.get("aiTitle"):
                    title = str(obj["aiTitle"])
                if not model and isinstance(obj.get("providerData"), dict):
                    pd = obj["providerData"]
                    model = str(pd.get("requestModelName") or pd.get("model") or "")
                if not title and obj.get("type") == "message" and obj.get("role") == "user":
                    content = obj.get("content")
                    if isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and part.get("type") == "input_text":
                                txt = part.get("text", "").strip()
                                if txt and not txt.startswith("<system-reminder") and not txt.startswith("<image_local_path"):
                                    title = txt.splitlines()[0][:80]
                                    break
                if idx > 80 and title and cwd and model:
                    break
    except OSError:
        pass
    return {
        "title": title,
        "cwd": cwd,
        "created_at": first_ts,
        "updated_at": last_ts,
        "model": model,
    }


def _build_session_flags(jsonl_path: Optional[Path]) -> tuple[int, bool, bool]:
    if not jsonl_path or not jsonl_path.exists():
        return 0, False, False
    try:
        size = jsonl_path.stat().st_size
    except OSError:
        size = 0
    sibling_dir = jsonl_path.with_suffix("")
    has_tr = (sibling_dir / "tool-results").is_dir()
    has_sub = (sibling_dir / "subagents").is_dir()
    return size, has_tr, has_sub


def scan_workbuddy(
    home: Optional[Path] = None,
    include_deleted: bool = False,
    only_with_jsonl: bool = True,
) -> list[SessionSummary]:
    """Scan local WorkBuddy sessions from workbuddy.db and projects/."""
    base = home or default_workbuddy_home()
    db_path = base / "workbuddy.db"
    projects_dir = base / "projects"
    jsonl_map = _index_jsonl_files(projects_dir)
    sessions: list[SessionSummary] = []
    seen_ids: set[str] = set()

    if db_path.exists():
        conn = None
        tmpdir = None
        try:
            conn, tmpdir = _open_sqlite_readonly(db_path)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if cols:
                want = [
                    "id", "cwd", "title", "custom_title", "status",
                    "created_at", "updated_at", "deleted_at", "model", "expert_id",
                ]
                select_expr = ", ".join(c if c in cols else f"NULL AS {c}" for c in want)
                rows = conn.execute(f"SELECT {select_expr} FROM sessions").fetchall()
                for row in rows:
                    sid = row["id"]
                    is_deleted = row["deleted_at"] is not None
                    if is_deleted and not include_deleted:
                        seen_ids.add(sid)
                        continue
                    jp = jsonl_map.get(sid)
                    if only_with_jsonl and jp is None:
                        seen_ids.add(sid)
                        continue
                    size, has_tr, has_sub = _build_session_flags(jp)
                    sessions.append(
                        SessionSummary(
                            id=sid,
                            source="workbuddy",
                            title=row["title"] or "",
                            custom_title=row["custom_title"],
                            cwd=row["cwd"] or "",
                            status=row["status"] or "",
                            model=row["model"] or "",
                            expert_id=row["expert_id"] or "",
                            created_at=row["created_at"],
                            updated_at=row["updated_at"],
                            deleted=is_deleted,
                            jsonl_path=str(jp) if jp else None,
                            file_size=size,
                            has_tool_results=has_tr,
                            has_subagents=has_sub,
                        )
                    )
                    seen_ids.add(sid)
        except sqlite3.Error:
            pass
        finally:
            if conn:
                conn.close()
            if tmpdir:
                tmpdir.cleanup()

    # Any orphan JSONL files not present in SQLite
    for sid, jp in jsonl_map.items():
        if sid in seen_ids:
            continue
        meta = _quick_jsonl_meta(jp)
        size, has_tr, has_sub = _build_session_flags(jp)
        sessions.append(
            SessionSummary(
                id=sid,
                source="workbuddy",
                title=meta["title"],
                cwd=meta["cwd"],
                model=meta["model"],
                created_at=meta["created_at"],
                updated_at=meta["updated_at"] or int(jp.stat().st_mtime * 1000),
                jsonl_path=str(jp),
                file_size=size,
                has_tool_results=has_tr,
                has_subagents=has_sub,
            )
        )

    sessions.sort(key=lambda s: s.updated_at or s.created_at or 0, reverse=True)
    return sessions


def scan_codebuddy(
    home: Optional[Path] = None,
    include_deleted: bool = False,
    only_with_jsonl: bool = True,
) -> list[SessionSummary]:
    """Scan local CodeBuddy sessions from codebuddy.db and projects/."""
    base = home or default_codebuddy_home()
    db_path = base / "codebuddy.db"
    projects_dir = base / "projects"
    jsonl_map = _index_jsonl_files(projects_dir)
    sessions: list[SessionSummary] = []
    seen_ids: set[str] = set()

    if db_path.exists():
        conn = None
        tmpdir = None
        try:
            conn, tmpdir = _open_sqlite_readonly(db_path)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
            if cols:
                want = [
                    "id", "workspace", "display_cwd", "title", "custom_title",
                    "status", "created_at", "last_message_at", "deleted_at", "type",
                ]
                select_expr = ", ".join(c if c in cols else f"NULL AS {c}" for c in want)
                rows = conn.execute(f"SELECT {select_expr} FROM conversations").fetchall()
                for row in rows:
                    sid = row["id"]
                    is_deleted = row["deleted_at"] is not None
                    if is_deleted and not include_deleted:
                        seen_ids.add(sid)
                        continue
                    jp = jsonl_map.get(sid)
                    if only_with_jsonl and jp is None:
                        seen_ids.add(sid)
                        continue
                    size, has_tr, has_sub = _build_session_flags(jp)
                    sessions.append(
                        SessionSummary(
                            id=sid,
                            source="codebuddy",
                            title=row["title"] or "",
                            custom_title=row["custom_title"],
                            cwd=row["display_cwd"] or row["workspace"] or "",
                            status=row["status"] or "",
                            model=row["type"] or "",
                            created_at=row["created_at"],
                            updated_at=row["last_message_at"] or row["created_at"],
                            deleted=is_deleted,
                            jsonl_path=str(jp) if jp else None,
                            file_size=size,
                            has_tool_results=has_tr,
                            has_subagents=has_sub,
                        )
                    )
                    seen_ids.add(sid)
        except sqlite3.Error:
            pass
        finally:
            if conn:
                conn.close()
            if tmpdir:
                tmpdir.cleanup()

    for sid, jp in jsonl_map.items():
        if sid in seen_ids:
            continue
        meta = _quick_jsonl_meta(jp)
        size, has_tr, has_sub = _build_session_flags(jp)
        sessions.append(
            SessionSummary(
                id=sid,
                source="codebuddy",
                title=meta["title"],
                cwd=meta["cwd"],
                model=meta["model"],
                created_at=meta["created_at"],
                updated_at=meta["updated_at"] or int(jp.stat().st_mtime * 1000),
                jsonl_path=str(jp),
                file_size=size,
                has_tool_results=has_tr,
                has_subagents=has_sub,
            )
        )

    sessions.sort(key=lambda s: s.updated_at or s.created_at or 0, reverse=True)
    return sessions


def scan_all(
    source: str = "workbuddy",
    workbuddy_home: Optional[Path] = None,
    codebuddy_home: Optional[Path] = None,
    include_deleted: bool = False,
    only_with_jsonl: bool = True,
) -> list[SessionSummary]:
    """Scan conversations for 'workbuddy', 'codebuddy', or 'all'."""
    out: list[SessionSummary] = []
    if source in ("workbuddy", "all"):
        out.extend(scan_workbuddy(workbuddy_home, include_deleted=include_deleted, only_with_jsonl=only_with_jsonl))
    if source in ("codebuddy", "all"):
        out.extend(scan_codebuddy(codebuddy_home, include_deleted=include_deleted, only_with_jsonl=only_with_jsonl))
    out.sort(key=lambda s: s.updated_at or s.created_at or 0, reverse=True)
    return out


def inspect_zip_archive(zip_path: Path) -> list[dict]:
    """List conversations contained inside an official WorkBuddy/CodeBuddy exported ZIP."""
    results: list[dict] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        manifest_map: dict[str, str] = {}
        if "manifest.json" in names:
            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8", errors="replace"))
                for c in manifest.get("conversations", []):
                    if isinstance(c, dict) and c.get("id"):
                        manifest_map[c["id"]] = c.get("name", "")
            except (json.JSONDecodeError, KeyError):
                pass
        for name in names:
            if name.endswith(".jsonl") and "/subagents/" not in name and "\\subagents\\" not in name:
                sid = Path(name).stem
                info = zf.getinfo(name)
                results.append(
                    {
                        "id": sid,
                        "entry": name,
                        "name": manifest_map.get(sid, ""),
                        "file_size": info.file_size,
                    }
                )
    return results

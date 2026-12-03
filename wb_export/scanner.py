"""Discover WorkBuddy, CodeBuddy, Antigravity, and DeepSeek Harness sessions."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import sqlite3
import tempfile
import urllib.parse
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


def default_antigravity_home() -> Path:
    env = os.environ.get("ANTIGRAVITY_HOME")
    return Path(env) if env else (Path.home() / ".gemini" / "antigravity")


def _discover_dsh_home_from_scripts() -> list[Path]:
    """Detect DSH_HOME from known launcher scripts (e.g. start-deepseek-harness.ps1)."""
    found: list[Path] = []
    candidates = [
        Path.home() / "CodeBuddy" / "codex" / "start-deepseek-harness.ps1",
        Path.home() / "Documents" / "deepseek-harness" / "start-deepseek-harness.ps1",
    ]
    for script in candidates:
        if not script.is_file():
            continue
        try:
            text = script.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m_dep = re.search(r"\$deploymentRoot\s*=\s*['\"]([^'\"]+)['\"]", text)
        m_home = re.search(r"\$env:DSH_HOME\s*=\s*['\"]([^'\"]+)['\"]", text)
        if m_home:
            p = Path(m_home.group(1))
            if p.exists() and p not in found:
                found.append(p)
        elif m_dep:
            dep = Path(m_dep.group(1))
            m_join = re.search(
                r"\$env:DSH_HOME\s*=\s*Join-Path\b[^\r\n]*-ChildPath\s*['\"]([^'\"]+)['\"]",
                text,
            )
            sub = m_join.group(1) if m_join else "runtime-home"
            p = dep / sub
            if p.exists() and p not in found:
                found.append(p)
    return found


def default_dsh_homes() -> list[Path]:
    """Default data directories for DeepSeek Harness (excluding DSH-Tavern)."""
    env = os.environ.get("DSH_HOME")
    if env:
        parts = [Path(p.strip()) for p in env.split(os.pathsep) if p.strip()]
        if parts:
            return parts
    paths: list[Path] = []
    for p in [
        *_discover_dsh_home_from_scripts(),
        Path.home() / "CodeBuddy" / "codex" / "deepseek-harness" / "runtime-home",
        Path.home() / ".dsh",
    ]:
        if p not in paths:
            paths.append(p)
    return paths


def default_dsh_tavern_homes() -> list[Path]:
    """Default data directories for DSH-Tavern."""
    env = os.environ.get("DSH_TAVERN_HOME")
    if env:
        parts = [Path(p.strip()) for p in env.split(os.pathsep) if p.strip()]
        if parts:
            return parts
    return [Path.home() / ".dsh-tavern"]


def _parse_iso_to_ms(value: Optional[str]) -> Optional[int]:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s or s.startswith("0001-01-01"):
        return None
    # Normalize Go/RFC3339 nanosecond timestamps to microsecond precision for Python 3.11
    s = s.replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", s)
    if m:
        base, frac, tz = m.groups()
        if frac:
            frac = (frac[:6]).ljust(6, "0")
            s = f"{base}.{frac}{tz}"
        else:
            s = f"{base}{tz}"
    try:
        dt = datetime.datetime.fromisoformat(s)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def _file_uri_to_path(uri: str) -> str:
    s = (uri or "").strip()
    if not s:
        return ""
    if s.startswith("file:///"):
        decoded = urllib.parse.unquote(s[len("file:///"):])
        if len(decoded) >= 2 and decoded[1] == ":":
            return decoded.replace("/", "\\")
        return "/" + decoded
    return s


def _open_sqlite_readonly(db_path: Path) -> tuple[sqlite3.Connection, Optional[tempfile.TemporaryDirectory]]:
    """Open SQLite DB safely in read-only mode, falling back to a temp copy if locked."""
    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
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
        dirs[:] = [d for d in dirs if d not in ("subagents", "tool-results")]
        for fn in files:
            if fn.endswith(".jsonl"):
                p = Path(root) / fn
                sid = p.stem
                if sid not in mapping or p.stat().st_size > mapping[sid].stat().st_size:
                    mapping[sid] = p
    return mapping


def _quick_jsonl_meta(jsonl_path: Path) -> dict:
    """Fast scan of a WorkBuddy/CodeBuddy JSONL file to extract title/cwd/timestamps."""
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


# ---------------------------------------------------------------------------
# 1. WorkBuddy Scanner
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# 2. CodeBuddy Scanner
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# 3. Antigravity Scanner
# ---------------------------------------------------------------------------

def _find_antigravity_transcript(brain_dir: Path, conv_id: str) -> Optional[Path]:
    logs = brain_dir / conv_id / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        p = logs / name
        if p.is_file():
            return p
    return None


def _quick_antigravity_meta(tf: Path) -> tuple[Optional[int], Optional[int], str, str]:
    """Extract first_ts, last_ts, model, and fallback title from an Antigravity transcript."""
    first_ts = None
    last_ts = None
    model = ""
    title = ""
    try:
        with tf.open("r", encoding="utf-8", errors="replace") as fp:
            for idx, line in enumerate(fp):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = _parse_iso_to_ms(obj.get("created_at"))
                if ts is not None:
                    if first_ts is None:
                        first_ts = ts
                    last_ts = ts
                if not model and obj.get("model"):
                    model = str(obj["model"])
                if not title and obj.get("type") == "USER_INPUT":
                    c = str(obj.get("content") or "")
                    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", c, re.DOTALL)
                    raw_u = m.group(1).strip() if m else c.strip()
                    if raw_u:
                        title = raw_u.splitlines()[0][:80]
                if idx > 40 and first_ts and model and title:
                    break
    except OSError:
        pass
    return first_ts, last_ts, model, title


def scan_antigravity(
    home: Optional[Path] = None,
    include_subagents: bool = False,
) -> list[SessionSummary]:
    """Scan local Antigravity conversations from conversation_summaries.db and brain/."""
    base = home or default_antigravity_home()
    brain_dir = base / "brain"
    db_path = base / "conversation_summaries.db"
    sessions: list[SessionSummary] = []
    seen_ids: set[str] = set()

    if db_path.exists():
        conn = None
        tmpdir = None
        try:
            conn, tmpdir = _open_sqlite_readonly(db_path)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
            if cols:
                want = [
                    "conversation_id", "title", "preview", "last_modified_time",
                    "workspace_uris", "status", "agent_name", "parent_conversation_id",
                    "nesting_depth", "last_user_input_time",
                ]
                select_expr = ", ".join(c if c in cols else f"NULL AS {c}" for c in want)
                rows = conn.execute(f"SELECT {select_expr} FROM conversation_summaries").fetchall()
                for row in rows:
                    cid = row["conversation_id"]
                    parent_id = str(row["parent_conversation_id"] or "").strip()
                    nesting = int(row["nesting_depth"] or 0)
                    is_sub = bool(parent_id or nesting > 0)
                    if is_sub and not include_subagents:
                        seen_ids.add(cid)
                        continue
                    tf = _find_antigravity_transcript(brain_dir, cid)
                    if tf is None:
                        seen_ids.add(cid)
                        continue
                    first_ts, last_ts, model, fallback_title = _quick_antigravity_meta(tf)
                    mod_ts = _parse_iso_to_ms(row["last_modified_time"]) or last_ts
                    ws_raw = str(row["workspace_uris"] or "").strip()
                    cwd = ""
                    if ws_raw:
                        # workspace_uris may be JSON array, newline-separated, or comma-separated
                        if ws_raw.startswith("["):
                            try:
                                arr = json.loads(ws_raw)
                                if arr:
                                    cwd = _file_uri_to_path(str(arr[0]))
                            except json.JSONDecodeError:
                                cwd = _file_uri_to_path(ws_raw)
                        else:
                            cwd = _file_uri_to_path(ws_raw.splitlines()[0].split(",")[0])
                    title = str(row["title"] or row["preview"] or "").strip() or fallback_title
                    agent_name = str(row["agent_name"] or "").strip()
                    if is_sub and agent_name and not title:
                        title = f"子 Agent ({agent_name})"
                    sessions.append(
                        SessionSummary(
                            id=cid,
                            source="antigravity",
                            title=title,
                            cwd=cwd,
                            status=str(row["status"] or ""),
                            model=model,
                            expert_id=agent_name,
                            created_at=first_ts or mod_ts,
                            updated_at=mod_ts or first_ts,
                            is_subagent=is_sub,
                            parent_id=parent_id,
                            jsonl_path=str(tf),
                            file_size=tf.stat().st_size,
                        )
                    )
                    seen_ids.add(cid)
        except sqlite3.Error:
            pass
        finally:
            if conn:
                conn.close()
            if tmpdir:
                tmpdir.cleanup()

    # Orphan brain folders not in conversation_summaries.db
    if brain_dir.is_dir():
        for d in brain_dir.iterdir():
            if not d.is_dir() or d.name in seen_ids:
                continue
            tf = _find_antigravity_transcript(brain_dir, d.name)
            if tf is None:
                continue
            first_ts, last_ts, model, fallback_title = _quick_antigravity_meta(tf)
            mtime_ms = int(tf.stat().st_mtime * 1000)
            sessions.append(
                SessionSummary(
                    id=d.name,
                    source="antigravity",
                    title=fallback_title,
                    model=model,
                    created_at=first_ts or mtime_ms,
                    updated_at=last_ts or mtime_ms,
                    jsonl_path=str(tf),
                    file_size=tf.stat().st_size,
                )
            )

    sessions.sort(key=lambda s: s.updated_at or s.created_at or 0, reverse=True)
    return sessions


# ---------------------------------------------------------------------------
# 4. DeepSeek Harness (DSH / DSH-Tavern) Scanner
# ---------------------------------------------------------------------------

def _load_dsh_profile_metadata(profile_root: Path) -> tuple[dict[str, dict], dict[str, dict]]:
    """Load projcache session JSONs and tavern data/index.json under a DSH profile root."""
    projcache_map: dict[str, dict] = {}
    pc_dir = profile_root / "storages" / "session_projcache" / "sessions"
    if pc_dir.is_dir():
        for f in pc_dir.glob("*.json"):
            try:
                projcache_map[f.stem] = json.loads(f.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                pass

    tavern_index: dict[str, dict] = {}
    idx_file = profile_root / "data" / "index.json"
    if idx_file.is_file():
        try:
            idx_data = json.loads(idx_file.read_text(encoding="utf-8", errors="replace"))
            for chat in idx_data.get("chats", []):
                if not isinstance(chat, dict):
                    continue
                sid = chat.get("sessionId")
                if sid:
                    tavern_index[sid] = chat
                bg_sid = chat.get("backgroundSessionId")
                if bg_sid:
                    tavern_index[bg_sid] = {**chat, "_is_bg": True}
        except (OSError, json.JSONDecodeError):
            pass

    return projcache_map, tavern_index


def _scan_dsh_roots(
    roots: list[Path],
    source_name: str,
    include_subagents: bool = False,
) -> list[SessionSummary]:
    """Shared scanner for DeepSeek Harness and DSH-Tavern session trees."""
    sessions: list[SessionSummary] = []
    seen_ids: set[str] = set()

    profile_roots: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        profile_roots.append(root)
        pd = root / "profile-data"
        if pd.is_dir():
            for child in pd.iterdir():
                if child.is_dir():
                    profile_roots.append(child)

    for prof in profile_roots:
        sess_root = prof / "sessions"
        if not sess_root.is_dir():
            continue
        projcache_map, tavern_index = _load_dsh_profile_metadata(prof)

        for sf in sess_root.rglob("session.v*.jsonl*"):
            if not sf.is_file():
                continue
            sid = sf.parent.name
            if sid in seen_ids:
                continue

            title = ""
            cwd = ""
            model = ""
            created_at: Optional[int] = None
            updated_at: Optional[int] = int(sf.stat().st_mtime * 1000)
            expert_id = ""
            is_sub = sid.startswith("background-")
            is_blank = False

            # Enrich from session_projcache
            pc = projcache_map.get(sid)
            if isinstance(pc, dict):
                rec = pc.get("record") or {}
                ident = rec.get("identity") or {}
                if ident.get("cwd"):
                    cwd = str(ident["cwd"])
                if isinstance(ident.get("createdAt"), (int, float)):
                    created_at = int(ident["createdAt"])
                rows = rec.get("rows") or {}

                # Subagent detection (DSH delegated subagents have non-empty subagent.val)
                sub_val = (rows.get("subagent") or {}).get("val")
                if isinstance(sub_val, dict) and sub_val:
                    is_sub = True
                    sub_ident = sub_val.get("identity") if isinstance(sub_val.get("identity"), dict) else {}
                    if sub_ident.get("label"):
                        expert_id = str(sub_ident["label"])

                # Session list metadata (exact sidebar timestamp & blank flag)
                slm = (rows.get("sessionListMetadata") or {}).get("val")
                if isinstance(slm, dict):
                    if slm.get("blank") is True:
                        is_blank = True
                    last_prompt = slm.get("lastPromptAt")
                    if isinstance(last_prompt, (int, float)) and last_prompt > 0:
                        updated_at = int(last_prompt)

                # Last used model
                msel = (rows.get("modelSelection") or {}).get("val")
                if isinstance(msel, dict):
                    lu = msel.get("lastUsed")
                    if isinstance(lu, dict) and lu.get("model"):
                        model = str(lu["model"])

                t_val = (rows.get("title") or {}).get("val")
                if isinstance(t_val, str) and t_val.strip():
                    title = t_val.strip()
                if not title:
                    ti = ((rows.get("titleInput") or {}).get("val") or {}).get("first") or {}
                    if isinstance(ti.get("text"), str) and ti["text"].strip():
                        title = ti["text"].strip().splitlines()[0][:80]

            # Fallback subagent check: in DSH, non-prefixed bare UUIDs (not starting with session-) are delegated subagents
            if not is_sub and not sid.startswith("session-"):
                is_sub = True

            if is_sub and not include_subagents:
                seen_ids.add(sid)
                continue
            if is_blank and not title and sf.stat().st_size < 1024:
                seen_ids.add(sid)
                continue

            # Enrich from tavern index.json (for DSH-Tavern)
            tchat = tavern_index.get(sid)
            if isinstance(tchat, dict):
                card_name = str(tchat.get("cardName") or "").strip()
                chat_title = str(tchat.get("title") or "").strip()
                mode = str(tchat.get("mode") or "").strip()
                if mode and not expert_id:
                    expert_id = f"tavern:{mode}"
                if not title:
                    title = chat_title or card_name
                elif card_name and card_name not in title:
                    title = f"{card_name} — {title}"
                if is_sub and card_name and "后台" not in title:
                    title = f"[后台] {card_name}"
                if created_at is None and isinstance(tchat.get("createdAt"), (int, float)):
                    created_at = int(tchat["createdAt"])
                if isinstance(tchat.get("updatedAt"), (int, float)):
                    updated_at = max(updated_at or 0, int(tchat["updatedAt"]))

            if not cwd:
                ws_dir = sf.parent.parent.name
                if ws_dir.startswith("--") and ws_dir.endswith("--"):
                    cwd = ws_dir.strip("-")

            sessions.append(
                SessionSummary(
                    id=sid,
                    source=source_name,
                    title=title,
                    cwd=cwd,
                    model=model,
                    expert_id=expert_id or ("background" if sid.startswith("background-") else ""),
                    created_at=created_at or updated_at,
                    updated_at=updated_at or created_at,
                    is_subagent=is_sub,
                    jsonl_path=str(sf),
                    file_size=sf.stat().st_size,
                )
            )
            seen_ids.add(sid)

    sessions.sort(key=lambda s: s.updated_at or s.created_at or 0, reverse=True)
    return sessions


def scan_dsh(
    homes: Optional[list[Path]] = None,
    include_subagents: bool = False,
) -> list[SessionSummary]:
    """Scan DeepSeek Harness sessions (DSH_HOME / runtime-home / ~/.dsh)."""
    roots = homes if homes is not None else default_dsh_homes()
    return _scan_dsh_roots(roots, source_name="dsh", include_subagents=include_subagents)


def scan_dsh_tavern(
    homes: Optional[list[Path]] = None,
    include_subagents: bool = False,
) -> list[SessionSummary]:
    """Scan DSH-Tavern sessions (~/.dsh-tavern)."""
    roots = homes if homes is not None else default_dsh_tavern_homes()
    return _scan_dsh_roots(roots, source_name="dsh-tavern", include_subagents=include_subagents)


# ---------------------------------------------------------------------------
# Unified Scanner
# ---------------------------------------------------------------------------

def scan_all(
    source: str = "all",
    workbuddy_home: Optional[Path] = None,
    codebuddy_home: Optional[Path] = None,
    antigravity_home: Optional[Path] = None,
    dsh_homes: Optional[list[Path]] = None,
    dsh_tavern_homes: Optional[list[Path]] = None,
    include_deleted: bool = False,
    include_subagents: bool = False,
    only_with_jsonl: bool = True,
) -> list[SessionSummary]:
    """Scan conversations for workbuddy, codebuddy, antigravity, dsh, dsh-tavern, or all."""
    out: list[SessionSummary] = []
    if source in ("workbuddy", "all"):
        out.extend(scan_workbuddy(workbuddy_home, include_deleted=include_deleted, only_with_jsonl=only_with_jsonl))
    if source in ("codebuddy", "all"):
        out.extend(scan_codebuddy(codebuddy_home, include_deleted=include_deleted, only_with_jsonl=only_with_jsonl))
    if source in ("antigravity", "all"):
        out.extend(scan_antigravity(antigravity_home, include_subagents=include_subagents))
    if source in ("dsh", "all"):
        out.extend(scan_dsh(dsh_homes, include_subagents=include_subagents))
    if source in ("dsh-tavern", "all"):
        out.extend(scan_dsh_tavern(dsh_tavern_homes, include_subagents=include_subagents))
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

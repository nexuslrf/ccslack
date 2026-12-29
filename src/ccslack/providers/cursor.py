"""Cursor Agent CLI provider — ``cursor-agent`` behind the AgentProvider protocol.

Cursor is unlike the other providers in two ways, which shape this module:

  1. **No hooks.** ccslack cannot install a SessionStart hook, so sessions are
     found by *hookless discovery* (:meth:`discover_transcript`): the monitor
     loop scans ``~/.cursor/chats/<md5(cwd)>/<agentId>/store.db`` for the newest
     chat matching a window's working directory.
  2. **SQLite store, not JSONL.** Each chat is a content-addressed SQLite blob
     store (``store.db``): a ``blobs(id, data)`` table where each row is either a
     JSON message (``{role, content, id}``) or a protobuf DAG node (skipped).
     Messages append in ``rowid`` order, so tailing = reading rows with
     ``rowid > last_offset`` — the "offset" carried by the monitor is the last
     rowid, not a byte position. ``supports_incremental_read=False`` routes reads
     through :meth:`read_transcript_file`, which owns the SQLite query.

Message content is a list of typed parts:
  - assistant: ``{type: "text", text}`` / ``{type: "tool-call", toolCallId,
    toolName, args}`` / ``{type: "redacted-reasoning"}`` (skipped)
  - tool:      ``{type: "tool-result", toolCallId, toolName, result}``

WAL note: Cursor writes with WAL, so committed rows land in ``store.db-wal``
before a checkpoint touches ``store.db``. Discovery therefore points
``transcript_path`` at the ``-wal`` file when present (its mtime advances on
every commit, so the monitor's mtime gate fires); reads strip the suffix and
open the base DB read-only.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, ClassVar

from ccslack.expandable_quote import format_expandable_quote
from ccslack.providers._jsonl import JsonlProvider
from ccslack.providers.base import (
    AgentMessage,
    ProviderCapabilities,
    RESUME_ID_RE,
    SessionCandidate,
    SessionStartEvent,
)

# Read-only SQLite connections use a short busy timeout; Cursor holds the
# writer, so a contended read just retries on the next poll.
_SQLITE_TIMEOUT = 1.0
_MAX_TOOL_SUMMARY = 200
_MAX_TOOL_RESULT = 4000
_DISCOVER_MAX_AGE_SECS = 300.0
_WAL_SUFFIXES = ("-wal", "-shm")
_STORE_DB_FD_RE = re.compile(r"/\.cursor/chats/[a-f0-9]+/([a-zA-Z0-9_-]+)/store\.db")


def _cursor_chats_root() -> Path:
    """Root of Cursor's per-project chat stores."""
    return Path.home() / ".cursor" / "chats"


def _project_hash(cwd: str) -> str:
    """Cursor keys chat stores by md5 of the resolved workspace path."""
    resolved = str(Path(cwd).expanduser().resolve())
    return hashlib.md5(resolved.encode(), usedforsecurity=False).hexdigest()


def _base_db_path(file_path: str) -> str:
    """Strip a ``-wal``/``-shm`` suffix to get the base ``store.db`` path."""
    for suffix in _WAL_SUFFIXES:
        if file_path.endswith(suffix):
            return file_path[: -len(suffix)]
    return file_path


def _wal_or_db(store: Path) -> str:
    """Prefer the ``-wal`` sibling for a live mtime; fall back to the DB."""
    wal = store.with_name(store.name + "-wal")
    return str(wal) if wal.exists() else str(store)


def _newest_mtime(agent_dir: Path) -> float:
    """Newest mtime across the store DB and its WAL/SHM sidecars."""
    newest = 0.0
    for name in ("store.db", "store.db-wal", "store.db-shm"):
        try:
            mtime = (agent_dir / name).stat().st_mtime
        except OSError:
            continue
        newest = max(newest, mtime)
    return newest


def _decode_blob(data: bytes) -> dict[str, Any] | None:
    """Decode a blob row into a message dict, or None for DAG/binary blobs."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(obj, dict) and "role" in obj:
        return obj
    return None


def _summarize_tool_args(args: Any) -> str:
    """Short one-line summary of a Cursor tool-call's args."""
    if not isinstance(args, dict):
        return ""
    for key in ("command", "file_path", "path", "query", "pattern", "url"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return value[:_MAX_TOOL_SUMMARY]
    for value in args.values():
        if isinstance(value, str) and value:
            return value[:_MAX_TOOL_SUMMARY]
    return ""


def _assistant_text_parts(content: Any) -> str:
    """Join all visible text parts from an assistant/user content list."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        part.get("text", "")
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    )


def _extract_cursor_resume_id(cmdline: str) -> str:
    """Extract ``--resume <chatId>`` from a cursor-agent command line."""
    import shlex

    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        return ""
    for i, tok in enumerate(tokens):
        if tok == "--resume" and i + 1 < len(tokens):
            val = tokens[i + 1]
            if RESUME_ID_RE.match(val):
                return val
        if tok.startswith("--resume="):
            val = tok[len("--resume=") :]
            if RESUME_ID_RE.match(val):
                return val
    return ""


def _find_store_in_proc_fds(
    pid: int, pattern: re.Pattern[str]
) -> tuple[str, Path] | None:
    """Inspect /proc/<pid>/fd (and descendant processes) for open store.db."""
    from .process_detection import get_descendant_pids

    pids = get_descendant_pids(pid) or [pid]
    for p in pids:
        fd_dir = f"/proc/{p}/fd"
        if not os.path.isdir(fd_dir):
            continue
        try:
            for fd in os.listdir(fd_dir):
                try:
                    target = os.readlink(os.path.join(fd_dir, fd))
                except OSError:
                    continue
                m = pattern.search(target)
                if m:
                    base_store = Path(_base_db_path(target))
                    if base_store.is_file():
                        return m.group(1), base_store
        except OSError:
            continue
    return None


def _clean_user_prompt(text: str) -> str:
    """Clean user prompt text by stripping xml tags and taking first line."""
    cleaned = text.strip()
    if "<user_query>" in cleaned:
        cleaned = cleaned.split("<user_query>", 1)[-1].strip()
    if "</user_query>" in cleaned:
        cleaned = cleaned.split("</user_query>", 1)[0].strip()
    if cleaned.startswith("<user_info>"):
        return ""
    return cleaned.lstrip("\n ").splitlines()[0][:60].strip()


def _summary_from_prompt_history(agent_dir: Path) -> str | None:
    prompt_hist = agent_dir / "prompt_history.json"
    if not prompt_hist.is_file():
        return None
    try:
        prompts = json.loads(prompt_hist.read_text(encoding="utf-8"))
        if isinstance(prompts, list):
            for p in reversed(prompts):
                if isinstance(p, str) and p.strip():
                    line = _clean_user_prompt(p)
                    if line:
                        return line
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _summary_from_meta(agent_dir: Path) -> str | None:
    meta_file = agent_dir / "meta.json"
    if not meta_file.is_file():
        return None
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if isinstance(meta, dict):
            title = meta.get("title")
            if isinstance(title, str) and title.strip():
                return title.strip()[:60]
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _summary_from_store_db(store: Path) -> str | None:
    try:
        con = sqlite3.connect(
            f"file:{store}?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT
        )
        try:
            for row in con.execute("SELECT data FROM blobs ORDER BY rowid LIMIT 15"):
                obj = _decode_blob(row[0])
                if obj and obj.get("role") == "user":
                    text = _assistant_text_parts(obj.get("content"))
                    line = _clean_user_prompt(text)
                    if line:
                        return line
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return None


def _filter_cursor_candidate_chats(
    agent_dirs: list[Path],
    *,
    min_mtime: float,
    age_limit: float,
    now: float,
    skip: frozenset[str],
) -> list[tuple[float, str, Path]]:
    candidates: list[tuple[float, str, Path]] = []
    for agent_dir in agent_dirs:
        if not agent_dir.is_dir() or agent_dir.name in skip:
            continue
        store = agent_dir / "store.db"
        if not store.is_file():
            continue
        mtime = _newest_mtime(agent_dir)
        if min_mtime > 0 and mtime < min_mtime:
            continue
        if age_limit > 0 and now - mtime > age_limit:
            continue
        candidates.append((mtime, agent_dir.name, store))
    return candidates


class CursorProvider(JsonlProvider):
    """AgentProvider implementation for the Cursor Agent CLI (``cursor-agent``)."""

    _CAPS = ProviderCapabilities(
        name="cursor",
        launch_command="cursor-agent",
        supports_hook=False,
        supports_hook_events=False,
        hook_install_managed_by_ccslack=False,
        supports_resume=True,
        supports_continue=True,
        supports_structured_transcript=True,
        # Reads route through read_transcript_file (SQLite), not byte offsets.
        supports_incremental_read=False,
        supports_hookless_discovery=True,
        transcript_format="jsonl",
    )

    _BUILTINS: ClassVar[dict[str, str]] = {}

    def make_launch_args(
        self,
        resume_id: str | None = None,
        use_continue: bool = False,
    ) -> str:
        """Build ``cursor-agent`` args: ``--resume <chatId>`` / ``--continue``."""
        if resume_id:
            if not RESUME_ID_RE.match(resume_id):
                raise ValueError(f"Invalid resume_id: {resume_id!r}")
            return f"--resume {resume_id}"
        if use_continue:
            return "--continue"
        return ""

    def read_transcript_file(
        self, file_path: str, last_offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Read new message blobs from a Cursor ``store.db`` after ``last_offset``.

        ``last_offset`` is the last SQLite rowid seen. Returns the decoded JSON
        message dicts (each tagged with ``__rowid``) plus the new max rowid.
        Non-message (protobuf DAG) rows are skipped but still advance the offset
        so they are not rescanned. Opens the base DB read-only so Cursor's own
        writer is never disturbed.
        """
        db_path = _base_db_path(file_path)
        entries: list[dict[str, Any]] = []
        new_offset = last_offset
        try:
            con = sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT
            )
        except sqlite3.Error:
            return [], last_offset
        try:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT rowid AS rid, data FROM blobs WHERE rowid > ? ORDER BY rowid",
                (last_offset,),
            )
            for row in rows:
                new_offset = row["rid"]
                obj = _decode_blob(row["data"])
                if obj is not None:
                    obj["__rowid"] = row["rid"]
                    entries.append(obj)
        except sqlite3.Error:
            return [], last_offset
        finally:
            con.close()
        return entries, new_offset

    def parse_transcript_entries(
        self,
        entries: list[dict[str, Any]],
        pending_tools: dict[str, Any],
        cwd: str | None = None,  # noqa: ARG002 — protocol signature
    ) -> tuple[list[AgentMessage], dict[str, Any]]:
        """Parse Cursor message blobs into AgentMessages.

        Emits assistant text, tool-call (``tool_use``), and tool-result
        (``tool_result``) messages; skips user/system turns (the user's prompt
        arrived from Slack) and redacted reasoning. Tool ids (``toolCallId``)
        pair a call with its result via ``pending``.
        """
        messages: list[AgentMessage] = []
        pending = dict(pending_tools)
        for entry in entries:
            role = entry.get("role")
            if role == "assistant":
                messages.extend(self._parse_assistant(entry, pending))
            elif role == "tool":
                messages.extend(self._parse_tool(entry, pending))
            elif role == "user":
                content = entry.get("content")
                text = _assistant_text_parts(content)
                cleaned = _clean_user_prompt(text)
                if cleaned:
                    messages.append(
                        AgentMessage(
                            text=cleaned,
                            role="user",
                            content_type="text",
                        )
                    )
        return messages, pending

    @staticmethod
    def _parse_assistant(
        entry: dict[str, Any], pending: dict[str, Any]
    ) -> list[AgentMessage]:
        content = entry.get("content")
        if not isinstance(content, list):
            text = _assistant_text_parts(content)
            return (
                [
                    AgentMessage(
                        text=text,
                        role="assistant",
                        content_type="text",
                        phase="final_answer",
                    )
                ]
                if text
                else []
            )
        has_tool_call = any(
            isinstance(part, dict) and part.get("type") == "tool-call"
            for part in content
        )
        text_phase = "commentary" if has_tool_call else "final_answer"
        out: list[AgentMessage] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text" and part.get("text"):
                out.append(
                    AgentMessage(
                        text=part["text"],
                        role="assistant",
                        content_type="text",
                        phase=text_phase,
                    )
                )
            elif ptype in ("reasoning", "thinking"):
                text = part.get("text", "")
                if isinstance(text, str) and text.strip():
                    out.append(
                        AgentMessage(
                            text=format_expandable_quote(text),
                            role="assistant",
                            content_type="thinking",
                            phase="commentary",
                        )
                    )
            elif ptype == "tool-call":
                tool_id = part.get("toolCallId")
                tool_name = part.get("toolName") or "tool"
                if isinstance(tool_id, str) and tool_id:
                    pending[tool_id] = tool_name
                summary = _summarize_tool_args(part.get("args"))
                text = f"**{tool_name}** `{summary}`" if summary else f"**{tool_name}**"
                out.append(
                    AgentMessage(
                        text=text,
                        role="assistant",
                        content_type="tool_use",
                        tool_use_id=tool_id if isinstance(tool_id, str) else None,
                        tool_name=tool_name,
                    )
                )
        return out

    @staticmethod
    def _parse_tool(
        entry: dict[str, Any], pending: dict[str, Any]
    ) -> list[AgentMessage]:
        content = entry.get("content")
        if not isinstance(content, list):
            return []
        out: list[AgentMessage] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "tool-result":
                continue
            tool_id = part.get("toolCallId")
            tool_name = part.get("toolName") or "tool"
            if isinstance(tool_id, str):
                pending.pop(tool_id, None)
            result = part.get("result")
            if not isinstance(result, str) or not result:
                continue
            out.append(
                AgentMessage(
                    text=result[:_MAX_TOOL_RESULT],
                    role="assistant",
                    content_type="tool_result",
                    tool_use_id=tool_id if isinstance(tool_id, str) else None,
                    tool_name=tool_name,
                )
            )
        return out

    def is_user_transcript_entry(self, entry: dict[str, Any]) -> bool:
        """Cursor user turns carry ``role == "user"``."""
        return entry.get("role") == "user"

    def parse_history_entry(self, entry: dict[str, Any]) -> AgentMessage | None:
        """Parse a stored message for history display (user + assistant text)."""
        role = entry.get("role")
        if role not in ("user", "assistant"):
            return None
        text = _assistant_text_parts(entry.get("content"))
        if not text:
            return None
        return AgentMessage(text=text, role=role, content_type="text")

    def discover_session_for_pane(
        self,
        cwd: str,
        tty: str,
    ) -> SessionStartEvent | None:
        """Attribute a session to the Cursor process running on *tty*.

        Cursor keeps the chat's ``store.db`` / ``store.db-wal`` open while
        the session is active. Inspect ``/proc/<pid>/fd`` first (tracks live
        switches), and fall back to ``--resume <chatId>`` on cmdline during
        startup before the DB is opened.
        """
        from .process_detection import get_foreground_pid, get_process_cmdline

        pid = int(get_foreground_pid(tty) or 0)
        if pid <= 0:
            return None
        found = _find_store_in_proc_fds(pid, _STORE_DB_FD_RE)
        if found:
            session_id, base_store = found
            return SessionStartEvent(
                session_id=session_id,
                cwd=cwd,
                transcript_path=_wal_or_db(base_store),
                window_key="",
            )
        cmdline = get_process_cmdline(pid)
        resume_id = _extract_cursor_resume_id(cmdline) if cmdline else ""
        if resume_id:
            transcript = self.resolve_session_transcript(resume_id, cwd)
            if transcript:
                return SessionStartEvent(
                    session_id=resume_id,
                    cwd=cwd,
                    transcript_path=transcript,
                    window_key="",
                )
        return None

    def resolve_session_transcript(
        self,  # noqa: ARG002 — protocol signature
        session_id: str,
        cwd: str,
    ) -> str | None:
        if not session_id:
            return None
        chats_root = _cursor_chats_root()
        if cwd:
            try:
                resolved_cwd = str(Path(cwd).expanduser().resolve())
                store = (
                    chats_root / _project_hash(resolved_cwd) / session_id / "store.db"
                )
                if store.is_file():
                    return _wal_or_db(store)
            except OSError:
                pass
        if not chats_root.is_dir():
            return None
        try:
            for proj_dir in chats_root.iterdir():
                if not proj_dir.is_dir():
                    continue
                store = proj_dir / session_id / "store.db"
                if store.is_file():
                    return _wal_or_db(store)
        except OSError:
            return None
        return None

    @staticmethod
    def _extract_session_summary(agent_dir: Path, agent_id: str) -> str:
        """Read a short summary from prompt_history.json, meta.json, or store.db."""
        summary = _summary_from_prompt_history(agent_dir)
        if summary:
            return summary
        summary = _summary_from_meta(agent_dir)
        if summary:
            return summary
        store = agent_dir / "store.db"
        if store.is_file():
            summary = _summary_from_store_db(store)
            if summary:
                return summary
        return f"Session {agent_id[:8]}"

    def list_sessions_for_cwd(
        self, cwd: str, limit: int = 6
    ) -> list[SessionCandidate]:
        """List recent Cursor sessions for cwd for the attach picker."""
        try:
            resolved_cwd = str(Path(cwd).expanduser().resolve())
        except OSError:
            return []
        chats_root = _cursor_chats_root() / _project_hash(resolved_cwd)
        if not chats_root.is_dir():
            return []

        candidates: list[tuple[float, str, Path, Path]] = []
        try:
            agent_dirs = list(chats_root.iterdir())
        except OSError:
            return []
        for agent_dir in agent_dirs:
            if not agent_dir.is_dir():
                continue
            store = agent_dir / "store.db"
            if not store.is_file():
                continue
            mtime = _newest_mtime(agent_dir)
            candidates.append((mtime, agent_dir.name, agent_dir, store))

        candidates.sort(key=lambda c: c[0], reverse=True)
        results: list[SessionCandidate] = []
        for mtime, agent_id, agent_dir, store in candidates[:limit]:
            summary = self._extract_session_summary(agent_dir, agent_id)
            results.append(
                SessionCandidate(
                    session_id=agent_id,
                    summary=summary,
                    mtime=mtime,
                    transcript_path=_wal_or_db(store),
                )
            )
        return results

    def discover_transcript(
        self,  # noqa: ARG002 — protocol signature
        cwd: str,
        window_key: str,
        *,
        max_age: float | None = None,
        exclude: frozenset[str] | None = None,
        min_mtime: float = 0.0,
    ) -> SessionStartEvent | None:
        """Find the newest Cursor chat store for ``cwd``.

        Cursor stores chats at ``~/.cursor/chats/<md5(resolved cwd)>/<agentId>/
        store.db``. Returns the most-recently-written chat (by WAL/DB mtime)
        within ``max_age`` seconds, with ``transcript_path`` pointing at the WAL
        sibling when present so the monitor's mtime gate tracks live commits.
        """
        try:
            resolved_cwd = str(Path(cwd).expanduser().resolve())
        except OSError:
            return None
        chats_root = _cursor_chats_root() / _project_hash(resolved_cwd)
        if not chats_root.is_dir():
            return None

        try:
            agent_dirs = list(chats_root.iterdir())
        except OSError:
            return None
        candidates = _filter_cursor_candidate_chats(
            agent_dirs,
            min_mtime=min_mtime,
            age_limit=_DISCOVER_MAX_AGE_SECS if max_age is None else max_age,
            now=time.time(),
            skip=exclude or frozenset(),
        )
        if not candidates:
            return None
        candidates.sort(key=lambda c: c[0], reverse=True)
        mtime, agent_id, store = candidates[0]
        return SessionStartEvent(
            session_id=agent_id,
            cwd=resolved_cwd,
            transcript_path=_wal_or_db(store),
            window_key=window_key,
        )

    def detect_from_pane_title(
        self,
        pane_current_command: str,  # noqa: ARG002 — protocol signature
        pane_title: str,  # noqa: ARG002 — protocol signature
    ) -> bool:
        # cursor-agent is detected by its command basename, not pane title.
        return False


# Re-exported for the discovery poller + tests without importing the class.
project_hash = _project_hash
cursor_chats_root = _cursor_chats_root

__all__ = ["CursorProvider", "cursor_chats_root", "project_hash"]

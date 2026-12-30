"""`/ccslack resume [session-id]` — resume a past session for this channel's cwd.

Supports every resumable provider (Claude, Codex, Cursor, Pi). With no
argument, presents the most recent sessions as ephemeral Block Kit buttons;
picking one (or passing an explicit session id) respawns the tmux window
through ``recovery.restore_in_channel`` with provider-correct resume flags and
session_map pre-registration.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import structlog
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from slack_sdk.errors import SlackApiError

from ..config import config
from ..providers import get_provider_for_window
from ..session import session_manager
from ..thread_router import thread_router
from ..utils import read_session_metadata_from_jsonl

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

logger = structlog.get_logger()

_MAX_SESSIONS = 6


@dataclass
class _SessionEntry:
    session_id: str
    summary: str
    mtime: float = 0.0
    transcript_path: str = ""


def scan_sessions_for_cwd(cwd: str) -> list[_SessionEntry]:
    """Return up to ``_MAX_SESSIONS`` past sessions for ``cwd`` (most recent first)."""
    if not config.claude_projects_path.exists() or not cwd:
        return []
    try:
        resolved_cwd = str(Path(cwd).resolve())
    except OSError:
        return []

    candidates: list[tuple[float, _SessionEntry]] = []
    seen_ids: set[str] = set()
    for project_dir in config.claude_projects_path.iterdir():
        if not project_dir.is_dir():
            continue
        index_file = project_dir / "sessions-index.json"
        if index_file.exists():
            _scan_index(index_file, resolved_cwd, seen_ids, candidates)
        _scan_bare_jsonls(project_dir, resolved_cwd, seen_ids, candidates)

    candidates.sort(key=lambda c: c[0], reverse=True)
    return [entry for _, entry in candidates[:_MAX_SESSIONS]]


def _scan_index(
    index_file: Path,
    resolved_cwd: str,
    seen_ids: set[str],
    candidates: list[tuple[float, _SessionEntry]],
) -> None:
    try:
        data = json.loads(index_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    original_path = data.get("originalPath", "")
    for entry in data.get("entries", []):
        session_id = entry.get("sessionId", "")
        full_path = entry.get("fullPath", "")
        project_path = entry.get("projectPath", original_path)
        if not session_id or not full_path or session_id in seen_ids:
            continue
        try:
            norm_pp = str(Path(project_path).resolve())
        except OSError:
            norm_pp = project_path
        if norm_pp != resolved_cwd:
            continue
        file_path = Path(full_path)
        if not file_path.exists():
            continue
        try:
            mtime = file_path.stat().st_mtime
        except OSError:
            mtime = 0.0
        summary = (
            entry.get("summary", "") or entry.get("firstPrompt", "") or session_id[:12]
        )
        seen_ids.add(session_id)
        candidates.append((mtime, _SessionEntry(session_id, summary, mtime)))


def _scan_bare_jsonls(
    project_dir: Path,
    resolved_cwd: str,
    seen_ids: set[str],
    candidates: list[tuple[float, _SessionEntry]],
) -> None:
    try:
        jsonl_iter = list(project_dir.glob("*.jsonl"))
    except OSError:
        return
    for jsonl_file in jsonl_iter:
        session_id = jsonl_file.stem
        if session_id in seen_ids:
            continue
        file_cwd, summary = read_session_metadata_from_jsonl(jsonl_file)
        if not file_cwd:
            continue
        try:
            norm_cwd = str(Path(file_cwd).resolve())
        except OSError:
            norm_cwd = file_cwd
        if norm_cwd != resolved_cwd:
            continue
        try:
            mtime = jsonl_file.stat().st_mtime
        except OSError:
            mtime = 0.0
        seen_ids.add(session_id)
        candidates.append(
            (mtime, _SessionEntry(session_id, summary or session_id[:12], mtime))
        )


def _worktree_tag(transcript_path: str) -> str:
    """Extract a short worktree tag from a Claude worktree transcript path, if any."""
    if not transcript_path:
        return ""
    marker = "-.claude-worktrees-"
    idx = transcript_path.find(marker)
    if idx == -1:
        return ""
    rest = transcript_path[idx + len(marker) :]
    name = rest.split("/", 1)[0].strip()
    return f"[wt:{name[:14]}] " if name else ""


def format_session_button_label(
    session_id: str,
    summary: str,
    mtime: float = 0.0,
    *,
    current_session_id: str = "",
    transcript_path: str = "",
    now: float | None = None,
) -> str:
    """Format a Slack picker button label (<= 75 chars) with age & badges."""
    from .debug import format_relative_age

    prefix = "★ " if current_session_id and session_id == current_session_id else ""
    age = format_relative_age(mtime, now=now)
    age_part = f"{age} · " if age else ""
    wt_part = _worktree_tag(transcript_path)
    body = summary.strip().replace("\n", " ") or session_id[:12]
    head = f"{prefix}{age_part}{wt_part}"
    budget = max(12, 75 - len(head))
    if len(body) > budget:
        body = body[: budget - 1].rstrip() + "…"
    return f"{head}{body}"[:75]


def _label_for(entry: _SessionEntry, *, current_session_id: str = "") -> str:
    return format_session_button_label(
        entry.session_id,
        entry.summary,
        entry.mtime,
        current_session_id=current_session_id,
        transcript_path=entry.transcript_path,
    )


def _list_resumable_sessions(provider_name: str, cwd: str) -> list[_SessionEntry]:
    """List recent resumable sessions for *provider_name* and *cwd*."""
    provider = get_provider_for_window("", provider_name=provider_name)
    candidates = provider.list_sessions_for_cwd(cwd, _MAX_SESSIONS)
    if candidates:
        return [
            _SessionEntry(c.session_id, c.summary, c.mtime, c.transcript_path)
            for c in candidates[:_MAX_SESSIONS]
        ]
    if provider_name == "claude":
        return scan_sessions_for_cwd(cwd)
    return []


async def handle_resume(
    client,  # noqa: ANN001
    channel_id: str,
    user_id: str,
    args: list[str] | None = None,
) -> None:
    """``/ccslack resume [session-id]`` — list or directly resume past sessions."""
    window_id = thread_router.get_window_for_channel(channel_id)
    if window_id is None:
        await _ephemeral(client, channel_id, user_id, "ccslack: not a session channel.")
        return
    view = session_manager.view_window(window_id)
    cwd = (view.cwd if view else "") or ""
    if not cwd:
        await _ephemeral(
            client,
            channel_id,
            user_id,
            "ccslack: no remembered cwd for this session.",
        )
        return
    provider_name = (view.provider_name if view else "") or config.provider_name
    provider = get_provider_for_window(window_id, provider_name=provider_name)
    if not provider.capabilities.supports_resume:
        await _ephemeral(
            client,
            channel_id,
            user_id,
            f"ccslack: `{provider_name}` does not support session resume.",
        )
        return

    if args and args[0].strip():
        await _do_resume(client, channel_id, user_id, window_id, args[0].strip())
        return

    sessions = await asyncio.to_thread(_list_resumable_sessions, provider_name, cwd)
    if not sessions:
        await _ephemeral(
            client,
            channel_id,
            user_id,
            f"ccslack: no past `{provider_name}` sessions found in `{cwd}`.",
        )
        return

    current_sid = (view.session_id if view else "") or ""
    elements: list[dict[str, Any]] = []
    for entry in sessions:
        elements.append(
            {
                "type": "button",
                "action_id": f"ccslack_resume_pick:{entry.session_id}",
                "text": {
                    "type": "plain_text",
                    "text": _label_for(entry, current_session_id=current_sid)[:75],
                },
                "value": window_id,
            }
        )
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f":rewind: Pick a `{provider_name}` session to resume in <#{channel_id}>."
                ),
            },
        },
        # Up to 25 elements per actions block — well under for 6 entries.
        {"type": "actions", "elements": elements},
    ]
    await _ephemeral(
        client,
        channel_id,
        user_id,
        f"Resume picker — {len(sessions)} session(s)",
        blocks=blocks,
    )


def register(app: AsyncApp) -> None:
    import re as _re

    @app.action(_re.compile(r"^ccslack_resume_pick:.+$"))
    async def on_pick(ack, body, client) -> None:  # noqa: ANN001
        await ack()
        user_id = body.get("user", {}).get("id", "")
        channel_id = body.get("channel", {}).get("id", "")
        from .auth import is_authorized

        if not is_authorized(user_id, channel_id) or not channel_id:
            return

        action_id = ""
        window_id = ""
        for action in body.get("actions", []) or []:
            aid = action.get("action_id", "")
            if aid.startswith("ccslack_resume_pick:"):
                action_id = aid
                window_id = action.get("value", "")
                break
        if not action_id or not window_id:
            return
        session_id = action_id.split(":", 1)[1]
        await _do_resume(client, channel_id, user_id, window_id, session_id)


async def _do_resume(
    client,  # noqa: ANN001
    channel_id: str,
    user_id: str,
    old_window_id: str,
    session_id: str,
) -> None:
    """Respawn the channel's tmux window with provider-correct resume args."""
    view = session_manager.view_window(old_window_id)
    if view is None or not view.cwd:
        await _ephemeral(
            client, channel_id, user_id, "ccslack: lost the original cwd; can't resume."
        )
        return
    provider_name = view.provider_name or config.provider_name
    provider = get_provider_for_window(old_window_id, provider_name=provider_name)
    if not provider.capabilities.supports_resume:
        await _ephemeral(
            client,
            channel_id,
            user_id,
            f"ccslack: `{provider_name}` does not support session resume.",
        )
        return
    try:
        provider.make_launch_args(resume_id=session_id)
    except ValueError as exc:
        await _ephemeral(client, channel_id, user_id, f"ccslack: {exc}")
        return

    from .recovery import restore_in_channel

    display_name = thread_router.get_display_name(old_window_id)
    new_window_id = await restore_in_channel(
        client,
        channel_id,
        provider=provider_name,
        cwd=view.cwd,
        session_id=session_id,
        mode="resume",
        old_window_id=old_window_id,
        window_name=display_name,
        announce=False,
    )
    if not new_window_id:
        await _ephemeral(
            client, channel_id, user_id, "ccslack: resume failed (check logs)."
        )
        return

    await _ephemeral(
        client,
        channel_id,
        user_id,
        f":rewind: resumed `{provider_name}` session `{session_id[:12]}…` "
        f"in tmux `{new_window_id}`",
    )


async def _ephemeral(
    client,  # noqa: ANN001
    channel_id: str,
    user_id: str,
    text: str,
    *,
    blocks: list[dict[str, Any]] | None = None,
) -> None:
    payload: dict[str, Any] = {"channel": channel_id, "user": user_id, "text": text}
    if blocks is not None:
        payload["blocks"] = blocks
    with contextlib.suppress(SlackApiError):
        await client.chat_postEphemeral(**payload)


__all__ = ["handle_resume", "register", "scan_sessions_for_cwd"]

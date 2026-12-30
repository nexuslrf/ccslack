"""`/ccslack attach [list]` — bind a channel to a running tmux agent session.

Supports direct process-tree attribution (pane TTY -> agent process -> active
session), unclaimed cwd fallback, and an interactive ephemeral picker
(``/ccslack attach list``) with relative ages and current/worktree badges.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from typing import Any

import structlog
from slack_sdk.errors import SlackApiError

from ..config import config
from ..session import session_manager
from ..thread_router import thread_router
from ..tmux_manager import tmux_manager
from ..window_state_store import window_store

logger = structlog.get_logger()


async def _post_ephemeral(client_method: Any, **kwargs: Any) -> None:
    with contextlib.suppress(SlackApiError):
        await client_method(**kwargs)


async def _detect_pane_provider(pane_cmd: str, pane_tty: str) -> str:
    from ..providers import detect_provider_from_command

    provider_name = detect_provider_from_command(pane_cmd)
    if not provider_name and pane_tty:
        from ..providers.process_detection import detect_provider_from_tty

        detected = await detect_provider_from_tty(pane_tty)
        if detected and detected != "shell":
            return detected
    return provider_name or ""


async def _discover_attach_event(
    provider: Any, window_id: str, cwd: str, pane_tty: str
) -> Any:
    if pane_tty and hasattr(provider, "discover_session_for_pane"):
        event = await asyncio.to_thread(
            provider.discover_session_for_pane, cwd, pane_tty
        )
        if event is not None:
            return event
    claimed_by_others = frozenset(
        ws.session_id
        for other_wid, ws in window_store.window_states.items()
        if other_wid != window_id
        and ws.session_id
        and thread_router.has_window(other_wid)
    )
    return await asyncio.to_thread(
        provider.discover_transcript,
        cwd,
        window_id,
        max_age=0,
        exclude=claimed_by_others,
    )


async def _handle_attach(
    client,  # noqa: ANN001
    channel_id: str,
    user_id: str,
    args: list[str] | None = None,
) -> None:
    """``/ccslack attach [list]`` — detect the bound tmux pane's agent session."""
    from .auth import is_authorized

    if not is_authorized(user_id, channel_id):
        return

    from ..providers import get_provider_for_window
    from ..session_map import session_map_sync

    window_id = thread_router.get_window_for_channel(channel_id)
    if window_id is None:
        await _post_ephemeral(
            client.chat_postEphemeral,
            channel=channel_id,
            user=user_id,
            text=(
                "ccslack: this channel isn't bound to a tmux window. "
                f"Use `{config.slash_command} here <dir> [provider]` first."
            ),
        )
        return

    window = await tmux_manager.find_window_by_id(window_id)
    if window is None:
        await _post_ephemeral(
            client.chat_postEphemeral,
            channel=channel_id,
            user=user_id,
            text=(
                f"ccslack: tmux window `{window_id}` is gone. "
                f"Use `{config.slash_command} restore` to respawn it."
            ),
        )
        return

    cwd = window.cwd or ""
    pane_cmd = window.pane_current_command or ""
    pane_tty = getattr(window, "pane_tty", "") or ""
    provider_name = await _detect_pane_provider(pane_cmd, pane_tty)

    wants_list = bool(args) and args[0].lower() in ("list", "pick", "ls")
    if wants_list:
        if not provider_name:
            provider_name = _attach_state_provider(window_id)
        await _post_attach_picker(
            client, channel_id, user_id, window_id, provider_name or "", cwd
        )
        return

    if not provider_name:
        await _post_ephemeral(
            client.chat_postEphemeral,
            channel=channel_id,
            user=user_id,
            text=(
                f"ccslack: couldn't detect an agent in `{window_id}` "
                f"(running `{pane_cmd or 'nothing'}`). "
                "Make sure the agent CLI is running in the pane."
            ),
        )
        return

    provider = get_provider_for_window(window_id, provider_name=provider_name)
    if not provider.capabilities.supports_hookless_discovery:
        await _post_ephemeral(
            client.chat_postEphemeral,
            channel=channel_id,
            user=user_id,
            text=(
                f"ccslack: `{provider_name}` doesn't support session discovery. "
                "Use `/ccslack resume` or `/ccslack restore` instead."
            ),
        )
        return

    event = await _discover_attach_event(provider, window_id, cwd, pane_tty)
    if event is None:
        await _post_ephemeral(
            client.chat_postEphemeral,
            channel=channel_id,
            user=user_id,
            text=(
                f"ccslack: no active `{provider_name}` session found in `{cwd}`. "
                "Start the agent first, then re-run `/ccslack attach`."
            ),
        )
        return

    session_map_sync.register_hookless_session(
        window_id,
        event.session_id,
        event.cwd,
        event.transcript_path,
        provider_name,
    )
    try:
        await asyncio.to_thread(
            session_map_sync.write_hookless_session_map,
            window_id,
            event.session_id,
            event.cwd,
            event.transcript_path,
            provider_name,
        )
    except OSError:
        logger.exception("attach: failed to write session_map for %s", window_id)

    session_manager.set_window_provider(window_id, provider_name, cwd=event.cwd)
    await _post_ephemeral(
        client.chat_postEphemeral,
        channel=channel_id,
        user=user_id,
        text=(
            f":link: Attached `{provider_name}` session `{event.session_id[:12]}…` "
            f"in `{event.cwd}` (tmux `{window_id}`)."
        ),
    )


def _attach_state_provider(window_id: str) -> str:
    """Best-effort provider name from the window's persisted state."""
    view = session_manager.view_window(window_id)
    return (view.provider_name if view else "") or ""


async def _post_attach_picker(
    client,  # noqa: ANN001
    channel_id: str,
    user_id: str,
    window_id: str,
    provider_name: str,
    cwd: str,
) -> None:
    """Ephemeral session picker for /ccslack attach list."""
    from ..providers import get_provider_for_window
    from ..providers.base import SessionCandidate
    from .resume import format_session_button_label

    candidates: list[SessionCandidate] = []
    if provider_name:
        provider = get_provider_for_window(window_id, provider_name=provider_name)
        candidates = await asyncio.to_thread(provider.list_sessions_for_cwd, cwd, 6)
    if not candidates:
        await _post_ephemeral(
            client.chat_postEphemeral,
            channel=channel_id,
            user=user_id,
            text=(
                f"ccslack: no recent sessions found in `{cwd}`"
                + (f" for `{provider_name}`" if provider_name else "")
                + ". Start the agent first, then re-run attach."
            ),
        )
        return

    view = session_manager.view_window(window_id)
    current_sid = (view.session_id if view else "") or ""
    elements: list[dict[str, Any]] = []
    for cand in candidates:
        label = format_session_button_label(
            cand.session_id,
            cand.summary,
            cand.mtime,
            current_session_id=current_sid,
            transcript_path=cand.transcript_path,
        )
        elements.append(
            {
                "type": "button",
                "action_id": f"ccslack_attach_pick:{cand.session_id}",
                "text": {"type": "plain_text", "text": label[:75]},
                "value": window_id,
            }
        )
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f":link: Pick a session to attach in <#{channel_id}> "
                    f"({len(candidates)} recent in `{cwd}`)."
                ),
            },
        },
        {"type": "actions", "elements": elements},
    ]
    await _post_ephemeral(
        client.chat_postEphemeral,
        channel=channel_id,
        user=user_id,
        text=f"Attach picker — {len(candidates)} session(s)",
        blocks=blocks,
    )


def _register_attach_pick_action(app) -> None:  # noqa: ANN001
    """Wire the ccslack_attach_pick:<session_id> picker buttons."""

    @app.action(re.compile(r"^ccslack_attach_pick:.+$"))
    async def on_attach_pick(ack, body, client) -> None:  # noqa: ANN001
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
            if aid.startswith("ccslack_attach_pick:"):
                action_id = aid
                window_id = action.get("value", "")
                break
        if not action_id or not window_id:
            return
        session_id = action_id.split(":", 1)[1]

        from ..providers import get_provider_for_window
        from ..session_map import session_map_sync

        live = await tmux_manager.find_window_by_id(window_id)
        view = session_manager.view_window(window_id)
        cwd = ((live.cwd if live else "") or (view.cwd if view else "")) or ""
        provider_name = (view.provider_name if view else "") or ""
        if not provider_name and live is not None:
            from ..providers import detect_provider_from_command

            provider_name = detect_provider_from_command(
                live.pane_current_command or ""
            )
        provider = get_provider_for_window(window_id, provider_name=provider_name)
        transcript = await asyncio.to_thread(
            provider.resolve_session_transcript, session_id, cwd
        )
        if not transcript:
            await _post_ephemeral(
                client.chat_postEphemeral,
                channel=channel_id,
                user=user_id,
                text=f"ccslack: couldn't resolve session `{session_id[:12]}…`.",
            )
            return
        session_map_sync.register_hookless_session(
            window_id, session_id, cwd, transcript, provider_name
        )
        try:
            await asyncio.to_thread(
                session_map_sync.write_hookless_session_map,
                window_id,
                session_id,
                cwd,
                transcript,
                provider_name,
            )
        except OSError:
            logger.exception("attach pick: session_map write failed for %s", window_id)
        window_store.clear_session_switch_pending(window_id)
        if provider_name:
            session_manager.set_window_provider(window_id, provider_name, cwd=cwd)
        await _post_ephemeral(
            client.chat_postEphemeral,
            channel=channel_id,
            user=user_id,
            text=(
                f":link: Attached `{provider_name}` session "
                f"`{session_id[:12]}…` (tmux `{window_id}`)."
            ),
        )


__all__ = [
    "_attach_state_provider",
    "_handle_attach",
    "_post_attach_picker",
    "_register_attach_pick_action",
]

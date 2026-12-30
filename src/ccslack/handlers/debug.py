"""`/ccslack debug` (alias `doctor`) — per-channel diagnostic card.

Reports a compact, read-only snapshot of a bound channel's live state:
tmux window & foreground process, provider detection, session_map alignment,
transcript file size vs monitor byte/rowid offset, active turn thread,
hang-clock timer, open toolbar, and concrete health warnings.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slack_sdk.errors import SlackApiError

from ..config import config
from ..providers import detect_provider_from_command, get_provider_for_window
from ..providers.process_detection import (
    detect_provider_from_tty,
    get_foreground_pid,
    get_process_cmdline,
    get_process_start_time,
)
from ..session import session_manager
from ..thread_router import thread_router
from ..tmux_manager import tmux_manager
from ..window_query import (
    get_echo_user_input,
    is_commentary_hidden,
    is_tool_threading_enabled,
    resolved_toolcall_detail,
)
from ..window_state_store import window_store


_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600
_SECONDS_PER_DAY = 86400
_BYTES_PER_KB = 1024
_BYTES_PER_MB = 1024 * 1024
_CMD_PREVIEW_MAX = 90


def format_relative_age(timestamp: float, *, now: float | None = None) -> str:
    """Format a Unix timestamp as a compact relative age (e.g. '5m ago')."""
    if timestamp <= 0:
        return ""
    ref = time.time() if now is None else now
    delta = max(0.0, ref - timestamp)
    if delta < _SECONDS_PER_MINUTE:
        return "just now"
    if delta < _SECONDS_PER_HOUR:
        return f"{int(delta // _SECONDS_PER_MINUTE)}m ago"
    if delta < _SECONDS_PER_DAY:
        return f"{int(delta // _SECONDS_PER_HOUR)}h ago"
    return f"{int(delta // _SECONDS_PER_DAY)}d ago"


def format_duration(seconds: float) -> str:
    """Format an elapsed duration in seconds compactly (e.g. '2m 15s')."""
    secs = max(0, int(seconds))
    if secs < _SECONDS_PER_MINUTE:
        return f"{secs}s"
    mins, rem = divmod(secs, _SECONDS_PER_MINUTE)
    if mins < _SECONDS_PER_MINUTE:
        return f"{mins}m {rem}s"
    hours, mins = divmod(mins, _SECONDS_PER_MINUTE)
    return f"{hours}h {mins}m"


def _format_bytes(size: int) -> str:
    if size < _BYTES_PER_KB:
        return f"{size} B"
    if size < _BYTES_PER_MB:
        return f"{size / _BYTES_PER_KB:.1f} KB"
    return f"{size / _BYTES_PER_MB:.1f} MB"


@dataclass
class ChannelDiagnostics:
    """Point-in-time diagnostic snapshot for a bound channel."""

    channel_id: str
    window_id: str
    display_name: str
    cwd: str
    configured_provider: str
    detected_provider: str = ""
    tmux_alive: bool = False
    pane_command: str = ""
    pane_tty: str = ""
    fg_pid: int | None = None
    fg_cmdline: str = ""
    proc_uptime: str = ""
    pane_session_id: str = ""
    state_session_id: str = ""
    map_session_id: str = ""
    map_present: bool = False
    transcript_path: str = ""
    transcript_exists: bool = False
    transcript_size: int = 0
    transcript_age: str = ""
    monitor_offset: int | None = None
    incremental_read: bool = True
    settings_line: str = ""
    turn_summary: str = "idle"
    hang_summary: str = "inactive"
    toolbar_summary: str = "closed"
    warnings: list[str] = field(default_factory=list)


def _read_session_map_entry(window_id: str) -> dict[str, Any] | None:
    path = config.session_map_file
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    key = f"{config.tmux_session_name}:{window_id}"
    entry = data.get(key)
    return entry if isinstance(entry, dict) else None


def _read_monitor_offset(session_id: str) -> int | None:
    if not session_id:
        return None
    path = config.monitor_state_file
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    tracked = data.get("tracked_sessions") if isinstance(data, dict) else None
    if not isinstance(tracked, dict):
        return None
    entry = tracked.get(session_id)
    if not isinstance(entry, dict):
        return None
    offset = entry.get("last_byte_offset")
    return int(offset) if isinstance(offset, int) else None


def _inspect_process(
    pane_tty: str, provider_name: str, cwd: str
) -> tuple[int | None, str, str, str]:
    if not pane_tty:
        return None, "", "", ""
    pid = get_foreground_pid(pane_tty)
    if pid is None:
        return None, "", "", ""
    cmdline = (get_process_cmdline(pid) or "").strip()
    start_ts = get_process_start_time(pid)
    uptime = format_duration(time.time() - start_ts) if start_ts and start_ts > 0 else ""
    pane_sid = ""
    if provider_name and cwd:
        provider = get_provider_for_window("", provider_name=provider_name)
        if hasattr(provider, "discover_session_for_pane"):
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                event = provider.discover_session_for_pane(cwd, pane_tty)
                if event is not None:
                    pane_sid = event.session_id
    return pid, cmdline, uptime, pane_sid


def _inspect_transcript(path_str: str) -> tuple[bool, int, str]:
    if not path_str:
        return False, 0, ""
    p = Path(path_str)
    try:
        st = p.stat()
    except OSError:
        return False, 0, ""
    return True, st.st_size, format_relative_age(st.st_mtime)


def _summarize_pipeline_state(
    channel_id: str, window_id: str
) -> tuple[str, str, str, str]:
    from .messaging_pipeline.turn_threads import _turns
    from .polling.coordinator import _auto_toolbar
    from .toolbar import _active_toolbars

    state = window_store.window_states.get(window_id)
    settings = (
        f"toolcalls=`{resolved_toolcall_detail(window_id)}` · "
        f"echo=`{'on' if get_echo_user_input(window_id) else 'off'}` · "
        f"commentary=`{'off' if is_commentary_hidden(window_id) else 'on'}` · "
        f"threads=`{'on' if is_tool_threading_enabled(window_id) else 'off'}`"
    )
    if state and state.session_switch_from:
        settings += f" · switch_pending=`{state.session_switch_from[:8]}…`"

    turn = _turns.get(channel_id)
    if turn is None:
        turn_str = "idle"
    else:
        age = format_duration(time.monotonic() - turn.started_at)
        turn_str = f"active ({turn.tool_count} tools, {age}, ts `{turn.parent_ts}`)"

    hang = _auto_toolbar.get(window_id)
    if hang is None:
        hang_str = "inactive"
    else:
        prompt_sent, opened, notified = hang
        elapsed = format_duration(time.monotonic() - prompt_sent)
        flags = []
        if opened:
            flags.append("toolbar_opened")
        if notified:
            flags.append("hang_notified")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        hang_str = f"running ({elapsed}{suffix})"

    open_ts = [
        ts for ts, sess in _active_toolbars.items() if sess.channel_id == channel_id
    ]
    persisted_ts = state.toolbar_message_ts if state else ""
    if open_ts:
        toolbar_str = f"open ({', '.join(f'`{t}`' for t in open_ts)})"
    elif persisted_ts:
        toolbar_str = f"persisted-only (`{persisted_ts}`)"
    else:
        toolbar_str = "closed"

    return settings, turn_str, hang_str, toolbar_str


def _collect_warnings(diag: ChannelDiagnostics) -> list[str]:
    warnings: list[str] = []
    if not diag.tmux_alive:
        warnings.append(
            f"tmux window `{diag.window_id}` is missing — run `{config.slash_command} restore`"
        )
    if diag.detected_provider and diag.detected_provider != diag.configured_provider:
        warnings.append(
            f"detected provider `{diag.detected_provider}` differs from configured `{diag.configured_provider}`"
        )
    if not diag.map_present:
        warnings.append(
            f"`session_map.json` has no entry for `{diag.window_id}` — run `{config.slash_command} attach`"
        )
    elif (
        diag.state_session_id
        and diag.map_session_id
        and diag.state_session_id != diag.map_session_id
    ):
        warnings.append(
            f"state session `{diag.state_session_id[:10]}` ≠ map session `{diag.map_session_id[:10]}`"
        )
    if (
        diag.pane_session_id
        and diag.state_session_id
        and diag.pane_session_id != diag.state_session_id
    ):
        warnings.append(
            f"pane process points to `{diag.pane_session_id[:12]}…` (bound to `{diag.state_session_id[:12]}…`) — run `{config.slash_command} attach`"
        )
    if diag.transcript_path and not diag.transcript_exists:
        warnings.append("transcript file does not exist on disk")
    elif (
        diag.incremental_read
        and diag.transcript_exists
        and diag.monitor_offset is not None
        and diag.transcript_size > diag.monitor_offset + 4096
    ):
        lag = diag.transcript_size - diag.monitor_offset
        warnings.append(f"unread transcript lag: {_format_bytes(lag)}")
    return warnings


async def gather_channel_diagnostics(
    channel_id: str, window_id: str
) -> ChannelDiagnostics:
    """Collect a full point-in-time diagnostic snapshot for *channel_id* / *window_id*."""
    view = session_manager.view_window(window_id)
    configured_provider = (view.provider_name if view else "") or config.provider_name
    display_name = thread_router.get_display_name(window_id)
    window = await tmux_manager.find_window_by_id(window_id)
    cwd = (window.cwd if window and window.cwd else "") or (view.cwd if view else "")
    pane_cmd = (window.pane_current_command if window else "") or ""
    pane_tty = (getattr(window, "pane_tty", "") if window else "") or ""

    detected = detect_provider_from_command(pane_cmd) if window else ""
    if not detected and pane_tty:
        tty_provider = await detect_provider_from_tty(pane_tty)
        if tty_provider and tty_provider != "shell":
            detected = tty_provider

    effective_provider = detected or configured_provider
    provider_obj = get_provider_for_window(window_id, provider_name=effective_provider)

    pid, cmdline, uptime, pane_sid = await asyncio.to_thread(
        _inspect_process, pane_tty, effective_provider, cwd
    )
    map_entry = await asyncio.to_thread(_read_session_map_entry, window_id)
    state_sid = (view.session_id if view else "") or ""
    map_sid = str(map_entry.get("session_id", "")) if map_entry else ""
    active_sid = map_sid or state_sid
    transcript_path = (
        str(map_entry.get("transcript_path", "")) if map_entry else ""
    ) or (str(view.transcript_path) if view and view.transcript_path else "")

    t_exists, t_size, t_age = await asyncio.to_thread(
        _inspect_transcript, transcript_path
    )
    offset = await asyncio.to_thread(_read_monitor_offset, active_sid)
    settings_line, turn_str, hang_str, toolbar_str = _summarize_pipeline_state(
        channel_id, window_id
    )

    diag = ChannelDiagnostics(
        channel_id=channel_id,
        window_id=window_id,
        display_name=display_name,
        cwd=cwd,
        configured_provider=configured_provider,
        detected_provider=detected,
        tmux_alive=window is not None,
        pane_command=pane_cmd,
        pane_tty=pane_tty,
        fg_pid=pid,
        fg_cmdline=cmdline,
        proc_uptime=uptime,
        pane_session_id=pane_sid,
        state_session_id=state_sid,
        map_session_id=map_sid,
        map_present=map_entry is not None,
        transcript_path=transcript_path,
        transcript_exists=t_exists,
        transcript_size=t_size,
        transcript_age=t_age,
        monitor_offset=offset,
        incremental_read=provider_obj.capabilities.supports_incremental_read,
        settings_line=settings_line,
        turn_summary=turn_str,
        hang_summary=hang_str,
        toolbar_summary=toolbar_str,
    )
    diag.warnings = _collect_warnings(diag)
    return diag


def format_diagnostics_blocks(diag: ChannelDiagnostics) -> tuple[list[dict[str, Any]], str]:
    """Render :class:`ChannelDiagnostics` into ephemeral Slack Block Kit blocks."""
    status_icon = ":white_check_mark:" if not diag.warnings else ":warning:"
    tmux_line = (
        f"alive (`{diag.pane_command or '?'}` on `{diag.pane_tty or '?'}`)"
        if diag.tmux_alive
        else "*missing*"
    )
    provider_line = f"`{diag.configured_provider}`"
    if diag.detected_provider and diag.detected_provider != diag.configured_provider:
        provider_line += f" (live: `{diag.detected_provider}`)"

    if diag.fg_pid is not None:
        cmd_preview = diag.fg_cmdline[:_CMD_PREVIEW_MAX] + (
            "…" if len(diag.fg_cmdline) > _CMD_PREVIEW_MAX else ""
        )
        up = f", up {diag.proc_uptime}" if diag.proc_uptime else ""
        proc_line = f"PID `{diag.fg_pid}`{up} · `{cmd_preview or '?'}`"
    else:
        proc_line = "_none_"

    sid_line = f"`{diag.state_session_id or 'none'}`"
    map_line = (
        f"`{diag.map_session_id or 'empty'}`"
        if diag.map_present
        else "*MISSING*"
    )
    if diag.pane_session_id:
        map_line += f" · pane: `{diag.pane_session_id[:12]}…`"

    if diag.transcript_path:
        if diag.transcript_exists:
            offset_part = (
                f", offset `{diag.monitor_offset}`"
                if diag.monitor_offset is not None
                else ", offset _untracked_"
            )
            transcript_line = (
                f"`{diag.transcript_path}`\n"
                f"{_format_bytes(diag.transcript_size)} ({diag.transcript_age or '?'}{offset_part})"
            )
        else:
            transcript_line = f"`{diag.transcript_path}` (*missing*)"
    else:
        transcript_line = "_none_"

    body_lines = [
        f"*Window:* `{diag.window_id}` ({diag.display_name}) · {tmux_line}",
        f"*Provider:* {provider_line} · *CWD:* `{diag.cwd or '?'}`",
        f"*Process:* {proc_line}",
        f"*Session:* {sid_line} · *Map:* {map_line}",
        f"*Transcript:* {transcript_line}",
        f"*Pipeline:* turn `{diag.turn_summary}` · hang `{diag.hang_summary}` · toolbar {diag.toolbar_summary}",
        f"*Settings:* {diag.settings_line}",
    ]

    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"{status_icon} *Diagnostics for <#{diag.channel_id}>*\n"
                + "\n".join(body_lines),
            },
        }
    ]
    if diag.warnings:
        warn_text = "\n".join(f"• {w}" for w in diag.warnings)
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f":warning: *Warnings*\n{warn_text}"},
            }
        )

    fallback = (
        f"Diagnostics for {diag.channel_id} ({diag.window_id}): "
        f"{len(diag.warnings)} warning(s)"
    )
    return blocks, fallback


async def handle_debug(
    client,  # noqa: ANN001
    channel_id: str,
    user_id: str,
) -> None:
    """``/ccslack debug`` (or ``doctor``) — ephemeral diagnostic card for this channel."""
    window_id = thread_router.get_window_for_channel(channel_id)
    if window_id is None:
        with contextlib.suppress(SlackApiError):
            await client.chat_postEphemeral(
                channel=channel_id,
                user=user_id,
                text=(
                    f"ccslack: this channel isn't bound to a tmux window. "
                    f"Run `{config.slash_command} debug` inside a session channel."
                ),
            )
        return

    diag = await gather_channel_diagnostics(channel_id, window_id)
    blocks, fallback = format_diagnostics_blocks(diag)
    with contextlib.suppress(SlackApiError):
        await client.chat_postEphemeral(
            channel=channel_id,
            user=user_id,
            text=fallback,
            blocks=blocks,
        )


__all__ = [
    "ChannelDiagnostics",
    "format_diagnostics_blocks",
    "format_duration",
    "format_relative_age",
    "gather_channel_diagnostics",
    "handle_debug",
]

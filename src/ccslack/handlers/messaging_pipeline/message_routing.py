"""Route SessionMonitor NewMessage events to Slack channels."""

from __future__ import annotations

import re
import structlog
from typing import TYPE_CHECKING

import structlog.contextvars

from ... import session_query, window_query
from ...session_monitor import NewMessage
from ...slack_sender import MAX_POST_CHARS, safe_post, safe_send_long, safe_update

if TYPE_CHECKING:
    from ...slack_client import SlackClient

logger = structlog.get_logger()

# Skip tiny "thinking" snippets so the channel doesn't fill with hesitation noise.
_MIN_THINKING_LENGTH = 20

# Visual prefix for echoes of the user's own prompt (transcript role="user").
# Mirrors ccgram's ``\U0001f464`` (:bust_in_silhouette:) prefix so the channel
# clearly separates "this is what you said" from "this is what the agent said".
_USER_ECHO_PREFIX = ":bust_in_silhouette: "
# ccgram caps user-message echoes at 3000 chars to keep the channel tidy.
_MAX_USER_ECHO_LEN = 3000

# Long user prompts whose FIRST LINE matches an earlier echo are scheduled/
# recurring task injections (e.g. a crontab monitor firing the same progress
# prompt every few hours — a timestamp inside makes each firing differ by a
# byte or two, but the opening line is stable). The first occurrence echoes
# in full; later ones collapse to a one-liner. Short messages (human repeats
# like "y" / "continue") are never touched.
_USER_COLLAPSE_MIN_CHARS = 200
_USER_FIRSTLINE_KEY_CHARS = 100
_USER_PROMPT_MEMORY = 32
_USER_SESSIONS_MEMORY = 64
_SEEN_USER_PROMPTS: dict[str, dict[str, int]] = {}


def _collapse_recurring_user_prompt(session_id: str, text: str) -> str | None:
    """Return a collapsed echo for a repeated long user prompt, or None.

    None = echo in full (first occurrence, short message, or new first line).
    """
    if len(text) < _USER_COLLAPSE_MIN_CHARS:
        return None
    first_line = text.strip().split("\n", 1)[0]
    key = first_line[:_USER_FIRSTLINE_KEY_CHARS]
    counts = _SEEN_USER_PROMPTS.setdefault(session_id, {})
    counts[key] = counts.get(key, 0) + 1
    if len(counts) > _USER_PROMPT_MEMORY:
        counts.pop(next(iter(counts)))
    if len(_SEEN_USER_PROMPTS) > _USER_SESSIONS_MEMORY:
        _SEEN_USER_PROMPTS.pop(next(iter(_SEEN_USER_PROMPTS)))
    if counts[key] == 1:
        return None
    return (
        f":repeat: _Recurring prompt — occurrence #{counts[key]}; the full "
        "text is identical to the earlier echo above._"
    )


# Per-session tool_use_id → (channel_id, slack_ts, decorated_tool_use_text).
# Populated when we post a ``tool_use`` message; consumed when the matching
# ``tool_result`` arrives. We rewrite the original message in place by
# ``chat.update`` so the channel reads as one tool call + result chunk.
#
# Entries are dropped on consumption; orphaned ones leak until the session ends.
# For walking-skeleton scope that's acceptable — agents typically pair every
# tool_use with a result within seconds, and the dict is bounded by tool calls
# per session.
_TOOL_USE_MEMO: dict[str, dict[str, tuple[str, str, str]]] = {}

# Keywords that bypass ``errors_only`` muting — port from ccgram.
_ERROR_KEYWORDS_RE = re.compile(
    r"\b(?:error|exception|failed|traceback|stderr|assertion)\b",
    re.IGNORECASE,
)


def _should_skip_for_mode(
    notification_mode: str,
    text: str,
    msg: NewMessage,
) -> bool:
    """True when ``notification_mode`` says this message should be suppressed."""
    if notification_mode == "silent":
        # Silent suppresses everything from tmux — even tool flows. The channel
        # only gets status-pill updates; drive/monitor via /toolbar + /screenshot.
        return True
    if notification_mode == "muted":
        # Don't drop tool flows in muted mode — agents stop progressing without
        # explicit acknowledgement.
        is_tool_flow = msg.content_type in ("tool_use", "tool_result")
        return not is_tool_flow
    if notification_mode == "errors_only":
        if msg.content_type in ("tool_use", "tool_result"):
            # Tool flows always pass through.
            return False
        if msg.phase == "final_answer":
            return False
        return not _ERROR_KEYWORDS_RE.search(text)
    return False


async def handle_new_message(msg: NewMessage, client: SlackClient) -> None:
    """Handle a new assistant message — post to every bound Slack channel.

    Policy:
      * tool-chain detail is per-window
        (``WindowState.tool_call_visibility`` ∈ ``default|full|calls|hidden``);
        ``default`` falls back to ``config.toolcall_detail``. ``full`` pairs the
        result into the call message (see ``_post_or_pair``); ``calls`` drops the
        result; ``hidden`` drops both.
      * short "thinking" snippets (< 20 chars) are dropped globally.
      * a "stuck" agent (no output for 2 min after a prompt) is handled by
        the auto-toolbar hang-detector — see ``handlers.toolbar``.
      * everything else is posted with Block Kit + plain-text fallback.
    """

    text = msg.text or ""
    if not text.strip():
        return

    channels = session_query.find_channels_for_session(msg.session_id)
    if not channels:
        logger.debug("No Slack channels bound to session %s", msg.session_id)
        return

    # Any agent message = the agent is working — reset the auto-toolbar hang
    # clock BEFORE any posting filter (short thinking is dropped from
    # posting but is still activity; "hang" means a quiet stretch with NO
    # message events at all). Every bound window's clock resets.
    if msg.role != "user":
        from ..polling.coordinator import mark_active

        for _channel_id, window_id in channels:
            mark_active(window_id)

    if msg.content_type == "thinking" and len(text.strip()) < _MIN_THINKING_LENGTH:
        return

    # Recurring/scheduled task prompts (same first line each firing) collapse
    # to a one-liner after the first full echo.
    display_text = text
    if msg.role == "user":
        collapsed = _collapse_recurring_user_prompt(msg.session_id, text)
        if collapsed is not None:
            display_text = collapsed

    for channel_id, window_id in channels:
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            window_id=window_id, channel_id=channel_id, session_id=msg.session_id
        )
        await _route_to_channel(client, channel_id, window_id, msg, display_text)


async def _pre_post_suppressed(
    client: SlackClient,
    channel_id: str,
    window_id: str,
    msg: NewMessage,
    text: str,
) -> bool:
    """Return True when *msg* must not get a normal channel post.

    Consolidates every pre-post gate — each also refreshes the status pill:

      * **silent** mode — suppress *everything* from tmux, including the live
        picker; the channel only shows the status pill (monitor via
        ``/toolbar`` + ``/screenshot``).
      * interactive **live picker** — a ``tool_use`` for an interactive tool
        drives the picker instead of a plain post.
      * picker **close** — a ``tool_result`` that resolves an open picker.
      * per-window **tool-call visibility** (``/ccslack toolcalls``).
      * **notification mode** (``/ccslack mute`` — all/errors_only/muted).
    """
    from ..status import update_status

    notification_mode = window_query.get_notification_mode(window_id)

    # Codex commentary (pre-tool-call narration, phase="commentary") can be
    # hidden per channel so only final answers + tool flows post.
    if msg.phase == "commentary" and window_query.is_commentary_hidden(window_id):
        logger.debug("Commentary hidden for window %s; skipping", window_id)
        await update_status(client, channel_id, window_id, "active")
        return True

    if notification_mode == "silent":
        _buffer_suppressed_answer(window_id, msg, text)
        await update_status(client, channel_id, window_id, "active")
        return True

    if msg.content_type in ("tool_use", "tool_result"):
        detail = window_query.resolved_toolcall_detail(window_id)
        # hidden → drop the whole chain; calls → keep the call, drop its result.
        if detail == "hidden" or (
            detail == "calls" and msg.content_type == "tool_result"
        ):
            logger.debug(
                "Tool detail=%s for window %s; skipping %s",
                detail,
                window_id,
                msg.content_type,
            )
            await update_status(client, channel_id, window_id, "active")
            return True

    if _should_skip_for_mode(notification_mode, text, msg):
        logger.debug(
            "Suppressing message for window %s (mode=%s)",
            window_id,
            notification_mode,
        )
        _buffer_suppressed_answer(window_id, msg, text)
        await update_status(client, channel_id, window_id, "active")
        return True

    return False


def _buffer_suppressed_answer(window_id: str, msg: NewMessage, text: str) -> None:
    """Stash a suppressed assistant *answer* so un-muting can flush it.

    Skips commentary (Codex preamble) — the buffer should hold the final answer
    worth catching up on, not running narration.
    """
    if (
        msg.role != "user"
        and msg.content_type == "text"
        and msg.phase != "commentary"
        and text.strip()
    ):
        from .. import mute_buffer

        mute_buffer.remember(window_id, text)


async def _safe_offer(
    offer_fn,  # noqa: ANN001
    label: str,
    client: SlackClient,
    channel_id: str,
    text: str,
) -> None:
    """Run an optional offer (table render / file refs) defensively.

    These are cosmetic niceties — a failure inside one must never kill the
    message routing (historically it did: an expanduser RuntimeError in the
    file-refs offer aborted the callback BEFORE end_turn ran, leaving the
    auto-toolbar hang clock alive → false-alarm toolbar + @channel).
    """
    try:
        await offer_fn(client, channel_id, text)
    except Exception:  # noqa: BLE001 — cosmetic path; log-and-continue
        logger.warning("Optional %s offer failed for %s", label, channel_id)


async def _route_to_channel(
    client: SlackClient,
    channel_id: str,
    window_id: str,
    msg: NewMessage,
    text: str,
) -> None:
    """Deliver one message to one bound channel, applying all routing policy."""
    # Lazy: status module pulls session_manager + slack helpers.
    from ..status import update_status
    from . import turn_threads

    # A fresh user message closes the previous turn's tool thread (if any)
    # so the new exchange starts with a clean parent.
    if msg.role == "user":
        await turn_threads.note_user_message(client, channel_id)
        # New conversation round — scopes the per-response purge button.
        from .. import purge

        purge.bump_round(channel_id)

        # A prompt sent via `/ccslack run` is quiet: drop its echo so nothing
        # visible marks it (the run invocation was ephemeral). @-mentions and
        # typed messages keep their echo.
        from .. import run_echo

        if run_echo.consume_user_echo_suppression(window_id):
            return

        # Per-window echo toggle (/ccslack echo off): skip the user's own
        # prompt echo entirely. The turn bookkeeping above already ran.
        if not window_query.get_echo_user_input(window_id):
            return

    # Everything that decides "don't post this normally" (silent mode, the live
    # picker, tool-call visibility, notification modes) lives in one gate so the
    # post path below stays linear.
    if await _pre_post_suppressed(client, channel_id, window_id, msg, text):
        return

    # Tool-call threading: route the turn's workflow chain — tool_use /
    # tool_result / thinking, plus Codex "commentary" (pre-tool-call narration)
    # — under a per-turn thread parent in the main channel. The final answer
    # stays flat (thread_ts None). The parent is created lazily on the first
    # threadable message of the turn.
    is_workflow = msg.content_type in ("tool_use", "tool_result", "thinking") or (
        msg.phase == "commentary"
    )
    thread_ts: str | None = None
    if (
        msg.role != "user"
        and is_workflow
        and window_query.is_tool_threading_enabled(window_id)
    ):
        thread_ts = await turn_threads.thread_parent_for(
            client, channel_id, is_tool=msg.content_type == "tool_use"
        )

    # Public-channel mode: post the round's single "purge" button just BEFORE
    # its first answer so it sits above the responses (deduped per round).
    from ...config import config

    if config.public_channels and msg.role != "user" and msg.content_type == "text":
        from .. import purge

        await purge.post_response_button(client, channel_id)

    decorated = _decorate(msg, text)
    # In-place native table: when a plain agent answer contains exactly one
    # markdown table (within Slack's native limits), embed it as a Block Kit
    # table block directly in the message instead of posting raw pipes and
    # offering a separate render post. Falls back to the normal post (and the
    # offer button) for zero/multiple/oversized tables.
    inline_tables = None
    # Tables render natively only for flat main-channel answers. Thread-routed
    # messages (the workflow thread — thinking already excluded by content
    # type; codex commentary is "text" but posts into the thread) keep the
    # plain-text path: threads don't need heavy table processing.
    if msg.role != "user" and msg.content_type == "text" and msg.phase != "commentary":
        from ..table_render import split_into_table_messages

        inline_tables = split_into_table_messages(decorated)
    await _post_or_pair(
        client,
        channel_id,
        msg,
        decorated,
        thread_ts=thread_ts,
        inline_tables=inline_tables,
    )

    # Offer to render any markdown table in a plain agent answer as an image
    # (Slack renders tables poorly). The raw text is already posted above; this
    # only adds an opt-in button. User echoes / tool flows are skipped.
    if (
        msg.role != "user"
        and msg.content_type == "text"
        and msg.phase != "commentary"
        and inline_tables is None
    ):
        from ..table_render import maybe_offer_table_render

        await _safe_offer(
            maybe_offer_table_render, "table render", client, channel_id, text
        )

    # Offer a "Show files" button when a final answer names real project files.
    # Skip pre-tool-call narration (commentary) — only the answer is scanned.
    if msg.role != "user" and msg.content_type == "text" and msg.phase != "commentary":
        from ..file_refs import maybe_offer_file_refs

        await _safe_offer(maybe_offer_file_refs, "file refs", client, channel_id, text)

    # No-hooks turn-end signal: only a final answer closes the thread. Codex
    # partial_answer stays in the main channel WITHOUT ending the turn — more
    # work is expected before the actual final answer.
    # The Stop hook also calls end_turn (idempotent), so this is just a
    # backstop for providers / setups without hooks.
    if (
        msg.role != "user"
        and msg.content_type == "text"
        and msg.phase not in ("commentary", "partial_answer")
    ):
        await turn_threads.end_turn(client, channel_id)

    # Flip status to "active" whenever the agent is producing output. The Stop
    # hook flips it to "done"; idle is the resting state between turns.
    await update_status(client, channel_id, window_id, "active")


def _decorate(msg: NewMessage, text: str) -> str:
    """Prefix transcript content with a small marker indicating its type.

    Role takes precedence over content_type — a user-role echo always gets the
    bust-in-silhouette prefix so the reader never confuses it with the agent's
    response. ccgram applies the same rule (see ``build_response_parts``).
    """
    if msg.role == "user":
        body = text.strip()
        if len(body) > _MAX_USER_ECHO_LEN:
            body = body[:_MAX_USER_ECHO_LEN] + "…"
        return f"{_USER_ECHO_PREFIX}{body}"
    if msg.content_type == "thinking":
        return f":thought_balloon: _{text.strip()}_"
    if msg.content_type == "tool_use":
        tool = msg.tool_name or "tool"
        return f":wrench: *{tool}*\n{text}"
    if msg.content_type == "tool_result":
        return f":receipt: ```{text}```"
    # Codex commentary — pre-tool-call narration, not the final answer. Mark it
    # so it reads as an aside next to the (unmarked) final response.
    if msg.phase == "commentary":
        return f":thinking_face: {text}"
    return text


def _purge_kind(msg: NewMessage) -> str:
    """Map a transcript message to a purge-ledger kind."""
    if msg.role == "user":
        return "echo"
    if msg.content_type in ("tool_use", "tool_result"):
        return "tool"
    if msg.content_type == "thinking":
        return "thinking"
    return "answer"


async def _post_or_pair(
    client: SlackClient,
    channel_id: str,
    msg: NewMessage,
    decorated: str,
    *,
    thread_ts: str | None = None,
    inline_tables: list[tuple[list[dict], str]] | None = None,
) -> str | None:
    """Post a transcript chunk OR pair it with a prior tool_use.

    ``thread_ts`` (when set) lands the message inside a Slack thread — used by
    the tool-call threading feature to group a turn's chain under one parent.

    Pairing rules:

      * ``tool_use``    — post, record (channel, ts, text) under
        ``_TOOL_USE_MEMO[session_id][tool_use_id]`` so the eventual result can
        rewrite the same message in place. ``chat.update`` targets the message
        ts directly, so it works whether or not the message is threaded.
      * ``tool_result`` — if we have a matching memo, ``chat.update`` the
        original tool_use message to include the result inline. Otherwise post
        as a standalone message (the tool_use may have streamed during a bot
        restart).
      * Everything else — straight post.
    """
    from .. import purge

    # In-place native tables: split at table boundaries — one table block
    # per message (Slack's limit), with each table's preceding text chunked
    # into section blocks in the same message. Applies to plain agent text;
    # multi-table answers post as a sequence.
    if inline_tables:
        from ...slack_sender import post_blocks_or_none

        first_ts: str | None = None
        native_failed = False
        for blocks, fallback in inline_tables:
            # Blocks-only post — detect rejection instead of safe_post's
            # silent plain-text fallback, so the offer button (native retry
            # → PNG) can fire as the safety net.
            ts = await post_blocks_or_none(
                client,
                channel=channel_id,
                text=fallback,
                blocks=blocks,
                thread_ts=thread_ts,
            )
            if ts is None:
                # Slack rejected the table blocks — post this segment as
                # plain text so the content is never lost.
                native_failed = True
                ts = await safe_post(
                    client,
                    channel=channel_id,
                    text=fallback,
                    thread_ts=thread_ts,
                )
            if ts:
                purge.record(channel_id, ts, thread_ts=thread_ts, kind="answer")
                if first_ts is None:
                    first_ts = ts
        if native_failed:
            # Safety net: worst-case table (native blocks rejected) — offer
            # the button, which retries natively and falls back to a PNG
            # image render if Slack rejects again.
            from ..table_render import maybe_offer_table_render

            await _safe_offer(
                maybe_offer_table_render, "table render", client, channel_id, decorated
            )
        return first_ts

    if msg.content_type == "tool_use" and msg.tool_use_id:
        ts = await safe_post(
            client, channel=channel_id, text=decorated, thread_ts=thread_ts
        )
        if ts is not None:
            _TOOL_USE_MEMO.setdefault(msg.session_id, {})[msg.tool_use_id] = (
                channel_id,
                ts,
                decorated,
            )
            purge.record(channel_id, ts, thread_ts=thread_ts, kind="tool")
        return ts

    if msg.content_type == "tool_result" and msg.tool_use_id:
        session_memo = _TOOL_USE_MEMO.get(msg.session_id, {})
        prior = session_memo.pop(msg.tool_use_id, None)
        if prior is not None:
            prior_channel, prior_ts, prior_text = prior
            if prior_channel == channel_id:
                combined = f"{prior_text}\n\n{decorated}"
                ok = await safe_update(
                    client, channel=channel_id, ts=prior_ts, text=combined
                )
                if ok:
                    # No new message — the tool_use ts is already recorded.
                    return prior_ts
        # No memo or chat.update failed — fall through to fresh post.

    kind = _purge_kind(msg)
    if len(decorated) > MAX_POST_CHARS:
        # Long messages are split into multiple posts; record every part so
        # purge can delete them all, not just the first chunk.
        all_ts = await safe_send_long(
            client, channel=channel_id, text=decorated, thread_ts=thread_ts
        )
        for i, split_ts in enumerate(all_ts):
            purge.record(
                channel_id,
                split_ts,
                thread_ts=thread_ts,
                kind=kind,
                # Only store echo text on the first part (used for annotation).
                text=decorated if (kind == "echo" and i == 0) else None,
            )
        return all_ts[0] if all_ts else None
    ts = await safe_post(
        client, channel=channel_id, text=decorated, thread_ts=thread_ts
    )
    # Keep the echo's text so a purge can annotate it in place (not delete it).
    purge.record(
        channel_id,
        ts,
        thread_ts=thread_ts,
        kind=kind,
        text=decorated if kind == "echo" else None,
    )
    return ts


__all__ = ["handle_new_message"]

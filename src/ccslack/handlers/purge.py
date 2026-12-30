"""Delete ccslack's own transcript output from a channel (privacy / cleanup).

ccslack records the message ``ts`` it posts for *transcript* content — agent
answers, tool chains, thinking, user echoes — in a per-channel ledger keyed by
round and thread. That lets it delete, on demand:

  * a whole channel's output (``/ccslack purge``),
  * output older than N hours (``/ccslack autopurge``),
  * one agent answer round (per-response button), or
  * one tool-chain thread (thread Close button).

Only ccslack's *own* transcript posts are recorded, so the pinned status
message, ``/ccslack chat`` threads, toolbar, and live pickers are never
recorded and thus never purged. Slack only lets a bot delete its own messages,
so a user's typed prompts are left untouched regardless.

The ledger persists to ``purge.json`` so ``autopurge`` survives a restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import structlog
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from slack_sdk.errors import SlackApiError

from ..config import config
from ..utils import atomic_write_json, task_done_callback

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

    from ..slack_client import SlackClient

logger = structlog.get_logger()

# Slack chat.delete is Tier 3 (~50/min sustained). A 0.2 s inter-delete gap
# keeps burst bursts under the threshold; the ratelimited retry below handles
# the rare case where a long purge still triggers a 429.
_DELETE_INTERVAL = 0.2
_MAX_RATE_LIMIT_RETRIES = 4
_PACER_TIER3_FLOOR = 1.2
_PACER_MAX_GAP = 5.0
_PACER_DECAY_STREAK = 10
_FAST_PURGE_WAIT = 3.0

_DeleteOutcome = Literal["deleted", "gone", "failed", "cancelled"]

# Cap ledger entries kept per channel (oldest dropped) so purge.json stays small.
_MAX_LEDGER_PER_CHANNEL = 2000

# channel_id -> list of {"ts": str, "thread": str|None, "round": int, "kind": str}
_ledger: dict[str, list[dict[str, Any]]] = {}
# channel_id -> autopurge window in hours (>0 = on).
_autopurge: dict[str, float] = {}
# channel_id -> current conversation round counter.
_round: dict[str, int] = {}
# channel_id -> round number a response purge-button was already posted for
# (so a round with several output messages still shows just ONE button).
_button_posted: dict[str, int] = {}
_loaded = False


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _ensure_loaded() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    if not config.purge_file.exists():
        return
    try:
        raw = json.loads(config.purge_file.read_text())
    except (OSError, json.JSONDecodeError):
        return
    led = raw.get("ledger", {})
    if isinstance(led, dict):
        for ch, entries in led.items():
            if not entries:
                continue
            _ledger[str(ch)] = list(entries)
            # Seed the round counter past the highest persisted round so that
            # after a restart a new round can't reuse an old round's number and
            # have the per-response button delete stale messages.
            with contextlib.suppress(ValueError, TypeError):
                highest = max(int(e.get("round", 0)) for e in entries)
                _round[str(ch)] = max(_round.get(str(ch), 0), highest)
    auto = raw.get("autopurge", {})
    if isinstance(auto, dict):
        for ch, hours in auto.items():
            with contextlib.suppress(TypeError, ValueError):
                if float(hours) > 0:
                    _autopurge[str(ch)] = float(hours)


def _save() -> None:
    with contextlib.suppress(OSError):
        atomic_write_json(
            config.purge_file,
            {"ledger": _ledger, "autopurge": _autopurge},
        )


def reset_for_testing() -> None:
    _ledger.clear()
    _autopurge.clear()
    _round.clear()
    _button_posted.clear()
    for job in list(_active_jobs.values()):
        job.cancel_event.set()
        if job.task is not None and not job.task.done():
            job.task.cancel()
    _active_jobs.clear()
    _pacer.reset()


# ---------------------------------------------------------------------------
# Round + recording
# ---------------------------------------------------------------------------


def current_round(channel_id: str) -> int:
    _ensure_loaded()
    return _round.get(channel_id, 0)


def bump_round(channel_id: str) -> None:
    """Advance the conversation round (called when a fresh user message lands)."""
    _ensure_loaded()
    _round[channel_id] = _round.get(channel_id, 0) + 1


def record(
    channel_id: str,
    ts: str | None,
    *,
    thread_ts: str | None = None,
    kind: str = "answer",
    file_id: str | None = None,
    text: str | None = None,
) -> None:
    """Record a ccslack-posted message so it can be purged later.

    ``file_id`` (for uploads) is also deleted via ``files.delete`` on purge, so
    the underlying file object is removed — not just the message. ``text`` is
    kept for the user-echo entry so purge can annotate it in place rather than
    delete it.
    """
    if not channel_id or not ts:
        return
    _ensure_loaded()
    entry: dict[str, Any] = {
        "ts": ts,
        "thread": thread_ts,
        "round": _round.get(channel_id, 0),
        "kind": kind,
    }
    if file_id:
        entry["file"] = file_id
    if text is not None:
        entry["text"] = text
    entries = _ledger.setdefault(channel_id, [])
    entries.append(entry)
    if len(entries) > _MAX_LEDGER_PER_CHANNEL:
        del entries[: len(entries) - _MAX_LEDGER_PER_CHANNEL]
    _save()


# ---------------------------------------------------------------------------
# Deletion
# ---------------------------------------------------------------------------


@dataclass
class PurgeJob:
    """Live state of an in-flight channel purge."""

    channel_id: str
    user_id: str
    description: str
    started_at: float = field(default_factory=time.monotonic)
    deleted: int = 0
    failed: int = 0
    status: Literal["running", "done", "cancelled"] = "running"
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()


_active_jobs: dict[str, PurgeJob] = {}


class _DeletePacer:
    """Workspace-wide adaptive delete pacer shared across all purge operations."""

    def __init__(self) -> None:
        self._lock: asyncio.Lock | None = None
        self._next_slot: float = 0.0
        self._adaptive_gap: float = 0.0
        self._success_streak: int = 0

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def reset(self) -> None:
        self._lock = None
        self._next_slot = 0.0
        self._adaptive_gap = 0.0
        self._success_streak = 0

    def _current_gap(self) -> float:
        return max(self._adaptive_gap, _DELETE_INTERVAL)

    async def wait_turn(self, cancel: asyncio.Event | None = None) -> bool:
        if cancel is not None and cancel.is_set():
            return False
        async with self._get_lock():
            if cancel is not None and cancel.is_set():
                return False
            now = time.monotonic()
            wait = self._next_slot - now
            if wait > 0 and not await _cancellable_sleep(wait, cancel):
                return False
            self._next_slot = max(time.monotonic(), self._next_slot) + self._current_gap()
            return True

    def note_success(self) -> None:
        self._success_streak += 1
        if self._adaptive_gap > 0 and self._success_streak >= _PACER_DECAY_STREAK:
            self._success_streak = 0
            next_gap = self._adaptive_gap * 0.9
            self._adaptive_gap = next_gap if next_gap > _DELETE_INTERVAL else 0.0

    def note_rate_limit(self, retry_after: float) -> float:
        delay = max(0.5, retry_after + 0.5)
        self._success_streak = 0
        self._adaptive_gap = min(
            max(self._adaptive_gap * 1.5, _PACER_TIER3_FLOOR), _PACER_MAX_GAP
        )
        self._next_slot = max(self._next_slot, time.monotonic() + delay)
        return delay


_pacer = _DeletePacer()


async def _cancellable_sleep(seconds: float, cancel: asyncio.Event | None) -> bool:
    """Sleep for *seconds*, returning False early if *cancel* fires."""
    if seconds <= 0:
        return not (cancel is not None and cancel.is_set())
    if cancel is None:
        await asyncio.sleep(seconds)
        return True
    try:
        await asyncio.wait_for(cancel.wait(), timeout=seconds)
        return False
    except TimeoutError:
        return True


def _retry_after(exc: SlackApiError) -> float:
    """Extract the Retry-After seconds from a ratelimited SlackApiError."""
    with contextlib.suppress(Exception):
        if exc.response and hasattr(exc.response, "headers"):
            return float(exc.response.headers.get("Retry-After", 1))
    return 1.0


async def _delete_one_message(
    client: SlackClient,
    channel_id: str,
    ts: str,
    *,
    cancel: asyncio.Event | None = None,
) -> _DeleteOutcome:
    """Delete one message via the workspace pacer with adaptive 429 retries."""
    for attempt in range(_MAX_RATE_LIMIT_RETRIES):
        if not await _pacer.wait_turn(cancel):
            return "cancelled"
        try:
            await client.chat_delete(channel=channel_id, ts=ts)
            _pacer.note_success()
            return "deleted"
        except SlackApiError as exc:
            error = exc.response.get("error") if exc.response else str(exc)
            if error in ("message_not_found", "already_deleted"):
                return "gone"
            if error == "ratelimited" and attempt < _MAX_RATE_LIMIT_RETRIES - 1:
                delay = _pacer.note_rate_limit(_retry_after(exc))
                logger.debug(
                    "purge: rate limited on chat.delete, backing off %.1fs", delay
                )
                continue
            logger.debug("purge: chat.delete %s failed: %s", ts, error)
            return "failed"
    return "failed"


async def _delete_one_file(
    client: SlackClient, file_id: str, *, cancel: asyncio.Event | None = None
) -> _DeleteOutcome:
    """Delete one file via the workspace pacer with adaptive 429 retries."""
    for attempt in range(_MAX_RATE_LIMIT_RETRIES):
        if not await _pacer.wait_turn(cancel):
            return "cancelled"
        try:
            await client.files_delete(file=file_id)
            _pacer.note_success()
            return "deleted"
        except SlackApiError as exc:
            error = exc.response.get("error") if exc.response else str(exc)
            if error in ("file_not_found", "file_deleted"):
                return "gone"
            if error == "ratelimited" and attempt < _MAX_RATE_LIMIT_RETRIES - 1:
                delay = _pacer.note_rate_limit(_retry_after(exc))
                logger.debug(
                    "purge: rate limited on files.delete, backing off %.1fs", delay
                )
                continue
            logger.debug("purge: files.delete %s failed: %s", file_id, error)
            return "failed"
    return "failed"


def _record_outcome(outcome: _DeleteOutcome, job: PurgeJob | None) -> int:
    if outcome == "deleted":
        if job is not None:
            job.deleted += 1
        return 1
    if outcome == "failed" and job is not None:
        job.failed += 1
    return 0


async def _delete_entries(
    client: SlackClient,
    channel_id: str,
    entries: list[dict[str, Any]],
    *,
    job: PurgeJob | None = None,
) -> tuple[int, set[str]]:
    """Delete entries and return ``(deleted_count, droppable_ts_set)``.

    Only entries whose message was confirmed deleted or already gone are included
    in ``droppable_ts_set``; failed entries remain in the ledger for retry.
    """
    cancel = job.cancel_event if job is not None else None
    deleted = 0
    droppable: set[str] = set()
    for entry in entries:
        if cancel is not None and cancel.is_set():
            break
        ts = entry.get("ts")
        file_id = entry.get("file")
        msg_outcome: _DeleteOutcome = "gone"
        if ts:
            msg_outcome = await _delete_one_message(client, channel_id, ts, cancel=cancel)
            if msg_outcome == "cancelled":
                break
            deleted += _record_outcome(msg_outcome, job)
        if file_id:
            file_outcome = await _delete_one_file(client, file_id, cancel=cancel)
            if file_outcome == "cancelled":
                break
            if not ts:
                deleted += _record_outcome(file_outcome, job)
        if ts and msg_outcome in ("deleted", "gone"):
            droppable.add(ts)
    return deleted, droppable


def _drop_entries(channel_id: str, ts_set: set[str]) -> None:
    entries = _ledger.get(channel_id)
    if not entries:
        return
    remaining = [e for e in entries if e["ts"] not in ts_set]
    if remaining:
        _ledger[channel_id] = remaining
    else:
        _ledger.pop(channel_id, None)
    _save()


async def purge(
    client: SlackClient,
    channel_id: str,
    *,
    count: int | None = None,
    since_seconds: float | None = None,
    before_seconds: float | None = None,
    job: PurgeJob | None = None,
) -> int:
    """Delete recorded output in *channel_id*.

    ``count`` — the most recent N. ``since_seconds`` — posted within the last
    window. ``before_seconds`` — posted *longer* ago than the window (the
    opposite of ``since``; keeps the recent tail). Neither — everything
    recorded. Returns the number confirmed deleted.
    """
    _ensure_loaded()
    entries = list(_ledger.get(channel_id, []))
    selected = _select_ledger_entries(
        entries,
        count=count,
        since_seconds=since_seconds,
        before_seconds=before_seconds,
    )
    deleted = 0
    if count is None:
        deleted += await _sweep_selected_thread_parents(
            client, channel_id, selected, job=job
        )
    if selected and not (job and job.is_cancelled):
        n_del, droppable = await _delete_entries(client, channel_id, selected, job=job)
        deleted += n_del
        if droppable:
            _drop_entries(channel_id, droppable)
    if job and job.is_cancelled:
        return deleted
    if count is None and since_seconds is None and before_seconds is None:
        deleted += await _purge_scan_history(client, channel_id, job=job)
    elif before_seconds is not None:
        deleted += await _purge_scan_history_windowed(
            client, channel_id, min_age=before_seconds, job=job
        )
    elif since_seconds is not None:
        deleted += await _purge_scan_history_windowed(
            client, channel_id, max_age=since_seconds, job=job
        )
    return deleted


def _select_ledger_entries(
    entries: list[dict[str, Any]],
    *,
    count: int | None,
    since_seconds: float | None,
    before_seconds: float | None,
) -> list[dict[str, Any]]:
    if since_seconds is not None:
        cutoff = time.time() - since_seconds
        return [e for e in entries if _ts_age_ok(e["ts"], cutoff)]
    if before_seconds is not None:
        cutoff = time.time() - before_seconds
        return [e for e in entries if not _ts_age_ok(e["ts"], cutoff)]
    if count is not None:
        return entries[-count:]
    return entries


async def _sweep_selected_thread_parents(
    client: SlackClient,
    channel_id: str,
    selected: list[dict[str, Any]],
    *,
    job: PurgeJob | None = None,
) -> int:
    thread_parents = [e["ts"] for e in selected if e.get("kind") == "thread_parent"]
    if not thread_parents:
        return 0
    bot_id = ""
    with contextlib.suppress(SlackApiError):
        auth = await client.auth_test()
        bot_id = (auth.get("bot_id") or "") if auth else ""
    if not bot_id:
        return 0
    deleted = 0
    for parent_ts in thread_parents:
        if job and job.is_cancelled:
            break
        deleted += await _delete_thread_replies(
            client, channel_id, parent_ts, bot_id, job=job
        )
    return deleted


def _status_preserved_ts(channel_id: str) -> set[str]:
    """Return the ts set that must survive a history scan (the status message)."""
    # Lazy: thread_router / window_store import purge indirectly via session
    # lifecycle — top-level import would create a cycle.
    from ..thread_router import thread_router
    from ..window_state_store import window_store

    preserved: set[str] = set()
    window_id = thread_router.get_window_for_channel(channel_id)
    if window_id:
        state = window_store.window_states.get(window_id)
        if state and state.status_message_ts:
            preserved.add(state.status_message_ts)
    return preserved


async def _delete_thread_replies(
    client: SlackClient,
    channel_id: str,
    thread_ts: str,
    bot_id: str,
    *,
    job: PurgeJob | None = None,
) -> int:
    """Delete all bot-owned replies in a thread (cursor-paginated).

    ``conversations.replies`` always includes the parent as the first message;
    skip it here since the caller already handled the parent.
    """
    cancel = job.cancel_event if job is not None else None
    deleted = 0
    cursor: str | None = None
    while True:
        if cancel is not None and cancel.is_set():
            break
        kwargs: dict[str, Any] = {"channel": channel_id, "ts": thread_ts, "limit": 200}
        if cursor:
            kwargs["cursor"] = cursor
        try:
            result = await client.conversations_replies(**kwargs)
        except SlackApiError:
            break
        messages = (result.get("messages") or []) if result else []
        for msg in messages:
            if cancel is not None and cancel.is_set():
                return deleted
            ts = msg.get("ts", "")
            if not ts or ts == thread_ts or msg.get("bot_id") != bot_id:
                continue
            outcome = await _delete_one_message(client, channel_id, ts, cancel=cancel)
            if outcome == "cancelled":
                return deleted
            deleted += _record_outcome(outcome, job)
        if not result or not result.get("has_more"):
            break
        cursor = (result.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            break
    return deleted


async def _scan_history_page(
    client: SlackClient,
    channel_id: str,
    bot_id: str,
    preserved: set[str],
    cursor: str | None,
    *,
    job: PurgeJob | None = None,
) -> tuple[int, str | None]:
    """Fetch one page of history, delete matching bot messages, return (count, next_cursor)."""
    cancel = job.cancel_event if job is not None else None
    kwargs: dict[str, Any] = {"channel": channel_id, "limit": 200}
    if cursor:
        kwargs["cursor"] = cursor
    result = await client.conversations_history(**kwargs)
    messages = (result.get("messages") or []) if result else []
    deleted = 0
    for msg in messages:
        if cancel is not None and cancel.is_set():
            return deleted, None
        ts = msg.get("ts", "")
        if not ts or ts in preserved or msg.get("bot_id") != bot_id:
            continue
        outcome = await _delete_one_message(client, channel_id, ts, cancel=cancel)
        if outcome == "cancelled":
            return deleted, None
        deleted += _record_outcome(outcome, job)
        if msg.get("reply_count", 0) > 0:
            deleted += await _delete_thread_replies(
                client, channel_id, ts, bot_id, job=job
            )
    next_cursor: str | None = None
    if result and result.get("has_more"):
        next_cursor = (result.get("response_metadata") or {}).get("next_cursor") or None
    return deleted, next_cursor


def _in_time_window(ts: str, *, min_age: float | None, max_age: float | None) -> bool:
    """True when a message ts falls in the requested age window.

    ``min_age`` — message must be at least this old (``before`` semantics).
    ``max_age`` — message must be at most this old (``since`` semantics).
    Unparseable ts → False (never delete on a technicality).
    """
    try:
        age = time.time() - float(ts)
    except (TypeError, ValueError):
        return False
    if min_age is not None and age < min_age:
        return False
    return max_age is None or age <= max_age


async def _delete_if_in_window(
    client: SlackClient,
    channel_id: str,
    msg: dict,
    bot_id: str,
    preserved: set[str],
    *,
    min_age: float | None,
    max_age: float | None,
    job: PurgeJob | None = None,
) -> int:
    """Delete one history message when it's a bot msg in the age window."""
    cancel = job.cancel_event if job is not None else None
    ts = msg.get("ts", "")
    if (
        not ts
        or ts in preserved
        or msg.get("bot_id") != bot_id
        or not _in_time_window(ts, min_age=min_age, max_age=max_age)
    ):
        return 0
    outcome = await _delete_one_message(client, channel_id, ts, cancel=cancel)
    if outcome == "cancelled":
        return 0
    deleted = _record_outcome(outcome, job)
    if msg.get("reply_count", 0) > 0 and not (cancel and cancel.is_set()):
        deleted += await _delete_thread_replies(
            client, channel_id, ts, bot_id, job=job
        )
    return deleted


async def _purge_scan_history_windowed(
    client: SlackClient,
    channel_id: str,
    *,
    min_age: float | None = None,
    max_age: float | None = None,
    job: PurgeJob | None = None,
) -> int:
    """Scan channel history and delete bot messages in the requested age window."""
    try:
        auth = await client.auth_test()
        bot_id = (auth.get("bot_id") or "") if auth else ""
    except SlackApiError:
        return 0
    if not bot_id:
        return 0
    preserved = _status_preserved_ts(channel_id)
    deleted = 0
    cursor: str | None = None
    while True:
        if job and job.is_cancelled:
            break
        try:
            kwargs: dict[str, Any] = {"channel": channel_id, "limit": 200}
            if cursor:
                kwargs["cursor"] = cursor
            result = await client.conversations_history(**kwargs)
            messages = (result.get("messages") or []) if result else []
            for msg in messages:
                if job and job.is_cancelled:
                    return deleted
                deleted += await _delete_if_in_window(
                    client,
                    channel_id,
                    msg,
                    bot_id,
                    preserved,
                    min_age=min_age,
                    max_age=max_age,
                    job=job,
                )
            if result and result.get("has_more"):
                cursor = (result.get("response_metadata") or {}).get(
                    "next_cursor"
                ) or None
            else:
                cursor = None
        except SlackApiError:
            break
        if not cursor:
            break
    return deleted


async def _purge_scan_history(
    client: SlackClient, channel_id: str, *, job: PurgeJob | None = None
) -> int:
    """Scan channel history and delete unrecorded bot messages (historical orphans)."""
    try:
        auth = await client.auth_test()
        bot_id = (auth.get("bot_id") or "") if auth else ""
    except SlackApiError:
        return 0
    if not bot_id:
        return 0

    preserved = _status_preserved_ts(channel_id)
    deleted = 0
    cursor: str | None = None
    while True:
        if job and job.is_cancelled:
            break
        try:
            count, cursor = await _scan_history_page(
                client, channel_id, bot_id, preserved, cursor, job=job
            )
            deleted += count
        except SlackApiError:
            break
        if not cursor:
            break
    return deleted


def _ts_age_ok(ts: str, cutoff: float) -> bool:
    try:
        return float(ts) >= cutoff
    except (TypeError, ValueError):
        return False


_ECHO_PURGED_NOTE = "\n\n_:wastebasket: Responses purged._"


async def purge_round(client: SlackClient, channel_id: str, round_id: int) -> int:
    """Delete the answer (+ its control button) messages of one round.

    The user's prompt echo is kept (not deleted) but annotated in place with a
    line noting its outputs were purged, so the channel still shows what was
    asked.
    """
    _ensure_loaded()
    ledger = _ledger.get(channel_id, [])
    selected = [
        e
        for e in ledger
        if e["round"] == round_id and e["kind"] in ("answer", "control")
    ]
    deleted, droppable = await _delete_entries(client, channel_id, selected)
    if droppable:
        _drop_entries(channel_id, droppable)

    if deleted:
        echo = next(
            (e for e in ledger if e["round"] == round_id and e["kind"] == "echo"),
            None,
        )
        if echo and echo.get("text") and _ECHO_PURGED_NOTE not in echo["text"]:
            from ..slack_sender import safe_update

            new_text = echo["text"] + _ECHO_PURGED_NOTE
            with contextlib.suppress(SlackApiError):
                await safe_update(
                    client, channel=channel_id, ts=echo["ts"], text=new_text
                )
            echo["text"] = new_text  # keep idempotent if re-run
            _save()
    return deleted


async def purge_thread(client: SlackClient, channel_id: str, parent_ts: str) -> int:
    """Delete a whole tool-chain thread (parent + all recorded replies)."""
    _ensure_loaded()
    selected = [e for e in _ledger.get(channel_id, []) if e["thread"] == parent_ts]
    if parent_ts not in {e["ts"] for e in selected}:
        selected.append({"ts": parent_ts})  # the parent, even if not recorded
    deleted, droppable = await _delete_entries(client, channel_id, selected)
    if droppable:
        _drop_entries(channel_id, droppable)
    from .messaging_pipeline import turn_threads

    turn_threads.clear_channel(channel_id)
    return deleted


async def delete_file(
    client: SlackClient, channel_id: str, file_id: str, ts: str
) -> None:
    """Remove an uploaded file (and its Remove-button message at *ts*)."""
    _, droppable = await _delete_entries(client, channel_id, [{"ts": ts, "file": file_id}])
    if droppable:
        _drop_entries(channel_id, droppable)


# ---------------------------------------------------------------------------
# Autopurge
# ---------------------------------------------------------------------------


def set_autopurge(channel_id: str, hours: float | None) -> None:
    _ensure_loaded()
    if hours and hours > 0:
        _autopurge[channel_id] = float(hours)
    else:
        _autopurge.pop(channel_id, None)
    _save()


def get_autopurge(channel_id: str) -> float:
    _ensure_loaded()
    return _autopurge.get(channel_id, 0.0)


async def sweep(client: SlackClient) -> int:
    """Delete output older than each channel's autopurge window. Returns count."""
    _ensure_loaded()
    if not _autopurge:
        return 0
    now = time.time()
    total = 0
    for channel_id, hours in list(_autopurge.items()):
        cutoff = now - hours * 3600.0
        stale = [
            e
            for e in _ledger.get(channel_id, [])
            if not _ts_age_ok(e["ts"], cutoff)  # older than cutoff
        ]
        if stale:
            n_del, droppable = await _delete_entries(client, channel_id, stale)
            total += n_del
            if droppable:
                _drop_entries(channel_id, droppable)
    return total


def forget_channel(channel_id: str) -> None:
    """Drop all ledger/autopurge state for a torn-down channel."""
    _ensure_loaded()
    had_ledger = _ledger.pop(channel_id, None) is not None
    had_auto = _autopurge.pop(channel_id, None) is not None
    _round.pop(channel_id, None)
    _button_posted.pop(channel_id, None)
    if had_ledger or had_auto:
        _save()


async def post_response_button(client: SlackClient, channel_id: str) -> None:
    """Post ONE 'Purge this response' button per round (after the first output).

    A round can emit several output messages; we only offer a single button for
    it (clicking purges the whole round), so the channel doesn't fill with a
    button per message. Recorded as ``control`` so a later purge sweeps it too.
    """
    _ensure_loaded()
    round_id = _round.get(channel_id, 0)
    if _button_posted.get(channel_id) == round_id:
        return  # already offered a button for this round
    _button_posted[channel_id] = round_id
    # Lazy: slack_sender pulls config + formatting helpers.
    from ..slack_sender import safe_post

    ts = await safe_post(
        client,
        channel=channel_id,
        text=":wastebasket: Purge",
        blocks=[
            {
                "type": "actions",
                "block_id": f"ccslack_purge_resp:{round_id}",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "ccslack_purge_response",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": ":wastebasket: Purge"},
                        "value": str(round_id),
                    }
                ],
            }
        ],
    )
    record(channel_id, ts, kind="control")


def file_id_from_upload(result: Any) -> str:
    """Best-effort extract the uploaded file id from a files_upload_v2 result."""
    if result is None or not hasattr(result, "get"):
        return ""
    files = result.get("files")
    if (
        isinstance(files, list)
        and files
        and isinstance(files[0], dict)
        and files[0].get("id")
    ):
        return str(files[0]["id"])
    single = result.get("file")
    if isinstance(single, dict) and single.get("id"):
        return str(single["id"])
    return ""


async def post_file_close_button(
    client: SlackClient, channel_id: str, file_id: str
) -> None:
    """Post a 'Remove file' button after an upload (screenshot / send).

    Recorded with the ``file_id`` so a click — or a later purge / autopurge —
    deletes both the button message and the underlying file.
    """
    if not file_id:
        return
    _ensure_loaded()
    from ..slack_sender import safe_post

    ts = await safe_post(
        client,
        channel=channel_id,
        text=":wastebasket: Remove",
        blocks=[
            {
                "type": "actions",
                "block_id": "ccslack_file_actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "ccslack_remove_file",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": ":wastebasket: Remove"},
                        "value": file_id,
                    }
                ],
            }
        ],
    )
    record(channel_id, ts, kind="file", file_id=file_id)


# ---------------------------------------------------------------------------
# Action buttons
# ---------------------------------------------------------------------------


def register(app: AsyncApp) -> None:
    """Wire the per-response purge + tool-thread close buttons."""

    @app.action("ccslack_purge_response")
    async def on_purge_response(ack, body, client) -> None:  # noqa: ANN001
        await ack()
        user_id = body.get("user", {}).get("id", "")
        channel_id = body.get("channel", {}).get("id", "")
        from .auth import is_authorized

        if not is_authorized(user_id, channel_id) or not channel_id:
            return
        value = _action_value(body, "ccslack_purge_response")
        if not value.isdigit():
            return
        await purge_round(client, channel_id, int(value))

    @app.action("ccslack_purge_thread")
    async def on_purge_thread(ack, body, client) -> None:  # noqa: ANN001
        await ack()
        user_id = body.get("user", {}).get("id", "")
        channel_id = body.get("channel", {}).get("id", "")
        from .auth import is_authorized

        if not is_authorized(user_id, channel_id) or not channel_id:
            return
        # The button lives on the thread parent, so the message ts IS the
        # thread's parent ts.
        parent_ts = (body.get("message") or {}).get("ts", "")
        if parent_ts:
            await purge_thread(client, channel_id, parent_ts)

    @app.action("ccslack_remove_file")
    async def on_remove_file(ack, body, client) -> None:  # noqa: ANN001
        await ack()
        user_id = body.get("user", {}).get("id", "")
        channel_id = body.get("channel", {}).get("id", "")
        from .auth import is_authorized

        if not is_authorized(user_id, channel_id) or not channel_id:
            return
        file_id = _action_value(body, "ccslack_remove_file")
        btn_ts = (body.get("message") or {}).get("ts", "")
        if file_id:
            await delete_file(client, channel_id, file_id, btn_ts)


def _action_value(body: dict[str, Any], action_id: str) -> str:
    for action in body.get("actions", []) or []:
        if action.get("action_id") == action_id:
            return action.get("value", "")
    return ""


def get_purge_job(channel_id: str) -> PurgeJob | None:
    """Return the active in-flight PurgeJob for *channel_id*, if any."""
    return _active_jobs.get(channel_id)


def cancel_purge_job(channel_id: str) -> PurgeJob | None:
    """Request cancellation of the active PurgeJob in *channel_id*."""
    job = _active_jobs.get(channel_id)
    if job is None:
        return None
    job.cancel_event.set()
    return job


async def start_purge_job(
    client: SlackClient,
    channel_id: str,
    user_id: str,
    *,
    count: int | None = None,
    since_seconds: float | None = None,
    before_seconds: float | None = None,
    description: str = "all",
    fast_wait: float | None = None,
) -> tuple[PurgeJob, bool]:
    """Start a background purge job for *channel_id* (at most one per channel).

    Returns ``(job, started)``. ``started=False`` means a purge is already
    running in *channel_id* and *job* is that existing job. If the new job
    finishes within *fast_wait* seconds, ``job.status`` is already ``"done"``.
    """
    existing = _active_jobs.get(channel_id)
    if existing is not None and existing.status == "running":
        return existing, False

    job = PurgeJob(channel_id=channel_id, user_id=user_id, description=description)
    _active_jobs[channel_id] = job
    notify_on_finish = False

    async def _runner() -> None:
        try:
            await purge(
                client,
                channel_id,
                count=count,
                since_seconds=since_seconds,
                before_seconds=before_seconds,
                job=job,
            )
            job.status = "cancelled" if job.is_cancelled else "done"
        finally:
            if _active_jobs.get(channel_id) is job:
                _active_jobs.pop(channel_id, None)
            if notify_on_finish:
                await _post_job_finished(client, job)

    task = asyncio.create_task(_runner(), name=f"ccslack-purge-{channel_id}")
    task.add_done_callback(task_done_callback)
    job.task = task
    wait = _FAST_PURGE_WAIT if fast_wait is None else fast_wait
    if wait > 0:
        done, _ = await asyncio.wait({task}, timeout=wait)
        if done:
            return job, True
    notify_on_finish = True
    return job, True


async def _post_job_finished(client: SlackClient, job: PurgeJob) -> None:
    failed_note = f" ({job.failed} failed)" if job.failed else ""
    if job.status == "cancelled":
        text = (
            f":octagonal_sign: Purge ({job.description}) cancelled after "
            f"{job.deleted} message(s){failed_note}."
        )
    else:
        text = (
            f":wastebasket: Background purge ({job.description}) finished: "
            f"purged {job.deleted} message(s){failed_note}."
        )
    with contextlib.suppress(SlackApiError):
        await client.chat_postEphemeral(
            channel=job.channel_id, user=job.user_id, text=text
        )


__all__ = [
    "PurgeJob",
    "bump_round",
    "cancel_purge_job",
    "current_round",
    "delete_file",
    "file_id_from_upload",
    "forget_channel",
    "get_autopurge",
    "get_purge_job",
    "post_file_close_button",
    "post_response_button",
    "purge",
    "purge_round",
    "purge_thread",
    "record",
    "register",
    "reset_for_testing",
    "set_autopurge",
    "start_purge_job",
    "sweep",
]

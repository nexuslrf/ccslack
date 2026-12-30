"""Window state storage — per-window mode and session metadata.

Owns the WindowState dataclass and all window-scoped mode settings
(approval, batch, notification). Extracted from SessionManager so that
providers, handlers, and tests can import window state without pulling in
the full session management stack.

Key class: WindowStateStore. Persistence and hookless-provider hooks are
injected via the constructor — the store cannot be built without
explicit callbacks.

Module-level access: ``get_window_store()`` returns the
SessionManager-owned instance (raises RuntimeError until SessionManager
has constructed the store). The legacy module attribute ``window_store``
is a thin proxy that delegates to the same instance for backward compat.

Key types: WindowState, BATCH_MODES, NOTIFICATION_MODES.
"""

from __future__ import annotations

import structlog
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Self, cast

logger = structlog.get_logger()

BATCH_MODES: frozenset[str] = frozenset({"batched", "verbose"})
DEFAULT_BATCH_MODE = "batched"

# all         → every transcript message posts
# errors_only → only error-like text + tool flows
# muted       → text suppressed; tool flows still post (agent keeps progressing)
# silent      → nothing from tmux posts (not even tool flows or the live
#               picker); only the status pill updates. Monitor via /toolbar +
#               /screenshot. Input still forwards INTO the session.
NOTIFICATION_MODES: tuple[str, ...] = ("all", "errors_only", "muted", "silent")

# Per-window tool-call *detail* level (how much of the tool chain syncs to Slack):
#   full    — the tool call AND its exec result (result pairs into the call msg)
#   calls   — the tool call only; the exec result is skipped (often noise)
#   hidden  — neither
#   default — defer to the global CCSLACK_TOOLCALLS
# ``shown`` is a legacy alias for ``full`` (kept for persisted state / muscle memory).
TOOL_CALL_VISIBILITY_MODES: tuple[str, ...] = ("default", "full", "calls", "hidden")
DEFAULT_TOOL_CALL_VISIBILITY: str = "default"
# Legacy value normalisation (old "shown" == "full").
_TOOL_CALL_LEGACY_ALIASES: dict[str, str] = {"shown": "full"}


def normalize_tool_call_visibility(mode: str) -> str:
    """Canonicalise a tool-call visibility value (maps the legacy ``shown``)."""
    return _TOOL_CALL_LEGACY_ALIASES.get(mode, mode)


# Per-window override for grouping tool chains into a Slack thread.
# "default" defers to config.thread_tool_calls; "on"/"off" force it.
THREAD_TOOL_CALLS_MODES: tuple[str, ...] = ("default", "on", "off")
DEFAULT_THREAD_TOOL_CALLS: str = "default"

# Per-window input mode. "auto" (default) forwards every channel message to the
# agent. "manual" makes the channel human-first: plain messages stay as chat and
# are NOT forwarded; the agent is driven only by @-mentioning the bot or
# ``/ccslack run <prompt>``.
INPUT_MODES: tuple[str, ...] = ("auto", "manual")
DEFAULT_INPUT_MODE: str = "auto"

# Per-window visibility of agent "commentary" — Codex tags its pre-tool-call
# narration with phase="commentary" (vs "final_answer"). Shown by default (with
# a marker); "hidden" suppresses it so only final answers + tool flows post.
COMMENTARY_VISIBILITY_MODES: tuple[str, ...] = ("shown", "hidden")
DEFAULT_COMMENTARY_VISIBILITY: str = "shown"

WINDOW_ORIGINS: frozenset[str] = frozenset(
    {"manual_discovered", "ccslack_created", "external"}
)
DEFAULT_WINDOW_ORIGIN = "manual_discovered"
CCSLACK_CREATED_WINDOW_ORIGIN = "ccslack_created"
MANUAL_DISCOVERED_WINDOW_ORIGIN = "manual_discovered"
EXTERNAL_WINDOW_ORIGIN = "external"

PaneState = Literal["active", "idle", "blocked", "dead"]
PANE_STATES: frozenset[str] = frozenset({"active", "idle", "blocked", "dead"})
DEFAULT_PANE_STATE: PaneState = "idle"


class _Sentinel:
    """Marker for "argument not provided" — distinct from ``None``."""

    __slots__ = ()


_SENTINEL = _Sentinel()


@dataclass
class PaneInfo:
    """Per-pane runtime state inside a tmux window.

    Attributes:
        pane_id: tmux pane id (e.g. ``%5``); unique within a tmux server.
        name: User-supplied pane name (None if never renamed).
        provider: Detected provider name for the pane (claude/codex/.../shell).
        last_active_ts: Unix timestamp of last detected activity.
        state: Current pane state — active/idle/blocked/dead.
        subscribed: Forward output of this pane to the bound topic when True.
    """

    pane_id: str
    name: str | None = None
    provider: str = ""
    last_active_ts: float = 0.0
    state: PaneState = DEFAULT_PANE_STATE
    subscribed: bool = False

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"pane_id": self.pane_id}
        if self.name is not None:
            d["name"] = self.name
        if self.provider:
            d["provider"] = self.provider
        if self.last_active_ts:
            d["last_active_ts"] = self.last_active_ts
        if self.state != DEFAULT_PANE_STATE:
            d["state"] = self.state
        if self.subscribed:
            d["subscribed"] = True
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        raw_state = data.get("state", DEFAULT_PANE_STATE)
        state: PaneState = raw_state if raw_state in PANE_STATES else DEFAULT_PANE_STATE
        return cls(
            pane_id=data.get("pane_id", ""),
            name=data.get("name"),
            provider=data.get("provider", ""),
            last_active_ts=float(data.get("last_active_ts", 0.0) or 0.0),
            state=state,
            subscribed=bool(data.get("subscribed", False)),
        )


@dataclass
class WindowState:
    """Persistent state for a tmux window.

    Attributes:
        session_id: Associated Claude session ID (empty if not yet detected)
        cwd: Working directory for direct file path construction
        window_name: Display name of the window
        transcript_path: Direct path to JSONL transcript file (from hook payload)
        notification_mode: "all" | "errors_only" | "muted" | "silent"
        provider_name: Name of the agent provider for this window
        batch_mode: "batched" | "verbose"
        tool_call_visibility: "default" | "shown" | "hidden"
        external: True for windows owned by external tools (emdash) — never killed by ccslack
        origin: Lifecycle origin. Manual/external windows are never auto-killed by ccslack.
        panes: Per-pane runtime state, keyed by tmux pane id (e.g. ``%5``).
        pane_lifecycle_notify: Per-window override for pane created/closed
            notifications. ``None`` means "use the global config default".
        rc_probe_state: Remote Control outcome-probe lifecycle —
            ``"armed"`` while a probe is running, ``"classified"`` once
            it has posted a verdict. In-memory only (NOT serialized) —
            transient and safe to drop on restart.
        rc_armed_at: ``time.monotonic()`` at probe arm. In-memory only.
        worktree_path: Absolute path of the git worktree this window was
            created in (None when the topic kept the current branch).
            Persisted — a forward investment for the eventual cleanup UX.
        worktree_branch: Branch name created for ``worktree_path``.
    """

    session_id: str = ""
    cwd: str = ""
    window_name: str = ""
    transcript_path: str = ""
    notification_mode: str = "all"
    provider_name: str = ""
    batch_mode: str = DEFAULT_BATCH_MODE
    tool_call_visibility: str = DEFAULT_TOOL_CALL_VISIBILITY
    thread_tool_calls: str = DEFAULT_THREAD_TOOL_CALLS
    input_mode: str = DEFAULT_INPUT_MODE
    commentary_visibility: str = DEFAULT_COMMENTARY_VISIBILITY
    external: bool = False
    origin: str = DEFAULT_WINDOW_ORIGIN
    panes: dict[str, PaneInfo] = field(default_factory=dict)
    pane_lifecycle_notify: bool | None = None
    # Transient RC-probe lifecycle — in-memory only, intentionally not in
    # to_dict/from_dict (drops on restart).
    rc_probe_state: Literal["armed", "classified"] | None = None
    rc_armed_at: float | None = None
    worktree_path: str | None = None
    worktree_branch: str | None = None
    # Set once after the user has been warned that this externally-launched
    # Gemini window lacks ccslack's hardened shell settings (issue #86).
    # Persisted so the warning is not re-shown on every bot restart.
    gemini_external_warned: bool = False
    # Slack ts of the pinned status message in the bound channel. Persisted so
    # ``chat.update`` can target the right message after bot restarts.
    status_message_ts: str = ""
    # Slack ts of the currently open toolbar message in the bound channel.
    # Persisted so a new toolbar after a bot restart still closes the old one.
    toolbar_message_ts: str = ""
    # Last-known status label rendered to the pinned status message
    # (active/idle/done/dead). Persisted so polling can dedup updates.
    status_state: str = "idle"
    # False = don't echo the user's own prompt back into the channel
    # (transcript role="user" messages are skipped). Persisted.
    echo_user_input: bool = False
    # Transient session-switch signal — set when the user sends a
    # session-switching command (/resume, /fork, /clone, /import) from Slack.
    # Stores the session_id we're switching FROM so hookless discovery can
    # wait for a *different* session to appear before rebinding (instead of
    # the default anti-hijack guard that blocks all session changes). In-memory
    # only — a bot restart during a switch just re-binds whatever's active.
    session_switch_from: str = ""
    session_switch_at: float = 0.0  # time.monotonic() when the switch was initiated
    # Wall-clock time (time.time()) when the window was (re)created. Hookless
    # discovery uses this to only consider transcripts NEWER than this
    # timestamp — excludes pre-existing sessions from a regular terminal in
    # the same cwd. 0 means "no floor" (consider all).
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:  # noqa: C901
        d: dict[str, Any] = {
            "session_id": self.session_id,
            "cwd": self.cwd,
        }
        if self.window_name:
            d["window_name"] = self.window_name
        if self.transcript_path:
            d["transcript_path"] = self.transcript_path
        if self.notification_mode != "all":
            d["notification_mode"] = self.notification_mode
        if self.provider_name:
            d["provider_name"] = self.provider_name
        if self.batch_mode != DEFAULT_BATCH_MODE:
            d["batch_mode"] = self.batch_mode
        if self.tool_call_visibility != DEFAULT_TOOL_CALL_VISIBILITY:
            d["tool_call_visibility"] = self.tool_call_visibility
        if self.thread_tool_calls != DEFAULT_THREAD_TOOL_CALLS:
            d["thread_tool_calls"] = self.thread_tool_calls
        if self.input_mode != DEFAULT_INPUT_MODE:
            d["input_mode"] = self.input_mode
        if self.commentary_visibility != DEFAULT_COMMENTARY_VISIBILITY:
            d["commentary_visibility"] = self.commentary_visibility
        if self.external:
            d["external"] = True
        if self.origin != DEFAULT_WINDOW_ORIGIN:
            d["origin"] = self.origin
        if self.panes:
            d["panes"] = {pid: p.to_dict() for pid, p in self.panes.items()}
        if self.pane_lifecycle_notify is not None:
            d["pane_lifecycle_notify"] = self.pane_lifecycle_notify
        if self.worktree_path:
            d["worktree_path"] = self.worktree_path
        if self.worktree_branch:
            d["worktree_branch"] = self.worktree_branch
        if self.gemini_external_warned:
            d["gemini_external_warned"] = True
        if self.status_message_ts:
            d["status_message_ts"] = self.status_message_ts
        if self.toolbar_message_ts:
            d["toolbar_message_ts"] = self.toolbar_message_ts
        if self.status_state and self.status_state != "idle":
            d["status_state"] = self.status_state
        if self.created_at:
            d["created_at"] = self.created_at
        if self.echo_user_input is True:
            d["echo_user_input"] = True
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:  # noqa: C901
        raw_panes = data.get("panes") or {}
        panes: dict[str, PaneInfo] = {}
        if isinstance(raw_panes, dict):
            for pid, pdata in raw_panes.items():
                if not isinstance(pdata, dict):
                    continue
                pane = PaneInfo.from_dict(
                    {**pdata, "pane_id": pdata.get("pane_id", pid)}
                )
                panes[pid] = pane
        return cls(
            session_id=data.get("session_id", ""),
            cwd=data.get("cwd", ""),
            window_name=data.get("window_name", ""),
            transcript_path=data.get("transcript_path", ""),
            notification_mode=data.get("notification_mode", "all"),
            provider_name=data.get("provider_name", ""),
            batch_mode=data.get("batch_mode", DEFAULT_BATCH_MODE),
            tool_call_visibility=data.get(
                "tool_call_visibility", DEFAULT_TOOL_CALL_VISIBILITY
            ),
            thread_tool_calls=data.get("thread_tool_calls", DEFAULT_THREAD_TOOL_CALLS),
            input_mode=data.get("input_mode", DEFAULT_INPUT_MODE),
            commentary_visibility=data.get(
                "commentary_visibility", DEFAULT_COMMENTARY_VISIBILITY
            ),
            external=data.get("external", False),
            origin=(
                data.get("origin", DEFAULT_WINDOW_ORIGIN)
                if data.get("origin", DEFAULT_WINDOW_ORIGIN) in WINDOW_ORIGINS
                else DEFAULT_WINDOW_ORIGIN
            ),
            panes=panes,
            pane_lifecycle_notify=data.get("pane_lifecycle_notify"),
            worktree_path=data.get("worktree_path"),
            worktree_branch=data.get("worktree_branch"),
            gemini_external_warned=data.get("gemini_external_warned", False),
            status_message_ts=data.get("status_message_ts", ""),
            toolbar_message_ts=data.get("toolbar_message_ts", ""),
            status_state=data.get("status_state", "idle"),
            created_at=data.get("created_at", 0.0),
            echo_user_input=data.get("echo_user_input", False),
        )


class WindowStateStore:
    """Per-window mode and session metadata store.

    Owns the window_states dict and all methods for reading/writing
    per-window settings: notification mode, approval mode, batch mode,
    provider name, and session/cwd association.

    Persistence and hookless-provider hooks are injected via the
    constructor:

    * ``schedule_save``: triggers a debounced save after mutations.
    * ``on_hookless_provider_switch``: called when switching to a
      hookless provider so session_map.json can be cleaned up without a
      circular dependency.
    """

    def __init__(
        self,
        *,
        schedule_save: Callable[[], None],
        on_hookless_provider_switch: Callable[[str], None],
    ) -> None:
        self.window_states: dict[str, WindowState] = {}
        self._schedule_save: Callable[[], None] = schedule_save
        self._on_hookless_provider_switch: Callable[[str], None] = (
            on_hookless_provider_switch
        )

    def reset(self) -> None:
        """Clear all state. Used for test isolation."""
        self.window_states.clear()

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Serialize window_states for state.json persistence."""
        return {k: v.to_dict() for k, v in self.window_states.items()}

    def from_dict(self, data: dict[str, Any]) -> None:
        """Load window_states from state.json data."""
        self.window_states = {
            k: WindowState.from_dict(v) for k, v in data.items() if isinstance(v, dict)
        }

    # ------------------------------------------------------------------
    # Core get/create
    # ------------------------------------------------------------------

    def get_window_state(self, window_id: str) -> WindowState:
        """Get or create window state."""
        if window_id not in self.window_states:
            self.window_states[window_id] = WindowState()
        return self.window_states[window_id]

    def update_cwd(self, window_id: str, cwd: str) -> None:
        """Update CWD for a window and schedule persistence."""
        if window_id in self.window_states:
            self.window_states[window_id].cwd = cwd
            self._schedule_save()

    def set_window_origin(self, window_id: str, origin: str) -> None:
        """Set the lifecycle origin for a window."""
        if origin not in WINDOW_ORIGINS:
            raise ValueError(f"Invalid window origin: {origin!r}")
        state = self.get_window_state(window_id)
        if state.origin == origin:
            return
        state.origin = origin
        if origin == EXTERNAL_WINDOW_ORIGIN:
            state.external = True
        self._schedule_save()

    def clear_session_fields(self, window_id: str) -> None:
        """Clear session_id and cwd for a window (session file gone)."""
        if window_id in self.window_states:
            self.window_states[window_id].session_id = ""
            self.window_states[window_id].cwd = ""
            self._schedule_save()

    def clear_window_session(self, window_id: str) -> None:
        """Clear session association for a window (e.g., after /clear command)."""
        state = self.get_window_state(window_id)
        state.session_id = ""
        state.notification_mode = "all"
        self._schedule_save()
        logger.info("Cleared session for window_id %s", window_id)

    def set_session_switch_pending(self, window_id: str) -> None:
        """Flag a window as awaiting a session switch (e.g. /resume sent from Slack).

        Records the current session_id as the one we're switching FROM so
        hookless discovery can wait for a *different* session to appear.
        No-op if the window has no tracked state yet.
        """
        import time

        state = self.window_states.get(window_id)
        if state is None:
            return
        state.session_switch_from = state.session_id
        state.session_switch_at = time.monotonic()
        logger.info(
            "Session switch pending for window %s (from %s)",
            window_id,
            state.session_switch_from or "(none)",
        )

    def clear_session_switch_pending(self, window_id: str) -> None:
        """Clear the session-switch flag (switch completed or timed out)."""
        state = self.window_states.get(window_id)
        if state is None:
            return
        state.session_switch_from = ""
        state.session_switch_at = 0.0

    def get_session_id_for_window(self, window_id: str) -> str | None:
        """Look up session_id for a window from window_states."""
        state = self.window_states.get(window_id)
        return state.session_id if state and state.session_id else None

    def has_window(self, window_id: str) -> bool:
        """Return True if window_id has a tracked state entry."""
        return window_id in self.window_states

    def iter_window_ids(self) -> list[str]:
        """Return all tracked window IDs as a snapshot list."""
        return list(self.window_states)

    def remove_window(self, window_id: str) -> bool:
        """Remove window state entry and schedule persistence.

        Returns True if the entry existed and was removed.
        """
        if window_id not in self.window_states:
            return False
        del self.window_states[window_id]
        self._schedule_save()
        return True

    # ------------------------------------------------------------------
    # Pane management
    # ------------------------------------------------------------------

    def get_pane(self, window_id: str, pane_id: str) -> PaneInfo | None:
        """Return the PaneInfo for a window/pane pair, or None if missing."""
        state = self.window_states.get(window_id)
        if state is None:
            return None
        return state.panes.get(pane_id)

    def upsert_pane(
        self,
        window_id: str,
        pane_id: str,
        *,
        name: str | None | _Sentinel = _SENTINEL,
        provider: str | None = None,
        last_active_ts: float | None = None,
        state: PaneState | None = None,
        subscribed: bool | None = None,
    ) -> PaneInfo:
        """Create or update a PaneInfo entry and schedule a save.

        Only fields that are explicitly passed are mutated; this lets callers
        update one attribute without clobbering the rest. ``name`` accepts
        ``None`` as a real value (clearing the name), so a sentinel is used to
        distinguish "not provided" from "set to None".
        """
        window_state = self.get_window_state(window_id)
        pane = window_state.panes.get(pane_id)
        if pane is None:
            pane = PaneInfo(pane_id=pane_id)
            window_state.panes[pane_id] = pane
        if not isinstance(name, _Sentinel):
            pane.name = name
        if provider is not None:
            pane.provider = provider
        if last_active_ts is not None:
            pane.last_active_ts = last_active_ts
        if state is not None:
            if state not in PANE_STATES:
                raise ValueError(f"Invalid pane state: {state!r}")
            pane.state = state
        if subscribed is not None:
            pane.subscribed = subscribed
        self._schedule_save()
        return pane

    def remove_pane(self, window_id: str, pane_id: str) -> bool:
        """Remove a pane entry. Returns True if the entry existed."""
        state = self.window_states.get(window_id)
        if state is None or pane_id not in state.panes:
            return False
        del state.panes[pane_id]
        self._schedule_save()
        return True

    def get_pane_lifecycle_notify(self, window_id: str, default: bool) -> bool:
        """Effective pane lifecycle notification setting for a window.

        Returns the per-window override when set, otherwise ``default``
        (typically the global config flag).
        """
        state = self.window_states.get(window_id)
        if state is None or state.pane_lifecycle_notify is None:
            return default
        return state.pane_lifecycle_notify

    def set_pane_lifecycle_notify(self, window_id: str, value: bool | None) -> None:
        """Persist the per-window pane lifecycle notification override.

        Pass ``None`` to clear the override and fall back to the global default.
        """
        state = self.get_window_state(window_id)
        if state.pane_lifecycle_notify == value:
            return
        state.pane_lifecycle_notify = value
        self._schedule_save()

    def was_gemini_external_warned(self, window_id: str) -> bool:
        """True if the external-Gemini shell-mode warning was already shown."""
        state = self.window_states.get(window_id)
        return bool(state and state.gemini_external_warned)

    def mark_gemini_external_warned(self, window_id: str) -> None:
        """Record that the external-Gemini warning was shown for this window."""
        state = self.get_window_state(window_id)
        if state.gemini_external_warned:
            return
        state.gemini_external_warned = True
        self._schedule_save()

    # ------------------------------------------------------------------
    # Provider management
    # ------------------------------------------------------------------

    def set_window_provider(
        self,
        window_id: str,
        provider_name: str,
        *,
        cwd: str | None = None,
        new_provider_supports_hook: bool = True,
    ) -> None:
        """Set the provider for a window. Empty string resets to config default.

        Always saves state unconditionally. When *cwd* is provided, persists it
        in the same write so provider/cwd updates stay atomic.

        When switching to a hookless provider (e.g. shell), invokes the
        ``_on_hookless_provider_switch`` callback so the caller can clear the
        stale session_map.json entry without a circular import.

        ``new_provider_supports_hook`` must be resolved by the caller (e.g.
        via ``registry.get(provider_name).capabilities.supports_hook``) so
        this layer stays free of provider imports.
        """
        state = self.get_window_state(window_id)
        old_provider = state.provider_name
        state.provider_name = provider_name
        if cwd:
            state.cwd = cwd

        # Guards: (1) only on real provider change, (2) only when non-empty
        # (empty string is a reset-to-default and must NOT trigger cleanup),
        # (3) only for hookless providers. Session fields are cleared only when
        # set, but the hookless-switch callback is always invoked for hookless.
        if (
            old_provider != provider_name
            and provider_name
            and not new_provider_supports_hook
        ):
            if state.session_id:
                state.session_id = ""
                state.transcript_path = ""
            self._on_hookless_provider_switch(window_id)

        self._schedule_save()

    # ------------------------------------------------------------------
    # Notification mode
    # ------------------------------------------------------------------

    _NOTIFICATION_MODES = NOTIFICATION_MODES

    def get_notification_mode(self, window_id: str) -> str:
        """Get notification mode for a window (default: 'all')."""
        state = self.window_states.get(window_id)
        return state.notification_mode if state else "all"

    def set_notification_mode(self, window_id: str, mode: str) -> None:
        """Set notification mode for a window."""
        if mode not in self._NOTIFICATION_MODES:
            raise ValueError(f"Invalid notification mode: {mode!r}")
        state = self.get_window_state(window_id)
        if state.notification_mode != mode:
            state.notification_mode = mode
            self._schedule_save()

    def cycle_notification_mode(self, window_id: str) -> str:
        """Cycle notify mode: all → errors_only → muted → silent → all. Returns new mode."""
        current = self.get_notification_mode(window_id)
        modes = self._NOTIFICATION_MODES
        idx = modes.index(current) if current in modes else 0
        new_mode = modes[(idx + 1) % len(modes)]
        self.set_notification_mode(window_id, new_mode)
        return new_mode

    # ------------------------------------------------------------------
    # Batch mode
    # ------------------------------------------------------------------

    def get_batch_mode(self, window_id: str) -> str:
        """Get batch mode for a window (default: 'batched')."""
        state = self.window_states.get(window_id)
        mode = state.batch_mode if state else DEFAULT_BATCH_MODE
        return mode if mode in BATCH_MODES else DEFAULT_BATCH_MODE

    def set_batch_mode(self, window_id: str, mode: str) -> None:
        """Set batch mode for a window."""
        if mode not in BATCH_MODES:
            raise ValueError(f"Invalid batch mode: {mode!r}")
        state = self.get_window_state(window_id)
        if state.batch_mode != mode:
            state.batch_mode = mode
            self._schedule_save()

    def cycle_batch_mode(self, window_id: str) -> str:
        """Toggle batch mode: batched ↔ verbose. Returns new mode."""
        current = self.get_batch_mode(window_id)
        new_mode = "verbose" if current == "batched" else "batched"
        self.set_batch_mode(window_id, new_mode)
        return new_mode

    # ------------------------------------------------------------------
    # Tool-call visibility
    # ------------------------------------------------------------------

    _TOOL_CALL_VISIBILITY_MODES = TOOL_CALL_VISIBILITY_MODES

    def get_tool_call_visibility(self, window_id: str) -> str:
        """Get tool-call visibility for a window (default: 'default')."""
        state = self.window_states.get(window_id)
        raw = state.tool_call_visibility if state else DEFAULT_TOOL_CALL_VISIBILITY
        return normalize_tool_call_visibility(raw)

    def set_tool_call_visibility(self, window_id: str, mode: str) -> None:
        """Set tool-call visibility for a window (accepts the legacy ``shown``)."""
        mode = normalize_tool_call_visibility(mode)
        if mode not in self._TOOL_CALL_VISIBILITY_MODES:
            raise ValueError(f"Invalid tool_call_visibility: {mode!r}")
        state = self.get_window_state(window_id)
        if state.tool_call_visibility != mode:
            state.tool_call_visibility = mode
            self._schedule_save()

    def cycle_tool_call_visibility(self, window_id: str) -> str:
        """Cycle detail: default → full → calls → hidden → default. Returns new mode."""
        current = self.get_tool_call_visibility(window_id)
        modes = self._TOOL_CALL_VISIBILITY_MODES
        idx = modes.index(current) if current in modes else 0
        new_mode = modes[(idx + 1) % len(modes)]
        self.set_tool_call_visibility(window_id, new_mode)
        return new_mode

    # ------------------------------------------------------------------
    # Tool-call threading
    # ------------------------------------------------------------------

    _THREAD_TOOL_CALLS_MODES = THREAD_TOOL_CALLS_MODES

    def get_thread_tool_calls(self, window_id: str) -> str:
        """Get tool-call threading mode for a window (default: 'default')."""
        state = self.window_states.get(window_id)
        return state.thread_tool_calls if state else DEFAULT_THREAD_TOOL_CALLS

    def set_thread_tool_calls(self, window_id: str, mode: str) -> None:
        """Set tool-call threading mode for a window."""
        if mode not in self._THREAD_TOOL_CALLS_MODES:
            raise ValueError(f"Invalid thread_tool_calls: {mode!r}")
        state = self.get_window_state(window_id)
        if state.thread_tool_calls != mode:
            state.thread_tool_calls = mode
            self._schedule_save()

    def cycle_thread_tool_calls(self, window_id: str) -> str:
        """Cycle threading mode: default → on → off → default. Returns new mode."""
        current = self.get_thread_tool_calls(window_id)
        modes = self._THREAD_TOOL_CALLS_MODES
        idx = modes.index(current) if current in modes else 0
        new_mode = modes[(idx + 1) % len(modes)]
        self.set_thread_tool_calls(window_id, new_mode)
        return new_mode

    # ------------------------------------------------------------------
    # Input mode (auto / manual)
    # ------------------------------------------------------------------

    _INPUT_MODES = INPUT_MODES

    def get_input_mode(self, window_id: str) -> str:
        """Get input mode for a window (default: 'auto')."""
        state = self.window_states.get(window_id)
        return state.input_mode if state else DEFAULT_INPUT_MODE

    def set_input_mode(self, window_id: str, mode: str) -> None:
        """Set input mode for a window ('auto' | 'manual')."""
        if mode not in self._INPUT_MODES:
            raise ValueError(f"Invalid input_mode: {mode!r}")
        state = self.get_window_state(window_id)
        if state.input_mode != mode:
            state.input_mode = mode
            self._schedule_save()

    def toggle_input_mode(self, window_id: str) -> str:
        """Flip input mode between 'auto' and 'manual'. Returns the new mode."""
        new_mode = "auto" if self.get_input_mode(window_id) == "manual" else "manual"
        self.set_input_mode(window_id, new_mode)
        return new_mode

    # ------------------------------------------------------------------
    # Commentary visibility (shown / hidden)
    # ------------------------------------------------------------------

    _COMMENTARY_VISIBILITY_MODES = COMMENTARY_VISIBILITY_MODES

    def get_commentary_visibility(self, window_id: str) -> str:
        """Get commentary visibility for a window (default: 'shown')."""
        state = self.window_states.get(window_id)
        return state.commentary_visibility if state else DEFAULT_COMMENTARY_VISIBILITY

    def set_commentary_visibility(self, window_id: str, mode: str) -> None:
        """Set commentary visibility for a window ('shown' | 'hidden')."""
        if mode not in self._COMMENTARY_VISIBILITY_MODES:
            raise ValueError(f"Invalid commentary_visibility: {mode!r}")
        state = self.get_window_state(window_id)
        if state.commentary_visibility != mode:
            state.commentary_visibility = mode
            self._schedule_save()

    def toggle_commentary_visibility(self, window_id: str) -> str:
        """Flip commentary visibility between 'shown' and 'hidden'."""
        new_mode = (
            "hidden"
            if self.get_commentary_visibility(window_id) == "shown"
            else "shown"
        )
        self.set_commentary_visibility(window_id, new_mode)
        return new_mode

    # ------------------------------------------------------------------
    # Stale state pruning
    # ------------------------------------------------------------------

    def prune_stale_window_states(
        self,
        live_window_ids: set[str],
        session_map_wids: set[str],
        bound_window_ids: set[str],
    ) -> bool:
        """Remove window_states not in session_map, not bound, and not live.

        Returns True if any changes were made.
        """
        stale = [
            wid
            for wid in self.window_states
            if (
                wid not in session_map_wids
                and wid not in bound_window_ids
                and wid not in live_window_ids
            )
        ]
        if not stale:
            return False
        for wid in stale:
            logger.info("Pruning stale window_state: %s", wid)
            del self.window_states[wid]
        self._schedule_save()
        return True


_active_store: WindowStateStore | None = None


def is_window_store_wired() -> bool:
    """Return True if SessionManager has installed the module-level store."""
    return _active_store is not None


def get_window_store() -> WindowStateStore:
    """Return the SessionManager-owned WindowStateStore.

    Raises:
        RuntimeError: when called before SessionManager has constructed
        and installed the store.
    """
    if _active_store is None:
        raise RuntimeError(
            "WindowStateStore not yet wired. "
            "Instantiate SessionManager() before accessing window_store."
        )
    return _active_store


def install_window_store(store: WindowStateStore) -> None:
    """Install the SessionManager-owned store as the module-level singleton.

    Called once by ``SessionManager.__post_init__``. Replaces any
    previously installed store (used by tests that build a fresh
    SessionManager).
    """
    global _active_store
    _active_store = store


class _WindowStoreProxy:
    """Backward-compat module-level facade that resolves to the wired store.

    All attribute access delegates to the SessionManager-owned
    ``WindowStateStore``. Raises ``RuntimeError`` if accessed before
    SessionManager has installed an instance.
    """

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        return getattr(get_window_store(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(get_window_store(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(get_window_store(), name)

    def __repr__(self) -> str:
        if _active_store is None:
            return "<WindowStoreProxy unwired>"
        return f"<WindowStoreProxy → {_active_store!r}>"


window_store: WindowStateStore = cast("WindowStateStore", _WindowStoreProxy())

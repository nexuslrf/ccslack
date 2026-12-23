"""Tests for session-switch detection on /resume from Slack."""

import pytest

from ccslack.handlers.agent_input import _is_session_switch_command


def test_resume_detected():
    assert _is_session_switch_command("/resume") is True


def test_fork_detected():
    assert _is_session_switch_command("/fork") is True


def test_clone_detected():
    assert _is_session_switch_command("/clone") is True


def test_import_detected():
    assert _is_session_switch_command("/import") is True


def test_case_insensitive():
    assert _is_session_switch_command("/RESUME") is True
    assert _is_session_switch_command("/Resume") is True


def test_resume_with_args_detected():
    assert _is_session_switch_command("/resume --last") is True


def test_normal_text_not_detected():
    assert _is_session_switch_command("hello world") is False
    assert _is_session_switch_command("fix the bug") is False


def test_ccslack_commands_not_detected():
    assert _is_session_switch_command("/ccslack resume") is False
    assert _is_session_switch_command("/ccslack kill") is False


def test_new_not_detected():
    # /new collides with bot-native /ccslack new — must not trigger switch.
    assert _is_session_switch_command("/new") is False


def test_empty_text_not_detected():
    assert _is_session_switch_command("") is False
    assert _is_session_switch_command("   ") is False


@pytest.mark.asyncio
async def test_deliver_sets_switch_pending(monkeypatch):
    """deliver_to_agent flags the window when /resume is forwarded."""
    from ccslack.handlers import agent_input
    from ccslack.window_state_store import window_store

    # Stub tmux send_keys so no real tmux is needed.
    async def _noop_send(*a, **kw):
        return None

    monkeypatch.setattr(agent_input.tmux_manager, "send_keys", _noop_send)
    monkeypatch.setattr(
        agent_input,
        "shell_capture",
        type("S", (), {"is_shell_window": staticmethod(lambda _: False)})(),
    )
    monkeypatch.setattr(
        agent_input,
        "shell_marker",
        type("M", (), {"has_marker": staticmethod(lambda _: False)})(),
    )

    async def _fake_open_toolbar(_client, _channel, _wid):
        pass

    monkeypatch.setattr("ccslack.handlers.toolbar.open_toolbar", _fake_open_toolbar)

    # Ensure the window exists in the store.
    store = window_store
    store.get_window_state("@9")  # creates if absent
    store.window_states["@9"].session_id = "session-A"

    class _FakeClient:
        async def chat_postEphemeral(self, **kw):  # noqa: N802
            return {"ok": True}

    await agent_input.deliver_to_agent(_FakeClient(), "C1", "@9", "/resume")

    state = store.window_states.get("@9")
    assert state is not None
    assert state.session_switch_from != ""
    assert state.session_switch_at > 0


@pytest.mark.asyncio
async def test_deliver_does_not_flag_normal_text(monkeypatch):
    from ccslack.handlers import agent_input
    from ccslack.window_state_store import window_store

    async def _noop_send(*a, **kw):
        return None

    monkeypatch.setattr(agent_input.tmux_manager, "send_keys", _noop_send)
    monkeypatch.setattr(
        agent_input,
        "shell_capture",
        type("S", (), {"is_shell_window": staticmethod(lambda _: False)})(),
    )
    monkeypatch.setattr(
        agent_input,
        "shell_marker",
        type("M", (), {"has_marker": staticmethod(lambda _: False)})(),
    )

    async def _fake_open_toolbar(_client, _channel, _wid):
        pass

    monkeypatch.setattr("ccslack.handlers.toolbar.open_toolbar", _fake_open_toolbar)

    store = window_store
    store.get_window_state("@10")

    class _FakeClient:
        async def chat_postEphemeral(self, **kw):  # noqa: N802
            return {"ok": True}

    await agent_input.deliver_to_agent(_FakeClient(), "C1", "@10", "hello")

    state = store.window_states.get("@10")
    assert state is not None
    assert state.session_switch_from == ""
    assert state.session_switch_at == 0.0


def test_set_and_clear_switch_pending():
    from ccslack.window_state_store import window_store

    store = window_store
    state = store.get_window_state("@11")
    original_sid = state.session_id

    store.set_session_switch_pending("@11")
    assert state.session_switch_from == original_sid
    assert state.session_switch_at > 0

    store.clear_session_switch_pending("@11")
    assert state.session_switch_from == ""
    assert state.session_switch_at == 0.0


@pytest.mark.asyncio
async def test_reconcile_clears_completed_switch_pending(monkeypatch):
    from ccslack.session_lifecycle import session_lifecycle
    from ccslack.session_monitor import SessionMonitor
    from ccslack.thread_router import thread_router
    from ccslack.window_state_store import window_store

    old_map = {"@19": {"session_id": "session-old"}}
    new_map = {"@19": {"session_id": "session-new"}}
    session_lifecycle.initialize(old_map)
    thread_router.bind_channel("C19", "@19", window_name="test")
    state = window_store.get_window_state("@19")
    state.session_id = "session-old"
    window_store.set_session_switch_pending("@19")
    assert state.session_switch_from == "session-old"

    monitor = SessionMonitor()

    async def _new_map():
        return new_map

    monkeypatch.setattr(monitor, "_load_current_session_map", _new_map)
    await monitor._detect_and_cleanup_changes()

    assert state.session_switch_from == ""
    assert state.session_switch_at == 0.0
    session_lifecycle.initialize({})


@pytest.mark.asyncio
async def test_missing_session_map_entry_allows_initial_discovery(monkeypatch):
    from types import SimpleNamespace
    import ccslack.session_monitor as monitor_mod
    from ccslack.session_monitor import SessionMonitor
    from ccslack.thread_router import thread_router
    from ccslack.window_state_store import window_store

    class _Provider:
        def __init__(self):
            self.capabilities = SimpleNamespace(
                supports_hookless_discovery=True, name="codex"
            )
            self.calls = []

        def discover_transcript(self, cwd, window_key, **kwargs):
            self.calls.append(kwargs)
            return None

    provider = _Provider()
    monkeypatch.setattr(
        monitor_mod, "get_provider_for_window", lambda *_a, **_k: provider
    )
    window_store.window_states.clear()
    thread_router.reset()
    thread_router.bind_channel("C1", "@1", window_name="test")
    state = window_store.get_window_state("@1")
    state.provider_name = "codex"
    state.session_id = "session-current"
    state.created_at = 123.0
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.get_session_map_window_ids",
        lambda: set(),
    )
    window = SimpleNamespace(window_id="@1", cwd="/x", pane_tty="")
    await SessionMonitor()._discover_hookless_sessions([window])
    assert provider.calls[-1]["max_age"] == monitor_mod._HOOKLESS_REDISCOVERY_MAX_AGE
    assert provider.calls[-1]["min_mtime"] == 123.0

    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.get_session_map_window_ids",
        lambda: {"@1"},
    )
    await SessionMonitor()._discover_hookless_sessions([window])
    assert provider.calls[-1]["max_age"] == monitor_mod._HOOKLESS_REDISCOVERY_MAX_AGE
    assert provider.calls[-1]["min_mtime"] == 0.0


@pytest.mark.asyncio
async def test_missing_session_map_entry_rebinds_same_session(monkeypatch):
    from types import SimpleNamespace
    import ccslack.session_monitor as monitor_mod
    from ccslack.providers.base import SessionStartEvent
    from ccslack.session_monitor import SessionMonitor
    from ccslack.thread_router import thread_router
    from ccslack.window_state_store import window_store

    event = SessionStartEvent(
        session_id="session-current",
        cwd="/x",
        transcript_path="/tmp/session-current.jsonl",
        window_key="@1",
    )

    class _Provider:
        capabilities = SimpleNamespace(supports_hookless_discovery=True, name="codex")

        def discover_transcript(self, cwd, window_key, **kwargs):
            return event

    provider = _Provider()
    written = []
    monkeypatch.setattr(
        monitor_mod, "get_provider_for_window", lambda *_a, **_k: provider
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.get_session_map_window_ids",
        lambda: set(),
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.register_hookless_session",
        lambda *_a: None,
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.write_hookless_session_map",
        lambda window_id, session_id, *_a: written.append((window_id, session_id)),
    )
    window_store.window_states.clear()
    thread_router.reset()
    thread_router.bind_channel("C1", "@1", window_name="test")
    state = window_store.get_window_state("@1")
    state.provider_name = "codex"
    state.session_id = "session-current"
    state.created_at = 123.0
    window = SimpleNamespace(window_id="@1", cwd="/x", pane_tty="")
    await SessionMonitor()._discover_hookless_sessions([window])
    assert written == [("@1", "session-current")]

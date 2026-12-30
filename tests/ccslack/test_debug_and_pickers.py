import json
from types import SimpleNamespace

import pytest

from ccslack.config import config
from ccslack.handlers.debug import (
    format_diagnostics_blocks,
    format_relative_age,
    gather_channel_diagnostics,
    handle_debug,
)
from ccslack.handlers.resume import format_session_button_label
from ccslack.session import session_manager
from ccslack.slack_client import FakeSlackClient
from ccslack.thread_router import thread_router
from ccslack.window_state_store import window_store


@pytest.fixture(autouse=True)
def _clean_state():
    window_store.window_states.clear()
    thread_router.reset()
    yield
    window_store.window_states.clear()
    thread_router.reset()


def test_format_relative_age_ranges():
    now = 1_700_000_000.0
    assert format_relative_age(0, now=now) == ""
    assert format_relative_age(now - 30, now=now) == "just now"
    assert format_relative_age(now - 300, now=now) == "5m ago"
    assert format_relative_age(now - 7200, now=now) == "2h ago"
    assert format_relative_age(now - 3 * 86400, now=now) == "3d ago"


def test_format_session_button_label_includes_age_star_and_worktree():
    now = 1_700_000_000.0
    label = format_session_button_label(
        "sess-1",
        "Fix resume across providers",
        now - 300,
        current_session_id="sess-1",
        transcript_path="/home/testuser/.claude/projects/-repo-.claude-worktrees-feat-x/sess-1.jsonl",
        now=now,
    )
    assert label.startswith("★ 5m ago · [wt:feat-x] Fix resume")
    assert len(label) <= 75


def test_format_session_button_label_truncates_to_slack_limit():
    now = 1_700_000_000.0
    label = format_session_button_label(
        "sess-2",
        "x" * 200,
        now - 120,
        now=now,
    )
    assert len(label) <= 75
    assert label.startswith("2m ago · ")
    assert label.endswith("…")


@pytest.mark.asyncio
async def test_gather_channel_diagnostics_healthy_session(tmp_path, monkeypatch):
    transcript = tmp_path / "sess-ok.jsonl"
    transcript.write_text('{"role":"assistant"}\n')
    session_map = tmp_path / "session_map.json"
    session_map.write_text(
        json.dumps(
            {
                f"{config.tmux_session_name}:@10": {
                    "session_id": "sess-ok",
                    "cwd": str(tmp_path),
                    "transcript_path": str(transcript),
                    "provider_name": "claude",
                }
            }
        )
    )
    monitor_state = tmp_path / "monitor_state.json"
    monitor_state.write_text(
        json.dumps(
            {
                "tracked_sessions": {
                    "sess-ok": {
                        "session_id": "sess-ok",
                        "file_path": str(transcript),
                        "last_byte_offset": transcript.stat().st_size,
                    }
                },
                "events_offset": 0,
            }
        )
    )
    monkeypatch.setattr(config, "session_map_file", session_map)
    monkeypatch.setattr(config, "monitor_state_file", monitor_state)

    session_manager.set_window_provider("@10", "claude", cwd=str(tmp_path))
    state = window_store.get_window_state("@10")
    state.session_id = "sess-ok"
    state.transcript_path = str(transcript)
    thread_router.bind_channel("C10", "@10", window_name="proj")

    fake_win = SimpleNamespace(
        window_id="@10",
        cwd=str(tmp_path),
        pane_current_command="claude",
        pane_tty="/dev/pts/10",
    )

    async def _find(_wid):
        return fake_win

    monkeypatch.setattr("ccslack.handlers.debug.tmux_manager.find_window_by_id", _find)
    monkeypatch.setattr(
        "ccslack.handlers.debug._inspect_process",
        lambda _tty, _prov, _cwd: (1234, "claude --resume sess-ok", "4m 10s", "sess-ok"),
    )

    diag = await gather_channel_diagnostics("C10", "@10")
    assert diag.tmux_alive is True
    assert diag.map_present is True
    assert diag.warnings == []
    blocks, fallback = format_diagnostics_blocks(diag)
    assert "0 warning(s)" in fallback
    assert "PID `1234`" in blocks[0]["text"]["text"]


@pytest.mark.asyncio
async def test_gather_channel_diagnostics_flags_missing_map_and_lag(
    tmp_path, monkeypatch
):
    transcript = tmp_path / "sess-lag.jsonl"
    transcript.write_text("a" * 10000)
    monkeypatch.setattr(config, "session_map_file", tmp_path / "missing_map.json")
    monitor_state = tmp_path / "monitor_state.json"
    monitor_state.write_text(
        json.dumps(
            {
                "tracked_sessions": {
                    "sess-lag": {
                        "session_id": "sess-lag",
                        "file_path": str(transcript),
                        "last_byte_offset": 0,
                    }
                }
            }
        )
    )
    monkeypatch.setattr(config, "monitor_state_file", monitor_state)

    session_manager.set_window_provider("@11", "codex", cwd=str(tmp_path))
    state = window_store.get_window_state("@11")
    state.session_id = "sess-lag"
    state.transcript_path = str(transcript)
    thread_router.bind_channel("C11", "@11", window_name="proj")

    async def _none(_wid):
        return None

    monkeypatch.setattr("ccslack.handlers.debug.tmux_manager.find_window_by_id", _none)

    diag = await gather_channel_diagnostics("C11", "@11")
    joined = "\n".join(diag.warnings)
    assert "missing" in joined
    assert "session_map.json" in joined
    assert "unread transcript lag" in joined


@pytest.mark.asyncio
async def test_handle_debug_rejects_unbound_channel():
    client = FakeSlackClient()
    await handle_debug(client, "C_UNBOUND", "U1")
    call = client.last_call("chat_postEphemeral")
    assert "isn't bound" in call.kwargs["text"]

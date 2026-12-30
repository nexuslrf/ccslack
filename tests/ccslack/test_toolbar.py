import asyncio

import pytest

from ccslack.handlers import toolbar
from ccslack.session import session_manager
from ccslack.slack_client import FakeSlackClient


def _has_codeblock(blocks: list[dict], needle: str) -> bool:
    for block in blocks:
        if block.get("type") != "section":
            continue
        text = block.get("text", {}).get("text", "")
        if text.startswith("```") and needle in text:
            return True
    return False


def test_build_toolbar_blocks_includes_pane_codeblock():
    session_manager.set_window_provider("@30", "claude", cwd="/tmp")
    blocks, _ = toolbar.build_toolbar_blocks("@30", "hello from the pane")
    assert _has_codeblock(blocks, "hello from the pane")


def test_build_toolbar_blocks_without_pane_omits_codeblock():
    session_manager.set_window_provider("@31", "claude", cwd="/tmp")
    blocks, _ = toolbar.build_toolbar_blocks("@31")
    assert not any(
        b.get("type") == "section"
        and b.get("text", {}).get("text", "").startswith("```")
        for b in blocks
    )


@pytest.mark.asyncio
async def test_open_toolbar_posts_live_text_and_starts_refresh(monkeypatch):
    session_manager.set_window_provider("@32", "claude", cwd="/tmp")

    panes = iter(["first pane", "first pane", "second pane"])

    async def fake_snippet(window_id, lines=12):  # noqa: ARG001
        return next(panes, "second pane")

    async def fake_find(window_id):  # noqa: ARG001
        return object()

    monkeypatch.setattr(toolbar, "_capture_pane_snippet", fake_snippet)
    monkeypatch.setattr(toolbar.tmux_manager, "find_window_by_id", fake_find)
    monkeypatch.setattr(toolbar, "REFRESH_INTERVAL", 0.01)

    client = FakeSlackClient()
    client.returns["chat_postMessage"] = {"ok": True, "ts": "111.222"}

    ts = await toolbar.open_toolbar(client, "C0LIVE", "@32")
    assert ts == "111.222"

    post = client.last_call("chat_postMessage")
    assert _has_codeblock(post.kwargs["blocks"], "first pane")

    # Refresh loop should chat.update once the pane changes.
    for _ in range(20):
        await asyncio.sleep(0.01)
        if client.call_count("chat_update"):
            break
    assert client.call_count("chat_update") >= 1
    update = client.last_call("chat_update")
    assert _has_codeblock(update.kwargs["blocks"], "second pane")

    toolbar._stop_refresh(ts)
    assert ts not in toolbar._active_toolbars


@pytest.mark.asyncio
async def test_refresh_loop_stops_when_window_dies(monkeypatch):
    session_manager.set_window_provider("@33", "claude", cwd="/tmp")

    async def fake_snippet(window_id, lines=12):  # noqa: ARG001
        return "pane"

    async def dead_window(window_id):  # noqa: ARG001
        return None

    monkeypatch.setattr(toolbar, "_capture_pane_snippet", fake_snippet)
    monkeypatch.setattr(toolbar.tmux_manager, "find_window_by_id", dead_window)
    monkeypatch.setattr(toolbar, "REFRESH_INTERVAL", 0.01)

    client = FakeSlackClient()
    client.returns["chat_postMessage"] = {"ok": True, "ts": "333.444"}

    ts = await toolbar.open_toolbar(client, "C0DEAD", "@33")
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ts not in toolbar._active_toolbars:
            break
    assert ts not in toolbar._active_toolbars


def test_toolbar_blocks_include_expand_button():
    blocks, _ = toolbar.build_toolbar_blocks("@32", "pane text")
    util_rows = [
        b
        for b in blocks
        if b["type"] == "actions"
        and any(e.get("action_id") == "ccslack_toolbar_expand" for e in b["elements"])
    ]
    assert len(util_rows) == 1
    # The expand button sits with Close in the same utility row.
    assert any(
        e.get("action_id") == "ccslack_toolbar_close" for e in util_rows[0]["elements"]
    )


def test_toolbar_snippet_clipped_to_lines():
    pane = "\n".join(f"line{i}" for i in range(30))
    blocks, _ = toolbar.build_toolbar_blocks("@32", pane, lines=20)
    code = [b for b in blocks if b["type"] == "section" and "```" in b["text"]["text"]][
        0
    ]["text"]["text"]
    assert "line29" in code
    assert "line9" not in code  # only the last 20 lines
    assert "line10" in code


@pytest.mark.asyncio
async def test_open_toolbar_closes_previous_toolbars_in_same_channel(monkeypatch):
    session_manager.set_window_provider("@40", "claude", cwd="/tmp")
    session_manager.set_window_provider("@41", "claude", cwd="/tmp")

    async def fake_snippet(window_id, lines=12):  # noqa: ARG001
        return "pane"

    async def fake_find(window_id):  # noqa: ARG001
        return object()

    monkeypatch.setattr(toolbar, "_capture_pane_snippet", fake_snippet)
    monkeypatch.setattr(toolbar.tmux_manager, "find_window_by_id", fake_find)
    monkeypatch.setattr(toolbar, "REFRESH_INTERVAL", 60.0)

    client = FakeSlackClient()
    client.returns["chat_postMessage"] = {"ok": True, "ts": "100.1"}
    ts1 = await toolbar.open_toolbar(client, "C0ONE", "@40")
    assert ts1 == "100.1"

    client.returns["chat_postMessage"] = {"ok": True, "ts": "200.1"}
    ts_other = await toolbar.open_toolbar(client, "C0OTHER", "@41")
    assert ts_other == "200.1"

    client.returns["chat_postMessage"] = {"ok": True, "ts": "100.2"}
    ts2 = await toolbar.open_toolbar(client, "C0ONE", "@40")
    assert ts2 == "100.2"

    assert "100.1" not in toolbar._active_toolbars
    assert "100.2" in toolbar._active_toolbars
    assert "200.1" in toolbar._active_toolbars
    deletes = [c for c in client.calls if c.method == "chat_delete"]
    assert [(c.kwargs["channel"], c.kwargs["ts"]) for c in deletes] == [
        ("C0ONE", "100.1")
    ]

    toolbar._stop_refresh("100.2")
    toolbar._stop_refresh("200.1")


@pytest.mark.asyncio
async def test_open_toolbar_closes_persisted_pre_restart_toolbar(monkeypatch):
    from ccslack.window_state_store import window_store

    session_manager.set_window_provider("@42", "claude", cwd="/tmp")
    window_store.get_window_state("@42").toolbar_message_ts = "999.0"

    async def fake_snippet(window_id, lines=12):  # noqa: ARG001
        return "pane"

    monkeypatch.setattr(toolbar, "_capture_pane_snippet", fake_snippet)
    monkeypatch.setattr(toolbar, "REFRESH_INTERVAL", 60.0)

    client = FakeSlackClient()
    client.returns["chat_postMessage"] = {"ok": True, "ts": "999.1"}
    ts = await toolbar.open_toolbar(client, "C0RESTART", "@42")
    assert ts == "999.1"
    assert window_store.get_window_state("@42").toolbar_message_ts == "999.1"
    deletes = [c for c in client.calls if c.method == "chat_delete"]
    assert [(c.kwargs["channel"], c.kwargs["ts"]) for c in deletes] == [
        ("C0RESTART", "999.0")
    ]
    toolbar._stop_refresh("999.1")


@pytest.mark.asyncio
async def test_concurrent_open_toolbar_leaves_only_one_active(monkeypatch):
    session_manager.set_window_provider("@43", "claude", cwd="/tmp")
    seq = iter(["500.1", "500.2"])

    async def fake_snippet(window_id, lines=12):  # noqa: ARG001
        await asyncio.sleep(0.01)
        return "pane"

    monkeypatch.setattr(toolbar, "_capture_pane_snippet", fake_snippet)
    monkeypatch.setattr(toolbar, "REFRESH_INTERVAL", 60.0)

    client = FakeSlackClient()
    orig_post = client.chat_postMessage

    async def fake_post(**kwargs):
        client.returns["chat_postMessage"] = {"ok": True, "ts": next(seq)}
        return await orig_post(**kwargs)

    monkeypatch.setattr(client, "chat_postMessage", fake_post)
    ts_a, ts_b = await asyncio.gather(
        toolbar.open_toolbar(client, "C0RACE", "@43"),
        toolbar.open_toolbar(client, "C0RACE", "@43"),
    )
    active_for_channel = [
        ts for ts, s in toolbar._active_toolbars.items() if s.channel_id == "C0RACE"
    ]
    assert active_for_channel == [ts_b]
    assert ts_a != ts_b
    deletes = [c for c in client.calls if c.method == "chat_delete"]
    assert [(c.kwargs["channel"], c.kwargs["ts"]) for c in deletes] == [
        ("C0RACE", ts_a)
    ]
    toolbar._stop_refresh(ts_b)

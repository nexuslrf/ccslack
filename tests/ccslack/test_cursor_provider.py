import json
import os
from pathlib import Path
import sqlite3

import pytest

from ccslack.providers import (
    detect_provider_from_command,
    detect_provider_from_transcript_path,
)
from ccslack.providers import cursor as cursor_mod
from ccslack.providers.cursor import CursorProvider


def _make_store(path: Path, messages: list) -> None:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    for i, msg in enumerate(messages):
        data = msg if isinstance(msg, bytes) else json.dumps(msg).encode()
        con.execute("INSERT INTO blobs (id, data) VALUES (?, ?)", (f"id{i}", data))
    con.commit()
    con.close()


_CONVERSATION = [
    {"role": "system", "content": "you are cursor"},
    {
        "role": "user",
        "content": [{"type": "text", "text": "<user_query>hi</user_query>"}],
    },
    {
        "role": "assistant",
        "content": [
            {"type": "redacted-reasoning", "data": "xxxx"},
            {"type": "text", "text": "Doing it."},
            {
                "type": "tool-call",
                "toolCallId": "tc1",
                "toolName": "Shell",
                "args": {"command": "ls -la"},
            },
        ],
    },
    b"\x12\x9c\x06\x99\x06binary-protobuf-dag-node",
    {
        "role": "tool",
        "content": [
            {
                "type": "tool-result",
                "toolCallId": "tc1",
                "toolName": "Shell",
                "result": "file1\nfile2",
            }
        ],
    },
    {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
]


def test_make_launch_args():
    p = CursorProvider()
    assert p.make_launch_args() == ""
    assert p.make_launch_args(use_continue=True) == "--continue"
    assert p.make_launch_args("8782f8a7-6254-43d2-9a1f-c32bf9257a44") == (
        "--resume 8782f8a7-6254-43d2-9a1f-c32bf9257a44"
    )


def test_make_launch_args_rejects_shell_metachars():
    with pytest.raises(ValueError):
        CursorProvider().make_launch_args("abc; rm -rf /")


def test_read_transcript_file_skips_binary_and_advances_offset(tmp_path):
    store = tmp_path / "store.db"
    _make_store(store, _CONVERSATION)
    entries, offset = CursorProvider().read_transcript_file(str(store), 0)
    # 5 JSON messages kept, binary DAG node skipped, offset = last rowid (6).
    assert len(entries) == 5
    assert offset == 6
    assert [e["role"] for e in entries] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


def test_read_transcript_file_incremental(tmp_path):
    store = tmp_path / "store.db"
    _make_store(store, _CONVERSATION)
    entries, offset = CursorProvider().read_transcript_file(str(store), 3)
    # rowids 4 (binary, skipped), 5 (tool), 6 (assistant)
    assert [e["role"] for e in entries] == ["tool", "assistant"]
    assert offset == 6


def test_read_transcript_file_strips_wal_suffix(tmp_path):
    store = tmp_path / "store.db"
    _make_store(store, _CONVERSATION)
    entries, _ = CursorProvider().read_transcript_file(str(store) + "-wal", 0)
    assert len(entries) == 5


def test_read_transcript_file_missing_db_is_graceful(tmp_path):
    entries, offset = CursorProvider().read_transcript_file(
        str(tmp_path / "nope.db"), 7
    )
    assert entries == []
    assert offset == 7


def test_parse_transcript_entries_emits_text_and_tool_pairing(tmp_path):
    store = tmp_path / "store.db"
    _make_store(store, _CONVERSATION)
    p = CursorProvider()
    entries, _ = p.read_transcript_file(str(store), 0)
    messages, pending = p.parse_transcript_entries(entries, {})

    kinds = [(m.content_type, m.text) for m in messages]
    assert ("text", "Doing it.") in kinds
    assert ("text", "Done.") in kinds
    tool_use = next(m for m in messages if m.content_type == "tool_use")
    tool_result = next(m for m in messages if m.content_type == "tool_result")
    assert tool_use.tool_use_id == "tc1"
    assert "Shell" in tool_use.text and "ls -la" in tool_use.text
    assert tool_result.tool_use_id == "tc1"
    assert tool_result.text == "file1\nfile2"
    user_msg = next(m for m in messages if m.role == "user")
    assert user_msg.text == "hi"
    assert pending == {}


def test_discover_transcript_matches_cwd_hash(tmp_path, monkeypatch):
    chats_root = tmp_path / "chats"
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: chats_root)

    cwd = tmp_path / "proj"
    cwd.mkdir()
    project_hash = cursor_mod.project_hash(str(cwd))
    agent_dir = chats_root / project_hash / "agent-xyz"
    agent_dir.mkdir(parents=True)
    _make_store(agent_dir / "store.db", _CONVERSATION)

    event = CursorProvider().discover_transcript(str(cwd), "ccslack:@1")
    assert event is not None
    assert event.session_id == "agent-xyz"
    assert event.cwd == str(cwd.resolve())
    assert event.transcript_path.endswith("store.db")
    assert event.window_key == "ccslack:@1"


def test_discover_transcript_prefers_wal_path(tmp_path, monkeypatch):
    chats_root = tmp_path / "chats"
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: chats_root)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    agent_dir = chats_root / cursor_mod.project_hash(str(cwd)) / "agent-1"
    agent_dir.mkdir(parents=True)
    _make_store(agent_dir / "store.db", _CONVERSATION)
    (agent_dir / "store.db-wal").write_bytes(b"wal")

    event = CursorProvider().discover_transcript(str(cwd), "ccslack:@1")
    assert event is not None
    assert event.transcript_path.endswith("store.db-wal")


def test_discover_transcript_none_when_no_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: tmp_path / "chats")
    assert CursorProvider().discover_transcript(str(tmp_path), "ccslack:@1") is None


def test_discover_transcript_respects_max_age(tmp_path, monkeypatch):
    chats_root = tmp_path / "chats"
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: chats_root)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    agent_dir = chats_root / cursor_mod.project_hash(str(cwd)) / "agent-old"
    agent_dir.mkdir(parents=True)
    store = agent_dir / "store.db"
    _make_store(store, _CONVERSATION)
    old = 1_000_000.0
    os.utime(store, (old, old))

    assert (
        CursorProvider().discover_transcript(str(cwd), "ccslack:@1", max_age=60.0)
        is None
    )


def test_detection_from_command_and_path():
    assert (
        detect_provider_from_command("/home/u/.local/bin/cursor-agent -p") == "cursor"
    )
    assert detect_provider_from_command("cursor-agent") == "cursor"
    assert (
        detect_provider_from_transcript_path("/home/u/.cursor/chats/a/b/store.db-wal")
        == "cursor"
    )


def test_discover_transcript_respects_exclude_and_min_mtime(tmp_path, monkeypatch):
    chats_root = tmp_path / "chats"
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: chats_root)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    p_hash = cursor_mod.project_hash(str(cwd))

    import time

    now = time.time()
    dir1 = chats_root / p_hash / "agent-1"
    dir1.mkdir(parents=True)
    _make_store(dir1 / "store.db", _CONVERSATION)
    os.utime(dir1 / "store.db", (now - 50.0, now - 50.0))

    dir2 = chats_root / p_hash / "agent-2"
    dir2.mkdir(parents=True)
    _make_store(dir2 / "store.db", _CONVERSATION)
    os.utime(dir2 / "store.db", (now - 10.0, now - 10.0))

    p = CursorProvider()
    # Without filters, picks newest (agent-2)
    ev = p.discover_transcript(str(cwd), "w1")
    assert ev is not None and ev.session_id == "agent-2"

    # Excluding agent-2 picks agent-1
    ev = p.discover_transcript(str(cwd), "w1", exclude=frozenset({"agent-2"}))
    assert ev is not None and ev.session_id == "agent-1"

    # min_mtime > (now - 30.0) skips agent-1
    ev = p.discover_transcript(
        str(cwd), "w1", exclude=frozenset({"agent-2"}), min_mtime=now - 30.0
    )
    assert ev is None


def test_resolve_session_transcript(tmp_path, monkeypatch):
    chats_root = tmp_path / "chats"
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: chats_root)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    p_hash = cursor_mod.project_hash(str(cwd))
    agent_dir = chats_root / p_hash / "sess-123"
    agent_dir.mkdir(parents=True)
    store = agent_dir / "store.db"
    _make_store(store, _CONVERSATION)

    p = CursorProvider()
    assert p.resolve_session_transcript("sess-123", str(cwd)) == str(store)
    assert p.resolve_session_transcript("nonexistent", str(cwd)) is None


def test_list_sessions_for_cwd(tmp_path, monkeypatch):
    chats_root = tmp_path / "chats"
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: chats_root)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    p_hash = cursor_mod.project_hash(str(cwd))

    # Session 1: with prompt_history.json
    dir1 = chats_root / p_hash / "sess-1"
    dir1.mkdir(parents=True)
    _make_store(dir1 / "store.db", _CONVERSATION)
    (dir1 / "prompt_history.json").write_text(
        json.dumps(["latest prompt", "first prompt"]), encoding="utf-8"
    )
    os.utime(dir1 / "store.db", (1000.0, 1000.0))

    # Session 2: with meta.json title
    dir2 = chats_root / p_hash / "sess-2"
    dir2.mkdir(parents=True)
    _make_store(dir2 / "store.db", _CONVERSATION)
    (dir2 / "meta.json").write_text(
        json.dumps({"title": "Fix the bug"}), encoding="utf-8"
    )
    os.utime(dir2 / "store.db", (2000.0, 2000.0))

    p = CursorProvider()
    cands = p.list_sessions_for_cwd(str(cwd), limit=5)
    assert len(cands) == 2
    # Newest first: sess-2, then sess-1
    assert cands[0].session_id == "sess-2"
    assert cands[0].summary == "Fix the bug"
    assert cands[1].session_id == "sess-1"
    assert cands[1].summary == "first prompt"


def test_discover_session_for_pane(tmp_path, monkeypatch):
    p = CursorProvider()
    # When get_foreground_pid returns 0, returns None
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_foreground_pid", lambda _tty: 0
    )
    assert p.discover_session_for_pane("/some/cwd", "/dev/pts/99") is None

    # When get_foreground_pid returns a PID with open store.db link
    pid = 99999
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_foreground_pid", lambda _tty: pid
    )
    store = tmp_path / ".cursor" / "chats" / "abc123hash" / "sess-pane" / "store.db"
    store.parent.mkdir(parents=True)
    _make_store(store, _CONVERSATION)

    monkeypatch.setattr(
        cursor_mod,
        "_find_store_in_proc_fds",
        lambda _p, _pat: ("sess-pane", store),
    )
    ev = p.discover_session_for_pane(str(tmp_path), "/dev/pts/99")
    assert ev is not None
    assert ev.session_id == "sess-pane"
    assert ev.transcript_path == str(store)


def test_parse_transcript_entries_reasoning(tmp_path):
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "text": "Let me think about this."},
                {"type": "text", "text": "Here is the answer."},
            ],
        },
    ]
    store = tmp_path / "store.db"
    _make_store(store, messages)
    p = CursorProvider()
    entries, _ = p.read_transcript_file(str(store), 0)
    parsed, _ = p.parse_transcript_entries(entries, {})
    assert len(parsed) == 3
    assert parsed[0].role == "user" and parsed[0].text == "hello"
    assert parsed[1].content_type == "thinking"
    assert "Let me think about this." in parsed[1].text
    assert parsed[1].phase == "commentary"
    assert parsed[2].content_type == "text"
    assert parsed[2].text == "Here is the answer."

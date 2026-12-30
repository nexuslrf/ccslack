import json
import os
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ccslack.handlers.agent_input import _is_session_switch_command
from ccslack.handlers.resume import handle_resume
from ccslack.providers import cursor as cursor_mod
from ccslack.providers import pi as pi_mod
from ccslack.providers.base import SessionStartEvent
from ccslack.providers.claude import ClaudeProvider
from ccslack.providers.codex import CodexProvider, _extract_codex_resume_id
from ccslack.providers.cursor import CursorProvider
from ccslack.providers.pi import PiProvider, _parse_filename_timestamp
from ccslack.providers.process_detection import get_foreground_pid
from ccslack.session import session_manager
from ccslack.session_monitor import SessionMonitor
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


def test_branch_and_tree_trigger_session_switch():
    assert _is_session_switch_command("/branch") is True
    assert _is_session_switch_command("/tree") is True


def test_claude_discover_session_for_pane_parses_resume_uuid(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = tmp_path / "proj"
    cwd.mkdir()
    sid = "01234567-89ab-cdef-0123-456789abcdef"
    pdir = tmp_path / ".claude" / "projects" / str(cwd).replace("/", "-")
    pdir.mkdir(parents=True)
    transcript = pdir / f"{sid}.jsonl"
    transcript.write_text(json.dumps({"sessionId": sid, "cwd": str(cwd)}) + "\n")

    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_foreground_pid", lambda _tty: 4242
    )
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_process_cmdline",
        lambda _pid: f"claude --resume {sid}",
    )

    event = ClaudeProvider().discover_session_for_pane(str(cwd), "/dev/pts/1")
    assert event is not None
    assert event.session_id == sid
    assert event.transcript_path == str(transcript)


def test_claude_resolve_session_transcript_finds_across_worktree_dirs(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    wt = repo / ".claude" / "worktrees" / "feat"
    wt.mkdir(parents=True)
    sid = "01234567-89ab-cdef-0123-456789abcd00"
    wt_dir = tmp_path / ".claude" / "projects" / str(wt).replace("/", "-")
    wt_dir.mkdir(parents=True)
    transcript = wt_dir / f"{sid}.jsonl"
    transcript.write_text(json.dumps({"sessionId": sid, "cwd": str(wt)}) + "\n")

    assert ClaudeProvider().resolve_session_transcript(sid, str(repo)) == str(transcript)


def test_codex_extract_resume_id_handles_flags_and_ignores_last():
    sid = "01a27d07-9ff6-7921-9833-283145575f81"
    assert _extract_codex_resume_id(f"codex resume {sid}") == sid
    assert _extract_codex_resume_id(f"codex -m gpt-6 resume {sid}") == sid
    assert _extract_codex_resume_id("codex resume --last") == ""
    assert _extract_codex_resume_id("codex") == ""


def test_codex_discover_session_for_pane_matches_cmdline_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = tmp_path / "proj"
    cwd.mkdir()
    sid = "01a27d07-9ff6-7921-9833-283145575f81"
    day_dir = tmp_path / ".codex" / "sessions" / "2026" / "12" / "15"
    day_dir.mkdir(parents=True)
    fpath = day_dir / f"rollout-2026-12-15T23-06-21-{sid}.jsonl"
    fpath.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": sid,
                    "cwd": str(cwd),
                    "originator": "codex_cli_rs",
                    "source": "cli",
                    "timestamp": "2026-12-15T23:06:21.000Z",
                },
            }
        )
        + "\n"
    )

    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_foreground_pid", lambda _tty: 5555
    )
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_process_cmdline",
        lambda _pid: f"codex resume {sid}",
    )

    event = CodexProvider().discover_session_for_pane(str(cwd), "/dev/pts/8")
    assert event is not None
    assert event.session_id == sid
    assert event.transcript_path == str(fpath)


def test_codex_discover_session_for_pane_uses_creation_timestamp_not_mtime(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = tmp_path / "proj"
    cwd.mkdir()
    sid = "01a27d07-9ff6-7921-9833-283145575f99"
    created_dt = datetime(2026, 12, 15, 10, 0, 10, tzinfo=timezone.utc)
    proc_start = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    day_dir = tmp_path / ".codex" / "sessions" / "2026" / "12" / "15"
    day_dir.mkdir(parents=True)
    fpath = day_dir / f"rollout-2026-12-15T10-00-10-{sid}.jsonl"
    fpath.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": sid,
                    "cwd": str(cwd),
                    "originator": "codex_cli_rs",
                    "source": "cli",
                    "timestamp": created_dt.isoformat().replace("+00:00", "Z"),
                },
            }
        )
        + "\n"
    )
    later_mtime = proc_start + 7200.0
    os.utime(fpath, (later_mtime, later_mtime))

    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_foreground_pid", lambda _tty: 6666
    )
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_process_cmdline", lambda _pid: "codex"
    )
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_process_start_time",
        lambda _pid: proc_start,
    )

    event = CodexProvider().discover_session_for_pane(str(cwd), "/dev/pts/8")
    assert event is not None
    assert event.session_id == sid
    assert event.transcript_path == str(fpath)


def test_pi_filename_timestamp_parses_as_utc():
    parsed = _parse_filename_timestamp("2026-08-23T04-48-02-669Z")
    expected = datetime(2026, 8, 23, 4, 48, 2, 669000, tzinfo=timezone.utc).timestamp()
    assert abs(parsed - expected) < 0.01


def test_pi_discover_session_for_pane_parses_session_cmdline(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = tmp_path / "proj"
    cwd.mkdir()
    sid = "01a00736-49aa-7348-b245-097f3668ce30"
    sdir = tmp_path / ".pi" / "agent" / "sessions" / pi_mod.encode_cwd_dirname(str(cwd))
    sdir.mkdir(parents=True)
    fpath = sdir / f"2026-08-15T20-56-33-450Z_{sid}.jsonl"
    fpath.write_text(
        json.dumps({"type": "session", "version": 3, "id": sid, "cwd": str(cwd)}) + "\n"
    )

    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_foreground_pid", lambda _tty: 7777
    )
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_process_cmdline",
        lambda _pid: f"pi --session {sid}",
    )

    event = PiProvider().discover_session_for_pane(str(cwd), "/dev/pts/7")
    assert event is not None
    assert event.session_id == sid
    assert event.transcript_path == str(fpath)


def test_cursor_discover_session_for_pane_falls_back_to_cmdline_resume(
    tmp_path, monkeypatch
):
    chats_root = tmp_path / "chats"
    monkeypatch.setattr(cursor_mod, "_cursor_chats_root", lambda: chats_root)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    sid = "5a13bab4-4e6b-4261-b465-02c1676ea7a7"
    store = chats_root / cursor_mod.project_hash(str(cwd)) / sid / "store.db"
    store.parent.mkdir(parents=True)
    con = sqlite3.connect(str(store))
    con.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    con.commit()
    con.close()

    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_foreground_pid", lambda _tty: 8888
    )
    monkeypatch.setattr(cursor_mod, "_find_store_in_proc_fds", lambda _p, _pat: None)
    monkeypatch.setattr(
        "ccslack.providers.process_detection.get_process_cmdline",
        lambda _pid: f"cursor-agent --resume {sid}",
    )

    event = CursorProvider().discover_session_for_pane(str(cwd), "/dev/pts/10")
    assert event is not None
    assert event.session_id == sid
    assert event.transcript_path == str(store)


def test_get_foreground_pid_prefers_group_leader(monkeypatch):
    class _Result:
        returncode = 0
        stdout = (
            "100 100 Ss -bash\n"
            "205 200 S+ python3 child.py\n"
            "200 200 Sl+ claude --resume abc\n"
        )

    monkeypatch.setattr("subprocess.run", lambda *_a, **_k: _Result())
    assert get_foreground_pid("/dev/pts/9") == 200


@pytest.mark.asyncio
async def test_resume_command_supports_codex_cursor_and_pi(tmp_path, monkeypatch):
    for provider_name, sid in (
        ("codex", "01a27d07-9ff6-7921-9833-283145575f81"),
        ("cursor", "5a13bab4-4e6b-4261-b465-02c1676ea7a7"),
        ("pi", "01a00736-49aa-7348-b245-097f3668ce30"),
    ):
        window_store.window_states.clear()
        thread_router.reset()
        session_manager.set_window_provider("@5", provider_name, cwd=str(tmp_path))
        thread_router.bind_channel("C5", "@5", window_name=f"{provider_name}-win")
        client = FakeSlackClient()
        restored = []

        async def _fake_restore(_client, channel_id, **kwargs):
            restored.append((channel_id, kwargs))
            return "@99"

        monkeypatch.setattr(
            "ccslack.handlers.recovery.restore_in_channel", _fake_restore
        )
        await handle_resume(client, "C5", "U1", [sid])
        assert len(restored) == 1
        ch, kw = restored[0]
        assert ch == "C5"
        assert kw["provider"] == provider_name
        assert kw["session_id"] == sid
        assert kw["mode"] == "resume"
        assert kw["window_name"] == f"{provider_name}-win"


@pytest.mark.asyncio
async def test_exact_pane_attribution_auto_attaches_on_live_switch(monkeypatch):
    import ccslack.session_monitor as monitor_mod

    new_event = SessionStartEvent(
        session_id="session-new",
        cwd="/proj",
        transcript_path="/tmp/session-new.jsonl",
        window_key="",
    )

    class _Provider:
        capabilities = SimpleNamespace(supports_hookless_discovery=True, name="cursor")

        def discover_session_for_pane(self, cwd, tty):
            return new_event

        def discover_transcript(self, cwd, window_key, **kwargs):
            return None

    written = []
    monkeypatch.setattr(
        monitor_mod, "get_provider_for_window", lambda *_a, **_k: _Provider()
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.get_session_map_window_ids",
        lambda: {"@12"},
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.register_hookless_session",
        lambda *_a: None,
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.write_hookless_session_map",
        lambda wid, sid, *_a: written.append((wid, sid)),
    )

    thread_router.bind_channel("C12", "@12", window_name="proj")
    state = window_store.get_window_state("@12")
    state.provider_name = "cursor"
    state.session_id = "session-old"

    window = SimpleNamespace(window_id="@12", cwd="/proj", pane_tty="/dev/pts/12")
    await SessionMonitor()._discover_hookless_sessions([window])
    assert written == [("@12", "session-new")]


@pytest.mark.asyncio
async def test_missing_session_map_repairs_via_resolve_before_heuristic(monkeypatch):
    import ccslack.session_monitor as monitor_mod

    heuristic_called = []

    class _Provider:
        capabilities = SimpleNamespace(supports_hookless_discovery=True, name="codex")

        def discover_session_for_pane(self, cwd, tty):
            return None

        def resolve_session_transcript(self, session_id, cwd):
            return f"/tmp/{session_id}.jsonl"

        def discover_transcript(self, cwd, window_key, **kwargs):
            heuristic_called.append(True)
            return SessionStartEvent(
                session_id="wrong-newer-sibling",
                cwd=cwd,
                transcript_path="/tmp/wrong.jsonl",
                window_key=window_key,
            )

    written = []
    monkeypatch.setattr(
        monitor_mod, "get_provider_for_window", lambda *_a, **_k: _Provider()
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
        lambda wid, sid, *_a: written.append((wid, sid)),
    )

    thread_router.bind_channel("C21", "@21", window_name="proj")
    state = window_store.get_window_state("@21")
    state.provider_name = "codex"
    state.session_id = "exact-remembered-sid"

    window = SimpleNamespace(window_id="@21", cwd="/proj", pane_tty="/dev/pts/15")
    await SessionMonitor()._discover_hookless_sessions([window])
    assert written == [("@21", "exact-remembered-sid")]
    assert heuristic_called == []


def test_prepare_fresh_launch_preassigns_uuid_for_claude_and_pi():
    from ccslack.providers import prepare_fresh_launch
    from ccslack.providers.base import UUID_RE

    for name in ("claude", "pi"):
        sid, args = prepare_fresh_launch(name)
        assert UUID_RE.match(sid)
        assert args == f"--session-id {sid}"
    for name in ("codex", "cursor", "shell"):
        assert prepare_fresh_launch(name) == ("", "")


@pytest.mark.asyncio
async def test_restore_fresh_passes_preassigned_session_id_and_channel_id(
    tmp_path, monkeypatch
):
    from ccslack.handlers.recovery import restore_in_channel
    from ccslack.providers.base import UUID_RE

    captured = {}

    async def _fake_create_window(**kwargs):
        captured.update(kwargs)
        return True, "ok", "proj", "@77"

    async def _fake_status(*_a, **_k):
        return "status.ts"

    monkeypatch.setattr(
        "ccslack.handlers.recovery.tmux_manager.create_window", _fake_create_window
    )
    monkeypatch.setattr("ccslack.handlers.status.ensure_status_message", _fake_status)
    client = FakeSlackClient()
    wid = await restore_in_channel(
        client,
        "C77",
        provider="pi",
        cwd=str(tmp_path),
        session_id="",
        mode="fresh",
        announce=False,
    )
    assert wid == "@77"
    assert captured["channel_id"] == "C77"
    assert captured["agent_args"].startswith("--session-id ")
    pre_sid = captured["agent_args"].split(" ", 1)[1]
    assert UUID_RE.match(pre_sid)
    assert window_store.get_window_state("@77").session_id == pre_sid


@pytest.mark.asyncio
async def test_preassigned_fresh_window_skips_heuristic_fallback_during_boot(
    monkeypatch,
):
    import time

    import ccslack.session_monitor as monitor_mod

    heuristic_called = []

    class _Provider:
        capabilities = SimpleNamespace(supports_hookless_discovery=True, name="pi")

        def discover_session_for_pane(self, cwd, tty):
            return None

        def resolve_session_transcript(self, session_id, cwd):
            return None

        def discover_transcript(self, cwd, window_key, **kwargs):
            heuristic_called.append(True)
            return SessionStartEvent(
                session_id="sibling-session",
                cwd=cwd,
                transcript_path="/tmp/sibling.jsonl",
                window_key=window_key,
            )

    written = []
    monkeypatch.setattr(
        monitor_mod, "get_provider_for_window", lambda *_a, **_k: _Provider()
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.get_session_map_window_ids",
        lambda: set(),
    )
    monkeypatch.setattr(
        "ccslack.session_map.session_map_sync.write_hookless_session_map",
        lambda wid, sid, *_a: written.append((wid, sid)),
    )

    thread_router.bind_channel("C88", "@88", window_name="proj")
    state = window_store.get_window_state("@88")
    state.provider_name = "pi"
    state.session_id = "01234567-89ab-cdef-0123-456789abcdef"
    state.created_at = time.time()

    window = SimpleNamespace(window_id="@88", cwd="/proj", pane_tty="/dev/pts/18")
    await SessionMonitor()._discover_hookless_sessions([window])
    assert written == []
    assert heuristic_called == []

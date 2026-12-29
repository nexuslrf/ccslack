"""Foreground process detection for tmux panes via ``ps -t``.

All supported CLIs (claude, codex, gemini) are Node.js scripts — tmux's
``pane_current_command`` shows ``bun`` or ``node`` instead of the CLI name.
This module inspects the actual foreground process group on the pane's TTY
to reliably identify which provider is running.

Detection flow:
1. Run ``ps -t <tty> -o pid=,pgid=,stat=,args=``
2. Filter for ``+`` in stat → foreground process group
3. Find the group leader (pid == pgid) among foreground processes
4. Match the leader's full args against provider patterns, skipping wrapper
   tokens (sudo, env, node, bun, …)
5. Cache by ``(window_id, fg_pgid)`` to avoid repeated subprocess calls

Exposed entry points:
- ``detect_provider_from_tty`` — uncached, single-shot detection
- ``detect_provider_cached`` — cached by foreground PGID per window
- ``clear_detection_cache`` — invalidate cache entries on cleanup
"""

from __future__ import annotations

import asyncio
import os
import subprocess

import structlog

from ..topic_state_registry import topic_state
from .shell import KNOWN_SHELLS as _KNOWN_SHELLS

_MIN_PS_PARTS = 3

logger = structlog.get_logger()

# Tokens that wrap the actual CLI binary — skip during classification.
_WRAPPER_TOKENS = frozenset(
    {"sudo", "env", "node", "bun", "npx", "bunx", "uv", "python", "python3"}
)

# Basename → provider name.  Checked via exact match and prefix (``claude-*``).
_PROVIDER_BASENAMES: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"claude", "ce", "cc-mirror", "zai"}), "claude"),
    (frozenset({"codex"}), "codex"),
    (frozenset({"gemini"}), "gemini"),
    (frozenset({"pi"}), "pi"),
    (frozenset({"cursor-agent", "cursor"}), "cursor"),
)

# Path substrings that identify a provider when basename alone is ambiguous
# (e.g. ``cli.js`` launched by bun).
_PROVIDER_PATH_MARKERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("claude-code", "cc-team"), "claude"),
    (("@openai/codex", "/codex/", "/codex-"), "codex"),
    (("gemini-cli",), "gemini"),
    (("@mariozechner/pi-coding-agent", "/pi-coding-agent/"), "pi"),
    (("cursor-agent", "/cursor-agent/"), "cursor"),
)


# JS runtimes that trigger ps-based detection in the caller.
JS_RUNTIMES = frozenset({"node", "bun", "npx", "bunx"})


def _match_token(token: str) -> str:
    """Match a single argv token against provider basenames and path markers."""
    basename = os.path.basename(token).lower().lstrip("-")

    # Direct basename match
    for names, provider in _PROVIDER_BASENAMES:
        if basename in names or basename.startswith(f"{provider}-"):
            return provider
    if basename in _KNOWN_SHELLS:
        return "shell"

    # Path-based match for ambiguous basenames (e.g. cli.js)
    token_lower = token.lower()
    for markers, provider in _PROVIDER_PATH_MARKERS:
        if any(m in token_lower for m in markers):
            return provider

    return ""


def classify_provider_from_args(args: str) -> str:
    """Classify provider from a process's full argv string.

    Skips wrapper tokens (``node``, ``bun``, ``sudo``, …) and matches the
    first meaningful token against known provider names or path markers.
    Returns provider name (``"claude"``, ``"codex"``, ``"gemini"``,
    ``"shell"``) or empty string if unrecognised.
    """
    if not args:
        return ""

    for token in args.split():
        cleaned = os.path.basename(token).lower().lstrip("-")
        if cleaned in _WRAPPER_TOKENS:
            continue
        return _match_token(token)

    return ""


async def _run_ps(tty_path: str) -> bytes | None:
    """Run ``ps -t <tty>`` with timeout, kill on timeout. None on error."""
    # Lazy: only needed inside the suppression branch
    import contextlib

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ps",
            "-t",
            tty_path,
            "-o",
            "pid=,pgid=,stat=,args=",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(3.0):
            stdout, _ = await proc.communicate()
    except TimeoutError:
        if proc:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
                await proc.wait()
        return None
    except OSError:
        return None
    return stdout if proc.returncode == 0 else None


async def get_foreground_args(tty_path: str) -> tuple[str, int]:
    """Get the full argv and PGID of the foreground process on a TTY.

    Runs ``ps -t <tty> -o pid=,pgid=,stat=,args=`` and filters for
    processes with ``+`` in their stat field (foreground group).  Among
    those, returns the group leader's (pid == pgid) argv string.

    Returns:
        ``(args_string, fg_pgid)`` on success, ``("", 0)`` on any error.
    """
    if not tty_path:
        return "", 0

    stdout = await _run_ps(tty_path)
    if not stdout:
        return "", 0

    best_args = ""
    best_pgid = 0
    for line in stdout.decode("utf-8", errors="replace").strip().splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:  # noqa: PLR2004
            continue
        pid_s, pgid_s, stat, args = parts
        if "+" not in stat:
            continue
        try:
            pid = int(pid_s)
            pgid = int(pgid_s)
        except ValueError:
            continue
        # Prefer the group leader (pid == pgid)
        if pid == pgid:
            return args, pgid
        # Track any foreground process as fallback
        if not best_args:
            best_args = args
            best_pgid = pgid

    return best_args, best_pgid


async def detect_provider_from_tty(tty_path: str) -> str:
    """Detect provider from the foreground process on a TTY (uncached)."""
    args, _ = await get_foreground_args(tty_path)
    return classify_provider_from_args(args)


# ---------------------------------------------------------------------------
# PGID-based cache
# ---------------------------------------------------------------------------

# window_id → (foreground_pgid, detected_provider_name)
_pgid_cache: dict[str, tuple[int, str]] = {}


async def detect_provider_cached(window_id: str, tty_path: str) -> str:
    """Detect provider with PGID-based caching.

    Always calls ``ps`` to read the current foreground PGID, but skips
    the more expensive ``classify_provider_from_args`` when the PGID
    matches the cached value.
    """
    args, pgid = await get_foreground_args(tty_path)
    if not args or pgid == 0:
        return ""

    cached = _pgid_cache.get(window_id)
    if cached and cached[0] == pgid:
        return cached[1]

    provider = classify_provider_from_args(args)
    if provider:
        _pgid_cache[window_id] = (pgid, provider)
    return provider


def get_foreground_pid(tty_path: str) -> int:
    """Return the foreground process group leader PID on *tty_path*, or 0.

    Synchronous ``ps`` call — used by session-attribution helpers that need
    the agent process's PID (to read /proc/<pid>/cmdline or start time).
    Prefers the group leader (``pid == pgid``) so a child command spawned by
    the agent does not shadow the agent process itself.
    """
    if not tty_path:
        return 0
    try:
        result = subprocess.run(
            ["ps", "-t", tty_path, "-o", "pid=,pgid=,stat=,args="],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if result.returncode != 0:
        return 0
    fallback_pid = 0
    for line in result.stdout.strip().splitlines():
        parts = line.split(None, 3)
        if len(parts) < _MIN_PS_PARTS:
            continue
        pid_s, pgid_s, stat = parts[0], parts[1], parts[2]
        if "+" not in stat:
            continue
        try:
            pid = int(pid_s)
            pgid = int(pgid_s)
        except ValueError:
            continue
        if pid == pgid:
            return pid
        if fallback_pid == 0:
            fallback_pid = pid
    return fallback_pid


_BOOT_TIME_CACHE: float | None = None
_PROC_STAT_STARTTIME_IDX = 19  # 0-based index after closing ')' of comm


def _read_boot_time() -> float:
    """Read Linux system boot time (``btime``) from ``/proc/stat``, cached."""
    global _BOOT_TIME_CACHE  # noqa: PLW0603
    if _BOOT_TIME_CACHE is not None:
        return _BOOT_TIME_CACHE
    try:
        with open("/proc/stat", encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime "):
                    _BOOT_TIME_CACHE = float(line.split()[1])
                    return _BOOT_TIME_CACHE
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def get_process_start_time(pid: int) -> float:
    """Return the start time of *pid* as a Unix timestamp, or 0.0.

    Reads field 22 (``starttime`` in clock ticks since boot) from
    ``/proc/<pid>/stat`` and adds ``btime`` from ``/proc/stat``. Falls back to
    ``/proc/<pid>`` mtime when ``stat`` is unavailable. Returns 0.0 if gone.
    """
    if pid <= 0:
        return 0.0
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            raw = f.read()
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2 :].split()
            if len(fields) > _PROC_STAT_STARTTIME_IDX:
                ticks = int(fields[_PROC_STAT_STARTTIME_IDX])
                clk = os.sysconf("SC_CLK_TCK")
                btime = _read_boot_time()
                if btime > 0 and clk > 0:
                    return btime + ticks / clk
    except (OSError, ValueError):
        pass
    try:
        return os.path.getmtime(f"/proc/{pid}")
    except OSError:
        return 0.0


def _direct_child_pids(pid: int) -> list[int]:
    """Return direct child PIDs across all threads of *pid*."""
    task_dir = f"/proc/{pid}/task"
    try:
        tids = os.listdir(task_dir)
    except OSError:
        return []
    children: list[int] = []
    for tid in tids:
        try:
            with open(f"{task_dir}/{tid}/children", encoding="utf-8") as f:
                entries = f.read().split()
        except OSError:
            continue
        for entry in entries:
            try:
                child = int(entry)
            except ValueError:
                continue
            if child > 0:
                children.append(child)
    return children


def get_descendant_pids(pid: int, *, max_depth: int = 3) -> list[int]:
    """Return *pid* followed by its Linux descendant PIDs (breadth-first)."""
    if pid <= 0:
        return []
    seen: set[int] = {pid}
    order: list[int] = [pid]
    frontier = [pid]
    for _ in range(max_depth):
        next_frontier: list[int] = []
        for current in frontier:
            for child in _direct_child_pids(current):
                if child not in seen:
                    seen.add(child)
                    order.append(child)
                    next_frontier.append(child)
        if not next_frontier:
            break
        frontier = next_frontier
    return order


def get_process_cmdline(pid: int) -> str:
    """Return the full cmdline of *pid*, or "".

    Reads ``/proc/<pid>/cmdline`` (Linux only). Returns "" if the process
    is gone or the file is unreadable.
    """
    if pid <= 0:
        return ""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().decode("utf-8", errors="replace").replace("\0", " ").strip()
    except OSError:
        return ""


@topic_state.register("window")
def clear_detection_cache(window_id: str | None = None) -> None:
    """Clear cached detection for a window, or all windows if None."""
    if window_id is None:
        _pgid_cache.clear()
    else:
        _pgid_cache.pop(window_id, None)

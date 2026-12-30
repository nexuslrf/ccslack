"""`/ccslack upgrade` — in-place git pull + uv sync + restart (local + fleet)."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

from slack_sdk.errors import SlackApiError

from ..config import config


async def _post_ephemeral(client_method: Any, **kwargs: Any) -> None:
    with contextlib.suppress(SlackApiError):
        await client_method(**kwargs)


def _ccslack_repo_dir() -> Path | None:
    """Locate the ccslack repo root (contains pyproject.toml + src/ccslack)."""
    for candidate in (Path.cwd(), *Path(__file__).resolve().parents):
        if (candidate / "pyproject.toml").is_file() and (
            candidate / "src" / "ccslack"
        ).is_dir():
            return candidate
    return None


async def _upgrade_local() -> str:
    """git pull --ff-only + uv sync in the local repo. Returns a report line."""
    repo = _ccslack_repo_dir()
    if repo is None:
        return ":x: local: repo dir not found"

    def _run(*args: str) -> tuple[int, str]:
        proc = subprocess.run(
            args, cwd=repo, capture_output=True, text=True, timeout=300
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()[-400:]

    code, before = _run("git", "log", "-1", "--oneline")
    if code != 0:
        return f":x: local: git not available ({before})"

    code, pull = _run("git", "pull", "--ff-only")
    if code != 0:
        return (
            f":x: local: `git pull --ff-only` failed — resolve manually\n```{pull}```"
        )

    code, after = _run("git", "log", "-1", "--oneline")
    code, sync = _run("uv", "sync", "--extra", "dev")
    if code != 0:
        return f":x: local: `uv sync` failed\n```{sync}```"

    return (
        f":white_check_mark: local `{config.host_name}`: "
        f"{before.strip()} → {after.strip()}"
    )


async def _upgrade_worker(host: str, ssh_target: str) -> str:
    """Best-effort upgrade of a fleet worker over plain SSH. Report line."""
    repo = _ccslack_repo_dir()
    remote_dir = str(repo) if repo else "~/ccslack"
    remote = f"cd {remote_dir} && git pull --ff-only && uv sync --extra dev"
    try:
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                ssh_target,
                remote,
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f":x: {host}: ssh failed ({exc})"
    if proc.returncode != 0:
        out = (proc.stdout + proc.stderr).strip()[-300:]
        return f":x: {host}: upgrade failed\n```{out}```"

    subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            ssh_target,
            "sudo -n systemctl restart ccslack 2>/dev/null"
            " || systemctl --user restart ccslack",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return f":white_check_mark: {host}: pulled + synced (restart attempted)"


async def _handle_upgrade(
    client,  # noqa: ANN001
    channel_id: str,
    user_id: str,
) -> None:
    """``/ccslack upgrade`` — git pull + uv sync in place, then restart."""
    from .auth import is_meta_authorized

    if not is_meta_authorized(user_id):
        return

    await _post_ephemeral(
        client.chat_postEphemeral,
        channel=channel_id,
        user=user_id,
        text=":rocket: ccslack upgrade starting…",
    )

    results: list[str] = [await _upgrade_local()]

    if config.workers_raw:
        from ..router_link import parse_workers

        specs = parse_workers(config.workers_raw, config.link_port)
        for spec in specs:
            results.append(await _upgrade_worker(spec.host, spec.ssh_target))
    else:
        results.append("fleet: no workers configured (local-only install)")

    summary = "\n".join(results)
    await _post_ephemeral(
        client.chat_postEphemeral,
        channel=channel_id,
        user=user_id,
        text=f":rocket: upgrade report:\n{summary}",
    )

    for cmd in (
        ["sudo", "-n", "systemctl", "restart", "ccslack"],
        ["systemctl", "--user", "restart", "ccslack"],
    ):
        if subprocess.run(cmd, timeout=30, capture_output=True).returncode == 0:
            await _post_ephemeral(
                client.chat_postEphemeral,
                channel=channel_id,
                user=user_id,
                text=":arrows_counterclockwise: ccslack restarting (new code).",
            )
            return

    await _post_ephemeral(
        client.chat_postEphemeral,
        channel=channel_id,
        user=user_id,
        text=":arrows_counterclockwise: restarting via self-signal.",
    )
    os.kill(os.getpid(), signal.SIGTERM)


__all__ = [
    "_ccslack_repo_dir",
    "_handle_upgrade",
    "_upgrade_local",
    "_upgrade_worker",
]

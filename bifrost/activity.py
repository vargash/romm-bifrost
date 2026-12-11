"""Tell RomM what this device is playing, from the ES-DE event hooks.

Best effort: every failure is logged and swallowed, so a launch or a sync is
never blocked by the activity feed.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bifrost.api.models import RomSummary
from bifrost.save_sync import resolve_target_rom_ids

_log = logging.getLogger("bifrost.activity")

# RomM drops a device's activity about 90 s after its last heartbeat (measured on
# 5.5.2), so a single POST at launch is not enough: a background process repeats it.
KEEPALIVE_INTERVAL_SECONDS = 30.0
KEEPALIVE_MAX_SECONDS = 12 * 3600.0
_PID_FILE = Path("~/.local/state/bifrost/activity-keepalive.pid").expanduser()


def announce_playing(
    client: Any,
    device_id: str,
    file_filters: list[str],
    roms: list[RomSummary],
    rom_path: str | None = None,
) -> int | None:
    """Heartbeat for the launched ROM; nothing if it is missing or still ambiguous.

    Returns the ROM id that was announced, or None.

    The same file name can exist on several platforms (a game released on both
    Master System and Game Gear), so the platform folder in ``rom_path`` narrows
    the match.
    """
    if not device_id:
        return None
    try:
        rom_ids = resolve_target_rom_ids(file_filters, roms)
        if rom_ids and len(rom_ids) > 1 and rom_path:
            parts = set(Path(rom_path).parts)
            platform_ids = {p.id for p in client.list_platforms() if p.fs_slug in parts}
            by_id = {rom.id: rom for rom in roms}
            rom_ids = frozenset(
                i for i in rom_ids if getattr(by_id.get(i), "platform_id", None) in platform_ids
            )
        if not rom_ids or len(rom_ids) != 1:
            _log.debug("activity heartbeat skipped: %s matching ROMs", len(rom_ids or ()))
            return None
        rom_id = next(iter(rom_ids))
        client.send_activity_heartbeat(rom_id, device_id)
        return rom_id
    except Exception as exc:  # noqa: BLE001
        _log.debug("activity heartbeat failed (ignored): %s", exc)
        return None


def clear_playing(client: Any, device_id: str) -> None:
    """Stop the keep-alive process and tell RomM the device is no longer playing."""
    stop_keepalive()
    if not device_id:
        return
    try:
        client.clear_activity(device_id)
    except Exception as exc:  # noqa: BLE001
        _log.debug("activity clear failed (ignored): %s", exc)


def start_keepalive(rom_id: int, config_path: Path | None = None) -> None:
    """Launch a detached process that keeps the heartbeat alive until it is stopped."""
    stop_keepalive()
    cmd = [sys.executable, "-m", "bifrost", "activity-keepalive", "--rom-id", str(rom_id)]
    if config_path is not None:
        cmd += ["--config", str(config_path)]
    try:
        process = subprocess.Popen(  # noqa: S603
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # Written here, not by the child, so an immediate game-end can already stop it.
        _PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        _PID_FILE.write_text(str(process.pid), encoding="utf-8")
    except OSError as exc:
        _log.debug("activity keep-alive could not start (ignored): %s", exc)


def stop_keepalive() -> None:
    """Terminate the keep-alive process recorded in the pid file, if it is still ours."""
    try:
        pid = int(_PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    with contextlib.suppress(OSError):
        if _is_keepalive(pid):
            os.kill(pid, signal.SIGTERM)
    with contextlib.suppress(OSError):
        _PID_FILE.unlink()


def _is_keepalive(pid: int) -> bool:
    """True when ``pid`` is a bifrost keep-alive (guards against a recycled pid)."""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"activity-keepalive" in cmdline


def run_keepalive(
    client: Any,
    rom_id: int,
    device_id: str,
    *,
    interval: float = KEEPALIVE_INTERVAL_SECONDS,
    max_seconds: float = KEEPALIVE_MAX_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    pid_file: Path | None = None,
) -> None:
    """Repeat the heartbeat every ``interval`` seconds until stopped or ``max_seconds``.

    Ends when the pid file (written by ``start_keepalive``) no longer names this
    process (a newer game started or the game ended) or on SIGTERM.
    """
    pid_file = pid_file or _PID_FILE
    deadline = monotonic() + max_seconds
    while monotonic() < deadline:
        sleep(interval)
        try:
            if int(pid_file.read_text(encoding="utf-8").strip()) != os.getpid():
                return
        except (OSError, ValueError):
            return
        try:
            client.send_activity_heartbeat(rom_id, device_id)
        except Exception as exc:  # noqa: BLE001
            _log.debug("activity keep-alive failed (will retry): %s", exc)

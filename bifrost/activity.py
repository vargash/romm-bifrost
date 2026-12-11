"""Tell RomM what this device is playing, from the ES-DE event hooks.

Best effort: every failure is logged and swallowed, so a launch or a sync is
never blocked by the activity feed.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from bifrost.api.models import RomSummary
from bifrost.save_sync import resolve_target_rom_ids

_log = logging.getLogger("bifrost.activity")


def announce_playing(
    client: Any,
    device_id: str,
    file_filters: list[str],
    roms: list[RomSummary],
    rom_path: str | None = None,
) -> None:
    """Heartbeat for the launched ROM; nothing if it is missing or still ambiguous.

    The same file name can exist on several platforms (a game released on both
    Master System and Game Gear), so the platform folder in ``rom_path`` narrows
    the match.
    """
    if not device_id:
        return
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
            return
        client.send_activity_heartbeat(next(iter(rom_ids)), device_id)
    except Exception as exc:  # noqa: BLE001
        _log.debug("activity heartbeat failed (ignored): %s", exc)


def clear_playing(client: Any, device_id: str) -> None:
    if not device_id:
        return
    try:
        client.clear_activity(device_id)
    except Exception as exc:  # noqa: BLE001
        _log.debug("activity clear failed (ignored): %s", exc)

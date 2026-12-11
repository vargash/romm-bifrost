"""Tell RomM what this device is playing, from the ES-DE event hooks.

Best effort: every failure is logged and swallowed, so a launch or a sync is
never blocked by the activity feed.
"""

from __future__ import annotations

import logging
from typing import Any

from bifrost.api.models import RomSummary
from bifrost.save_sync import resolve_target_rom_ids

_log = logging.getLogger("bifrost.activity")


def announce_playing(
    client: Any, device_id: str, file_filters: list[str], roms: list[RomSummary]
) -> None:
    """Heartbeat for the ROM matching the launched file; nothing if it is missing or ambiguous."""
    if not device_id:
        return
    try:
        rom_ids = resolve_target_rom_ids(file_filters, roms)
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

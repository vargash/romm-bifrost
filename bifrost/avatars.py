"""Profile pictures: each user's RomM avatar, kept next to their profile for the user picker."""

from __future__ import annotations

import os
import time
from pathlib import Path

from bifrost.api.client import RommApiClient
from bifrost.config import load_config
from bifrost.errors import BifrostError
from bifrost.profile_store import list_profiles, profile_dir, selectable_profiles

_AVATAR_FILE = "avatar"
_MAX_AGE_SECONDS = 24 * 3600
_MAX_BYTES = 5 * 1024 * 1024


def avatar_file(config_path: Path, name: str) -> Path | None:
    """The stored picture of a user, or None when there is none."""
    path = profile_dir(config_path, name) / _AVATAR_FILE
    return path if path.is_file() else None


def refresh_avatar(config_path: Path, name: str, *, force: bool = False) -> bool:
    """Fetch the user's RomM picture with their own login; True when one is stored afterwards.

    Skipped while the stored copy is under a day old unless ``force``. Never raises:
    a picture is decoration, so an unreachable server or a login without the needed
    scope leaves what is already stored.
    """
    path = profile_dir(config_path, name) / _AVATAR_FILE
    if not force and path.is_file() and time.time() - path.stat().st_mtime < _MAX_AGE_SECONDS:
        return True
    try:
        config = load_config(config_path, profile=name)
        with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
            user_id = client.current_user().get("id")
            image = client.download_user_avatar(user_id) if isinstance(user_id, int) else None
    except (BifrostError, OSError):
        return path.is_file()
    if image is None:
        path.unlink(missing_ok=True)
        return False
    if len(image) > _MAX_BYTES:
        return path.is_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(image)
    os.replace(part, path)
    return True


def refresh_all(config_path: Path, *, force: bool = True) -> dict[str, bool]:
    """Refresh every user's picture; maps each name to whether one is stored."""
    names = selectable_profiles(config_path) or list_profiles(config_path)
    return {name: refresh_avatar(config_path, name, force=force) for name in names}

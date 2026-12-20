"""Profile pictures: each user's RomM avatar, kept next to their profile for the user picker."""

from __future__ import annotations

import os
from pathlib import Path

from bifrost.api.client import RommApiClient
from bifrost.config import load_config
from bifrost.errors import BifrostError
from bifrost.profile_store import list_profiles, profile_dir, selectable_profiles

_AVATAR_FILE = "avatar"
_VERSION_FILE = "avatar.version"
_MAX_BYTES = 5 * 1024 * 1024


def avatar_file(config_path: Path, name: str) -> Path | None:
    """The stored picture of a user, or None when there is none."""
    path = profile_dir(config_path, name) / _AVATAR_FILE
    return path if path.is_file() else None


def refresh_avatar(config_path: Path, name: str, *, force: bool = False) -> bool:
    """Fetch the user's RomM picture with their own login; True when one is stored afterwards.

    The picture is only downloaded when the user's ``updated_at`` differs from the one
    stored with it (or ``force``), so a changed picture shows up at the next run for
    the price of one small request. Never raises: a picture is decoration, so an
    unreachable server or a login without the needed scope leaves what is already stored.
    """
    path = profile_dir(config_path, name) / _AVATAR_FILE
    marker = path.with_name(_VERSION_FILE)
    try:
        config = load_config(config_path, profile=name)
        with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
            user = client.current_user()
            version = str(user.get("updated_at") or "")
            if (
                not force
                and version
                and path.is_file()
                and marker.is_file()
                and marker.read_text() == version
            ):
                return True
            user_id = user.get("id")
            image = client.download_user_avatar(user_id) if isinstance(user_id, int) else None
    except (BifrostError, OSError):
        return path.is_file()
    if image is None:
        path.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        return False
    if len(image) > _MAX_BYTES:
        return path.is_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(image)
    os.replace(part, path)
    if version:
        marker.write_text(version)
    else:
        marker.unlink(missing_ok=True)
    return True


def refresh_all(config_path: Path, *, force: bool = True) -> dict[str, bool]:
    """Refresh every user's picture; maps each name to whether one is stored."""
    names = selectable_profiles(config_path) or list_profiles(config_path)
    return {name: refresh_avatar(config_path, name, force=force) for name in names}

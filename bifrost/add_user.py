"""Adding a user from the GUI: approve a RomM login on a phone, then keep it as a profile.

The new user is named after their RomM username, so no typing is needed on a
controller. ``begin`` asks RomM for a code to show (link and QR); ``finish`` waits for
the approval, then stores the login. If that RomM user already has a profile, their
login is replaced and the old token revoked.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from bifrost.api.client import RommApiClient
from bifrost.avatars import refresh_avatar
from bifrost.config import AppConfig
from bifrost.device_auth import DeviceAuthRequest, begin_authorization, wait_for_approval
from bifrost.errors import BifrostError, ConfigError
from bifrost.profile_store import (
    DEFAULT_PROFILE,
    ProfileCredentials,
    list_profiles,
    load_profile,
    profile_name_from_username,
    save_profile,
)
from bifrost.revocation import OwedRevocation, revoke_or_owe


class AddUserCancelled(BifrostError):
    """The user backed out while waiting for the approval."""


@dataclass(frozen=True)
class AddedUser:
    name: str
    replaced: bool  # an existing profile of that RomM user got a new login


def begin(config: AppConfig) -> DeviceAuthRequest:
    """Ask RomM for the code and link to approve."""
    return begin_authorization(config.file_romm.url)


def finish(
    config_path: Path,
    config: AppConfig,
    request: DeviceAuthRequest,
    cancel: threading.Event,
) -> AddedUser:
    """Wait for the approval (until ``cancel`` is set), then store the login as a profile."""

    def sleep(seconds: float) -> None:
        if cancel.wait(seconds):
            raise AddUserCancelled("Cancelled.")

    url = config.file_romm.url
    result = wait_for_approval(url, request, sleep=sleep)
    login = config.model_copy(
        update={
            "romm": config.romm.model_copy(
                update={
                    "url": url,
                    "client_token": result.access_token,
                    "device_id": result.device_id,
                }
            )
        }
    )
    with RommApiClient(login, timeout_seconds=login.romm.timeout_seconds) as client:
        me = client.current_user()
    username = me.get("username")
    name = profile_name_from_username(username) if isinstance(username, str) else None
    name = name or f"user-{me.get('id', 'new')}"
    if name == DEFAULT_PROFILE:
        raise ConfigError("That RomM user is the login kept in config.toml; it is already there.")

    replaced = name in list_profiles(config_path)
    old = load_profile(config_path, name) if replaced else None
    save_profile(
        config_path,
        name,
        ProfileCredentials(result.access_token, result.device_id, result.token_id),
    )
    # Only a token whose id is known is revoked: for an unknown one the device fallback would
    # list, and revoke, the new token too (same user, same device).
    if old is not None and old.token_id and old.token_id != result.token_id:
        revoke_or_owe(
            config_path, OwedRevocation(url, old.client_token, old.device_id, old.token_id)
        )
    refresh_avatar(config_path, name, force=True)
    return AddedUser(name, replaced)

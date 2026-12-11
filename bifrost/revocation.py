"""Revoke a removed user's RomM login, and keep trying when RomM cannot be reached.

Deleting a profile only forgets the token locally; the token would stay valid on the
server. Removing a user therefore also revokes it (``DELETE /api/client-tokens/{id}``,
which a token may always do to itself). When that cannot be done now - offline, say -
the token is kept in a private file of owed revocations and retried by later syncs,
so a removed user's login is never left valid for good.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from bifrost.api.client import RommApiClient
from bifrost.config import AppConfig, RommConfig, load_config
from bifrost.errors import ApiError, AuthenticationError, BifrostError, NetworkError
from bifrost.profile_store import DEFAULT_PROFILE, load_profile

_OWED_FILE = "owed-revocations.json"


@dataclass(frozen=True)
class OwedRevocation:
    url: str
    client_token: str
    device_id: str = ""
    token_id: int | None = None


def owed_path(config_path: Path) -> Path:
    return config_path.parent / _OWED_FILE


def load_owed(config_path: Path) -> list[OwedRevocation]:
    path = owed_path(config_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [OwedRevocation(**item) for item in data]
    except (OSError, ValueError, TypeError):
        return []


def _save_owed(config_path: Path, owed: list[OwedRevocation]) -> None:
    path = owed_path(config_path)
    if not owed:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump([asdict(item) for item in owed], handle)
    if os.name == "posix":
        path.chmod(0o600)


def _client_for(item: OwedRevocation, template: AppConfig | None = None) -> RommApiClient:
    base = template or AppConfig(romm=RommConfig(url=item.url, client_token=item.client_token))
    config = base.model_copy(
        update={
            "romm": base.romm.model_copy(
                update={
                    "url": item.url,
                    "client_token": item.client_token,
                    "device_id": item.device_id,
                }
            )
        }
    )
    return RommApiClient(config, timeout_seconds=config.romm.timeout_seconds)


def revoke(item: OwedRevocation) -> bool:
    """Revoke the token on RomM. True when it is gone (revoked, or already invalid).

    False when it could not be tried or the server could not be reached; raises nothing.
    With the token id known that one is revoked. Otherwise, for a device-bound token,
    the tokens RomM lists for that device are (they are all this user's on this machine);
    for any other token there is no safe way to tell which one it is, so it is left.
    """
    try:
        with _client_for(item) as client:
            if item.token_id is not None:
                ids = [item.token_id]
            elif item.device_id:
                ids = [
                    t["id"]
                    for t in client.list_client_tokens()
                    if t.get("device_id") == item.device_id and isinstance(t.get("id"), int)
                ]
            else:
                return True  # nothing identifies it; the user can revoke it in RomM's web UI
            for token_id in ids:
                try:
                    client.revoke_client_token(token_id)
                except ApiError as exc:
                    if exc.http_status != 404:  # 404: already gone
                        raise
        return True
    except AuthenticationError:
        return True  # 401: the token is already invalid
    except (NetworkError, ApiError, httpx.HTTPError, BifrostError, OSError):
        return False


def revoke_or_owe(config_path: Path, item: OwedRevocation) -> bool:
    """Revoke now; if that fails, keep the token owed for a later sync. True when revoked."""
    if revoke(item):
        return True
    owed = load_owed(config_path)
    if item not in owed:
        _save_owed(config_path, [*owed, item])
    return False


def pay_owed(config_path: Path) -> tuple[int, int]:
    """Retry the owed revocations; returns (revoked, still owed)."""
    owed = load_owed(config_path)
    if not owed:
        return 0, 0
    still = [item for item in owed if not revoke(item)]
    _save_owed(config_path, still)
    return len(owed) - len(still), len(still)


def credentials_of(config_path: Path, name: str, url: str) -> OwedRevocation:
    """What is needed to revoke the login of profile ``name`` (read before it is deleted)."""
    if name == DEFAULT_PROFILE:
        raise ValueError("the default profile is not stored as a profile")
    credentials = load_profile(config_path, name)
    return OwedRevocation(
        url, credentials.client_token, credentials.device_id, credentials.token_id
    )


def config_url(config_path: Path) -> str:
    config: Any = load_config(config_path, require_login=False)
    return str(config.file_romm.url)

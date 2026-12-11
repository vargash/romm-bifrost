"""Removing a user: send their saves, revoke their RomM login, then forget the profile."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from bifrost.errors import BifrostError, ConfigError
from bifrost.locking import SaveSyncLockError, save_sync_lock
from bifrost.outbox import FlushResult, flush_profile, outbox_root, queued_files
from bifrost.profile_store import check_removable, remove_profile
from bifrost.revocation import config_url, credentials_of, revoke_or_owe


class UnsentSavesError(ConfigError):
    """Some of the user's queued saves could not be sent, so nothing was removed."""

    def __init__(self, count: int, name: str, reason: str) -> None:
        super().__init__(
            f"{count} saved game file(s) of '{name}' could not be sent to RomM{reason}; "
            "nothing was removed. Try again when RomM is reachable, or remove with "
            "--discard-saves to throw them away."
        )
        self.count = count
        self.reason = reason


@dataclass(frozen=True)
class RemovalResult:
    sent: FlushResult | None  # the user's queue, sent before removing
    discarded: int  # queued saves thrown away on request
    revoked: bool  # False: RomM could not be reached, the revocation is owed and retried


def remove_user(config_path: Path, name: str, *, discard_saves: bool = False) -> RemovalResult:
    """Remove user ``name`` without losing their saves or leaving their login valid.

    Their queued saves are sent first with their own login. If some cannot be sent the
    user is not removed, unless ``discard_saves``. Their token is then revoked on RomM;
    when RomM cannot be reached the revocation is kept and retried by later syncs.
    """
    check_removable(config_path, name)
    box = outbox_root(config_path, name)
    sent: FlushResult | None = None
    reason = ""
    if queued_files(box):
        try:
            with save_sync_lock():
                sent = flush_profile(config_path, name)
        except (BifrostError, OSError, SaveSyncLockError) as exc:
            reason = f" ({exc})"
    left = len(queued_files(box))
    if left and not discard_saves:
        raise UnsentSavesError(left, name, reason)
    revoked = revoke_or_owe(config_path, credentials_of(config_path, name, config_url(config_path)))
    remove_profile(config_path, name)
    return RemovalResult(sent, left, revoked)

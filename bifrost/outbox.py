"""Per-profile save queue: park a user's local saves while someone else is active.

All users share one set of emulator save folders, so switching user must not leave
the previous user's files there: the next user's sync would see them as new saves
of their own. On a switch the outgoing user's saves are *parked*: copied (and
verified) into ``profiles/<name>/outbox/``, a folder with the same layout as the
saves root, and only then removed from the shared folders. Nothing is deleted
before it is safe elsewhere.

The outbox is itself a saves root, so sending it reuses the normal sync with that
user's own token (``flush``): files that reach the server, or are already there
byte for byte, leave the queue; conflicts and failures stay. When the user comes
back, what is still parked is put back into the shared folders (``restore``) and
the normal sync takes over.

Only plain save files are handled. Directory-based saves (e.g. PS2 memory card
folders) stay in the shared folders.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from bifrost.api.client import RommApiClient
from bifrost.config import AppConfig, load_config
from bifrost.errors import BifrostError, ConfigError
from bifrost.locking import SaveSyncLockError, save_sync_lock
from bifrost.profile_store import (
    DEFAULT_PROFILE,
    active_profile,
    list_profiles,
    profile_dir,
    set_active_profile,
)
from bifrost.save_sync import (
    _card_dirs,
    build_save_sync_preview,
    execute_save_sync_preview,
)
from bifrost.saves.layout import EmudeckEsdeLayout

_OUTBOX_DIR = "outbox"
_PREVIOUS_MARK = ".prev-"


@dataclass(frozen=True)
class ParkResult:
    parked: int
    kept: int  # could not be parked safely; left in the shared folders


@dataclass(frozen=True)
class RestoreResult:
    restored: int
    kept: int  # destination already exists; left in the outbox


@dataclass(frozen=True)
class FlushResult:
    sent: int  # uploads attempted
    cleared: int  # files now on the server and removed from the queue
    remaining: int


def outbox_root(config_path: Path, name: str) -> Path:
    return profile_dir(config_path, name) / _OUTBOX_DIR


def _md5(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 - same fingerprint RomM uses
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_saves(config: AppConfig, root: Path) -> list[Path]:
    """Plain save files under ``root`` that sync would handle (no directory saves)."""
    scanned = EmudeckEsdeLayout().scan_saves(
        root,
        enabled_emulators=config.sync.profiles.enabled or None,
        card_dirs=_card_dirs(config),
    )
    return [sf.path for sf in scanned if sf.profile.mapping != "per_rom_dir"]


def queued_files(root: Path) -> list[Path]:
    """Every file waiting in an outbox (conflict copies included)."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def park(config: AppConfig, saves_root: Path, outbox: Path) -> ParkResult:
    """Copy the user's saves into ``outbox``, verify, then remove them from ``saves_root``."""
    parked = kept = 0
    for source in _file_saves(config, saves_root):
        try:
            relative = source.relative_to(saves_root)
        except ValueError:
            kept += 1  # reached through a symlink outside the saves root
            continue
        target = outbox / relative
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and _md5(target) != _md5(source):
                # An older queued copy: keep it next to the new one, never overwrite.
                target.rename(target.with_name(f"{target.name}{_PREVIOUS_MARK}{int(time.time())}"))
            tmp = target.with_name(target.name + ".part")
            shutil.copy2(source, tmp)
            if _md5(tmp) != _md5(source):
                tmp.unlink()
                kept += 1
                continue
            tmp.replace(target)
            source.unlink()
            parked += 1
        except OSError:
            kept += 1
    return ParkResult(parked, kept)


def restore(outbox: Path, saves_root: Path) -> RestoreResult:
    """Put the parked saves back where they came from, never replacing an existing file."""
    restored = kept = 0
    for queued in queued_files(outbox):
        if _PREVIOUS_MARK in queued.name:
            kept += 1
            continue
        target = saves_root / queued.relative_to(outbox)
        if target.exists():
            kept += 1
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(queued, target)
            if _md5(target) != _md5(queued):
                target.unlink()
                kept += 1
                continue
            queued.unlink()
            restored += 1
        except OSError:
            kept += 1
    _prune_empty_dirs(outbox)
    return RestoreResult(restored, kept)


def flush(config: AppConfig, client: RommApiClient, outbox: Path) -> FlushResult:
    """Send a user's queue with their own login; drop what is on the server afterwards.

    ``config`` and ``client`` belong to the queue's owner. Only uploads are done:
    conflicts and downloads are left alone, so a newer save on the server is never
    overwritten and a queued file is never removed unless the server has it.
    """
    if not queued_files(outbox):
        return FlushResult(0, 0, 0)
    queue_config = config.model_copy(
        update={"emudeck": config.emudeck.model_copy(update={"saves_path": str(outbox)})}
    )
    preview = build_save_sync_preview(queue_config, client)
    uploads = [op for op in preview.operations if op.action == "upload"]
    # Always executed, even with nothing to upload: that is what closes the sync
    # session the negotiation opened on the server.
    execute_save_sync_preview(
        queue_config,
        client,
        dataclasses.replace(preview, operations=uploads),
        include_play_sessions=False,
    )

    on_server = {
        (save.rom_id, save.content_hash)
        for save in client.list_saves(device_id=queue_config.romm.device_id)
        if save.content_hash
    }
    by_name = {state.file_name.lower(): state for state in preview.local_saves}
    cleared = 0
    for path in _file_saves(queue_config, outbox):
        state = by_name.get(path.name.lower())
        if state and (state.rom_id, _md5(path)) in on_server:
            path.unlink()
            cleared += 1
    _prune_empty_dirs(outbox)
    return FlushResult(len(uploads), cleared, len(queued_files(outbox)))


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        path = Path(dirpath)
        if path != root:
            try:
                path.rmdir()
            except OSError:
                pass


def pending_profiles(config_path: Path, skip: str | None = None) -> list[str]:
    """Profiles (named ones and the config.toml login) that have saves waiting in a queue."""
    from bifrost.profile_store import DEFAULT_PROFILE, list_profiles

    return [
        name
        for name in [DEFAULT_PROFILE, *list_profiles(config_path)]
        if name != skip and queued_files(outbox_root(config_path, name))
    ]


def flush_profile(config_path: Path, name: str) -> FlushResult:
    """Send one user's queue with their own login; raises the API/config errors as they are."""
    config = load_config(config_path, profile=name)
    with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
        return flush(config, client, outbox_root(config_path, name))


def flush_pending(config_path: Path, skip: str | None = None) -> dict[str, FlushResult | str]:
    """Flush every other user's queue. A failure for one user (offline, login revoked)
    is reported as its message and never stops the others or the caller."""
    results: dict[str, FlushResult | str] = {}
    for name in pending_profiles(config_path, skip):
        try:
            with save_sync_lock():
                results[name] = flush_profile(config_path, name)
        except (BifrostError, OSError) as exc:
            results[name] = str(exc)
    return results


@dataclass(frozen=True)
class SwitchResult:
    changed: bool
    outgoing: str
    parked: ParkResult
    restored: RestoreResult
    sent: FlushResult | None = None  # the outgoing queue, when it was sent right away
    send_error: str | None = None  # why it was not (it stays queued)


def switch_profile(config_path: Path, name: str, *, send: bool = True) -> SwitchResult:
    """Make ``name`` the active user, moving the previous user's saves out of the way.

    The outgoing user's saves are parked in their own queue (copied, verified, then
    removed from the shared folders) and the incoming user's parked saves are put
    back, so each user's next sync only sees their own files. With ``send`` the
    outgoing queue is sent at once when RomM is reachable; otherwise a later sync does.
    """
    outgoing = active_profile(config_path)
    empty = ParkResult(0, 0), RestoreResult(0, 0)
    if outgoing == name:
        return SwitchResult(False, outgoing, *empty)
    if name != DEFAULT_PROFILE and name not in list_profiles(config_path):
        raise ConfigError(f"Unknown profile {name!r}. Run 'bifrost profile list'.")

    config = load_config(config_path)
    saves_root = Path(config.emudeck.saves_path).expanduser()
    out_box = outbox_root(config_path, outgoing)
    try:
        with save_sync_lock():
            parked = park(config, saves_root, out_box)
            if parked.kept:
                restore(out_box, saves_root)  # undo: nothing leaves the shared folders
                raise ConfigError(
                    f"{parked.kept} save file(s) of '{outgoing}' could not be set aside safely; "
                    "profile not changed."
                )
            set_active_profile(config_path, name)
            restored = restore(outbox_root(config_path, name), saves_root)
    except SaveSyncLockError as exc:
        raise ConfigError(f"A save sync is running; try again in a moment ({exc}).") from exc

    sent: FlushResult | None = None
    send_error: str | None = None
    if send and parked.parked:
        try:
            with save_sync_lock():
                sent = flush_profile(config_path, outgoing)
        except (BifrostError, OSError, SaveSyncLockError) as exc:
            send_error = str(exc)
    return SwitchResult(True, outgoing, parked, restored, sent, send_error)

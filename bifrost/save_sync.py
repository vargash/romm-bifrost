"""Save sync: negotiate with RomM, upload/download save files."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from bifrost.api.client import RommApiClient
from bifrost.api.models import (
    ClientSaveState,
    CompleteOutcome,
    DeviceSyncSchema,
    RomSummary,
    SaveSummary,
    SyncCompletePayload,
    SyncNegotiatePayload,
    SyncOperationSchema,
)
from bifrost.config import AppConfig, CoreMapping
from bifrost.errors import ApiError, ConfigError
from bifrost.launch_targets import with_game_files
from bifrost.play_sessions import consume_pending_sessions
from bifrost.saves.dir_map import load_dir_map, remember_dir
from bifrost.saves.folder_pack import pack_dirs, unpack_to_dirs
from bifrost.saves.layout import EmudeckEsdeLayout, ScannedFile
from bifrost.saves.profiles import (
    PROFILES,
    CoreMappingResolution,
    SaveProfile,
    find_compatible_profile,
    resolve_core_mapping,
)

_log = logging.getLogger("bifrost.save_sync")

_MULTISPACE_RE = re.compile(r"\s+")
_TRAILING_TAG_RE = re.compile(r"\s*\[[^\]]+\]$")
_ROMM_TIMESTAMP_TAG_RE = re.compile(r"\s*\[\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\]")
_STATE_FILE_RE = re.compile(r"\.state\d*(\.png)?$", re.IGNORECASE)
_SLOT_SUFFIX_RE = re.compile(r"_\d+$")
_SUPPORTED_SAVE_EXTENSIONS = {
    ".srm",
    ".sav",
    ".mcr",
    ".mcd",
    ".dsv",
    ".fla",
    ".eep",
    ".sra",
    ".gme",
    ".mem",
    ".vmp",
    ".vm1",
    ".vm2",
    ".nv",
    ".hi",
}


@dataclass(frozen=True)
class LocalSaveFile:
    path: Path
    file_name: str
    file_size_bytes: int
    updated_at: str
    content_hash: str


@dataclass(frozen=True)
class SaveSyncPreview:
    device_id: str
    scanned_files: int
    mapped_files: int
    skipped_files: int
    local_saves: list[ClientSaveState]
    operations: list[SyncOperationSchema]
    skipped_paths: list[Path]
    session_id: int | None = None
    # Maps file_name (basename) → destination directory for profile-aware downloads.
    # Falls back to save_root when a file_name is not present.
    profile_destinations: dict[str, Path] = None  # type: ignore[assignment]
    # Maps rom_id → RomSummary for canonical filename derivation on download.
    rom_index: dict[int, RomSummary] = None  # type: ignore[assignment]
    # Human-readable notices for ROMs whose local saves were scanned from more
    # than one emulator without sharing a matching key — i.e. Bifrost treats
    # them as unrelated save families. See resolve_core_mapping for opting
    # specific pairs into automatic cross-core matching.
    cross_core_warnings: list[str] = None  # type: ignore[assignment]
    # rom_id(s) that file_filters resolved to via the remote ROM catalog (e.g.
    # --rom-path). None when file_filters was empty or matched no known ROM —
    # execute_save_sync_preview falls back to filename matching in that case.
    target_rom_ids: frozenset[int] | None = None
    # Maps lowercase file_name ("<first dir>.zip") -> the game directories of one
    # ROM for per_rom_dir saves, which are packed into one zip on demand when
    # uploaded (see _dirs_to_local).
    dir_saves: dict[str, list[Path]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.dir_saves is None:
            object.__setattr__(self, "dir_saves", {})
        if self.profile_destinations is None:
            object.__setattr__(self, "profile_destinations", {})
        if self.rom_index is None:
            object.__setattr__(self, "rom_index", {})
        if self.cross_core_warnings is None:
            object.__setattr__(self, "cross_core_warnings", [])


@dataclass(frozen=True)
class SaveSyncExecutionResult:
    executed: int
    failed: int
    skipped: int
    details: list[tuple[str, str, str]]


def _expand_path(path_value: str) -> Path:
    return Path(path_value).expanduser()


def _hash_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _scanned_to_local(sf: ScannedFile) -> LocalSaveFile:
    """Convert a layout-provider ScannedFile into a LocalSaveFile."""
    stat_result = sf.path.stat()
    return LocalSaveFile(
        path=sf.path,
        file_name=sf.path.name,
        file_size_bytes=stat_result.st_size,
        updated_at=datetime.fromtimestamp(stat_result.st_mtime, tz=UTC).isoformat(),
        content_hash=_hash_file(sf.path),
    )


def _dir_max_mtime(path: Path) -> float:
    latest = path.stat().st_mtime
    for dirpath, dirnames, filenames in os.walk(path, followlinks=True):
        for name in [*dirnames, *filenames]:
            try:
                latest = max(latest, (Path(dirpath) / name).stat().st_mtime)
            except OSError:
                pass
    return latest


def _dirs_to_local(dirs: list[Path]) -> LocalSaveFile:
    """Describe the single zip that bundles a ROM's per_rom_dir game directories.

    A game can own several directories (e.g. PCSX2 creates one per in-game save
    slot) but RomM keeps one save per (ROM, slot), so they travel together. The
    bundle is named after its first directory, which for a single-directory game
    matches the name used before bundling existed.
    """
    dirs = sorted(dirs, key=lambda d: d.name)
    blob = pack_dirs(dirs)
    return LocalSaveFile(
        path=dirs[0],
        file_name=f"{dirs[0].name}.zip",
        file_size_bytes=len(blob),
        updated_at=datetime.fromtimestamp(
            max(_dir_max_mtime(d) for d in dirs), tz=UTC
        ).isoformat(),
        content_hash=hashlib.md5(blob).hexdigest(),
    )


def _card_dirs(config: AppConfig) -> dict[str, str]:
    return {"pcsx2": config.sync.profiles.pcsx2_memcard}


def scan_local_save_files(root: Path) -> list[LocalSaveFile]:
    """Return all non-hidden files under root, regardless of extension.

    Callers are responsible for filtering by _is_syncable_save_file.
    Returning all files lets the preview report how many were found vs skipped.
    """
    if not root.exists():
        return []

    save_files: list[LocalSaveFile] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=True):
        for filename in filenames:
            if filename.startswith("."):
                continue
            path = Path(dirpath) / filename
            try:
                stat_result = path.stat()
                updated_at = datetime.fromtimestamp(stat_result.st_mtime, tz=UTC).isoformat()
                save_files.append(
                    LocalSaveFile(
                        path=path,
                        file_name=path.name,
                        file_size_bytes=stat_result.st_size,
                        updated_at=updated_at,
                        content_hash=_hash_file(path),
                    )
                )
            except (OSError, PermissionError):
                pass

    return sorted(save_files, key=lambda f: f.path)


def _strip_romm_timestamp(file_name: str) -> str:
    """Strip RomM-appended [YYYY-MM-DD_HH-MM-SS] tag, preserving extension."""
    p = Path(file_name)
    return _ROMM_TIMESTAMP_TAG_RE.sub("", p.stem).strip() + p.suffix


def _local_filename_for_operation(
    operation: SyncOperationSchema,
    rom_index: dict[int, RomSummary],
) -> str:
    """Canonical local filename for a sync operation.

    Strips the RomM timestamp tag, then resolves slot-number stems (e.g. "1")
    via the ROM index so the file lands with the game's proper name.
    """
    ts_stripped = _strip_romm_timestamp(operation.file_name)
    p = Path(ts_stripped)
    if p.stem.strip().isdigit():
        rom = rom_index.get(operation.rom_id)
        if rom:
            return (rom.launch_stem or rom.name or p.stem) + p.suffix
    return ts_stripped


def _strip_trailing_tags(value: str) -> str:
    normalized = value
    while True:
        updated = _TRAILING_TAG_RE.sub("", normalized)
        if updated == normalized:
            break
        normalized = updated
    return normalized.strip()


def _normalize_name(value: str) -> str:
    lowered = value.strip().lower().replace("_", " ").replace(".", " ")
    lowered = _strip_trailing_tags(lowered)
    lowered = _MULTISPACE_RE.sub(" ", lowered)
    return lowered.strip()


def _is_syncable_save_file(path: Path) -> bool:
    name = path.name.lower()
    if _STATE_FILE_RE.search(name):
        return False
    if name.endswith(".png"):
        return False
    return path.suffix.lower() in _SUPPORTED_SAVE_EXTENSIONS


def _matches_file_filter(value: str, file_filters: list[str] | None) -> bool:
    if not file_filters:
        return True
    lowered = value.lower()
    for item in file_filters:
        selector = item.strip().lower()
        if not selector:
            continue
        if lowered == selector or selector in lowered:
            return True
    return False


def _build_remote_rom_index(remote_roms: list[RomSummary]) -> dict[str, RomSummary]:
    index: dict[str, RomSummary] = {}
    for rom in remote_roms:
        for candidate in rom.name_candidates:
            normalized = _normalize_name(candidate)
            if normalized:
                index.setdefault(normalized, rom)

    return index


def resolve_target_rom_ids(
    file_filters: list[str] | None,
    remote_roms: list[RomSummary],
) -> frozenset[int] | None:
    """Resolve file_filters (e.g. --rom-path stem) to rom_id(s) via the remote
    ROM catalog, independent of the save's own file_name — which may differ
    from the ROM's local filename (stripped slot suffix, cross-core naming,
    server-side canonicalization). Returns None when file_filters is empty or
    matches no known ROM, so callers can fall back to filename matching.
    """
    if not file_filters:
        return None
    matched: set[int] = set()
    for rom in remote_roms:
        if any(_matches_file_filter(candidate, file_filters) for candidate in rom.name_candidates):
            matched.add(rom.id)
    return frozenset(matched) if matched else None


def _build_local_save_state(
    local_save: LocalSaveFile,
    remote_index: dict[str, RomSummary],
    emulator: str | None = None,
    strip_slot_suffix: bool = False,
    default_slot: str = "autosave",
) -> tuple[ClientSaveState | None, str | None]:
    file_name_no_ext = local_save.path.stem
    slot: str | None = None
    if strip_slot_suffix:
        slot_match = _SLOT_SUFFIX_RE.search(file_name_no_ext)
        if slot_match:
            slot = slot_match.group().lstrip("_")
        file_name_no_ext = _SLOT_SUFFIX_RE.sub("", file_name_no_ext)
    if slot is None or slot == "1":
        slot = default_slot
    stripped_name = _strip_trailing_tags(file_name_no_ext)
    candidates = [local_save.file_name, file_name_no_ext, stripped_name]

    remote: RomSummary | None = None
    for candidate in candidates:
        normalized = _normalize_name(candidate)
        if not normalized:
            continue
        remote = remote_index.get(normalized)
        if remote is not None:
            break

    if remote is None:
        return None, None

    return (
        ClientSaveState(
            rom_id=remote.id,
            file_name=local_save.file_name,
            slot=slot,
            emulator=emulator,
            content_hash=local_save.content_hash,
            updated_at=local_save.updated_at,
            file_size_bytes=local_save.file_size_bytes,
        ),
        remote.name,
    )


def _save_lookup_key(rom_id: int, file_name: str) -> tuple[int, str]:
    # Strip a trailing "_N" slot suffix (DuckStation's local naming convention,
    # see SaveProfile.strip_slot_suffix) before _normalize_name turns "_" into a
    # space — otherwise a local "Game_1.mcd" never matches the server's bare
    # "Game.mcd" (uploaded without the suffix, see _upload_file_name), so
    # _legacy_negotiate/_build_remote_save_index treat every DuckStation save as
    # permanently new and re-upload it on every --resync.
    stem = _SLOT_SUFFIX_RE.sub("", Path(file_name).stem)
    stem = _normalize_name(_strip_trailing_tags(stem))
    extension = Path(file_name).suffix.lower()
    return (rom_id, f"{stem}{extension}")


def _build_remote_save_index(remote_saves: list[SaveSummary]) -> dict[tuple[int, str], SaveSummary]:
    index: dict[tuple[int, str], SaveSummary] = {}
    for save in remote_saves:
        index.setdefault(_save_lookup_key(save.rom_id, save.file_name), save)
    return index


def _find_device_sync(save: SaveSummary, device_id: str) -> DeviceSyncSchema | None:
    """Return the DeviceSyncSchema entry for device_id on this save, or None."""
    return next((ds for ds in save.device_syncs if ds.device_id == device_id), None)


def _find_save_by_content_hash(
    client: RommApiClient, rom_id: int, slot: str | None, content_hash: str
) -> SaveSummary | None:
    """Look up an existing save for (rom_id, slot) with the same content_hash,
    regardless of emulator.

    RomM's own POST /api/saves dedups on (user, rom_id, content_hash, slot) —
    emulator is not part of that key — and when it finds a match it silently
    discards the uploaded bytes and returns the existing row *without* linking
    this device via DeviceSaveSync (that link is only created on the code path
    that actually creates a new row). Checking here first lets the caller use
    a PUT-based link (see RommApiClient.link_save_for_device) instead of a
    POST that would just be discarded again — otherwise this device's local
    file can permanently look "out of sync" even though the content already
    exists on the server under a different emulator tag.
    """
    if not slot:
        return None
    for save in client.list_saves(rom_id=rom_id, slot=slot):
        if save.content_hash and save.content_hash.lower() == content_hash.lower():
            return save
    return None


def _is_redundant_upload_operation(
    operation: SyncOperationSchema,
    local_state: ClientSaveState | None,
    remote_save: SaveSummary | None,
) -> bool:
    if operation.action != "upload" or local_state is None or remote_save is None:
        return False

    if remote_save.content_hash and local_state.content_hash:
        return remote_save.content_hash.lower() == local_state.content_hash.lower()

    if remote_save.file_size_bytes is not None:
        return int(remote_save.file_size_bytes) == int(local_state.file_size_bytes)

    return False


def _is_redundant_download(operation: SyncOperationSchema, destination: Path) -> bool:
    """Return True if destination already matches the server's content hash."""
    server_hash = operation.server_content_hash
    if not server_hash:
        return False
    if not destination.exists():
        return False
    return _hash_file(destination).lower() == server_hash.lower()


def _backup_local_file(path: Path) -> Path | None:
    """Create <filename>.bak before overwriting. Returns backup path or None."""
    if not path.exists():
        return None
    backup = path.with_name(path.name + ".bak")
    tmp = backup.with_name(backup.name + ".tmp")
    try:
        tmp.write_bytes(path.read_bytes())
        tmp.replace(backup)
    except OSError:
        tmp.unlink(missing_ok=True)
        return None
    _log.debug("backed up %s -> %s", path.name, backup.name)
    return backup


def _resolve_conflict_action(
    conflict_strategy: str,
    is_interactive: bool,
    file_name: str,
    rom_id: int,
) -> str:
    """Map a 'conflict' operation to upload/download/skip."""
    if conflict_strategy == "server_wins":
        return "download"
    if conflict_strategy == "local_wins":
        return "upload"
    # "ask" strategy
    if not is_interactive:
        _log.warning(
            "conflict auto-resolved as local_wins (headless, no TTY): %s (rom_id=%d)",
            file_name,
            rom_id,
        )
        return "upload"
    # Interactive mode: the CLI layer should provide conflict_overrides before calling execute.
    # If it hasn't (shouldn't happen), fall back to local_wins and log.
    _log.warning(
        "conflict for %s (rom_id=%d) reached execute without resolution — defaulting to local_wins",
        file_name,
        rom_id,
    )
    return "upload"


def _upload_resolving_slot_conflict(
    upload: Callable[..., dict[str, Any]],
    operation: SyncOperationSchema,
    config: AppConfig,
    is_interactive: bool,
    force: bool,
) -> dict[str, Any]:
    """Run ``upload(overwrite=...)``; on RomM's "slot has a newer save" 409 settle it
    like any other conflict instead of failing every sync from then on.

    RomM refuses a plain upload when the slot changed since this device last synced it
    (a device with no sync history included), and only ``overwrite=True`` adds the new
    version. ``force`` is set for a conflict already resolved as local-wins. Otherwise the
    configured ``conflict_strategy`` decides; ``server_wins`` leaves the server copy alone.
    A 409 for a save held by a snapshot or sync channel is not this case and is re-raised.
    """
    try:
        return upload(overwrite=force)
    except ApiError as exc:
        if force or exc.http_status != 409 or "newer save" not in str(exc).lower():
            raise
        action = _resolve_conflict_action(
            config.sync.conflict_strategy, is_interactive, operation.file_name, operation.rom_id
        )
        if action != "upload":
            raise ApiError(
                f"{operation.file_name}: the server has a newer save and conflict_strategy "
                f"is {config.sync.conflict_strategy!r}; not overwritten.",
                http_status=409,
            ) from exc
        _log.warning(
            "slot has a newer save for %s (rom_id=%d); uploading as a new version",
            operation.file_name,
            operation.rom_id,
        )
        return upload(overwrite=True)


def _lookup_local_file_for_operation(
    operation: SyncOperationSchema,
    local_index: dict[str, list[LocalSaveFile]],
    rom_index: dict[int, RomSummary] | None = None,
    local_states: list[ClientSaveState] | None = None,
) -> LocalSaveFile | None:
    candidates = local_index.get(operation.file_name.lower())
    if candidates:
        return candidates[0]
    canonical = _local_filename_for_operation(operation, rom_index or {})
    if canonical.lower() != operation.file_name.lower():
        candidates = local_index.get(canonical.lower())
        if candidates:
            return candidates[0]
    # Fall back to the server's own (rom_id, slot) pairing key instead of filename
    # matching. operation.file_name for an upload can echo the *existing* server
    # save's name rather than this device's local filename — e.g. a save that
    # arrived here via cross-core routing (renamed to the target profile's
    # convention on download) and was then genuinely modified locally never
    # matches by name, even though it's exactly the file the server is asking
    # to receive an update for.
    if local_states is not None:
        for state in local_states:
            if state.rom_id == operation.rom_id and state.slot == operation.slot:
                candidates = local_index.get(state.file_name.lower())
                if candidates:
                    return candidates[0]
    return None


# RomM 5.5+: a save held by a snapshot is never rewritten (409 on legacy routes, 423 on
# RetroArch Cloud Sync).
_SNAPSHOT_LOCKED_STATUSES = frozenset({409, 423})


def _legacy_negotiate(
    local_states: list[ClientSaveState],
    remote_save_index: dict[tuple[int, str], SaveSummary],
    sync_mode: str,
    device_id: str = "",
) -> tuple[list[SyncOperationSchema], None]:
    """Fallback when /api/sync/negotiate is unavailable (older RomM server), also
    used directly when the caller passes force_resync=True to build_save_sync_preview.

    Builds upload/download operations by direct local↔server comparison, ignoring
    any server-side per-device sync state (e.g. DeviceSyncSchema.is_current) that
    /api/sync/negotiate's stateful pairing may rely on — useful to recover a save
    the server still thinks this device has after it was deleted locally.
    Downloads are only added in push_pull mode.
    Saves marked is_current for our device are skipped (already in sync).
    """
    _log.warning(
        "using legacy negotiate fallback (no session tracking); %d local saves, %d remote saves",
        len(local_states),
        len(remote_save_index),
    )
    ops: list[SyncOperationSchema] = []
    local_keys = {_save_lookup_key(s.rom_id, s.file_name) for s in local_states}

    for state in local_states:
        key = _save_lookup_key(state.rom_id, state.file_name)
        remote = remote_save_index.get(key)
        if remote is None:
            ops.append(
                SyncOperationSchema(
                    action="upload",
                    rom_id=state.rom_id,
                    file_name=state.file_name,
                    reason="Save exists on client but not on server",
                )
            )
        else:
            ds = _find_device_sync(remote, device_id) if device_id else None
            if ds is not None and ds.is_current:
                _log.debug("legacy: skipping upload, already current: %s", state.file_name)
                continue
            if (
                state.content_hash
                and remote.content_hash
                and state.content_hash.lower() != remote.content_hash.lower()
            ):
                ops.append(
                    SyncOperationSchema(
                        action="upload",
                        rom_id=state.rom_id,
                        file_name=state.file_name,
                        save_id=remote.id,
                        reason="Client version differs from server",
                    )
                )

    if sync_mode == "push_pull":
        for key, remote in remote_save_index.items():
            if key not in local_keys:
                ops.append(
                    SyncOperationSchema(
                        action="download",
                        rom_id=remote.rom_id,
                        save_id=remote.id,
                        file_name=remote.file_name,
                        emulator=remote.emulator,
                        slot=remote.slot,
                        reason="Save exists on server but not on client",
                    )
                )

    return ops, None


def _detect_unlinked_cross_core_saves(
    local_states: list[ClientSaveState],
    rom_names: dict[int, str],
) -> list[str]:
    """Return advisory messages for ROMs with local saves from >1 emulator that
    don't share a save-matching key, meaning Bifrost treats them as unrelated
    save families with no automatic linking between them (see _save_lookup_key).
    """
    by_rom: dict[int, dict[str, set[tuple[int, str]]]] = {}
    for state in local_states:
        key = _save_lookup_key(state.rom_id, state.file_name)
        by_rom.setdefault(state.rom_id, {}).setdefault(state.emulator or "?", set()).add(key)

    warnings: list[str] = []
    for rom_id, per_emulator in sorted(by_rom.items()):
        if len(per_emulator) < 2:
            continue
        all_keys: set[tuple[int, str]] = set()
        for keys in per_emulator.values():
            all_keys |= keys
        if len(all_keys) <= 1:
            continue  # every emulator agreed on the same key -> already linked
        name = rom_names.get(rom_id, f"rom #{rom_id}")
        emulators = ", ".join(sorted(per_emulator))
        warnings.append(
            f"{name}: local saves found under different emulators ({emulators}) that "
            "are not linked — each will sync independently, not with each other."
        )
    return warnings


def _apply_profile_naming(name: str, target_profile: SaveProfile) -> str:
    """Rename a downloaded save to the naming convention of the local profile
    that will own it — used both for opt-in cross-core matches (see
    resolve_core_mapping) and for a normal same-emulator download whose
    server-side file_name was uploaded bare (see _upload_file_name): swaps
    the extension to the target profile's and, for profiles that expect a
    slot suffix (e.g. DuckStation's "<game>_<slot>.mcd"), appends "_1" when
    the name didn't already carry one.
    """
    stem = Path(name).stem
    ext = (
        target_profile.include_globs[0].lstrip("*")
        if target_profile.include_globs
        else Path(name).suffix
    )
    if target_profile.strip_slot_suffix and not _SLOT_SUFFIX_RE.search(stem):
        stem = f"{stem}_1"
    return f"{stem}{ext}"


def _upload_file_name(
    local_file: LocalSaveFile,
    source_profile: SaveProfile | None,
    rom: RomSummary | None,
) -> str:
    """Name to report to RomM for an uploaded save.

    For profiles with strip_slot_suffix (e.g. DuckStation's "<game>_1.mcd"),
    upload under the bare ROM name instead of the local on-disk filename: the
    local "_N" slot suffix is this device's own per-emulator naming
    convention, not something other RomM clients (or the emulator core that
    originally produced the save on another device) share. RomM already
    pairs saves on (rom_id, slot), not filename — see resolve_core_mapping
    and _apply_profile_naming for the corresponding read-back conversion.
    The file on disk is never renamed; only the name sent in the upload
    changes.
    """
    if source_profile is None or not source_profile.strip_slot_suffix or rom is None:
        return local_file.file_name
    stem = rom.launch_stem or rom.name or local_file.path.stem
    return f"{stem}{local_file.path.suffix}"


def _detect_unrouted_remote_emulators(
    operations: list[SyncOperationSchema],
    rom_names: dict[int, str],
    known_local_emulators: set[str],
    core_mappings: list[CoreMapping],
) -> list[str]:
    """Return advisory messages for pending downloads tagged with a foreign
    "emulator" (a core/client this device has no local profile for), e.g. a
    save originally uploaded by a mobile RetroArch client whose core id never
    appears in a local scan on this machine. Unlike
    _detect_unlinked_cross_core_saves, this catches the case where the other
    side of the pair was never scanned locally at all — only reported by
    RomM in the negotiate response.
    """
    warnings: list[str] = []
    seen: set[tuple[int, str]] = set()
    mapping_by_remote_core = {m.remote_core: m for m in core_mappings}
    for op in operations:
        if op.action != "download" or not op.emulator:
            continue
        if op.emulator in known_local_emulators:
            continue
        key = (op.rom_id, op.emulator)
        if key in seen:
            continue
        configured = mapping_by_remote_core.get(op.emulator)
        if configured is not None:
            resolution = resolve_core_mapping(
                platform=configured.platform,
                remote_core=configured.remote_core,
                local_emulator=configured.local_emulator,
                expected_size_bytes=configured.expected_size_bytes,
            )
            if resolution.ok:
                continue  # opted in already -> will be routed correctly on execute
            seen.add(key)
            name = rom_names.get(op.rom_id, f"rom #{op.rom_id}")
            warnings.append(
                f"{name}: server save tagged '{op.emulator}' has an invalid "
                f"sync.core_mappings entry ({resolution.rejected_reason}) — it will "
                "download to the bare saves root until the mapping is fixed."
            )
            continue
        seen.add(key)
        name = rom_names.get(op.rom_id, f"rom #{op.rom_id}")
        found = find_compatible_profile(op.emulator)
        if found is not None:
            profile, alias = found
            warnings.append(
                f"{name}: server save tagged '{op.emulator}' has no local profile on "
                f"this device — known-compatible with {profile.romm_emulator} "
                f"({alias.note}); add a sync.core_mappings entry "
                f'(platform="{profile.platform}", remote_core="{op.emulator}", '
                f'local_emulator="{profile.romm_emulator}") to sync it there.'
            )
        else:
            warnings.append(
                f"{name}: server save tagged '{op.emulator}' has no matching local "
                "profile — it will download to the bare saves root, not a game "
                "directory, unless a profile or sync.core_mappings entry is added for it."
            )
    return warnings


def build_save_sync_preview(
    config: AppConfig,
    client: RommApiClient,
    device_id: str | None = None,
    file_filters: list[str] | None = None,
    force_resync: bool = False,
    session_start: datetime | None = None,
) -> SaveSyncPreview:
    """session_start is the start of the play session being closed (game-end): it
    lets per_rom_dir saves changed since then be attributed to the single targeted
    ROM, and is the only context in which such saves are uploaded."""
    resolved_device_id = (device_id or config.romm.device_id).strip()
    if not resolved_device_id:
        raise ConfigError(
            "Save sync requires a RomM device_id. Run 'bifrost device-enroll' first, "
            "or pass --device-id."
        )

    save_root = _expand_path(config.emudeck.saves_path)
    enabled_emulators = config.sync.profiles.enabled or None
    layout = EmudeckEsdeLayout()
    all_scanned = layout.scan_saves(
        save_root, enabled_emulators=enabled_emulators, card_dirs=_card_dirs(config)
    )

    # Apply optional file filters (--only-file / --rom-path scoping). Directory saves
    # are named after a game serial, never the ROM, so they bypass name filters and
    # are narrowed by rom_id at execute time instead.
    scanned_files = [
        sf
        for sf in all_scanned
        if sf.profile.mapping == "per_rom_dir"
        or _matches_file_filter(sf.path.name, file_filters)
        or _matches_file_filter(str(sf.path), file_filters)
    ]

    # Build profile destination map for download path resolution in execute
    profile_destinations: dict[str, Path] = {
        sf.path.name: sf.path.parent for sf in all_scanned
    }

    remote_roms = with_game_files(config, client, client.list_roms())
    remote_rom_index = _build_remote_rom_index(remote_roms)
    target_rom_ids = resolve_target_rom_ids(file_filters, remote_roms)

    # Detect orphan saves: this device uploaded them (origin_device_id matches) but
    # DeviceSyncSchema was never created, so GET /api/saves?device_id=X excludes them.
    # Repair by calling /track, then re-fetch the device-filtered list.
    # NOTE: GET /api/saves (unfiltered) always returns device_syncs=[], so orphan
    # detection must compare IDs between the two fetches, not inspect device_syncs.
    all_remote_saves = client.list_saves()
    device_saves = client.list_saves(device_id=resolved_device_id)
    device_save_ids = {s.id for s in device_saves}

    repaired = False
    for save in all_remote_saves:
        if save.origin_device_id == resolved_device_id and save.id not in device_save_ids:
            _log.warning(
                "repairing missing device_sync for save %d (%s) — calling /track",
                save.id,
                save.file_name,
            )
            try:
                client.track_save_for_device(save.id, resolved_device_id)
                repaired = True
            except ApiError as exc:
                _log.warning("track repair failed for save %d: %s", save.id, exc)

    remote_saves = client.list_saves(device_id=resolved_device_id) if repaired else device_saves

    # Filter out saves this device has explicitly untracked — never sync them.
    untracked_save_ids: set[int] = set()
    for save in remote_saves:
        ds = _find_device_sync(save, resolved_device_id)
        if ds is not None and ds.is_untracked:
            untracked_save_ids.add(save.id)
            _log.debug("skipping untracked save: %s (id=%d)", save.file_name, save.id)

    tracked_remote_saves = [s for s in remote_saves if s.id not in untracked_save_ids]
    remote_save_index = _build_remote_save_index(tracked_remote_saves)

    local_states: list[ClientSaveState] = []
    local_state_index: dict[tuple[int, str], ClientSaveState] = {}
    skipped_paths: list[Path] = []
    rom_names: dict[int, str] = {}

    dir_saves: dict[str, list[Path]] = {}
    dir_rom_ids: dict[str, dict[str, int]] = {}
    dirs_by_rom: dict[tuple[int, str | None], list[Path]] = {}

    for sf in scanned_files:
        if sf.profile.mapping == "per_rom_dir":
            emulator_id = sf.profile.emulator
            if emulator_id not in dir_rom_ids:
                dir_rom_ids[emulator_id] = load_dir_map(emulator_id)
            rom_id = dir_rom_ids[emulator_id].get(sf.path.name)
            if (
                rom_id is None
                and session_start is not None
                and target_rom_ids is not None
                and len(target_rom_ids) == 1
                and datetime.fromtimestamp(_dir_max_mtime(sf.path), tz=UTC) >= session_start
            ):
                rom_id = next(iter(target_rom_ids))
                remember_dir(emulator_id, sf.path.name, rom_id)
            if rom_id is None:
                skipped_paths.append(sf.path)
                continue
            dirs_by_rom.setdefault((rom_id, sf.profile.romm_emulator), []).append(sf.path)
            continue

        local_save = _scanned_to_local(sf)
        state, rom_name = _build_local_save_state(
            local_save,
            remote_rom_index,
            emulator=sf.profile.romm_emulator,
            strip_slot_suffix=sf.profile.strip_slot_suffix,
            default_slot=config.sync.slot,
        )
        if state is None:
            skipped_paths.append(sf.path)
            continue
        local_states.append(state)
        local_state_index[_save_lookup_key(state.rom_id, state.file_name)] = state
        if rom_name:
            rom_names[state.rom_id] = rom_name

    # A ROM's game directories (one per in-game save slot for PCSX2) are bundled
    # into a single zip: RomM keeps one save per (ROM, slot).
    for (rom_id, romm_emulator), dirs in dirs_by_rom.items():
        bundle = _dirs_to_local(dirs)
        dir_saves[bundle.file_name.lower()] = sorted(dirs, key=lambda d: d.name)
        state = ClientSaveState(
            rom_id=rom_id,
            file_name=bundle.file_name,
            slot=config.sync.slot,
            emulator=romm_emulator,
            content_hash=bundle.content_hash,
            updated_at=bundle.updated_at,
            file_size_bytes=bundle.file_size_bytes,
        )
        local_states.append(state)
        local_state_index[_save_lookup_key(state.rom_id, state.file_name)] = state

    cross_core_warnings = _detect_unlinked_cross_core_saves(local_states, rom_names)
    for warning in cross_core_warnings:
        _log.warning("cross-core: %s", warning)

    # Negotiate with RomM, falling back to local comparison on 404/405 (or forced via --resync)
    session_id: int | None
    raw_operations: list[SyncOperationSchema]
    if force_resync:
        _log.warning(
            "forced resync: bypassing server negotiate, reconciling purely from local files "
            "vs server saves (device_syncs state on server is ignored)"
        )
        raw_operations, session_id = _legacy_negotiate(
            local_states,
            remote_save_index,
            config.sync.direction,
            device_id=resolved_device_id,
        )
    else:
        try:
            negotiate_response = client.negotiate_sync(
                SyncNegotiatePayload(device_id=resolved_device_id, saves=local_states)
            )
            session_id = negotiate_response.session_id
            raw_operations = negotiate_response.operations
            _log.info(
                "negotiate complete: session=%d upload=%d download=%d "
                "conflict=%d no_op=%d delete=%d",
                session_id,
                negotiate_response.total_upload,
                negotiate_response.total_download,
                negotiate_response.total_conflict,
                negotiate_response.total_no_op,
                negotiate_response.total_delete,
            )
        except ApiError as exc:
            if exc.endpoint_missing:
                raw_operations, session_id = _legacy_negotiate(
                    local_states,
                    remote_save_index,
                    config.sync.direction,
                    device_id=resolved_device_id,
                )
            else:
                raise

    filtered_operations = [
        operation
        for operation in raw_operations
        if operation.save_id not in untracked_save_ids
        # Directory saves are only uploaded when a play session just ended: outside
        # one there is no way to tell which game a changed directory belongs to.
        and not (
            operation.action == "upload"
            and session_start is None
            and operation.file_name.lower() in dir_saves
        )
        and not _is_redundant_upload_operation(
            operation,
            local_state_index.get(_save_lookup_key(operation.rom_id, operation.file_name)),
            remote_save_index.get(_save_lookup_key(operation.rom_id, operation.file_name)),
        )
    ]

    known_local_emulators = {
        p.romm_emulator for p in PROFILES if p.romm_emulator and p.supported
    }
    remote_rom_names = {
        rom.id: (rom.name or rom.fs_name or f"rom #{rom.id}") for rom in remote_roms
    }
    remote_warnings = _detect_unrouted_remote_emulators(
        filtered_operations,
        remote_rom_names,
        known_local_emulators,
        config.sync.core_mappings,
    )
    for warning in remote_warnings:
        _log.warning("cross-core: %s", warning)
    cross_core_warnings = cross_core_warnings + remote_warnings

    return SaveSyncPreview(
        device_id=resolved_device_id,
        scanned_files=len(scanned_files),
        mapped_files=len(local_states),
        skipped_files=len(skipped_paths),
        local_saves=local_states,
        operations=filtered_operations,
        skipped_paths=skipped_paths,
        session_id=session_id,
        profile_destinations=profile_destinations,
        rom_index={rom.id: rom for rom in remote_roms},
        cross_core_warnings=cross_core_warnings,
        target_rom_ids=target_rom_ids,
        dir_saves=dir_saves,
    )


def _lookup_dir_save(
    operation: SyncOperationSchema, preview: SaveSyncPreview
) -> list[Path] | None:
    dirs = preview.dir_saves.get(operation.file_name.lower())
    if dirs is not None:
        return dirs
    for state in preview.local_saves:
        if (
            state.rom_id == operation.rom_id
            and state.slot == operation.slot
            and state.file_name.lower() in preview.dir_saves
        ):
            return preview.dir_saves[state.file_name.lower()]
    return None


def execute_save_sync_preview(
    config: AppConfig,
    client: RommApiClient,
    preview: SaveSyncPreview,
    file_filters: list[str] | None = None,
    is_interactive: bool = False,
    conflict_overrides: dict[str, str] | None = None,
    include_play_sessions: bool = True,
) -> SaveSyncExecutionResult:
    """Execute selected sync operations from a previously negotiated preview.

    conflict_overrides maps file_name → "upload"|"download"|"skip" for conflicts
    resolved interactively by the CLI layer. When absent, conflict_strategy from
    config is applied automatically (headless-safe).

    include_play_sessions=False keeps the recorded play sessions out of this sync's
    completion: they belong to whoever played, not to the user whose queue is sent.
    """
    save_root = _expand_path(config.emudeck.saves_path)
    profile_by_romm_emulator: dict[str, SaveProfile] = {
        p.romm_emulator: p for p in PROFILES if p.romm_emulator and p.supported
    }
    core_mapping_by_remote: dict[str, CoreMapping] = {
        m.remote_core: m for m in config.sync.core_mappings
    }
    local_files = scan_local_save_files(save_root)
    local_index: dict[str, list[LocalSaveFile]] = {}
    for local_save in local_files:
        local_index.setdefault(local_save.file_name.lower(), []).append(local_save)

    # Index emulator/slot from negotiated local states for use during upload.
    # Keyed both by (rom_id, file_name) — the common case — and by (rom_id, slot),
    # the server's own pairing key, as a fallback for when operation.file_name
    # doesn't match this device's local filename (see _lookup_local_file_for_operation).
    local_state_meta: dict[tuple[int, str], tuple[str | None, str | None]] = {
        (s.rom_id, s.file_name.lower()): (s.emulator, s.slot)
        for s in preview.local_saves
    }
    local_state_meta_by_slot: dict[tuple[int, str | None], tuple[str | None, str | None]] = {
        (s.rom_id, s.slot): (s.emulator, s.slot) for s in preview.local_saves
    }

    if preview.target_rom_ids is not None:
        # file_filters resolved to known rom_id(s) via the ROM catalog — match on
        # that instead of op.file_name, which may not textually contain the local
        # ROM stem (server-side canonical naming, stripped slot suffix, cross-core
        # naming). See resolve_target_rom_ids.
        selected_ops = [op for op in preview.operations if op.rom_id in preview.target_rom_ids]
    else:
        selected_ops = [
            op
            for op in preview.operations
            if _matches_file_filter(op.file_name, file_filters)
        ]

    remote_save_index: dict[tuple[int, str], SaveSummary] | None = None

    completed = 0
    failed = 0
    skipped = 0
    details: list[tuple[str, str, str]] = []

    _log.info(
        "save-sync execute: device=%s session=%s ops=%d apply=True",
        preview.device_id,
        preview.session_id,
        len(selected_ops),
    )

    for raw_op in selected_ops:
        # A conflict already resolved as local-wins uploads over the server's newer copy.
        force_upload = False
        # Resolve conflicts to a concrete upload/download/skip action
        if raw_op.action == "conflict":
            if conflict_overrides and raw_op.file_name in conflict_overrides:
                resolved_action = conflict_overrides[raw_op.file_name]
            else:
                resolved_action = _resolve_conflict_action(
                    config.sync.conflict_strategy,
                    is_interactive,
                    raw_op.file_name,
                    raw_op.rom_id,
                )
            if resolved_action == "skip":
                skipped += 1
                details.append(("conflict", raw_op.file_name, "skipped (conflict unresolved)"))
                continue
            force_upload = resolved_action == "upload"
            operation = SyncOperationSchema(
                action=resolved_action,
                rom_id=raw_op.rom_id,
                save_id=raw_op.save_id,
                file_name=raw_op.file_name,
                slot=raw_op.slot,
                emulator=raw_op.emulator,
                reason=f"conflict resolved as {resolved_action}",
                server_updated_at=raw_op.server_updated_at,
                server_content_hash=raw_op.server_content_hash,
            )
        else:
            operation = raw_op

        if operation.action not in {"upload", "download"}:
            skipped += 1
            details.append(
                (operation.action, operation.file_name, "skipped (non-transfer operation)")
            )
            continue

        try:
            if operation.action == "upload":
                dir_paths = _lookup_dir_save(operation, preview)
                if dir_paths is not None:
                    blob = pack_dirs(dir_paths)
                    with tempfile.TemporaryDirectory(prefix="bifrost-dirsave-") as tmp_dir:
                        packed = Path(tmp_dir) / f"{dir_paths[0].name}.zip"
                        packed.write_bytes(blob)
                        packed_hash = hashlib.md5(blob).hexdigest()
                        existing = _find_save_by_content_hash(
                            client, operation.rom_id, operation.slot, packed_hash
                        )
                        if existing is not None:
                            client.link_save_for_device(existing.id, preview.device_id)
                            details.append(
                                ("upload", operation.file_name, "linked (already on server)")
                            )
                        else:
                            _upload_resolving_slot_conflict(
                                partial(
                                    client.upload_save_file,
                                    rom_id=operation.rom_id,
                                    save_path=packed,
                                    device_id=preview.device_id,
                                    session_id=preview.session_id,
                                    save_id=None,
                                    autocleanup=config.sync.autocleanup,
                                    autocleanup_limit=config.sync.autocleanup_limit,
                                    emulator=operation.emulator or "pcsx2",
                                    slot=operation.slot or config.sync.slot,
                                    upload_file_name=packed.name,
                                ),
                                operation,
                                config,
                                is_interactive,
                                force_upload,
                            )
                            details.append(("upload", operation.file_name, "ok"))
                    completed += 1
                    continue
                local_file = _lookup_local_file_for_operation(
                    operation, local_index, preview.rom_index, preview.local_saves
                )
                if local_file is None:
                    skipped += 1
                    details.append(
                        ("upload", operation.file_name, "skipped (local file not found)")
                    )
                    continue
                _do_autocleanup = config.sync.autocleanup
                _autocleanup_limit = config.sync.autocleanup_limit
                _meta = local_state_meta.get((operation.rom_id, operation.file_name.lower()))
                if _meta is None:
                    _meta = local_state_meta_by_slot.get((operation.rom_id, operation.slot))
                _emulator, _slot = _meta or (None, None)
                _source_profile = profile_by_romm_emulator.get(_emulator) if _emulator else None
                _upload_name = _upload_file_name(
                    local_file, _source_profile, preview.rom_index.get(operation.rom_id)
                )

                # If the server already has this exact content for this (rom_id, slot)
                # under any emulator, POSTing it again would just be silently discarded
                # by RomM's own dedup without linking this device — see
                # _find_save_by_content_hash. Link directly instead of uploading bytes
                # that would never actually land.
                _existing_by_hash = _find_save_by_content_hash(
                    client, operation.rom_id, operation.slot, local_file.content_hash
                )
                if _existing_by_hash is not None:
                    client.link_save_for_device(_existing_by_hash.id, preview.device_id)
                    completed += 1
                    details.append(
                        ("upload", operation.file_name, "linked (content already on server)")
                    )
                    continue

                try:
                    _upload_resolving_slot_conflict(
                        partial(
                            client.upload_save_file,
                            rom_id=operation.rom_id,
                            save_path=local_file.path,
                            device_id=preview.device_id,
                            session_id=preview.session_id,
                            save_id=None,  # always POST → create new save version
                            autocleanup=_do_autocleanup,
                            autocleanup_limit=_autocleanup_limit,
                            emulator=_emulator,
                            slot=_slot,
                            upload_file_name=_upload_name,
                        ),
                        operation,
                        config,
                        is_interactive,
                        force_upload,
                    )
                except ApiError as exc:
                    # Legacy workaround: some RomM builds return 500 on POST when a save
                    # already exists. Re-list saves to find the existing id and retry with PUT.
                    # Only active when romm.legacy_upload_fallback = true in config.
                    if operation.save_id is None and config.romm.legacy_upload_fallback:
                        if remote_save_index is None:
                            device_scoped = client.list_saves(device_id=preview.device_id)
                            global_scoped = client.list_saves()
                            remote_save_index = {}
                            for save in [*device_scoped, *global_scoped]:
                                remote_save_index.setdefault(
                                    _save_lookup_key(save.rom_id, save.file_name),
                                    save,
                                )
                        existing = remote_save_index.get(
                            _save_lookup_key(operation.rom_id, operation.file_name)
                        )
                        if existing is not None:
                            try:
                                client.upload_save_file(
                                    rom_id=operation.rom_id,
                                    save_path=local_file.path,
                                    device_id=preview.device_id,
                                    session_id=preview.session_id,
                                    save_id=existing.id,
                                    overwrite=True,
                                    emulator=_emulator,
                                    slot=_slot,
                                    upload_file_name=_upload_name,
                                )
                            except ApiError as put_exc:
                                if put_exc.http_status in _SNAPSHOT_LOCKED_STATUSES:
                                    raise ApiError(
                                        f"{operation.file_name} is held by a RomM snapshot "
                                        "and cannot be overwritten through the legacy route "
                                        f"(HTTP {put_exc.http_status}). Disable "
                                        "romm.legacy_upload_fallback so it uploads as a "
                                        "new snapshot.",
                                        http_status=put_exc.http_status,
                                    ) from put_exc
                                raise
                        else:
                            raise exc
                    else:
                        raise exc
                # No separate track_save_for_device call needed here: upload_save_file
                # already sends device_id on the POST/PUT itself, which is what
                # establishes the DeviceSyncSchema link server-side. A follow-up
                # POST /api/saves/{id}/track was redundant.
                completed += 1
                details.append(("upload", operation.file_name, "ok"))
                continue

            # download
            if operation.save_id is None:
                failed += 1
                details.append(("download", operation.file_name, "failed (missing save_id)"))
                continue

            # Derive canonical local filename (strips timestamp, resolves slot numbers via ROM
            # index)
            canonical_name = _local_filename_for_operation(operation, preview.rom_index)
            # Resolve dest: existing-file map -> emulator subdir -> opt-in cross-core match ->
            # bare root
            mapping_resolution: CoreMappingResolution | None = None
            target_profile: SaveProfile | None = None
            dest_dir = preview.profile_destinations.get(canonical_name)
            if dest_dir is None and operation.emulator:
                target_profile = profile_by_romm_emulator.get(operation.emulator)
                if target_profile is not None:
                    dest_dir = save_root / target_profile.save_subpath
                else:
                    configured = core_mapping_by_remote.get(operation.emulator)
                    if configured is not None:
                        resolution = resolve_core_mapping(
                            platform=configured.platform,
                            remote_core=configured.remote_core,
                            local_emulator=configured.local_emulator,
                            expected_size_bytes=configured.expected_size_bytes,
                        )
                        if resolution.ok and resolution.target_profile is not None:
                            mapping_resolution = resolution
                            target_profile = resolution.target_profile
                            dest_dir = save_root / target_profile.save_subpath
                            _log.warning(
                                "cross-core compat: %s save %r treated as %s-compatible (%s)",
                                operation.emulator,
                                operation.file_name,
                                target_profile.romm_emulator,
                                resolution.note,
                            )
                        else:
                            _log.warning(
                                "cross-core compat: sync.core_mappings entry for %r is "
                                "invalid (%s) — leaving save unrouted",
                                operation.emulator,
                                resolution.rejected_reason,
                            )
                # Restore the local profile's own naming convention (e.g. DuckStation's
                # "_1" slot suffix) — needed whenever the server-side name doesn't already
                # carry it: either a cross-core save (foreign naming entirely) or a
                # same-emulator save this device itself uploaded bare (see
                # _upload_file_name).
                if target_profile is not None and target_profile.strip_slot_suffix:
                    renamed = _apply_profile_naming(canonical_name, target_profile)
                    if renamed != canonical_name:
                        canonical_name = renamed
                        _log.info(
                            "save-sync: restored local naming convention -> %s", canonical_name
                        )
            if target_profile is not None and target_profile.mapping == "per_rom_dir":
                card_dir = save_root / target_profile.save_subpath / _card_dirs(config).get(
                    target_profile.emulator, ""
                )
                # The server save is either a bundle of every directory this ROM owns,
                # or (saves uploaded before bundling) a single directory.
                legacy_dir = card_dir / Path(canonical_name).stem
                rom_dirs = sorted(
                    card_dir / name
                    for name, mapped_rom_id in load_dir_map(target_profile.emulator).items()
                    if mapped_rom_id == operation.rom_id and (card_dir / name).is_dir()
                )
                in_sync_candidates = [rom_dirs] if rom_dirs else []
                if legacy_dir.is_dir():
                    in_sync_candidates.append([legacy_dir])
                if operation.server_content_hash and any(
                    hashlib.md5(pack_dirs(dirs)).hexdigest()
                    == operation.server_content_hash.lower()
                    for dirs in in_sync_candidates
                ):
                    for held in in_sync_candidates[0]:
                        remember_dir(target_profile.emulator, held.name, operation.rom_id)
                    skipped += 1
                    details.append(("download", operation.file_name, "skipped (already in sync)"))
                    continue
                use_optimistic = config.sync.optimistic_downloads
                content = client.download_save_file_content(
                    save_id=operation.save_id,
                    device_id=preview.device_id,
                    session_id=preview.session_id,
                    optimistic=use_optimistic,
                )
                extracted = unpack_to_dirs(content, card_dir)
                for directory in extracted:
                    remember_dir(target_profile.emulator, directory.name, operation.rom_id)
                if not use_optimistic:
                    client.confirm_save_download(
                        save_id=operation.save_id, device_id=preview.device_id
                    )
                completed += 1
                details.append(
                    ("download", operation.file_name, f"ok -> {', '.join(map(str, extracted))}")
                )
                continue
            if dest_dir is None:
                dest_dir = save_root
            destination = dest_dir / canonical_name

            # Skip download if local already matches server
            if _is_redundant_download(operation, destination):
                skipped += 1
                details.append(("download", operation.file_name, "skipped (already in sync)"))
                continue

            use_optimistic = config.sync.optimistic_downloads
            content = client.download_save_file_content(
                save_id=operation.save_id,
                device_id=preview.device_id,
                session_id=preview.session_id,
                optimistic=use_optimistic,
            )
            if (
                mapping_resolution is not None
                and mapping_resolution.expected_size_bytes is not None
                and len(content) > mapping_resolution.expected_size_bytes
            ):
                stripped = len(content) - mapping_resolution.expected_size_bytes
                _log.warning(
                    "cross-core compat: truncating %s from %d to %d bytes "
                    "(stripping %d trailing bytes not part of the %s memory card image)",
                    operation.file_name,
                    len(content),
                    mapping_resolution.expected_size_bytes,
                    stripped,
                    target_profile.romm_emulator if target_profile else operation.emulator,
                )
                content = content[: mapping_resolution.expected_size_bytes]
            destination.parent.mkdir(parents=True, exist_ok=True)
            _backup_local_file(destination)
            part = destination.with_name(destination.name + ".part")
            try:
                part.write_bytes(content)
                os.replace(part, destination)
            except Exception:
                part.unlink(missing_ok=True)
                raise
            if not use_optimistic:
                client.confirm_save_download(
                    save_id=operation.save_id, device_id=preview.device_id
                )
            completed += 1
            details.append(("download", operation.file_name, f"ok -> {destination}"))

        except Exception as exc:  # noqa: BLE001
            failed += 1
            details.append((operation.action, operation.file_name, f"failed ({exc})"))
            _log.error("save-sync op failed: %s %s: %s", operation.action, operation.file_name, exc)

    if preview.session_id is not None:
        pending_play_sessions = consume_pending_sessions() if include_play_sessions else []
        if pending_play_sessions:
            _log.info(
                "including %d pending play session(s) in complete", len(pending_play_sessions)
            )
        outcome = client.complete_sync_session(
            preview.session_id,
            SyncCompletePayload(
                operations_completed=completed,
                operations_failed=failed,
                play_sessions=pending_play_sessions if pending_play_sessions else None,
            ),
        )
        if outcome == CompleteOutcome.RETRY_LATER:
            _log.warning(
                "sync session %d not confirmed; may auto-expire on server", preview.session_id
            )

    _log.info(
        "save-sync execute done: completed=%d failed=%d skipped=%d",
        completed,
        failed,
        skipped,
    )
    return SaveSyncExecutionResult(
        executed=completed,
        failed=failed,
        skipped=skipped,
        details=details,
    )

"""Symlink planning and application."""

from __future__ import annotations

import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bifrost.api.client import RommApiClient
from bifrost.api.models import PlatformSummary, RomSummary
from bifrost.config import AppConfig
from bifrost.launch_targets import (
    BIOS_SUBFOLDER_PLATFORMS,
    LaunchEntry,
    esde_rom_name,
    extras_entries,
    inner_file_platforms,
    launch_entries,
    nested_game_file,
    rom_target_path,
)

# Maps folder_map keys to the corresponding field name in SsMetadata.
_SS_METADATA_PATH_FIELD: dict[str, str] = {
    "bezel": "bezel_path",
    "box2d_back": "box2d_back_path",
    "box3d": "box3d_path",
    "fanart": "fanart_path",
    "logo": "logo_path",
    "marquee": "marquee_path",
    "miximage": "miximage_path",
    "physical": "physical_path",
    "title_screen": "title_screen_path",
    "video_normalized": "video_normalized_path",
}


def _resource_relative_path(raw: str | None) -> str | None:
    """Extract the resources-relative path ('roms/<pid>/<rid>/...') from any RomM path format.

    Handles both bare relative paths ('roms/11/1047/bezel/bezel.png') and the URL-style
    paths used by path_cover_large / merged_screenshots
    ('/assets/romm/resources/roms/11/1047/cover/big.png?ts=...').
    """
    if not raw:
        return None
    path = raw.split("?")[0]  # strip query string
    idx = path.find("/roms/")
    if idx >= 0:
        return path[idx + 1:]  # strip leading slash → "roms/..."
    return path if path.startswith("roms/") else None


def _asset_relative_path(rom: RomSummary, romm_asset_type: str) -> str | None:
    """Return the resources-relative path for the given asset type, or None if absent.

    Reads from the API response rather than guessing filenames, so the path and
    extension are always authoritative and no NAS probing is needed.
    """
    if romm_asset_type == "cover":
        return _resource_relative_path(rom.path_cover_large)
    if romm_asset_type == "manual":
        return _resource_relative_path(rom.path_manual) if rom.has_manual else None
    if romm_asset_type == "screenshots":
        first = rom.merged_screenshots[0] if rom.merged_screenshots else None
        return _resource_relative_path(first)
    ss_field = _SS_METADATA_PATH_FIELD.get(romm_asset_type)
    if ss_field and rom.ss_metadata:
        raw = getattr(rom.ss_metadata, ss_field, None)
        return _resource_relative_path(raw)
    return None


@dataclass(frozen=True)
class SymlinkOperation:
    category: str
    destination: Path
    target: Path
    is_dir: bool


@dataclass(frozen=True)
class RemoveSymlinkOperation:
    """Remove a stale symlink that is no longer in the sync plan."""

    category: str
    destination: Path

    @property
    def target(self) -> Path:
        try:
            raw = os.readlink(self.destination)
            t = Path(raw)
            return t if t.is_absolute() else self.destination.parent / t
        except OSError:
            return self.destination

    @property
    def is_dir(self) -> bool:
        return False


@dataclass(frozen=True)
class OperationResult:
    operation: SymlinkOperation | RemoveSymlinkOperation | OrphanRemovalOperation
    action: str
    detail: str = ""


def _normalize_path(path_value: str) -> Path:
    return Path(path_value).expanduser()


_rom_target_path = rom_target_path


def _rom_launch(
    rom: RomSummary,
    slug: str,
    path_hint: str,
    roms_root: Path,
    inner_platforms: frozenset[str],
    claimed: dict[tuple[str, str], int],
) -> tuple[list[LaunchEntry], str] | None:
    """Entries ES-DE should see for rom plus the stem used for its media; None to skip it.

    claimed maps (slug, link name) to the ROM that owns it, so two folders holding a
    game file with the same name don't fight over one link: the later one keeps its
    folder link.
    """
    fs_name = rom.fs_name or ""
    target = _rom_target_path(roms_root, path_hint, fs_name)
    entries = launch_entries(slug, fs_name, rom.fs_extension, target, inner_platforms)
    if entries is None:
        return None
    if any(claimed.get((slug, e.name), rom.id) != rom.id for e in entries):
        entries = [LaunchEntry(esde_rom_name(slug, fs_name, True), target)]
    for entry in entries:
        claimed[(slug, entry.name)] = rom.id
    # Several entries (discs) share one playlist named after the folder.
    stem_source = entries[0].name if len(entries) == 1 else esde_rom_name(slug, fs_name, True)
    stem = Path(stem_source).stem
    # ES-DE looks media up under the game's path relative to the system folder.
    game_file = None if rom.fs_extension else nested_game_file(slug, target)
    if game_file:
        stem = f"{stem_source}/{Path(game_file).stem}"
    return entries, stem


def _extras_ops(
    config: AppConfig, rom: RomSummary, slug: str, path_hint: str, roms_root: Path
) -> list[SymlinkOperation]:
    target = _rom_target_path(roms_root, path_hint, rom.fs_name)
    return [
        SymlinkOperation(
            category="extras", destination=Path(e.name), target=e.target, is_dir=True
        )
        for e in extras_entries(config, slug, rom.fs_name or "", rom.fs_extension, target)
    ]


def _bios_target_path(bios_root: Path, file_path: str, file_name: str) -> Path:
    candidate = Path(file_path)
    if candidate.is_absolute():
        return candidate
    if candidate.parts and candidate.parts[0] == "bios":
        candidate = Path(*candidate.parts[1:])
    if not str(candidate) or candidate.name != file_name:
        candidate = candidate / file_name
    return bios_root / candidate


def _bios_destination(emudeck_bios_root: Path, bios_root: Path, target: Path) -> Path:
    """Where a firmware file is linked: flat, except for platforms with their own folder."""
    try:
        platform = target.relative_to(bios_root).parts[0]
    except (ValueError, IndexError):
        platform = ""
    if platform in BIOS_SUBFOLDER_PLATFORMS and target.parent != bios_root:
        return emudeck_bios_root / platform / target.name
    return emudeck_bios_root / target.name


def plan_incremental_symlink_ops(
    config: AppConfig,
    client: RommApiClient,
    delta_roms: list[RomSummary],
) -> list[SymlinkOperation]:
    """Plan symlink operations for a subset of ROMs (incremental sync).

    Only covers ROM and asset symlinks for the provided delta ROMs.
    BIOS and M3U operations are not included — those require the full list.
    """
    platforms = client.list_platforms()
    platform_slug_by_id = {p.id: p.fs_slug for p in platforms if p.fs_slug}

    roms_root = _normalize_path(config.nas.library_path) / config.nas.roms_subpath
    resources_base = _normalize_path(config.nas.resources_path)
    esde_roms_root = _normalize_path(config.esde.roms_path)
    media_root = _normalize_path(config.emudeck.media_path)

    inner_platforms = inner_file_platforms(config)
    claimed: dict[tuple[str, str], int] = {}
    ops: list[SymlinkOperation] = []
    for rom in delta_roms:
        path_hint = rom.full_path or rom.fs_path
        if rom.platform_id is None or not rom.fs_name or not path_hint:
            continue
        slug = platform_slug_by_id.get(rom.platform_id)
        if not slug:
            continue
        launch = _rom_launch(rom, slug, path_hint, roms_root, inner_platforms, claimed)
        if launch is None:
            continue
        entries, rom_stem = launch

        for entry in entries:
            ops.append(SymlinkOperation(
                category="rom",
                destination=esde_roms_root / slug / entry.name,
                target=entry.target,
                is_dir=False,
            ))
        ops.extend(_extras_ops(config, rom, slug, path_hint, roms_root))

        for romm_asset_type, esde_folder in config.assets.folder_map.items():
            rel = _asset_relative_path(rom, romm_asset_type)
            if not rel:
                continue
            target = resources_base / rel
            ops.append(SymlinkOperation(
                category="asset",
                destination=media_root / slug / esde_folder / f"{rom_stem}{target.suffix}",
                target=target,
                is_dir=False,
            ))

    return ops


def _symlink_target(link: Path) -> Path | None:
    try:
        raw = Path(os.readlink(link))
    except OSError:
        return None
    return raw if raw.is_absolute() else link.parent / raw


def plan_stale_removals_from_deleted_ids(
    config: AppConfig,
    deleted_ids: set[int],
    cached_roms: list[dict[str, Any]],
    platform_slug_by_id: dict[int, str],
) -> list[RemoveSymlinkOperation]:
    """Plan removal of ROM symlinks for IDs no longer present in RomM.

    Uses the disk-cache ROM data to resolve id → (library path, platform) without
    a full API fetch. A ROM can own several links (one per disc, or one inside a
    folder), so links are matched by where they point rather than by name. Only
    ROM symlinks are removed; asset symlinks are left for the next full sync
    (stale assets are cosmetic, not launch-blocking).
    """
    roms_root = _normalize_path(config.nas.library_path) / config.nas.roms_subpath
    esde_roms_root = _normalize_path(config.esde.roms_path)
    cache_by_id: dict[int, dict[str, Any]] = {
        item["id"]: item
        for item in cached_roms
        if isinstance(item.get("id"), int)
    }

    ops: list[RemoveSymlinkOperation] = []
    for rom_id in deleted_ids:
        rom = cache_by_id.get(rom_id)
        if not rom:
            continue
        fs_name = rom.get("fs_name")
        platform_id = rom.get("platform_id")
        path_hint = rom.get("full_path") or rom.get("fs_path")
        if not fs_name or not path_hint or not isinstance(platform_id, int):
            continue
        slug = platform_slug_by_id.get(platform_id)
        platform_dir = esde_roms_root / slug if slug else None
        if platform_dir is None or not platform_dir.is_dir():
            continue
        rom_path = _rom_target_path(roms_root, path_hint, fs_name)
        for item in platform_dir.iterdir():
            target = _symlink_target(item) if item.is_symlink() else None
            if target is not None and (target == rom_path or rom_path in target.parents):
                ops.append(RemoveSymlinkOperation(category="rom", destination=item))

    return ops


def plan_broken_link_cleanup(
    config: AppConfig,
    ops: list[SymlinkOperation],
) -> list[RemoveSymlinkOperation]:
    """Remove dangling bifrost links left behind by ROMs whose entry names changed.

    Incremental sync only plans the changed ROMs, so unlike plan_stale_removals it
    can't tell which healthy links are unplanned. It only touches the platform
    directories of the plan, and only symlinks that are broken, under the NAS root
    and not themselves planned. Skipped while the NAS is unreachable.
    """
    nas_root = _normalize_path(config.nas.library_path)
    if not nas_root.is_dir():
        return []
    esde_roms_root = _normalize_path(config.esde.roms_path)
    planned = {op.destination for op in ops}
    slugs = {op.destination.parent.name for op in ops if op.category == "rom"}

    remove_ops: list[RemoveSymlinkOperation] = []
    for slug in sorted(slugs):
        platform_dir = esde_roms_root / slug
        if not platform_dir.is_dir():
            continue
        for item in platform_dir.iterdir():
            if (
                item.is_symlink()
                and item not in planned
                and not item.exists()
                and _is_bifrost_symlink(item, nas_root)
            ):
                remove_ops.append(RemoveSymlinkOperation(category="rom", destination=item))
    return remove_ops


def plan_symlink_operations(config: AppConfig, client: RommApiClient) -> list[SymlinkOperation]:
    platforms = client.list_platforms()
    roms = client.list_roms()
    firmware_items = client.list_firmware()

    platform_slug_by_id = {p.id: p.fs_slug for p in platforms if p.fs_slug}

    roms_root = _normalize_path(config.nas.library_path) / config.nas.roms_subpath
    bios_root = _normalize_path(config.nas.library_path) / config.nas.bios_subpath
    resources_base = _normalize_path(config.nas.resources_path)

    esde_roms_root = _normalize_path(config.esde.roms_path)
    emudeck_bios_root = _normalize_path(config.emudeck.bios_path)
    media_root = _normalize_path(config.emudeck.media_path)

    inner_platforms = inner_file_platforms(config)
    claimed: dict[tuple[str, str], int] = {}
    media_stems: dict[int, str] = {}
    ops: list[SymlinkOperation] = []

    for rom in roms:
        path_hint = rom.full_path or rom.fs_path
        if rom.platform_id is None or not rom.fs_name or not path_hint:
            continue
        slug = platform_slug_by_id.get(rom.platform_id)
        if not slug:
            continue

        launch = _rom_launch(rom, slug, path_hint, roms_root, inner_platforms, claimed)
        if launch is None:
            continue
        entries, media_stems[rom.id] = launch
        for entry in entries:
            ops.append(
                SymlinkOperation(
                    category="rom",
                    destination=esde_roms_root / slug / entry.name,
                    target=entry.target,
                    is_dir=False,
                )
            )
        ops.extend(_extras_ops(config, rom, slug, path_hint, roms_root))

    for fw in firmware_items:
        file_name = fw.get("file_name")
        file_path = fw.get("file_path")
        if not isinstance(file_name, str) or not file_name:
            continue

        if isinstance(file_path, str) and file_path:
            target = _bios_target_path(bios_root, file_path, file_name)
        else:
            target = bios_root / file_name

        destination = _bios_destination(emudeck_bios_root, bios_root, target)
        ops.append(
            SymlinkOperation(
                category="bios",
                destination=destination,
                target=target,
                is_dir=False,
            )
        )

    for rom in roms:
        if rom.platform_id is None or not rom.fs_name:
            continue
        slug = platform_slug_by_id.get(rom.platform_id)
        rom_stem = media_stems.get(rom.id)
        if not slug or rom_stem is None:
            continue
        for romm_asset_type, esde_folder in config.assets.folder_map.items():
            rel = _asset_relative_path(rom, romm_asset_type)
            if not rel:
                continue  # asset not present for this ROM according to the API
            target = resources_base / rel
            ext = target.suffix
            destination = media_root / slug / esde_folder / f"{rom_stem}{ext}"
            ops.append(
                SymlinkOperation(
                    category="asset",
                    destination=destination,
                    target=target,
                    is_dir=False,
                )
            )

    return ops


def _is_bifrost_symlink(path: Path, nas_root: Path) -> bool:
    """True if path is a symlink whose target falls under nas_root (bifrost-managed)."""
    if not path.is_symlink():
        return False
    try:
        raw = os.readlink(str(path))
    except OSError:
        return False
    t = Path(raw)
    if not t.is_absolute():
        t = path.parent / t
    return str(t.resolve(strict=False)).startswith(str(nas_root.resolve()))


def _subdirs(path: Path) -> list[Path]:
    if not path.is_dir():
        return []
    return [p for p in path.iterdir() if p.is_dir() and not p.is_symlink()]


def plan_stale_removals(
    config: AppConfig,
    ops: list[SymlinkOperation],
) -> list[RemoveSymlinkOperation]:
    """Find symlinks in bifrost-managed directories that should be removed.

    Scans ROM platform directories and the BIOS directory.  A symlink is
    flagged for removal when:
    - it is not in the current plan AND (its target is missing OR it points under the NAS root), OR
    - it IS in the plan but its target is missing on the NAS and the NAS is reachable
      (handles cache-stale plans where a ROM was deleted from RomM but the cache still lists it).

    The NAS-reachable guard prevents mass removal when the NAS is temporarily offline.
    Only symlinks are touched; regular files and directories are left alone.
    """
    planned_destinations: set[Path] = {op.destination for op in ops}
    nas_root = _normalize_path(config.nas.library_path)
    esde_roms_root = _normalize_path(config.esde.roms_path)
    emudeck_bios_root = _normalize_path(config.emudeck.bios_path)
    nas_accessible = nas_root.is_dir()

    remove_ops: list[RemoveSymlinkOperation] = []

    # ROM symlinks: only scan platform dirs that have at least one planned ROM op.
    managed_slugs: set[str] = {
        op.destination.parent.name for op in ops if op.category == "rom"
    }
    for slug in managed_slugs:
        platform_dir = esde_roms_root / slug
        if not platform_dir.is_dir():
            continue
        for item in platform_dir.iterdir():
            if not item.is_symlink():
                continue
            if item in planned_destinations:
                if nas_accessible and not item.exists():
                    remove_ops.append(RemoveSymlinkOperation(category="rom", destination=item))
                continue
            if not item.exists() or _is_bifrost_symlink(item, nas_root):
                remove_ops.append(RemoveSymlinkOperation(category="rom", destination=item))

    # Extras links (update/dlc folders). Only judged while the NAS is reachable, since
    # an unreadable NAS is also why a planned link would be missing from the plan.
    extras_dirs = {op.destination.parent for op in ops if op.category == "extras"}
    if nas_accessible and config.esde.extras_path:
        extras_root = _normalize_path(config.esde.extras_path)
        extras_dirs |= {d for slug_dir in _subdirs(extras_root) for d in _subdirs(slug_dir)}
    for game_dir in sorted(extras_dirs):
        for item in game_dir.iterdir() if game_dir.is_dir() else []:
            if (
                nas_accessible
                and item.is_symlink()
                and item not in planned_destinations
                and (not item.exists() or _is_bifrost_symlink(item, nas_root))
            ):
                remove_ops.append(RemoveSymlinkOperation(category="extras", destination=item))

    # BIOS symlinks.
    if emudeck_bios_root.is_dir():
        planned_bios: set[Path] = {op.destination for op in ops if op.category == "bios"}
        bios_dirs = [emudeck_bios_root, *(emudeck_bios_root / s for s in BIOS_SUBFOLDER_PLATFORMS)]
        for item in (i for d in bios_dirs if d.is_dir() for i in d.iterdir()):
            if not item.is_symlink():
                continue
            if item in planned_bios:
                if nas_accessible and not item.exists():
                    remove_ops.append(RemoveSymlinkOperation(category="bios", destination=item))
                continue
            if not item.exists() or _is_bifrost_symlink(item, nas_root):
                remove_ops.append(RemoveSymlinkOperation(category="bios", destination=item))

    # Old asset-dir directory symlinks (legacy flat NAS structure).
    # These are directory-level symlinks like downloaded_media/psx/covers
    # → NAS/resources/roms/<id>/covers.
    # They point under resources_root, not nas_root, so we check against resources_root.
    # The new per-game approach creates file symlinks inside real directories, so these must go.
    media_root = _normalize_path(config.emudeck.media_path)
    resources_root = _normalize_path(config.nas.resources_path)
    planned_asset_parents: set[Path] = {
        op.destination.parent for op in ops if op.category == "asset"
    }
    for slug_dir in (media_root.iterdir() if media_root.is_dir() else []):
        if not slug_dir.is_dir():
            continue
        for item in slug_dir.iterdir():
            if item.is_symlink() and item not in planned_asset_parents:
                if not item.exists() or _is_bifrost_symlink(item, resources_root):
                    remove_ops.append(
                        RemoveSymlinkOperation(category="asset-dir", destination=item)
                    )

    return remove_ops


@dataclass(frozen=True)
class OrphanPlatformFolder:
    """A top-level esde.roms_path folder with no matching RomM platform."""

    path: Path
    safe: bool
    reason: str = ""


# Known EmuDeck scaffolding files that every platform folder gets stamped with,
# regardless of whether the platform is actually in use. Ignored during the safety
# scan so genuinely-empty-of-user-data folders (e.g. platforms EmuDeck supports but
# RomM doesn't have) still qualify for automatic removal.
_ORPHAN_SAFE_MARKER_FILES = frozenset({"systeminfo.txt", "metadata.txt"})


@dataclass(frozen=True)
class OrphanRemovalOperation:
    """Remove an orphan platform folder."""

    destination: Path
    category: str = "orphan-platform"
    # True when a human explicitly reviewed the folder's real contents and confirmed
    # removal despite it being unsafe (contains files beyond the known-safe markers).
    force: bool = False

    @property
    def target(self) -> Path:
        # No distinct target for a directory removal; kept for OperationResult table compat.
        return self.destination


def _scan_orphan_candidate(root: Path, nas_root: Path) -> tuple[bool, str]:
    """Walk root (never following symlinked subdirectories).

    Returns (safe, reason). Safe means every entry anywhere in the tree is either
    a subdirectory, a symlink whose target resolves under nas_root (bifrost-owned),
    or a known EmuDeck scaffolding file (_ORPHAN_SAFE_MARKER_FILES). Any other real
    file, or any symlink pointing elsewhere, makes the folder unsafe.
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for name in dirnames:
            item = current / name
            if item.is_symlink():
                return False, f"contains foreign directory symlink: {item.relative_to(root)}"
        for name in filenames:
            if name in _ORPHAN_SAFE_MARKER_FILES:
                continue
            item = current / name
            if not item.is_symlink():
                return False, f"contains file: {item.relative_to(root)}"
            if not _is_bifrost_symlink(item, nas_root):
                return False, f"contains foreign symlink: {item.relative_to(root)}"
    return True, ""


def list_orphan_folder_contents(root: Path, nas_root: Path) -> list[str]:
    """List every real file / foreign symlink under root, as paths relative to root.

    Unlike _scan_orphan_candidate, this ignores the safe-marker whitelist entirely —
    it's meant for showing a human the full picture before an explicit override removal
    of a folder that _scan_orphan_candidate flagged as unsafe.
    """
    offenders: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for name in dirnames:
            item = current / name
            if item.is_symlink():
                offenders.append(str(item.relative_to(root)))
        for name in filenames:
            item = current / name
            if not item.is_symlink() or not _is_bifrost_symlink(item, nas_root):
                offenders.append(str(item.relative_to(root)))
    return offenders


def find_orphan_platform_folders(
    config: AppConfig,
    platforms: list[PlatformSummary],
) -> list[OrphanPlatformFolder]:
    """Find top-level esde.roms_path folders with no matching RomM platform.

    Only directories are candidates; regular files at the top level are ignored.
    A candidate is 'safe' for removal only if its entire tree contains nothing but
    subdirectories and symlinks bifrost itself created (target under nas.library_path).
    """
    esde_roms_root = _normalize_path(config.esde.roms_path)
    nas_root = _normalize_path(config.nas.library_path)
    known_slugs = {p.fs_slug for p in platforms if p.fs_slug}

    if not esde_roms_root.is_dir():
        return []

    results: list[OrphanPlatformFolder] = []
    for entry in sorted(esde_roms_root.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name in known_slugs:
            continue
        safe, reason = _scan_orphan_candidate(entry, nas_root)
        results.append(OrphanPlatformFolder(path=entry, safe=safe, reason=reason))
    return results


def evaluate_orphan_removal(op: OrphanRemovalOperation) -> OperationResult:
    if not op.destination.is_dir() or op.destination.is_symlink():
        return OperationResult(op, "skip", "Not a directory")
    return OperationResult(op, "would-remove")


def apply_orphan_removal(op: OrphanRemovalOperation, nas_root: Path) -> OperationResult:
    """Re-verify safety (TOCTOU guard) immediately before deleting, then shutil.rmtree.

    shutil.rmtree unlinks symlink entries it encounters rather than following them,
    so nothing under nas_root is ever touched given the safety scan already guarantees
    the tree contains nothing but directories and bifrost-owned symlinks.

    When op.force is True, the safety re-check is skipped: a human already reviewed
    the folder's real contents (via list_orphan_folder_contents) and explicitly
    confirmed removal despite it containing files beyond the known-safe markers.
    """
    if not op.destination.is_dir() or op.destination.is_symlink():
        return OperationResult(op, "skip", "Not a directory")
    if not op.force:
        safe_now, reason_now = _scan_orphan_candidate(op.destination, nas_root)
        if not safe_now:
            return OperationResult(op, "skip", f"unsafe at apply time: {reason_now}")
    try:
        shutil.rmtree(op.destination)
        return OperationResult(op, "remove")
    except OSError as exc:
        return OperationResult(op, "error", str(exc))


def evaluate_operation(op: SymlinkOperation) -> OperationResult:
    dest = op.destination
    target = op.target

    if dest.exists() or dest.is_symlink():
        if dest.is_symlink():
            resolved_dest = dest.resolve(strict=False)
            resolved_target = target.resolve(strict=False)
            if resolved_dest == resolved_target:
                if dest.exists():
                    return OperationResult(op, "ok")
                return OperationResult(op, "broken", "Symlink target missing on NAS")
            return OperationResult(op, "replace")
        return OperationResult(op, "conflict", "Destination exists and is not a symlink")

    return OperationResult(op, "create")


def evaluate_remove_operation(op: RemoveSymlinkOperation) -> OperationResult:
    if not op.destination.is_symlink():
        return OperationResult(op, "skip", "Not a symlink")
    return OperationResult(op, "remove")


def evaluate_operations(ops: list[SymlinkOperation], workers: int = 16) -> list[OperationResult]:
    """Evaluate operations in parallel (NAS stat calls release the GIL).

    Results are returned in the same order as ops.
    Falls back to serial execution when workers=1 or ops has ≤1 item.
    """
    if workers <= 1 or len(ops) <= 1:
        return [evaluate_operation(op) for op in ops]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(evaluate_operation, ops))


def apply_operations(ops: list[SymlinkOperation], workers: int = 16) -> list[OperationResult]:
    """Apply operations in parallel, continuing on per-item failures.

    Results are returned in the same order as ops.
    Falls back to serial execution when workers=1 or ops has ≤1 item.
    """
    if workers <= 1 or len(ops) <= 1:
        return [apply_operation(op) for op in ops]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(apply_operation, ops))


def apply_operation(op: SymlinkOperation) -> OperationResult:
    """Apply one operation and return a structured status without raising."""

    eval_result = evaluate_operation(op)
    action = eval_result.action

    if action in {"ok", "conflict", "broken"}:
        return eval_result

    # Don't create a symlink when the NAS is reachable but the target is absent.
    # Check both parent and grandparent: an asset type dir (parent) may not exist even
    # when the NAS is up — the grandparent (ROM asset root) is enough to confirm reachability.
    if not op.target.exists() and (
        op.target.parent.is_dir() or op.target.parent.parent.is_dir()
    ):
        return OperationResult(op, "missing-target", "NAS target does not exist")

    parent = op.destination.parent
    if parent.is_symlink():
        # Replace any legacy directory-level symlink (broken or valid) with a real directory
        # so per-ROM asset files land locally instead of inside the NAS tree.
        try:
            parent.unlink()
        except OSError as exc:
            return OperationResult(op, "error", f"Failed to remove stale parent symlink: {exc}")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return OperationResult(op, "error", f"Failed to create parent directory: {exc}")

    if action == "replace" and op.destination.is_symlink():
        try:
            op.destination.unlink()
        except OSError as exc:
            return OperationResult(op, "error", f"Failed to replace existing symlink: {exc}")

    try:
        op.destination.symlink_to(op.target, target_is_directory=op.is_dir)
    except OSError as exc:
        return OperationResult(op, "error", f"Failed to create symlink: {exc}")

    return OperationResult(op, action)


def apply_remove_operation(op: RemoveSymlinkOperation) -> OperationResult:
    """Remove a stale symlink atomically."""
    eval_result = evaluate_remove_operation(op)
    if eval_result.action != "remove":
        return eval_result
    try:
        op.destination.unlink()
        return OperationResult(op, "remove")
    except OSError as exc:
        return OperationResult(op, "error", str(exc))

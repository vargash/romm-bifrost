"""User profiles: one RomM token and device id per person using the machine.

A profile is a folder ``<config dir>/profiles/<name>/`` holding ``profile.toml``
(``[romm] client_token`` and ``device_id``, mode 600). Paths, mappings and
library settings stay in the shared ``config.toml``.

Two names are tracked: the *active* profile (who is using the machine now,
``profiles/active``) and the *default* profile (who it falls back to when nobody
chose, e.g. for the background timers, ``profiles/default_profile``). The first
profile created by a fresh ``setup`` becomes the default. Installs from before
profiles keep working: the login still in ``config.toml`` is the implicit
``default`` profile, and stays the default until ``profile use --default`` says otherwise.
"""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path

import tomli_w

from bifrost.errors import ConfigError, ConfigPermissionError

# The login kept in config.toml by installs from before profiles existed.
DEFAULT_PROFILE = "default"
_PROFILES_DIR = "profiles"
_ACTIVE_FILE = "active"
_DEFAULT_FILE = "default_profile"
_PROFILE_FILE = "profile.toml"
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


@dataclass(frozen=True)
class ProfileCredentials:
    client_token: str
    device_id: str = ""
    token_id: int | None = None  # RomM's id of the token, when known (device authorization)


def profiles_dir(config_path: Path) -> Path:
    return config_path.parent / _PROFILES_DIR


def profile_dir(config_path: Path, name: str) -> Path:
    return profiles_dir(config_path) / validate_name(name)


def validate_name(name: str) -> str:
    """Return ``name`` if it is a usable profile name (lowercase letters, digits, - and _)."""
    if not _NAME_RE.fullmatch(name):
        raise ConfigError(
            f"Invalid profile name {name!r}: use 1-32 lowercase letters, digits, '-' or '_', "
            "starting with a letter or digit."
        )
    return name


def list_profiles(config_path: Path) -> list[str]:
    """Names of the stored profiles (not including ``default``), sorted."""
    root = profiles_dir(config_path)
    if not root.is_dir():
        return []
    return sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and (entry / _PROFILE_FILE).is_file() and _NAME_RE.fullmatch(entry.name)
    )


def _named(config_path: Path, filename: str) -> str | None:
    """Profile name stored in ``profiles/<filename>``, if it is a profile that exists."""
    try:
        name = (profiles_dir(config_path) / filename).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return name if name in list_profiles(config_path) else None


def default_profile(config_path: Path) -> str:
    """The profile used when nobody chose one; ``default`` (config.toml) when none is set."""
    return _named(config_path, _DEFAULT_FILE) or DEFAULT_PROFILE


def active_profile(config_path: Path) -> str:
    """Name of the active profile, falling back to the default profile."""
    return _named(config_path, _ACTIVE_FILE) or default_profile(config_path)


def _select(config_path: Path, filename: str, name: str) -> None:
    if name != DEFAULT_PROFILE and name not in list_profiles(config_path):
        raise ConfigError(f"Unknown profile {name!r}. Run 'bifrost profile list'.")
    root = profiles_dir(config_path)
    root.mkdir(parents=True, exist_ok=True)
    _write_private(root / filename, name + "\n")


def set_active_profile(config_path: Path, name: str) -> None:
    _select(config_path, _ACTIVE_FILE, name)


def set_default_profile(config_path: Path, name: str) -> None:
    _select(config_path, _DEFAULT_FILE, name)


def load_profile(config_path: Path, name: str) -> ProfileCredentials:
    path = profile_dir(config_path, name) / _PROFILE_FILE
    if not path.is_file():
        raise ConfigError(f"Profile {name!r} not found: {path}")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise ConfigPermissionError(f"Unsafe permissions on {path}: expected 0o600 or stricter.")
    try:
        with path.open("rb") as handle:
            romm = tomllib.load(handle).get("romm", {})
        token = str(romm["client_token"])
    except (OSError, tomllib.TOMLDecodeError, KeyError) as exc:
        raise ConfigError(f"Profile {name!r} is unreadable: {path}") from exc
    if not token.startswith("rmm_"):
        raise ConfigError(f"Profile {name!r}: client_token must start with 'rmm_'.")
    token_id = romm.get("token_id")
    return ProfileCredentials(
        client_token=token,
        device_id=str(romm.get("device_id", "")),
        token_id=token_id if isinstance(token_id, int) else None,
    )


def save_profile(config_path: Path, name: str, credentials: ProfileCredentials) -> Path:
    """Create or replace a profile; the folder is private to the user."""
    if name == DEFAULT_PROFILE:
        raise ConfigError("'default' is the profile kept in config.toml; it cannot be stored.")
    directory = profile_dir(config_path, name)
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        directory.chmod(0o700)
    path = directory / _PROFILE_FILE
    _write_private(
        path,
        tomli_w.dumps(
            {
                "romm": {
                    "client_token": credentials.client_token,
                    "device_id": credentials.device_id,
                    **({"token_id": credentials.token_id} if credentials.token_id else {}),
                }
            }
        ),
    )
    return path


def check_removable(config_path: Path, name: str) -> None:
    """Raise ConfigError unless profile ``name`` may be deleted."""
    if name == DEFAULT_PROFILE:
        raise ConfigError("The default profile lives in config.toml and cannot be removed.")
    if name not in list_profiles(config_path):
        raise ConfigError(f"Unknown profile {name!r}.")
    if active_profile(config_path) == name:
        raise ConfigError(f"Profile {name!r} is active. Switch with 'bifrost profile use' first.")
    if default_profile(config_path) == name:
        raise ConfigError(
            f"Profile {name!r} is the default. Pick another with 'bifrost profile use --default'."
        )


def remove_profile(config_path: Path, name: str) -> None:
    """Delete a profile's folder (login, picture and queued saves). Does not revoke the token."""
    check_removable(config_path, name)
    shutil.rmtree(profile_dir(config_path, name))


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so it is never readable by others, even briefly."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    if os.name == "posix":
        path.chmod(0o600)


def profile_name_from_username(username: str) -> str | None:
    """A valid profile name derived from a RomM username, or None if nothing usable remains."""
    name = re.sub(r"[^a-z0-9_-]+", "-", username.lower()).strip("-_")[:32].strip("-_")
    return name if _NAME_RE.fullmatch(name) and name != DEFAULT_PROFILE else None


def selectable_profiles(config_path: Path) -> list[str]:
    """Profiles to offer, ``default`` first when it is a distinct login.

    The login kept in config.toml by older installs is listed only while it exists and
    is not already a profile of its own (a copy left after moving to profiles).
    """
    from bifrost.config import load_config

    names = list_profiles(config_path)
    try:
        legacy_token = load_config(config_path, require_login=False).file_romm.client_token
        stored_tokens = {load_profile(config_path, n).client_token for n in names}
    except ConfigError:
        return names
    if legacy_token and legacy_token not in stored_tokens:
        return [DEFAULT_PROFILE, *names]
    return names

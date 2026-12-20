"""Check GitHub Releases for a newer Bifrost and install it, rolling back on failure.

The installed copy is a pipx venv built from a release wheel (see install-deck.sh).
``apply_update`` replaces it with the wheel of the latest release and then finishes the
upgrade with the *new* binary (config migration, systemd units, ES-DE hooks), the same steps
``install-deck.sh --update`` runs. If any critical step fails, the previous wheel is
reinstalled, so a bad release cannot leave the device without a working ``bifrost``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from bifrost import __version__
from bifrost.errors import BifrostError

GITHUB_REPO = "vargash/romm-bifrost"
_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases"
_TIMEOUT = 20.0
SUMS_ASSET = "SHA256SUMS"
STATE_FILE = Path("~/.local/state/bifrost/update.json").expanduser()
WHEELS_DIR = Path("~/.local/share/bifrost/wheels").expanduser()

# Pip extras that map to an optional package; kept on update so the GUI does not vanish.
_EXTRAS = (("watch", "watchdog"), ("gui", "pygame"), ("qr", "segno"))

Say = Callable[[str], None]


class UpdateError(BifrostError):
    """The update could not be checked or installed."""


@dataclass(frozen=True)
class Release:
    version: str
    wheel_name: str
    wheel_url: str
    sums_url: str | None
    notes: str


def parse_version(text: str) -> tuple[int, ...]:
    """``v1.2.3`` -> ``(1, 2, 3)``. Pre-release suffixes are ignored."""
    parts: list[int] = []
    for piece in text.strip().lstrip("v").split("."):
        digits = ""
        for char in piece:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            raise UpdateError(f"Unrecognised version: {text!r}")
        parts.append(int(digits))
    return tuple(parts)


def is_newer(candidate: str, current: str = __version__) -> bool:
    return parse_version(candidate) > parse_version(current)


def _get(url: str) -> httpx.Response:
    try:
        response = httpx.get(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"bifrost/{__version__}",
            },
            timeout=_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise UpdateError(f"Could not reach GitHub: {exc}") from exc
    return response


def fetch_release(tag: str | None = None) -> Release:
    """The latest published release, or the one tagged ``tag``."""
    data = _get(f"{_API}/tags/{tag}" if tag else f"{_API}/latest").json()
    assets = {a["name"]: a["browser_download_url"] for a in data.get("assets", [])}
    wheel = next((name for name in assets if name.endswith(".whl")), None)
    if wheel is None:
        raise UpdateError(f"Release {data.get('tag_name')} has no wheel asset")
    return Release(
        version=str(data["tag_name"]).lstrip("v"),
        wheel_name=wheel,
        wheel_url=assets[wheel],
        sums_url=assets.get(SUMS_ASSET),
        notes=str(data.get("body") or ""),
    )


# ── cached check result ────────────────────────────────────────────────────


def check_for_update() -> Release | None:
    """Ask GitHub for the latest release and remember the answer; None when up to date."""
    release = fetch_release()
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps({"checked_at": int(time.time()), "latest": release.version}), encoding="utf-8"
    )
    return release if is_newer(release.version) else None


def pending_update() -> str | None:
    """Latest version seen by the last check, if newer than the running one (no network)."""
    try:
        latest = str(json.loads(STATE_FILE.read_text(encoding="utf-8"))["latest"])
        return latest if is_newer(latest) else None
    except (OSError, ValueError, KeyError, UpdateError):
        return None


# ── install ────────────────────────────────────────────────────────────────


def is_pipx_install() -> bool:
    """Whether this interpreter runs in a pipx venv (an editable dev checkout must not update)."""
    return (Path(sys.prefix) / "pipx_metadata.json").exists()


def _extras() -> str:
    found = [extra for extra, module in _EXTRAS if importlib.util.find_spec(module) is not None]
    # The QR code of the add-user flow is small and pure Python: every install gets it.
    return ",".join(dict.fromkeys([*found, "qr"]))


def _spec(wheel: Path, extras: str) -> str:
    name = f"romm-bifrost[{extras}]" if extras else "romm-bifrost"
    return f"{name} @ {wheel.as_uri()}"


def _download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + ".part")
    try:
        with httpx.stream(
            "GET", url, timeout=_TIMEOUT, follow_redirects=True,
            headers={"User-Agent": f"bifrost/{__version__}"},
        ) as response:
            response.raise_for_status()
            with partial.open("wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
    except (httpx.HTTPError, OSError) as exc:
        partial.unlink(missing_ok=True)
        raise UpdateError(f"Download failed ({url}): {exc}") from exc
    partial.replace(dest)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify(wheel: Path, sums_url: str) -> None:
    """Check ``wheel`` against the release's SHA256SUMS (``<hex>  <name>`` per line)."""
    for line in _get(sums_url).text.splitlines():
        digest, _, name = line.strip().partition(" ")
        if name.strip().lstrip("*") == wheel.name:
            if digest.lower() != _sha256(wheel):
                raise UpdateError(f"Checksum mismatch for {wheel.name}")
            return
    raise UpdateError(f"{wheel.name} is not listed in {SUMS_ASSET}")


def _fetch_wheel(release: Release, *, verify: bool) -> Path:
    wheel = WHEELS_DIR / release.wheel_name
    if wheel.exists() and not verify:
        return wheel
    _download(release.wheel_url, wheel)
    if verify:
        if release.sums_url is None:
            wheel.unlink(missing_ok=True)
            raise UpdateError(f"Release {release.version} has no {SUMS_ASSET}; refusing to install")
        try:
            _verify(wheel, release.sums_url)
        except UpdateError:
            wheel.unlink(missing_ok=True)
            raise
    return wheel


def _pipx() -> list[str]:
    found = shutil.which("pipx") or str(Path.home() / ".local" / "bin" / "pipx")
    if not Path(found).exists():
        raise UpdateError("pipx not found; run install-deck.sh --update instead")
    return [found]


def _bifrost_bin() -> str:
    return shutil.which("bifrost") or str(Path.home() / ".local" / "bin" / "bifrost")


def _systemd_user_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg).expanduser() if xdg else Path.home() / ".config") / "systemd" / "user"


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def _pipx_install(wheel: Path, extras: str) -> None:
    result = _run([*_pipx(), "install", "--force", _spec(wheel, extras)])
    if result.returncode != 0:
        raise UpdateError(f"pipx install failed: {(result.stderr or result.stdout).strip()}")


def _finish_upgrade(version: str, extras: str, say: Say) -> None:
    """Run the post-install steps with the new binary; raises UpdateError on a critical one."""
    exe = _bifrost_bin()
    reported = _run([exe, "--version"])
    if reported.returncode != 0 or version not in reported.stdout:
        raise UpdateError(
            f"New install does not report version {version}: {reported.stdout.strip()}"
        )

    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    config = config_home / "bifrost" / "config.toml"
    if config.exists():
        shutil.copy2(config, config.with_name(f"config.toml.pre-{version}"))
    steps: list[tuple[str, list[str], bool]] = [
        ("config migrate", [exe, "config", "migrate"], True)
    ]
    units = _systemd_user_dir()
    if (units / "bifrost-sync.timer").exists():
        no_save = [] if (units / "bifrost-save-sync.timer").exists() else ["--no-save-sync"]
        steps.append(("systemd install", [exe, "systemd", "install", *no_save], True))
    steps.append(("esde-hooks install", [exe, "esde-hooks", "install"], False))
    if "gui" in extras.split(","):
        steps.append(("gui install-launcher", [exe, "gui", "install-launcher"], False))
    for label, argv, critical in steps:
        say(f"Running: bifrost {label}")
        result = _run(argv)
        if result.returncode == 0:
            continue
        detail = (result.stderr or result.stdout).strip().splitlines()[-1:] or [""]
        if critical:
            raise UpdateError(f"bifrost {label} failed: {detail[0]}")
        say(f"Warning: bifrost {label} failed ({detail[0]}); run it manually")


def _rollback_wheel(say: Say) -> Path:
    """The wheel of the running version, fetched before anything is touched."""
    cached = next(iter(WHEELS_DIR.glob(f"*-{__version__}-*.whl")), None)
    if cached is not None:
        return cached
    say(f"Saving v{__version__} as the rollback copy")
    return _fetch_wheel(fetch_release(f"v{__version__}"), verify=False)


def apply_update(say: Say) -> str | None:
    """Install the latest release. Returns its version, or None when already up to date.

    Everything that can fail without side effects (network, checksum, rollback copy) runs
    before pipx replaces the venv. Afterwards any failure reinstalls the previous wheel.
    """
    if not is_pipx_install():
        raise UpdateError("Not a pipx install (development checkout?); update it with git or pip")
    release = fetch_release()
    if not is_newer(release.version):
        say(f"Already up to date ({__version__})")
        return None
    say(f"Updating {__version__} -> {release.version}")
    extras = _extras()
    previous = _rollback_wheel(say)
    say(f"Downloading {release.wheel_name}")
    wheel = _fetch_wheel(release, verify=True)
    say("Checksum OK; installing")
    try:
        _pipx_install(wheel, extras)
        _finish_upgrade(release.version, extras, say)
    except UpdateError as exc:
        say(f"Update failed: {exc}")
        say(f"Rolling back to {__version__}")
        wheel.unlink(missing_ok=True)
        try:
            _pipx_install(previous, extras)
            if (_systemd_user_dir() / "bifrost-sync.timer").exists():
                _run([_bifrost_bin(), "systemd", "install"])
        except UpdateError as inner:
            raise UpdateError(
                f"{exc}; rollback also failed ({inner}). "
                f"Reinstall with: pipx install --force '{_spec(previous, extras)}'"
            ) from exc
        raise UpdateError(f"{exc}; rolled back to {__version__}") from exc
    for old in WHEELS_DIR.glob("*.whl"):
        if old != wheel:
            old.unlink(missing_ok=True)
    return release.version

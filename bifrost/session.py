"""Desktop entry that starts a frontend behind the "who is playing" screen."""

from __future__ import annotations

import shlex
from pathlib import Path

from bifrost.errors import BifrostError

ENTRY_NAME = "bifrost-session.desktop"
MARKER = "# Managed by bifrost session install-desktop"


class DesktopEntryError(BifrostError):
    """The entry cannot be written or removed safely."""


def default_directory() -> Path:
    return Path.home() / ".local" / "share" / "applications"


def _quote(argument: str) -> str:
    """One argument of a .desktop Exec line (double quotes; \\ \" ` $ escaped)."""
    escaped = "".join("\\" + c if c in '\\"`$' else c for c in argument)
    return f'"{escaped}"' if escaped != argument or not argument or " " in argument else argument


def entry_content(
    session_command: list[str], then: str, title: str, with_power_off: bool = False
) -> str:
    exec_line = [*session_command, "session", "start", "--then", then]
    if with_power_off:
        exec_line.append("--with-power-off")
    return (
        "[Desktop Entry]\n"
        f"{MARKER} - do not edit manually.\n"
        "Type=Application\n"
        f"Name={title}\n"
        "Comment=Choose who is playing, then start the frontend\n"
        f"Exec={' '.join(_quote(a) for a in exec_line)}\n"
        "Terminal=false\n"
        "Categories=Game;\n"
    )


def is_managed(path: Path) -> bool:
    try:
        return MARKER in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def install(
    directory: Path,
    session_command: list[str],
    then: str,
    title: str,
    with_power_off: bool = False,
) -> Path:
    """Write the entry; refuses to replace a file of the same name it did not create."""
    if not shlex.split(then):
        raise DesktopEntryError("The command to start after the choice is empty.")
    path = directory / ENTRY_NAME
    if path.exists() and not is_managed(path):
        raise DesktopEntryError(
            f"{path} exists and was not created by Bifrost; not overwriting it."
        )
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(entry_content(session_command, then, title, with_power_off), encoding="utf-8")
    path.chmod(0o755)
    return path


def remove(directory: Path) -> Path | None:
    path = directory / ENTRY_NAME
    if not path.exists():
        return None
    if not is_managed(path):
        raise DesktopEntryError(f"{path} was not created by Bifrost; not removing it.")
    path.unlink()
    return path

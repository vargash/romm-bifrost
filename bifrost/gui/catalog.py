"""The commands offered by each action screen."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from bifrost.gui.actions_screen import ActionScreen, Command, Link, Runner
from bifrost.outbox import outbox_root, queued_files
from bifrost.profile_store import DEFAULT_PROFILE, active_profile, list_profiles

Start = Callable[[Command], Runner]


def build_screens(start: Start) -> dict[str, ActionScreen]:
    """Action screens by home-tile key."""
    return {
        "setup": ActionScreen(
            "Setup",
            (
                Link("Edit RomM connection", "Server URL, token and device id", "settings:romm"),
                Command("Check connection", "Contact RomM with the saved settings", ("status",)),
                Command(
                    "Enroll this device",
                    "Register this machine in RomM (needed for save sync)",
                    ("device-enroll",),
                    confirm=True,
                ),
            ),
            start,
        ),
        "sync": ActionScreen(
            "Sync",
            (
                Command("Preview library sync", "Show planned ROM, BIOS, asset links", ("sync",)),
                Command(
                    "Apply library sync",
                    "Create and update links for ES-DE",
                    ("sync", "--apply"),
                    confirm=True,
                ),
                Command(
                    "Apply incremental sync",
                    "Only ROMs changed since the last sync",
                    ("sync", "--apply", "--incremental"),
                    confirm=True,
                ),
                Command("Preview gamelists", "Show gamelist.xml changes", ("gamelist",)),
                Command(
                    "Write gamelists",
                    "Write gamelist.xml files for ES-DE",
                    ("gamelist", "--apply"),
                    confirm=True,
                ),
                Command("Preview save sync", "Compare local saves with RomM", ("save", "sync")),
                Command(
                    "Apply save sync",
                    "Upload and download saves",
                    ("save", "sync", "--apply"),
                    confirm=True,
                ),
                Command(
                    "Force save resync",
                    "Full reconciliation, e.g. after deleting a save locally",
                    ("save", "sync", "--apply", "--resync"),
                    confirm=True,
                ),
            ),
            start,
        ),
        "services": ActionScreen(
            "Services",
            (
                Command(
                    "Timer and watcher status",
                    "Systemd user units",
                    ("systemd", "status"),
                    takes_config=False,
                ),
                Command(
                    "Install timers",
                    "Periodic sync and save watcher",
                    ("systemd", "install"),
                    confirm=True,
                ),
                Command(
                    "Remove timers",
                    "Disable and delete the systemd units",
                    ("systemd", "uninstall", "--yes"),
                    confirm=True,
                    takes_config=False,
                ),
                Command(
                    "ES-DE hooks status",
                    "Event scripts in ES-DE/scripts",
                    ("esde-hooks", "status"),
                    takes_config=False,
                ),
                Command(
                    "Add GUI launcher to ES-DE",
                    "A Bifrost entry in ES-DE that opens this window",
                    ("gui", "install-launcher"),
                    confirm=True,
                ),
                Command(
                    "Remove GUI launcher",
                    "Delete the Bifrost entry from ES-DE",
                    ("gui", "uninstall-launcher"),
                    confirm=True,
                ),
                Command(
                    "Install ES-DE hooks",
                    "Sync saves when games start and end",
                    ("esde-hooks", "install"),
                    confirm=True,
                    takes_config=False,
                ),
                Command(
                    "Remove ES-DE hooks",
                    "Delete the Bifrost event scripts",
                    ("esde-hooks", "uninstall", "--yes"),
                    confirm=True,
                    takes_config=False,
                ),
            ),
            start,
        ),
        "maintenance": ActionScreen(
            "Maintenance",
            (
                Command("Run diagnostics", "Check paths, connectivity and services", ("doctor",)),
                Command("Check RomM connection", "API heartbeat and endpoints", ("status",)),
                Command("Cache status", "Age and size of cached API data", ("cache", "status")),
                Command(
                    "Clear cache",
                    "Forget cached API data; the next sync refetches it",
                    ("cache", "invalidate"),
                    confirm=True,
                ),
                Command("Scan library", "Missing, duplicate and unmatched ROMs", ("scan",)),
            ),
            start,
        ),
    }


def users_screen(start: Start, config_path: Path) -> ActionScreen:
    """Who is playing: one entry per user, built when the screen opens so it is current."""
    active = active_profile(config_path)
    entries: list[Command | Link] = []
    for name in [DEFAULT_PROFILE, *list_profiles(config_path)]:
        if name == DEFAULT_PROFILE and not _has_login(config_path):
            continue
        notes = ["playing now"] if name == active else []
        queued = len(queued_files(outbox_root(config_path, name)))
        if queued:
            notes.append(f"{queued} saves waiting to be sent")
        entries.append(
            Command(
                f"{name}",
                ", ".join(notes) or "Switch to this user",
                ("profile", "use", name),
            )
        )
    entries.append(Command("Show users", "Users, default and queued saves", ("profile", "list")))
    return ActionScreen("Users", tuple(entries), start)


def _has_login(config_path: Path) -> bool:
    from bifrost.config import load_config
    from bifrost.errors import ConfigError

    try:
        return bool(
            load_config(config_path, require_login=False, profile=DEFAULT_PROFILE).romm.client_token
        )
    except ConfigError:
        return False

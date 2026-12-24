"""Bifrost CLI entrypoint."""

from __future__ import annotations

import dataclasses
import logging
import os
import platform as sys_platform
import re
import shlex
import shutil
import signal
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

import click
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeRemainingColumn

from bifrost import __version__ as _bifrost_version
from bifrost.activity import (
    announce_playing,
    clear_playing,
    run_keepalive,
    start_keepalive,
)
from bifrost.api.client import RommApiClient, exchange_pairing_code
from bifrost.api.models import DeviceCreatePayload, DeviceUpdatePayload, RomSummary
from bifrost.avatars import refresh_all, refresh_avatar
from bifrost.cache import BifrostCache, merge_by_id
from bifrost.config import (
    AppConfig,
    CacheConfig,
    CoreMapping,
    EmudeckConfig,
    EsdeConfig,
    NasConfig,
    RommConfig,
    SyncConfig,
    default_config_path,
    leaf_field_info,
    load_config,
    save_config,
    set_config_value,
    unknown_config_keys,
)
from bifrost.device_auth import (
    DeviceAuthResult,
    begin_authorization,
    render_qr,
    wait_for_approval,
)
from bifrost.errors import (
    ApiError,
    AuthenticationError,
    BifrostError,
    ConfigError,
    NetworkError,
)
from bifrost.gamelist import apply_gamelist_delta, apply_gamelist_plan, build_gamelist_plan
from bifrost.locking import SaveSyncLockError, save_sync_lock
from bifrost.logging_setup import set_verbose, setup_file_logging
from bifrost.multidisc import (
    M3uOperation,
    apply_m3u_operation,
    evaluate_m3u_operation,
    plan_m3u_operations,
)
from bifrost.outbox import flush_pending, outbox_root, queued_files, switch_profile
from bifrost.preflight import (
    PreflightResult,
    run_nas_check,
    run_save_api_preflight,
    run_save_preflight,
    run_sync_preflight,
)
from bifrost.profile_store import (
    DEFAULT_PROFILE,
    ProfileCredentials,
    active_profile,
    default_profile,
    list_profiles,
    profile_name_from_username,
    save_profile,
    selectable_profiles,
    set_active_profile,
    set_default_profile,
    validate_name,
)
from bifrost.report import (
    ReportTable,
    ask,
    check_result,
    confirm,
    is_interactive,
    make_console,
    row_limit,
    section,
)
from bifrost.revocation import load_owed, pay_owed
from bifrost.save_sync import build_save_sync_preview, execute_save_sync_preview
from bifrost.saves.profiles import PROFILES, find_compatible_profile, resolve_core_mapping
from bifrost.symlink_manager import (
    OrphanRemovalOperation,
    RemoveSymlinkOperation,
    apply_operation,
    apply_orphan_removal,
    apply_remove_operation,
    evaluate_operations,
    evaluate_orphan_removal,
    evaluate_remove_operation,
    find_orphan_platform_folders,
    list_orphan_folder_contents,
    plan_broken_link_cleanup,
    plan_incremental_symlink_ops,
    plan_stale_removals,
    plan_stale_removals_from_deleted_ids,
    plan_symlink_operations,
)
from bifrost.users import remove_user

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_AUTH_ERROR = 3
EXIT_API_ERROR = 4

PAIRING_CODE_PATTERN = re.compile(r"^[A-Z0-9]{4}-?[A-Z0-9]{4}$", re.IGNORECASE)

# ES-DE hook events: (event-name, installed-script-filename)
_ESDE_HOOK_EVENTS: list[tuple[str, str]] = [
    ("startup", "10-bifrost-sync.sh"),
    ("game-start", "10-bifrost-pull.sh"),
    ("game-end", "10-bifrost-push.sh"),
    ("quit", "10-bifrost-flush.sh"),
    ("poweroff", "10-bifrost-flush.sh"),
    ("reboot", "10-bifrost-flush.sh"),
    ("suspend", "10-bifrost-push.sh"),
]

_ESDE_EVENT_DOWNLOAD_ONLY: frozenset[str] = frozenset({"game-start"})
_ESDE_EVENT_UPLOAD_ONLY: frozenset[str] = frozenset(
    {"game-end", "suspend", "quit", "poweroff", "reboot"}
)


def _get_mac_address() -> str | None:
    """Return primary NIC MAC address, or None if unavailable."""
    import uuid as _uuid
    node = _uuid.getnode()
    if node >> 40 & 1:  # multicast bit set → random/fallback value, not a real MAC
        return None
    return ":".join(f"{(node >> (8 * i)) & 0xFF:02x}" for i in range(5, -1, -1))


def _authorize_device(console: Console, url: str) -> DeviceAuthResult:
    """Run the RomM device authorization flow, showing a link (and QR) to approve."""
    try:
        request = begin_authorization(url)
        console.print("\nApprove this device in RomM:")
        console.print(f"  [cyan]{request.verification_url_complete}[/cyan]")
        console.print(
            f"  (the page has no code field: the code is the [bold]user_code[/bold] "
            f"part of the address, [bold]{request.user_code}[/bold])"
        )
        qr = render_qr(request.verification_url_complete)
        if qr:
            console.print(qr, highlight=False, markup=False)
        else:
            console.print("[dim]Install the 'qr' extra to show a QR code here.[/dim]")
        console.print(f"Waiting for approval (up to {request.expires_in // 60} min)...")
        result = wait_for_approval(url, request)
    except (NetworkError, ApiError) as exc:
        console.print(f"[red]API error:[/red] {exc}")
        raise SystemExit(EXIT_API_ERROR) from exc
    console.print("[green]Device authorized.[/green]")
    return result


def _choose_profile_name(
    console: Console, config: AppConfig, requested: str | None, *, interactive: bool
) -> str | None:
    """Profile name for the login just verified: --profile, else the RomM username.

    None keeps the login in config.toml, as before profiles existed (used when the
    server does not tell who the token belongs to).
    """
    suggested = requested
    if suggested is None:
        try:
            with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
                username = client.current_username()
        except (AuthenticationError, NetworkError, ApiError):
            username = None
        suggested = profile_name_from_username(username) if username else None
        if suggested is None:
            console.print(
                "[yellow]Could not read the RomM username; keeping the login in config.toml."
                "[/yellow]"
            )
            return None
    if interactive and requested is None:
        suggested = ask("Profile name", default=suggested).strip() or suggested
    return suggested


def _abort_on_preflight(result: PreflightResult, console: Console) -> None:
    """Print pre-flight warnings/errors and abort with EXIT_CONFIG_ERROR if any errors."""
    for warn in result.warnings:
        console.print(f"[yellow]Pre-flight warning:[/yellow] {warn}")
    if not result.ok:
        console.print("[red bold]Pre-flight checks failed — aborting --apply:[/red bold]")
        for err in result.errors:
            console.print(f"  [red]✗[/red] {err}")
        console.print(
            "\nFix the issues above and retry. "
            "Run [cyan]bifrost doctor[/cyan] for a full diagnostics report."
        )
        raise SystemExit(EXIT_CONFIG_ERROR)


# ---------------------------------------------------------------------------
# Shared option decorators + error-handling helpers
#
# Every subcommand that touches the config file or the RomM API used to
# hand-roll its own --config option and its own try/except around
# load_config()/RommApiClient calls. These four helpers are the single
# implementation; commands below apply them instead of repeating the pattern.
# ---------------------------------------------------------------------------

_F = TypeVar("_F", bound=Callable[..., Any])


def config_path_option(f: _F) -> _F:
    """Shared `--config` option for commands that load AppConfig from a TOML file."""
    return click.option(
        "--config",
        "config_path",
        type=click.Path(path_type=Path, dir_okay=False),
        default=None,
        help="Override config file path (default: ~/.config/bifrost/config.toml).",
    )(f)


def no_cache_option(f: _F) -> _F:
    """Shared `--no-cache` flag for commands that hit the RomM API."""
    return click.option(
        "--no-cache", "no_cache", is_flag=True, help="Bypass disk cache for this run."
    )(f)


def _ask_text(prompt: str, default: str) -> str:
    """Prompt for text; rich types the answer as optional, an empty answer keeps the default."""
    return ask(prompt, default=default) or default


def load_config_or_exit(console: Console, config_path: Path | None) -> tuple[AppConfig, Path]:
    """Resolve config_path (or the XDG default), load it, or print an error and exit.

    Exits EXIT_CONFIG_ERROR on a ConfigError, matching every command's previous
    hand-rolled try/except around load_config().
    """
    resolved_path = config_path or default_config_path()
    try:
        config = load_config(resolved_path)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    for key in unknown_config_keys(resolved_path):
        console.print(f"[yellow]Warning:[/yellow] unknown config key '{key}' is ignored.")
    return config, resolved_path


@contextmanager
def api_errors(console: Console) -> Iterator[None]:
    """Wrap RomM API calls: print an error and exit on auth/network/API failures."""
    try:
        yield
    except AuthenticationError as exc:
        console.print(f"[red]Authentication error:[/red] {exc}")
        raise SystemExit(EXIT_AUTH_ERROR) from exc
    except (NetworkError, ApiError) as exc:
        console.print(f"[red]API error:[/red] {exc}")
        raise SystemExit(EXIT_API_ERROR) from exc


@click.group(help="Bifrost: RomM <-> ES-DE bridge CLI")
@click.version_option(version=_bifrost_version, prog_name="bifrost")
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Log at DEBUG level, to the log file and to stderr.",
)
def main(verbose: bool) -> None:
    """Main CLI group."""
    set_verbose(verbose)


@main.group(name="save", help="Sync, untrack, watch and debug local save files.")
def save_group() -> None:
    """Save command group."""


@main.group(help="View and update Bifrost configuration values.")
def config() -> None:
    """Configuration command group."""


@main.group(help="Manage user profiles: one RomM login and device per person.")
def profile() -> None:
    """User profile command group."""


@profile.command(name="list", help="List the profiles; * is active, (default) is the fallback.")
@config_path_option
def profile_list(config_path: Path | None) -> None:
    console = make_console()
    resolved_path = config_path or default_config_path()
    active = active_profile(resolved_path)
    fallback = default_profile(resolved_path)
    names = selectable_profiles(resolved_path)
    for name in names:
        marker = "[green]*[/green]" if name == active else " "
        tags = []
        if name == DEFAULT_PROFILE:
            tags.append("config.toml")
        if name == fallback:
            tags.append("default")
        queued = len(queued_files(outbox_root(resolved_path, name)))
        if queued:
            tags.append(f"{queued} saves queued")
        note = f" [dim]({', '.join(tags)})[/dim]" if tags else ""
        console.print(f" {marker} {name}{note}")


@profile.command(name="avatars", help="Download every user's RomM profile picture for the picker.")
@config_path_option
def profile_avatars(config_path: Path | None) -> None:
    console = make_console()
    resolved_path = config_path or default_config_path()
    for name, stored in refresh_all(resolved_path).items():
        console.print(f" {name}: {'picture saved' if stored else 'no picture'}")


@profile.command(name="add", help="Create a profile and log it in to RomM.")
@click.argument("name")
@click.option(
    "--token",
    "client_token",
    default=None,
    help="Use this client token instead of the web approval flow.",
)
@config_path_option
def profile_add(name: str, client_token: str | None, config_path: Path | None) -> None:
    console = make_console()
    resolved_path = config_path or default_config_path()
    try:
        validate_name(name)
        if name == DEFAULT_PROFILE or name in list_profiles(resolved_path):
            raise ConfigError(f"Profile {name!r} already exists.")
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    try:
        config = load_config(resolved_path, require_login=False)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    if client_token:
        credentials = ProfileCredentials(client_token.strip())
    else:
        authorized = _authorize_device(console, config.file_romm.url)
        credentials = ProfileCredentials(
            authorized.access_token, authorized.device_id, authorized.token_id
        )
    try:
        save_profile(resolved_path, name, credentials)
        refresh_avatar(resolved_path, name, force=True)
        if not config.file_romm.client_token and not list_profiles(resolved_path)[1:]:
            # Nothing else to fall back to: the first login on a config without one.
            set_default_profile(resolved_path, name)
            set_active_profile(resolved_path, name)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    console.print(
        f"[green]Profile '{name}' created.[/green] Switch with: bifrost profile use {name}"
    )
    if not credentials.device_id:
        console.print(
            "[dim]No device yet: run 'bifrost device enroll' after switching to it.[/dim]"
        )


@profile.command(name="use", help="Switch to a profile (--default: set the fallback instead).")
@click.argument("name")
@click.option(
    "--default",
    "as_default",
    is_flag=True,
    help="Set the profile used when nobody chose one (background timers, watcher).",
)
@config_path_option
def profile_use(name: str, as_default: bool, config_path: Path | None) -> None:
    console = make_console()
    resolved_path = config_path or default_config_path()
    try:
        if as_default:
            set_default_profile(resolved_path, name)
            console.print(f"Default profile: [bold]{name}[/bold]")
        else:
            _switch_profile(console, resolved_path, name)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc


def _switch_profile(console: Console, config_path: Path, name: str) -> None:
    result = switch_profile(config_path, name)
    if not result.changed:
        console.print(f"Active profile: [bold]{name}[/bold] (unchanged)")
        return
    console.print(f"Active profile: [bold]{name}[/bold]")
    if result.parked.parked:
        console.print(
            f"  {result.parked.parked} save(s) of '{result.outgoing}' set aside in their queue."
        )
    if result.restored.restored:
        console.print(f"  {result.restored.restored} queued save(s) of '{name}' put back.")
    if result.restored.kept:
        console.print(
            f"[yellow]  {result.restored.kept} queued save(s) of '{name}' kept in the queue "
            "(a file with that name already exists).[/yellow]"
        )
    if result.sent is not None:
        console.print(
            f"  Sent for '{result.outgoing}': {result.sent.sent} upload(s); "
            f"{result.sent.remaining} still queued."
        )
    if result.send_error is not None:
        console.print(
            f"[yellow]  Could not send '{result.outgoing}' saves now ({result.send_error}); "
            "they stay queued and are retried by the next sync.[/yellow]"
        )


@profile.command(
    name="remove",
    help="Delete a profile (not the active one): its saves are sent first and its login revoked.",
)
@click.argument("name")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option(
    "--discard-saves",
    is_flag=True,
    help="Remove even if some of the user's queued saves cannot be sent; they are deleted.",
)
@config_path_option
def profile_remove(name: str, yes: bool, discard_saves: bool, config_path: Path | None) -> None:
    console = make_console()
    resolved_path = config_path or default_config_path()
    if not yes and not confirm(
        f"Remove user '{name}': send their saves, revoke their RomM login, delete the profile",
        default=False,
    ):
        raise SystemExit(EXIT_OK)
    try:
        result = remove_user(resolved_path, name, discard_saves=discard_saves)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    console.print(f"Profile '{name}' removed.")
    if result.sent is not None:
        console.print(f"  Saves sent: {result.sent.sent} upload(s).")
    if result.discarded:
        console.print(f"[yellow]  {result.discarded} queued save(s) discarded.[/yellow]")
    if result.revoked:
        console.print("  Login revoked on RomM.")
    else:
        console.print(
            "[yellow]  RomM could not be reached: the login stays valid until a later "
            "sync revokes it.[/yellow]"
        )


@main.group(
    name="gui",
    invoke_without_command=True,
    help="Open the settings window (mouse, keyboard or controller).",
)
@click.option("--fullscreen", is_flag=True, help="Run fullscreen, e.g. when launched from ES-DE.")
@click.option(
    "--pick-user",
    is_flag=True,
    help="Open on the users screen and quit when it is closed (a 'who is playing' prompt).",
)
@config_path_option
@click.pass_context
def gui(ctx: click.Context, fullscreen: bool, pick_user: bool, config_path: Path | None) -> None:
    if ctx.invoked_subcommand is not None:
        return
    from bifrost.gui.app import pygame_available, run

    console = make_console()
    if not pygame_available():
        console.print(
            "[red]The GUI needs pygame.[/red] Install it with: "
            "pipx inject romm-bifrost pygame  (or: pip install 'romm-bifrost[gui]')"
        )
        raise SystemExit(EXIT_CONFIG_ERROR)
    loaded, resolved_path = load_config_or_exit(console, config_path)
    run(loaded, resolved_path, fullscreen=fullscreen, pick_user=pick_user)
    raise SystemExit(EXIT_OK)


EXIT_POWER_OFF = 10  # 'session start': the user chose "Power off" in the picker


@main.command(
    name="update",
    help="Check GitHub for a newer release; with --apply, install it (rolls back on failure).",
)
@click.option("--apply", is_flag=True, help="Install the latest release if it is newer.")
def update(apply: bool) -> None:
    from bifrost.update import UpdateError, apply_update, check_for_update

    console = make_console()
    try:
        if apply:
            version = apply_update(lambda line: console.print(escape(line)))
            if version:
                console.print(
                    f"[green]Updated to {escape(version)}.[/green] "
                    "Restart Bifrost windows to use the new version."
                )
            raise SystemExit(EXIT_OK)
        release = check_for_update()
    except UpdateError as exc:
        console.print(f"[red]Update:[/red] {escape(str(exc))}")
        raise SystemExit(EXIT_API_ERROR) from exc
    if release is None:
        console.print(f"[green]Up to date[/green] ({_bifrost_version})")
    else:
        console.print(f"[yellow]Update available:[/yellow] {_bifrost_version} -> {release.version}")
        for line in release.notes.strip().splitlines()[:12]:
            console.print(f"  {escape(line)}")
        console.print("Install it with: [cyan]bifrost update --apply[/cyan]")
    raise SystemExit(EXIT_OK)


@main.group(name="session", help="Steps to run around the frontend (e.g. from the session script).")
def session_group() -> None:
    """Session command group."""


@session_group.command(
    name="start",
    help=(
        "Ask who is playing, then optionally start the frontend (--then). The question is "
        "skipped when there is one user, no display or no pygame, so it can never keep the "
        "frontend from starting. Exits 10 when 'Power off' was chosen (--with-power-off); "
        "--then is not started in that case."
    ),
)
@click.option(
    "--then",
    "then",
    type=str,
    default=None,
    help="Command to start once a user is chosen, e.g. the frontend (replaces this process).",
)
@click.option("--with-power-off", is_flag=True, help="Offer a Power off tile next to the users.")
@click.option("--windowed", is_flag=True, help="Do not run fullscreen.")
@config_path_option
def session_start(
    then: str | None, with_power_off: bool, windowed: bool, config_path: Path | None
) -> None:
    log = logging.getLogger("bifrost.cli.session")
    if then is not None:
        try:
            command = shlex.split(then)
        except ValueError as exc:
            raise click.UsageError(f"--then: {exc}") from exc
        if not command:
            raise click.UsageError("--then: the command is empty.")
    resolved_path = config_path or default_config_path()
    outcome = None
    try:
        users = selectable_profiles(resolved_path)
        config = load_config(resolved_path)
        if len(users) >= 2:  # with one user there is nobody to choose
            from bifrost.gui.app import pygame_available, run

            if pygame_available():
                outcome = run(
                    config,
                    resolved_path,
                    fullscreen=not windowed,
                    pick_user=True,
                    power_off_tile=with_power_off,
                )
    except Exception as exc:  # noqa: BLE001 - e.g. no display: the frontend must still start
        log.warning("user question skipped: %s", exc)
    from bifrost.gui.app import POWER_OFF

    if outcome == POWER_OFF:
        raise SystemExit(EXIT_POWER_OFF)
    if then is not None:
        try:
            os.execvp(command[0], command)
        except OSError as exc:
            log.error("could not start %r: %s", command[0], exc)
            click.echo(f"Could not start {command[0]!r}: {exc}", err=True)
            raise SystemExit(EXIT_CONFIG_ERROR) from exc
    raise SystemExit(EXIT_OK)


@session_group.command(
    name="install-desktop",
    help="Write a desktop entry that asks who is playing, then starts the frontend.",
)
@click.option("--then", "then", type=str, required=True, help="Command that starts the frontend.")
@click.option("--name", "title", type=str, default="Frontend (choose user)", show_default=True)
@click.option("--with-power-off", is_flag=True, help="Offer a Power off tile.")
@click.option("--dir", "directory", type=click.Path(path_type=Path), default=None)
@click.option("--bifrost-bin", type=str, default=None, help="Override path to the bifrost binary.")
def session_install_desktop(
    then: str, title: str, with_power_off: bool, directory: Path | None, bifrost_bin: str | None
) -> None:
    from bifrost import session
    from bifrost.gui import launcher

    console = make_console()
    try:
        path = session.install(
            directory or session.default_directory(),
            launcher.bifrost_command(bifrost_bin),
            then,
            title,
            with_power_off,
        )
    except BifrostError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    console.print(f"[green]written[/green]  {path}")
    raise SystemExit(EXIT_OK)


@session_group.command(name="uninstall-desktop", help="Remove the desktop entry again.")
@click.option("--dir", "directory", type=click.Path(path_type=Path), default=None)
def session_uninstall_desktop(directory: Path | None) -> None:
    from bifrost import session

    console = make_console()
    try:
        removed = session.remove(directory or session.default_directory())
    except BifrostError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    console.print(f"[red]removed[/red]  {removed}" if removed else "Nothing to remove.")
    raise SystemExit(EXIT_OK)


_launcher_dir_option = click.option(
    "--dir",
    "directory",
    type=click.Path(path_type=Path),
    default=None,
    help="Folder ES-DE lists launchers from (default: <esde.roms_path>/emulators).",
)


@gui.command(
    name="install-launcher",
    help="Add a Bifrost entry to ES-DE that opens this window fullscreen.",
)
@_launcher_dir_option
@click.option("--bifrost-bin", type=str, default=None, help="Override path to the bifrost binary.")
@config_path_option
def gui_install_launcher(
    directory: Path | None, bifrost_bin: str | None, config_path: Path | None
) -> None:
    from bifrost.gui import launcher

    console = make_console()
    config, _ = load_config_or_exit(console, config_path)
    target = directory or launcher.default_directory(config)
    try:
        written = launcher.install(target, launcher.bifrost_command(bifrost_bin))
    except launcher.LauncherError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    console.print(f"[green]written[/green]  {written}")
    gamelist = launcher.gamelist_file(config, target)
    if launcher.register(gamelist):
        console.print(f"[green]listed[/green]   {gamelist}")
    console.print(
        "\nRestart ES-DE (or reload its game lists) and open the [bold]Bifrost[/bold] entry in "
        "the emulators system. The GUI needs pygame: pipx inject romm-bifrost pygame"
    )
    raise SystemExit(EXIT_OK)


@gui.command(name="uninstall-launcher", help="Remove the Bifrost entry from ES-DE.")
@_launcher_dir_option
@config_path_option
def gui_uninstall_launcher(directory: Path | None, config_path: Path | None) -> None:
    from bifrost.gui import launcher

    console = make_console()
    config, _ = load_config_or_exit(console, config_path)
    try:
        target = directory or launcher.default_directory(config)
        removed = launcher.remove(target)
    except launcher.LauncherError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc
    if removed:
        launcher.unregister(launcher.gamelist_file(config, target))
    console.print(f"[red]removed[/red]  {removed}" if removed else "Nothing to remove.")
    raise SystemExit(EXIT_OK)


@main.group(name="cache", help="Manage the Bifrost API response cache.")
def cache_group() -> None:
    """Cache management command group."""


def _format_age(age_seconds: float | None) -> str:
    if age_seconds is None:
        return "never"
    hours = int(age_seconds // 3600)
    minutes = int((age_seconds % 3600) // 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


@cache_group.command(name="status", help="Show age and item count for each cached collection.")
@config_path_option
def cache_status(config_path: Path | None) -> None:
    console = make_console()
    resolved_path = config_path or default_config_path()

    try:
        cfg = load_config(resolved_path)
        cache_cfg = cfg.cache
    except ConfigError:
        cache_cfg = CacheConfig()

    bifrost_cache = BifrostCache(cache_cfg)
    statuses = bifrost_cache.status()

    if not cache_cfg.enabled:
        console.print("[yellow]Cache is disabled in config (cache.enabled = false).[/yellow]")

    table = ReportTable(title="Bifrost Cache Status")
    table.add_column("Key")
    table.add_column("Fetched at")
    table.add_column("Age")
    table.add_column("Items")
    table.add_column("TTL (h)")
    table.add_column("Status")

    ttl_map = {
        "platforms": cache_cfg.ttl_platforms_hours,
        "roms": cache_cfg.ttl_roms_hours,
        "firmware": cache_cfg.ttl_firmware_hours,
    }
    for key, st in sorted(statuses.items()):
        fetched_str = st.fetched_at.isoformat(timespec="seconds") if st.fetched_at else "—"
        age_str = _format_age(st.age_seconds)
        status_str = "[red]expired[/red]" if st.is_expired else "[green]fresh[/green]"
        table.add_row(
            key,
            fetched_str,
            age_str,
            str(st.item_count) if st.item_count else "—",
            str(ttl_map.get(key, 24)),
            status_str,
        )
    console.print(table)
    raise SystemExit(EXIT_OK)


@cache_group.command(name="invalidate", help="Invalidate one or all cached collections.")
@config_path_option
@click.option(
    "--key",
    type=click.Choice(["platforms", "roms", "firmware"]),
    default=None,
    help="Invalidate only this key. Omit to invalidate all.",
)
def cache_invalidate(config_path: Path | None, key: str | None) -> None:
    console = make_console()
    resolved_path = config_path or default_config_path()

    try:
        cfg = load_config(resolved_path)
        cache_cfg = cfg.cache
    except ConfigError:
        cache_cfg = CacheConfig()

    bifrost_cache = BifrostCache(cache_cfg)
    bifrost_cache.invalidate(key)

    if key:
        console.print(f"[green]Cache invalidated:[/green] {key}")
    else:
        console.print("[green]Cache invalidated:[/green] all keys")
    raise SystemExit(EXIT_OK)


def _flatten_config(prefix: str, value: Any, out: dict[str, str]) -> None:
    """Flatten nested config values into dot-path keys."""

    if isinstance(value, dict):
        for key in sorted(value):
            path = f"{prefix}.{key}" if prefix else key
            _flatten_config(path, value[key], out)
        return
    out[prefix] = str(value)


def _resolve_interactive_base_config(existing_config: AppConfig | None) -> AppConfig:
    """Return defaults used by setup wizard when no config is available."""

    if existing_config is not None:
        return existing_config
    return AppConfig(
        romm=RommConfig(url="http://localhost:8080", client_token="rmm_placeholder", device_id="")
    )


# (result key, prompt label, "section.field" on AppConfig) for every NAS/ES-DE/EmuDeck
# path `setup` can configure. Drives _resolve_setup_paths so the interactive wizard and
# the --flag-driven path don't each hand-roll the same 8 prompt-or-default blocks.
_SETUP_PATH_FIELDS: list[tuple[str, str, str]] = [
    ("nas_library", "NAS library path", "nas.library_path"),
    ("nas_resources", "NAS resources path", "nas.resources_path"),
    ("esde_roms", "ES-DE ROMs path", "esde.roms_path"),
    ("esde_gamelists", "ES-DE gamelists path", "esde.gamelists_path"),
    ("esde_custom_systems", "ES-DE custom_systems path", "esde.custom_systems_path"),
    ("emudeck_bios", "EmuDeck BIOS path", "emudeck.bios_path"),
    ("emudeck_media", "EmuDeck media path", "emudeck.media_path"),
    ("emudeck_saves", "EmuDeck saves path", "emudeck.saves_path"),
]


def _resolve_setup_paths(
    base_config: AppConfig, *, prompt: bool, flag_values: dict[str, str | None]
) -> dict[str, str]:
    """Resolve every setup path field from an explicit flag, a prompt, or the config default.

    Used by both `setup` branches: the interactive wizard calls this with
    flag_values={} (no flags exist in that branch) and prompt=<user said yes to
    updating paths>; the --flag-driven branch passes prompt=configure_paths and
    the real flag values, so an explicit flag always wins over prompting.
    """
    resolved: dict[str, str] = {}
    for key, label, attr_path in _SETUP_PATH_FIELDS:
        section, field = attr_path.split(".")
        default = str(getattr(getattr(base_config, section), field))
        flag_value = flag_values.get(key)
        if prompt:
            resolved[key] = flag_value if flag_value is not None else ask(
                label, default=default
            )
        else:
            resolved[key] = flag_value or default
    return resolved


def _collect_save_debug_rows(root: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Return folder and file rows for a local save-tree inspection (follows symlinks)."""

    folder_rows: list[dict[str, str]] = []
    file_rows: list[dict[str, str]] = []

    if not root.exists():
        return folder_rows, file_rows

    immediate_children = sorted(root.iterdir(), key=lambda path: path.name.lower())
    for child in immediate_children:
        if child.name.startswith("."):
            continue
        if not (child.is_dir() or (child.is_symlink() and child.resolve().is_dir())):
            continue
        
        file_count = 0
        try:
            for _dirpath, _dirnames, filenames in os.walk(child, followlinks=True):
                for filename in filenames:
                    if not filename.startswith("."):
                        file_count += 1
        except (OSError, PermissionError):
            pass
        
        folder_rows.append(
            {
                "name": child.name,
                "path": str(child),
                "files": str(file_count),
            }
        )

    for dirpath, _dirnames, filenames in os.walk(root, followlinks=True):
        for filename in filenames:
            if filename.startswith("."):
                continue
            path = Path(dirpath) / filename
            try:
                relative_path = path.relative_to(root)
            except ValueError:
                relative_path = path
            try:
                size = path.stat().st_size
                file_rows.append(
                    {
                        "path": str(relative_path),
                        "size": str(size),
                    }
                )
            except (OSError, PermissionError):
                pass

    return folder_rows, file_rows


@save_group.command(name="debug", help="Inspect the local save tree that Bifrost scans.")
@config_path_option
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=50,
    show_default=True,
    help="Maximum number of file rows to print.",
)
def save_debug(config_path: Path | None, limit: int) -> None:
    """Show the local save path, folder counts and discovered files."""

    console = make_console()
    config, resolved_path = load_config_or_exit(console, config_path)

    save_root = Path(config.emudeck.saves_path).expanduser()
    folder_rows, file_rows = _collect_save_debug_rows(save_root)

    summary = ReportTable(title="Bifrost Save Debug")
    summary.add_column("Metric")
    summary.add_column("Value")
    summary.add_row("Config file", str(resolved_path))
    summary.add_row("Configured saves_path", config.emudeck.saves_path)
    summary.add_row("Expanded saves_path", str(save_root))
    summary.add_row("Exists", "yes" if save_root.exists() else "no")
    summary.add_row("Top-level folders", str(len(folder_rows)))
    summary.add_row("Files discovered", str(len(file_rows)))
    console.print(summary)

    if folder_rows:
        folders = ReportTable(title="Top-Level Save Folders")
        folders.add_column("Folder")
        folders.add_column("Path")
        folders.add_column("Files")
        for row in folder_rows:
            folders.add_row(row["name"], row["path"], row["files"])
        console.print(folders)

    if file_rows:
        files = ReportTable(title="Discovered Save Files")
        files.add_column("Path")
        files.add_column("Size")
        for row in file_rows[:limit]:
            files.add_row(row["path"], row["size"])
        console.print(files)
        if len(file_rows) > limit:
            console.print(f"[yellow]Showing first {limit} files out of {len(file_rows)}.[/yellow]")
    else:
        console.print("[yellow]No save files discovered under the configured root.[/yellow]")

    raise SystemExit(EXIT_OK)


@config.command(
    name="migrate",
    help="Rewrite the config file: apply migrations, fill new defaults, drop obsolete keys.",
)
@config_path_option
def config_migrate(config_path: Path | None) -> None:
    """Reload and resave the config file headlessly (no prompts).

    load_config already runs every legacy-key migration in-memory (see
    _migrate_sync_mode, _migrate_cross_core_compat, etc.) and save_config
    only ever writes fields declared on AppConfig — so this round-trip is
    enough to drop obsolete keys the current schema no longer has and add
    any new field's default that a config file predating it doesn't carry
    yet. Intended for non-interactive upgrade flows (e.g. install-deck.sh
    --update) where re-running the interactive setup wizard isn't wanted.
    """

    console = make_console()
    loaded, resolved_path = load_config_or_exit(console, config_path)
    save_path = save_config(loaded, resolved_path)
    console.print(f"[green]Configuration migrated:[/green] {save_path}")
    raise SystemExit(EXIT_OK)


@config.command(name="show", help="Print current configuration values.")
@config_path_option
def config_show(config_path: Path | None) -> None:
    """Print loaded config values in a key/value table."""

    console = make_console()
    loaded, resolved_path = load_config_or_exit(console, config_path)

    flattened: dict[str, str] = {}
    _flatten_config("", loaded.model_dump(mode="python"), flattened)

    table = ReportTable(title="Bifrost Config")
    table.add_column("Key")
    table.add_column("Value")
    table.add_column("Description")
    table.add_row("config.path", str(resolved_path), "Path to the loaded config file.")
    for key in sorted(flattened):
        field_info = leaf_field_info(key.split("."))
        description = field_info.description if field_info is not None else ""
        table.add_row(key, flattened[key], description or "")
    console.print(table)
    raise SystemExit(EXIT_OK)


@config.command(
    name="set",
    help=(
        "Update one configuration value using dot notation, e.g.: "
        "bifrost config set romm.url http://romm.local. "
        "For list values (e.g. sync.profiles.enabled), "
        "pass a comma-separated string: "
        "bifrost config set sync.profiles.enabled retroarch,mgba "
        "-- pass an empty string to clear the list. "
        "For sync.core_mappings, use 'bifrost config add-core-mapping' / "
        "'remove-core-mapping' instead (it is a list of structured entries, "
        "not plain strings). "
        "Run 'bifrost config show' to see current keys and values."
    ),
)
@click.argument("key", type=str)
@click.argument("value", type=str)
@config_path_option
def config_set(key: str, value: str, config_path: Path | None) -> None:
    """Set a config value and persist it to disk."""

    console = make_console()
    loaded, resolved_path = load_config_or_exit(console, config_path)

    try:
        updated, normalized_value = set_config_value(loaded, key, value)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc

    save_path = save_config(updated, resolved_path)
    console.print(f"[green]Updated[/green] {key} = {normalized_value}")
    console.print(f"[green]Configuration saved:[/green] {save_path}")
    raise SystemExit(EXIT_OK)


@config.command(
    name="add-core-mapping",
    help="Declare a cross-core save compatibility mapping (see README).",
)
@click.option(
    "--remote-core",
    default=None,
    help="Foreign core/emulator tag as reported by RomM. Omit to be prompted interactively.",
)
@click.option("--local-emulator", default=None, help="Local profile to route matching saves to.")
@click.option("--platform", "platform_", default=None, help="Platform this mapping applies to.")
@click.option(
    "--expected-size-bytes", type=int, default=None, help="Truncate downloads to this many bytes."
)
@click.option(
    "--yes", is_flag=True, default=False, help="Skip confirmation for unverified mappings."
)
@config_path_option
def config_add_core_mapping(
    remote_core: str | None,
    local_emulator: str | None,
    platform_: str | None,
    expected_size_bytes: int | None,
    yes: bool,
    config_path: Path | None,
) -> None:
    """Add or replace a sync.core_mappings entry."""

    console = make_console()
    loaded, resolved_path = load_config_or_exit(console, config_path)

    if remote_core is None:
        known_platforms = sorted({p.platform for p in PROFILES if p.platform != "multi"})
        console.print(f"Known platforms: {', '.join(known_platforms)} (or any other slug).")
        platform_ = platform_ or ask("Platform this mapping applies to")

        remote_core = ask(
            "Remote/source core slug, as reported by RomM (e.g. mednafen_psx_hw)"
        )
        curated = find_compatible_profile(remote_core)
        default_target = None
        if curated is not None:
            curated_profile, curated_alias = curated
            console.print(
                f"[green]Bifrost knows this core:[/green] compatible with "
                f"'{curated_profile.romm_emulator}' ({curated_alias.note})"
            )
            default_target = curated_profile.romm_emulator

        candidates = sorted(
            {
                p.romm_emulator
                for p in PROFILES
                if p.supported and p.romm_emulator and p.platform in (platform_, "multi")
            }
        )
        if candidates:
            console.print(f"Local profiles for platform {platform_!r}: {', '.join(candidates)}")
        local_emulator = local_emulator or ask(
            "Local emulator to route these saves to", default=default_target
        )
        if not local_emulator:
            console.print("[red]Configuration error:[/red] a local emulator is required.")
            raise SystemExit(EXIT_CONFIG_ERROR)

        if expected_size_bytes is None and curated is None:
            size_answer = ask(
                "Expected raw save size in bytes, to truncate downloads to (blank to skip)",
                default="",
            )
            if size_answer.strip():
                try:
                    expected_size_bytes = int(size_answer)
                except ValueError:
                    console.print(
                        f"[red]Configuration error:[/red] not a valid byte count: {size_answer!r}"
                    )
                    raise SystemExit(EXIT_CONFIG_ERROR) from None
    elif local_emulator is None or platform_ is None:
        curated = find_compatible_profile(remote_core)
        if curated is None:
            console.print(
                f"[red]Configuration error:[/red] no Bifrost-curated pairing known for "
                f"'{remote_core}' — pass --local-emulator and --platform explicitly."
            )
            raise SystemExit(EXIT_CONFIG_ERROR)
        profile, _alias = curated
        local_emulator = local_emulator or profile.romm_emulator
        platform_ = platform_ or profile.platform

    if not local_emulator:
        console.print("[red]Configuration error:[/red] a local emulator is required.")
        raise SystemExit(EXIT_CONFIG_ERROR)

    resolution = resolve_core_mapping(
        platform=platform_,
        remote_core=remote_core,
        local_emulator=local_emulator,
        expected_size_bytes=expected_size_bytes,
    )
    if not resolution.ok:
        console.print(f"[red]Configuration error:[/red] {resolution.rejected_reason}")
        raise SystemExit(EXIT_CONFIG_ERROR)

    if resolution.verified:
        console.print(f"[green]Verified mapping:[/green] {resolution.note}")
    else:
        label = "Likely mismatch" if resolution.known_compatible_with else "Unknown core"
        console.print(f"[yellow]Warning ({label}):[/yellow] {resolution.note}")
        console.print(
            "You are responsible for confirming these save formats are truly "
            "compatible before it overwrites real saves."
        )
        if not yes and not confirm("Add this unverified mapping anyway?", default=False):
            console.print("Aborted — no changes made.")
            raise SystemExit(EXIT_OK)

    resolved_size = (
        expected_size_bytes if expected_size_bytes is not None else resolution.expected_size_bytes
    )
    new_entry = CoreMapping(
        platform=platform_,
        remote_core=remote_core,
        local_emulator=local_emulator,
        expected_size_bytes=resolved_size,
    )
    mappings = [
        m
        for m in loaded.sync.core_mappings
        if (m.platform, m.remote_core) != (new_entry.platform, new_entry.remote_core)
    ]
    mappings.append(new_entry)
    updated = loaded.model_copy(
        update={"sync": loaded.sync.model_copy(update={"core_mappings": mappings})}
    )
    save_path = save_config(updated, resolved_path)
    console.print(
        f"[green]Saved[/green] core mapping: {remote_core} -> {local_emulator} ({platform_})"
    )
    console.print(f"[green]Configuration saved:[/green] {save_path}")
    raise SystemExit(EXIT_OK)


@config.command(
    name="remove-core-mapping",
    help="Remove a sync.core_mappings entry.",
)
@click.option("--remote-core", required=True, help="Foreign core/emulator tag to remove.")
@click.option(
    "--platform",
    "platform_",
    default=None,
    help="Disambiguate if remote-core maps under multiple platforms.",
)
@config_path_option
def config_remove_core_mapping(
    remote_core: str, platform_: str | None, config_path: Path | None
) -> None:
    """Remove matching sync.core_mappings entries."""

    console = make_console()
    loaded, resolved_path = load_config_or_exit(console, config_path)

    remaining = [
        m
        for m in loaded.sync.core_mappings
        if not (m.remote_core == remote_core and (platform_ is None or m.platform == platform_))
    ]
    if len(remaining) == len(loaded.sync.core_mappings):
        console.print(f"[yellow]No matching core mapping found for '{remote_core}'.[/yellow]")
        raise SystemExit(EXIT_OK)

    updated = loaded.model_copy(
        update={"sync": loaded.sync.model_copy(update={"core_mappings": remaining})}
    )
    save_path = save_config(updated, resolved_path)
    console.print(f"[green]Removed[/green] core mapping(s) for '{remote_core}'.")
    console.print(f"[green]Configuration saved:[/green] {save_path}")
    raise SystemExit(EXIT_OK)


@config.command(
    name="list-core-mappings",
    help="List built-in (curated) and configured cross-core save mappings.",
)
@config_path_option
def config_list_core_mappings(config_path: Path | None) -> None:
    """Show curated compatible_remote_cores alongside configured sync.core_mappings."""

    console = make_console()
    loaded, _resolved_path = load_config_or_exit(console, config_path)

    table = ReportTable(title="Cross-Core Save Mappings")
    table.add_column("Source")
    table.add_column("Platform")
    table.add_column("Remote core")
    table.add_column("Local emulator")
    table.add_column("Status")
    table.add_column("Note")

    for profile in PROFILES:
        for alias in profile.compatible_remote_cores:
            table.add_row(
                "built-in",
                profile.platform,
                alias.core_slug,
                profile.romm_emulator or "",
                "[green]verified[/green]",
                alias.note,
            )
    for mapping in loaded.sync.core_mappings:
        resolution = resolve_core_mapping(
            platform=mapping.platform,
            remote_core=mapping.remote_core,
            local_emulator=mapping.local_emulator,
            expected_size_bytes=mapping.expected_size_bytes,
        )
        if not resolution.ok:
            status = f"[red]invalid ({resolution.rejected_reason})[/red]"
        elif resolution.verified:
            status = "[green]verified[/green]"
        elif resolution.known_compatible_with:
            status = f"[yellow]mismatch (curated for {resolution.known_compatible_with})[/yellow]"
        else:
            status = "[yellow]unverified (unknown core)[/yellow]"
        table.add_row(
            "configured",
            mapping.platform,
            mapping.remote_core,
            mapping.local_emulator,
            status,
            resolution.note,
        )

    console.print(table)
    raise SystemExit(EXIT_OK)


@main.command(name="activity-keepalive", hidden=True)
@config_path_option
@click.option("--rom-id", type=int, required=True)
def activity_keepalive(config_path: Path | None, rom_id: int) -> None:
    """Internal: keep the "now playing" heartbeat alive; started by the game-start hook."""
    config, _ = load_config_or_exit(make_console(), config_path)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
        run_keepalive(client, rom_id, config.romm.device_id)


@main.command(help="Check RomM API connectivity and basic library endpoints.")
@config_path_option
def status(config_path: Path | None) -> None:
    """Validate current configuration and API reachability."""

    console = make_console()
    config, resolved_path = load_config_or_exit(console, config_path)

    with (
        api_errors(console),
        RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client,
    ):
        heartbeat = client.heartbeat()
        stats = client.stats(include_platform_stats=False)

    table = ReportTable(title="Bifrost Status")
    table.add_column("Check")
    table.add_column("Value")
    table.add_row("Config file", str(resolved_path))
    table.add_row("RomM URL", config.romm.url)
    table.add_row("Heartbeat", heartbeat.summary)
    table.add_row("Platforms", str(stats.PLATFORMS))
    table.add_row("ROMs", str(stats.ROMS))
    if stats.SAVES is not None:
        table.add_row("Saves", str(stats.SAVES))
    if stats.STATES is not None:
        table.add_row("States", str(stats.STATES))
    if stats.SCREENSHOTS is not None:
        table.add_row("Screenshots", str(stats.SCREENSHOTS))

    console.print(table)
    raise SystemExit(EXIT_OK)


@main.command(help="Scan RomM for missing, duplicate and unmatched ROM anomalies.")
@config_path_option
def scan(config_path: Path | None) -> None:
    """Display a lightweight RomM anomaly report."""

    console = make_console()
    config, _resolved_path = load_config_or_exit(console, config_path)

    with (
        api_errors(console),
        RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client,
    ):
        stats = client.stats(include_platform_stats=False)
        unmatched_roms = client.roms_count(matched=False)
        missing_roms = client.roms_count(missing=True)
        duplicate_roms = client.roms_count(duplicate=True)

    table = ReportTable(title="Bifrost Scan")
    table.add_column("Check")
    table.add_column("Value")
    table.add_row("RomM URL", config.romm.url)
    table.add_row("Total platforms", str(stats.PLATFORMS))
    table.add_row("Total ROMs", str(stats.ROMS))
    table.add_row("Unmatched ROMs", str(unmatched_roms))
    table.add_row("Missing ROMs", str(missing_roms))
    table.add_row("Duplicate ROMs", str(duplicate_roms))

    console.print(table)
    raise SystemExit(EXIT_OK)


@main.command(help="Generate or preview ES-DE gamelist.xml files from RomM metadata.")
@config_path_option
@click.option(
    "--apply",
    is_flag=True,
    help="Write gamelist.xml files to disk. Without this flag, command runs in dry-run mode.",
)
@no_cache_option
def gamelist(config_path: Path | None, apply: bool, no_cache: bool) -> None:
    """Generate merge-safe gamelist.xml plans or files."""

    console = make_console()
    config, _resolved_path = load_config_or_exit(console, config_path)
    rows: list[dict[str, Any]] = []

    if apply:
        _abort_on_preflight(run_sync_preflight(config), console)

    with (
        api_errors(console),
        RommApiClient(
            config, timeout_seconds=config.romm.timeout_seconds, no_cache=no_cache
        ) as client,
    ):
        if apply:
            apply_results = apply_gamelist_plan(config, client)
            rows = [
                {
                    "platform": result.plan.platform_slug,
                    "path": result.plan.output_path,
                    "roms": result.plan.total_roms,
                    "new": result.plan.new_entries,
                    "updated": result.plan.updated_entries,
                    "unchanged": result.plan.unchanged_entries,
                    "removed": result.plan.removed_entries,
                    "written": result.written,
                }
                for result in apply_results
            ]
        else:
            plans = build_gamelist_plan(config, client)
            rows = [
                {
                    "platform": plan.platform_slug,
                    "path": plan.output_path,
                    "roms": plan.total_roms,
                    "new": plan.new_entries,
                    "updated": plan.updated_entries,
                    "unchanged": plan.unchanged_entries,
                    "removed": plan.removed_entries,
                    "written": False,
                }
                for plan in plans
            ]

    total_platforms = len(rows)
    total_roms = sum(int(row["roms"]) for row in rows)
    total_new = sum(int(row["new"]) for row in rows)
    total_updated = sum(int(row["updated"]) for row in rows)
    total_unchanged = sum(int(row["unchanged"]) for row in rows)
    total_removed = sum(int(row["removed"]) for row in rows)
    total_written = sum(1 for row in rows if bool(row["written"]))

    mode_label = "apply" if apply else "dry-run"
    summary = ReportTable(title=f"Bifrost Gamelist ({mode_label})")
    summary.add_column("Metric")
    summary.add_column("Value")
    summary.add_row("Platforms", str(total_platforms))
    summary.add_row("ROM entries", str(total_roms))
    summary.add_row("New entries", str(total_new))
    summary.add_row("Updated entries", str(total_updated))
    summary.add_row("Unchanged entries", str(total_unchanged))
    summary.add_row("Removed entries", str(total_removed))
    if apply:
        summary.add_row("Files written", str(total_written))
    console.print(summary)

    details = ReportTable(title="Gamelist Platform Summary")
    details.add_column("Platform")
    details.add_column("ROMs")
    details.add_column("New")
    details.add_column("Updated")
    details.add_column("Unchanged")
    details.add_column("Removed")
    details.add_column("Output")
    if apply:
        details.add_column("Written")

    max_rows = row_limit()
    for row in rows[:max_rows]:
        detail_values = [
            str(row["platform"]),
            str(row["roms"]),
            str(row["new"]),
            str(row["updated"]),
            str(row["unchanged"]),
            str(row["removed"]),
            str(row["path"]),
        ]
        if apply:
            detail_values.append("yes" if bool(row["written"]) else "no")
        details.add_row(*detail_values)

    if rows:
        console.print(details)
        if max_rows is not None and len(rows) > max_rows:
            console.print(
                f"[yellow]Showing first {max_rows} platforms out of {len(rows)}.[/yellow]"
            )

    if not apply:
        console.print(
            "[cyan]Dry-run mode: no files were written. "
            "Re-run with --apply to write gamelist.xml files.[/cyan]"
        )

    raise SystemExit(EXIT_OK)


def _sync_apply_ops(
    all_ops: list[Any],
    workers: int,
    console: Console,
    quiet: bool,
    nas_root: Path | None = None,
) -> list[Any]:
    """Apply a mixed list of sync operations in parallel, with optional progress."""
    if not all_ops:
        return []

    results: list[Any] = []
    if quiet:
        pending: list[Future[Any]] = []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for op in all_ops:
                if isinstance(op, M3uOperation):
                    results.append(apply_m3u_operation(op))
                elif isinstance(op, RemoveSymlinkOperation):
                    results.append(apply_remove_operation(op))
                elif isinstance(op, OrphanRemovalOperation):
                    assert nas_root is not None
                    results.append(apply_orphan_removal(op, nas_root))
                else:
                    pending.append(ex.submit(apply_operation, op))
            for future in as_completed(pending):
                results.append(future.result())
    else:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("{task.completed}/{task.total}"),
            TimeRemainingColumn(),
            console=console,
        ) as progress:
            task_id = progress.add_task("Applying sync", total=len(all_ops))
            pending2: list[Future[Any]] = []
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for op in all_ops:
                    if isinstance(op, M3uOperation):
                        results.append(apply_m3u_operation(op))
                        progress.advance(task_id)
                    elif isinstance(op, RemoveSymlinkOperation):
                        results.append(apply_remove_operation(op))
                        progress.advance(task_id)
                    elif isinstance(op, OrphanRemovalOperation):
                        assert nas_root is not None
                        results.append(apply_orphan_removal(op, nas_root))
                        progress.advance(task_id)
                    else:
                        pending2.append(ex.submit(apply_operation, op))
                for future in as_completed(pending2):
                    results.append(future.result())
                    progress.advance(task_id)
    return results


def _print_sync_summary(
    results: list[Any],
    mode_label: str,
    console: Console,
) -> dict[str, int]:
    """Print sync summary and details tables. Returns action counts."""
    counts: dict[str, int] = {}
    by_category: dict[str, int] = {}
    error_by_category: dict[str, int] = {}
    for result in results:
        counts[result.action] = counts.get(result.action, 0) + 1
        category = result.operation.category
        by_category[category] = by_category.get(category, 0) + 1
        if result.action == "error":
            error_by_category[category] = error_by_category.get(category, 0) + 1

    summary = ReportTable(title=f"Bifrost Sync ({mode_label})")
    summary.add_column("Metric")
    summary.add_column("Value")
    summary.add_row("Total operations", str(len(results)))
    summary.add_row("ROM symlinks", str(by_category.get("rom", 0)))
    summary.add_row("Extras symlinks", str(by_category.get("extras", 0)))
    summary.add_row("BIOS symlinks", str(by_category.get("bios", 0)))
    summary.add_row("Asset symlinks", str(by_category.get("asset", 0)))
    summary.add_row("Legacy asset dirs removed", str(by_category.get("asset-dir", 0)))
    summary.add_row("Orphan platforms removed", str(by_category.get("orphan-platform", 0)))
    summary.add_row("M3U playlists", str(by_category.get("m3u", 0)))
    summary.add_row("Create", str(counts.get("create", 0)))
    summary.add_row("Replace", str(counts.get("replace", 0)))
    summary.add_row("Already OK", str(counts.get("ok", 0)))
    summary.add_row("Stale removed", str(counts.get("remove", 0)))
    summary.add_row("Broken (NAS file missing)", str(counts.get("broken", 0)))
    summary.add_row("Missing target (skipped)", str(counts.get("missing-target", 0)))
    summary.add_row("Conflicts", str(counts.get("conflict", 0)))
    summary.add_row("Errors", str(counts.get("error", 0)))
    console.print(summary)

    _SYNC_ACTION_PRIORITY = {
        "error": 0, "conflict": 1, "create": 2, "replace": 3, "remove": 4,
        "broken": 5, "missing-target": 6, "ok": 7, "skip": 8,
    }
    preview_results = sorted(results, key=lambda r: _SYNC_ACTION_PRIORITY.get(r.action, 9))
    max_rows = row_limit()
    details = ReportTable(title="Sync Operation Preview")
    details.add_column("Category")
    details.add_column("Action")
    details.add_column("Destination")
    details.add_column("Target")
    details.add_column("Detail")
    for result in preview_results[:max_rows]:
        details.add_row(
            result.operation.category,
            result.action,
            escape(str(result.operation.destination)),
            escape(str(result.operation.target)),
            escape(result.detail),
        )
    if results:
        console.print(details)
        if max_rows is not None and len(results) > max_rows:
            console.print(
                f"[yellow]Showing first {max_rows} operations out of {len(results)}.[/yellow]"
            )

    if error_by_category:
        error_table = ReportTable(title="Sync Errors by Category")
        error_table.add_column("Category")
        error_table.add_column("Errors")
        for category in sorted(error_by_category):
            error_table.add_row(category, str(error_by_category[category]))
        console.print(error_table)

    return counts


@main.command(help="Plan/apply ROM, BIOS and asset symlinks for ES-DE.")
@config_path_option
@click.option(
    "--apply",
    is_flag=True,
    help="Apply filesystem changes. Without this flag, sync runs in dry-run mode.",
)
@no_cache_option
@click.option(
    "--incremental",
    is_flag=True,
    help=(
        "Fast path: sync only ROMs updated since last sync (uses updated_after filter). "
        "Skips stale removal. Falls back to full sync if no prior sync timestamp exists."
    ),
)
@click.option(
    "--check-stale",
    "check_stale",
    is_flag=True,
    help=(
        "Remove ROM symlinks whose IDs are no longer present in RomM "
        "(uses GET /api/roms/identifiers). Does not require --apply."
    ),
)
@click.option(
    "--quiet",
    is_flag=True,
    help="Suppress all Rich output. Exits with non-zero code on errors only. For ES-DE hooks.",
)
@click.option(
    "--prune-orphans",
    "prune_orphans",
    is_flag=True,
    help=(
        "Enable orphan platform folder removal for this run "
        "(equivalent to setting sync.prune_orphan_platforms=true for this invocation). "
        "Detection/reporting always happens regardless of this flag; this flag "
        "additionally allows removal per sync.orphan_platform_strategy."
    ),
)
def sync(
    config_path: Path | None,
    apply: bool,
    no_cache: bool,
    incremental: bool,
    check_stale: bool,
    quiet: bool,
    prune_orphans: bool,
) -> None:
    """Create a dry-run plan or apply symlink operations."""

    console = make_console()
    _sync_log = logging.getLogger("bifrost.cli.sync")
    interactive = is_interactive()

    if incremental and check_stale:
        console.print("[red]--incremental and --check-stale are mutually exclusive.[/red]")
        raise SystemExit(EXIT_CONFIG_ERROR)

    config, resolved_path = load_config_or_exit(console, config_path)

    bifrost_cache = BifrostCache(config.cache) if config.cache.enabled else None

    # ------------------------------------------------------------------
    # --check-stale path: lightweight stale detection via identifiers API
    # ------------------------------------------------------------------
    if check_stale:
        if bifrost_cache is None:
            if not quiet:
                console.print(
                    "[yellow]Cache disabled — cannot determine deleted ROMs "
                    "without full sync.[/yellow]"
                )
            raise SystemExit(EXIT_OK)

        cached_id_set = bifrost_cache.get_rom_id_set()
        if cached_id_set is None:
            if not quiet:
                console.print(
                    "[yellow]No cached ROM ID set found. "
                    "Run bifrost sync --apply first to establish a baseline.[/yellow]"
                )
            raise SystemExit(EXIT_OK)

        try:
            with RommApiClient(
                config, timeout_seconds=config.romm.timeout_seconds, no_cache=True
            ) as client:
                server_ids = client.list_rom_identifiers()
                server_id_set = set(server_ids)
                deleted_ids = cached_id_set - server_id_set

                if not deleted_ids:
                    bifrost_cache.update_rom_id_set(server_ids)
                    if not quiet:
                        console.print(
                            f"[green]Stale check: no deleted ROMs detected "
                            f"({len(server_id_set)} IDs in RomM).[/green]"
                        )
                    raise SystemExit(EXIT_OK)

                cached_roms_raw = bifrost_cache.get_stale("roms")
                if not cached_roms_raw:
                    if not quiet:
                        console.print(
                            "[yellow]Stale check: deleted ROMs detected but ROM cache is empty "
                            "— cannot resolve symlink paths. Run bifrost sync --apply.[/yellow]"
                        )
                    raise SystemExit(EXIT_OK)

                platforms = client.list_platforms()
                platform_slug_by_id = {p.id: p.fs_slug for p in platforms if p.fs_slug}
                remove_ops = plan_stale_removals_from_deleted_ids(
                    config, deleted_ids, cached_roms_raw, platform_slug_by_id
                )

        except AuthenticationError as exc:
            console.print(f"[red]Authentication error:[/red] {exc}")
            raise SystemExit(EXIT_AUTH_ERROR) from exc
        except (NetworkError, ApiError) as exc:
            if not quiet:
                console.print(f"[red]API error:[/red] {exc}")
            raise SystemExit(EXIT_API_ERROR) from exc

        removed = 0
        for op in remove_ops:
            result = apply_remove_operation(op)
            if result.action == "remove":
                removed += 1

        bifrost_cache.update_rom_id_set(server_ids)

        if not quiet:
            console.print(
                f"[green]Stale check complete:[/green] "
                f"{removed} stale ROM symlink(s) removed "
                f"({len(deleted_ids)} deleted ROM(s) detected)."
            )
        raise SystemExit(EXIT_OK)

    # ------------------------------------------------------------------
    # --incremental path: apply only delta ROMs since last sync
    # ------------------------------------------------------------------
    if incremental:
        last_applied = bifrost_cache.get_last_applied() if bifrost_cache else None

        if last_applied is None:
            if not quiet:
                console.print(
                    "[yellow]No prior sync timestamp — falling back to full sync.[/yellow]"
                )
            # fall through to full sync below

        else:
            # NAS check: required before creating symlinks
            if apply:
                _abort_on_preflight(run_nas_check(config), console)
                _abort_on_preflight(run_sync_preflight(config), console)

            try:
                with RommApiClient(
                    config, timeout_seconds=config.romm.timeout_seconds, no_cache=no_cache
                ) as client:
                    delta_raw = client.list_roms_delta_raw(last_applied)

                    if not delta_raw:
                        if not quiet:
                            console.print(
                                f"[green]Incremental sync: no changes since "
                                f"{last_applied.isoformat(timespec='seconds')}.[/green]"
                            )
                        if bifrost_cache and apply:
                            bifrost_cache.set_last_applied()
                        raise SystemExit(EXIT_OK)

                    delta_roms = [RomSummary.model_validate(item) for item in delta_raw]
                    ops = plan_incremental_symlink_ops(config, client, delta_roms)
                    # ROMs whose link names changed (e.g. promoted to a folder) leave dead links.
                    ops_with_cleanup: list[Any] = [*ops, *plan_broken_link_cleanup(config, ops)]
                    ops = ops_with_cleanup

            except AuthenticationError as exc:
                console.print(f"[red]Authentication error:[/red] {exc}")
                raise SystemExit(EXIT_AUTH_ERROR) from exc
            except (NetworkError, ApiError) as exc:
                if not quiet:
                    console.print(f"[red]API error:[/red] {exc}")
                raise SystemExit(EXIT_API_ERROR) from exc

            workers = config.sync.parallel_workers
            results: list[Any]
            if apply:
                results = _sync_apply_ops(ops, workers, console, quiet)
                if bifrost_cache:
                    existing = bifrost_cache.get_stale("roms")
                    if existing is not None:
                        try:
                            bifrost_cache.set(
                                "roms", merge_by_id(existing, delta_raw), full_fetch=False
                            )
                        except OSError:
                            pass
                    bifrost_cache.set_last_applied()
                # incremental gamelist patch (best-effort, non-fatal)
                try:
                    with RommApiClient(
                        config, timeout_seconds=config.romm.timeout_seconds, no_cache=no_cache
                    ) as gl_client:
                        apply_gamelist_delta(config, gl_client, delta_raw)
                except Exception as exc:  # noqa: BLE001
                    logging.getLogger(__name__).warning(
                        "incremental gamelist update failed: %s", exc
                    )
            else:
                link_ops = [op for op in ops if not isinstance(op, RemoveSymlinkOperation)]
                results = evaluate_operations(link_ops, workers=workers)
                results += [
                    evaluate_remove_operation(op)
                    for op in ops
                    if isinstance(op, RemoveSymlinkOperation)
                ]

            if not quiet:
                counts = _print_sync_summary(results, "incremental", console)
                if not apply:
                    console.print(
                        "[cyan]Dry-run mode — re-run with --apply to execute.[/cyan]"
                    )
                if apply and counts.get("error", 0):
                    console.print("[yellow]Apply completed with errors.[/yellow]")
                    raise SystemExit(EXIT_CONFIG_ERROR)
            elif apply and any(r.action == "error" for r in results):
                raise SystemExit(EXIT_CONFIG_ERROR)

            raise SystemExit(EXIT_OK)

    # ------------------------------------------------------------------
    # Full sync path (default)
    # ------------------------------------------------------------------

    # NAS check runs in both dry-run and --apply: a down NAS makes the plan meaningless.
    _abort_on_preflight(run_nas_check(config), console)

    if apply:
        _abort_on_preflight(run_sync_preflight(config), console)

    try:
        with RommApiClient(
            config, timeout_seconds=config.romm.timeout_seconds, no_cache=no_cache
        ) as client:
            ops = plan_symlink_operations(config, client)
            m3u_ops = plan_m3u_operations(config, client)
            platforms = client.list_platforms()
    except AuthenticationError as exc:
        console.print(f"[red]Authentication error:[/red] {exc}")
        raise SystemExit(EXIT_AUTH_ERROR) from exc
    except (NetworkError, ApiError) as exc:
        console.print(f"[red]API error:[/red] {exc}")
        raise SystemExit(EXIT_API_ERROR) from exc

    remove_ops = plan_stale_removals(config, ops)
    nas_root = Path(config.nas.library_path).expanduser()

    orphans = find_orphan_platform_folders(config, platforms)
    safe_orphans = [o for o in orphans if o.safe]
    unsafe_orphans = [o for o in orphans if not o.safe]
    if orphans and not quiet:
        console.print(
            f"[yellow]{len(orphans)} orphan platform folder(s) found "
            "(no matching RomM platform).[/yellow]"
        )
        for o in unsafe_orphans:
            console.print(f"  [dim]{o.path} — kept, {o.reason}[/dim]")

    should_prune = config.sync.prune_orphan_platforms or prune_orphans
    to_remove: list[OrphanRemovalOperation] = []
    if safe_orphans and should_prune:
        strategy = config.sync.orphan_platform_strategy
        if strategy == "skip":
            pass
        elif not apply:
            # Dry-run: preview what would happen, never prompt for a decision.
            to_remove = [OrphanRemovalOperation(destination=o.path) for o in safe_orphans]
        elif strategy == "remove":
            to_remove = [OrphanRemovalOperation(destination=o.path) for o in safe_orphans]
        elif interactive:  # strategy == "ask" (or unrecognized -> safest, treat as ask)
            for o in safe_orphans:
                if confirm(
                    f"  Remove orphan platform folder [bold]{o.path}[/bold]?", default=False
                ):
                    to_remove.append(OrphanRemovalOperation(destination=o.path))
        else:
            _sync_log.info(
                "orphan platform folder(s) left in place (headless, strategy=ask): %s",
                [str(o.path) for o in safe_orphans],
            )

    # Unsafe orphans (contain real files beyond known EmuDeck scaffolding) are never
    # removed automatically, regardless of strategy. Interactively, review contents
    # and let the user explicitly override on a per-folder basis.
    if unsafe_orphans and should_prune and apply:
        if interactive:
            for o in unsafe_orphans:
                contents = list_orphan_folder_contents(o.path, nas_root)
                preview = ", ".join(contents[:5])
                if len(contents) > 5:
                    preview += f", … (+{len(contents) - 5} more)"
                if confirm(
                    f"  Orphan folder [bold]{o.path}[/bold] contains real content "
                    f"({preview}). Remove anyway?",
                    default=False,
                ):
                    to_remove.append(OrphanRemovalOperation(destination=o.path, force=True))
        else:
            _sync_log.info(
                "%d orphan platform folder(s) contain real files and require manual "
                "review (headless): %s",
                len(unsafe_orphans),
                [str(o.path) for o in unsafe_orphans],
            )

    all_ops: list[Any] = list(ops) + list(m3u_ops) + list(remove_ops) + list(to_remove)

    workers = config.sync.parallel_workers
    if apply:
        results = _sync_apply_ops(all_ops, workers, console, quiet, nas_root=nas_root)
        if bifrost_cache:
            bifrost_cache.set_last_applied()
        mode_label = "apply"
    else:
        sym_ops = [
            op
            for op in all_ops
            if not isinstance(op, (M3uOperation, RemoveSymlinkOperation, OrphanRemovalOperation))
        ]
        sym_results = iter(evaluate_operations(sym_ops, workers=workers))
        results = []
        for op in all_ops:
            if isinstance(op, M3uOperation):
                results.append(evaluate_m3u_operation(op))
            elif isinstance(op, RemoveSymlinkOperation):
                results.append(evaluate_remove_operation(op))
            elif isinstance(op, OrphanRemovalOperation):
                results.append(evaluate_orphan_removal(op))
            else:
                results.append(next(sym_results))
        mode_label = "dry-run"

    if not quiet:
        counts = _print_sync_summary(results, mode_label, console)
        if not apply:
            console.print(
                "[cyan]Dry-run mode: no filesystem changes were made. "
                "Re-run with --apply to execute.[/cyan]"
            )
            if safe_orphans:
                console.print(
                    f"[cyan]{len(safe_orphans)} orphan platform folder(s) can be pruned — "
                    "run `bifrost sync --apply --prune-orphans` if desired.[/cyan]"
                )
            if unsafe_orphans:
                console.print(
                    f"[cyan]{len(unsafe_orphans)} orphan platform folder(s) contain real "
                    "files — re-run interactively with `bifrost sync --apply "
                    "--prune-orphans` to review and optionally remove them.[/cyan]"
                )
        if apply and counts.get("error", 0):
            console.print(
                "[yellow]Apply completed with filesystem errors. "
                "Check paths/permissions and re-run sync --apply.[/yellow]"
            )
            raise SystemExit(EXIT_CONFIG_ERROR)
    elif apply and any(r.action == "error" for r in results):
        raise SystemExit(EXIT_CONFIG_ERROR)

    raise SystemExit(EXIT_OK)


@save_group.command(name="sync", help="Preview RomM save sync negotiation from local save files.")
@config_path_option
@click.option(
    "--device-id",
    type=str,
    default=None,
    help="Override RomM device_id for sync negotiation.",
)
@click.option(
    "--apply",
    is_flag=True,
    help="Execute selected sync operations. Without this flag, command runs in preview mode.",
)
@click.option(
    "--only-file",
    "only_files",
    multiple=True,
    type=str,
    help="Filter sync to one or more file names/path fragments.",
)
@no_cache_option
@click.option(
    "--on-event",
    "on_event",
    type=click.Choice(
        ["startup", "game-start", "game-end", "quit", "poweroff", "reboot", "suspend"]
    ),
    default=None,
    help="Run as ES-DE event hook; constrains direction and enables fail-open behavior.",
)
@click.option(
    "--rom-path",
    "rom_path",
    type=str,
    default=None,
    help="Scope sync to this ROM file (ES-DE $1 argument; stem used as file filter).",
)
@click.option(
    "--timeout",
    "timeout_seconds",
    type=click.IntRange(min=1),
    default=None,
    help="Hard timeout in seconds; exits 0 on expiry (fail-open, for ES-DE event hooks).",
)
@click.option(
    "--resync",
    is_flag=True,
    help=(
        "Force a full local-vs-server reconciliation, bypassing the server's stateful "
        "negotiate. Use to recover a save deleted locally that the server still thinks "
        "this device has synced."
    ),
)
def save_sync(
    config_path: Path | None,
    device_id: str | None,
    apply: bool,
    only_files: tuple[str, ...],
    no_cache: bool,
    on_event: str | None,
    rom_path: str | None,
    timeout_seconds: int | None,
    resync: bool,
) -> None:
    """Scan local saves and preview the RomM sync negotiation."""

    # ES-DE backslash-escapes shell-special characters (spaces, parens, ...) in the
    # $1 it hands to custom event scripts, expecting an unquoted shell context. Our
    # hook scripts pass "$1" quoted, so those backslashes survive literally and break
    # every downstream stem/filename match (rom_id resolution, file filters).
    if rom_path:
        rom_path = re.sub(r"\\(.)", r"\1", rom_path)

    console = make_console()
    setup_file_logging()
    _cli_log = logging.getLogger("bifrost.cli.save_sync")

    config, resolved_path = load_config_or_exit(console, config_path)

    if apply:
        _abort_on_preflight(run_save_preflight(config), console)

    interactive = is_interactive()
    _cli_log.info(
        "save sync started: apply=%s interactive=%s filters=%s on_event=%s",
        apply,
        interactive,
        list(only_files),
        on_event,
    )

    # Record ES-DE play session timestamps (fail-open: never block game launch)
    session_start = None
    if on_event in {"game-start", "game-end"} and rom_path:
        try:
            from bifrost.play_sessions import (
                record_game_end,
                record_game_start,
                session_start_time,
            )

            if on_event == "game-start":
                record_game_start(rom_path)
            else:
                session_start = session_start_time(rom_path)
                record_game_end(rom_path)
        except Exception as _ps_exc:  # noqa: BLE001
            _cli_log.debug("play session record failed (ignored): %s", _ps_exc)

    # Merge --rom-path stem into file filters
    effective_filters: list[str] = list(only_files)
    if rom_path:
        rom_stem = Path(rom_path).stem
        if rom_stem and rom_stem not in effective_filters:
            effective_filters.append(rom_stem)

    # Hard timeout via SIGALRM — fail-open on expiry
    _timeout_active = timeout_seconds is not None
    _prev_alarm_handler: Any = None
    if _timeout_active:
        def _alarm_handler(signum: int, frame: Any) -> None:
            raise TimeoutError()
        _prev_alarm_handler = signal.signal(signal.SIGALRM, _alarm_handler)
        signal.alarm(timeout_seconds)  # type: ignore[arg-type]

    try:
        try:
            with RommApiClient(
                config, timeout_seconds=config.romm.timeout_seconds, no_cache=no_cache
            ) as client:
                # API-level preflight: device enrolled + negotiate capability
                # Skipped in hook mode (adds latency; timeout + fail-open cover it)
                if apply and on_event is None:
                    _abort_on_preflight(run_save_api_preflight(config, client), console)

                if on_event in _ESDE_EVENT_UPLOAD_ONLY:
                    clear_playing(client, (device_id or config.romm.device_id).strip())

                preview = build_save_sync_preview(
                    config,
                    client,
                    device_id=device_id,
                    file_filters=effective_filters if effective_filters else None,
                    force_resync=resync,
                    session_start=session_start,
                )

                if on_event == "game-start":
                    announced = announce_playing(
                        client,
                        (device_id or config.romm.device_id).strip(),
                        effective_filters,
                        list(preview.rom_index.values()),
                        rom_path,
                    )
                    if announced is not None:
                        start_keepalive(announced, resolved_path)

                # Event-based direction filtering
                if on_event in _ESDE_EVENT_DOWNLOAD_ONLY:
                    _allowed_actions: frozenset[str] | None = frozenset({"download", "conflict"})
                    _event_conflict_res: str | None = "download"
                elif on_event in _ESDE_EVENT_UPLOAD_ONLY:
                    _allowed_actions = frozenset({"upload", "conflict"})
                    _event_conflict_res = "upload"
                else:
                    _allowed_actions = None
                    _event_conflict_res = None

                if _allowed_actions is not None:
                    preview = dataclasses.replace(
                        preview,
                        operations=[
                            op for op in preview.operations if op.action in _allowed_actions
                        ],
                    )

                # Conflict resolution: event-based auto-resolve or interactive
                conflict_overrides: dict[str, str] = {}
                if _event_conflict_res is not None:
                    conflict_overrides = {
                        op.file_name: _event_conflict_res
                        for op in preview.operations
                        if op.action == "conflict"
                    }
                elif apply and interactive and config.sync.conflict_strategy == "ask":
                    conflict_ops = [op for op in preview.operations if op.action == "conflict"]
                    if conflict_ops:
                        console.print(
                            f"[yellow]{len(conflict_ops)} conflict(s) require resolution:[/yellow]"
                        )
                    for op in conflict_ops:
                        console.print(
                            f"  [bold]{op.file_name}[/bold] (rom_id={op.rom_id}): {op.reason}"
                        )
                        choice = ask(
                            "  Resolve as [u]pload (local wins),"
                            " [d]ownload (server wins), or [s]kip?",
                            choices=["u", "d", "s"],
                            default="u",
                        )
                        conflict_overrides[op.file_name] = {
                            "u": "upload",
                            "d": "download",
                            "s": "skip",
                        }[choice]

                execution = None
                if apply:
                    try:
                        with save_sync_lock():
                            execution = execute_save_sync_preview(
                                config,
                                client,
                                preview,
                                file_filters=effective_filters if effective_filters else None,
                                is_interactive=interactive,
                                conflict_overrides=conflict_overrides or None,
                            )
                    except SaveSyncLockError as exc:
                        if on_event is not None:
                            _cli_log.info(
                                "save sync already running; skipping hook (%s)", on_event
                            )
                            raise SystemExit(EXIT_OK) from exc
                        _cli_log.error("lock error: %s", exc)
                        console.print(f"[red]Save sync already running:[/red] {exc}")
                        raise SystemExit(EXIT_CONFIG_ERROR) from exc
        except AuthenticationError as exc:
            _cli_log.error("authentication error: %s", exc)
            console.print(f"[red]Authentication error:[/red] {exc}")
            raise SystemExit(EXIT_AUTH_ERROR) from exc
        except ConfigError as exc:
            _cli_log.error("config error: %s", exc)
            console.print(f"[red]Configuration error:[/red] {exc}")
            raise SystemExit(EXIT_CONFIG_ERROR) from exc
        except (NetworkError, ApiError) as exc:
            _cli_log.error("api/network error: %s", exc)
            console.print(f"[red]API error:[/red] {exc}")
            raise SystemExit(EXIT_API_ERROR) from exc

    except TimeoutError:
        _cli_log.warning(
            "save sync timed out after %ds (on_event=%s); fail-open exit 0",
            timeout_seconds,
            on_event,
        )
        raise SystemExit(EXIT_OK) from None

    finally:
        if _timeout_active:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, _prev_alarm_handler)

    selected_operations = preview.operations
    if effective_filters:
        lowered_filters = [item.lower() for item in effective_filters]
        selected_operations = [
            op
            for op in preview.operations
            if any(fragment in op.file_name.lower() for fragment in lowered_filters)
        ]

    conflict_count = sum(1 for op in selected_operations if op.action == "conflict")
    summary = ReportTable(title="Bifrost Save Sync (preview)")
    summary.add_column("Metric")
    summary.add_column("Value")
    summary.add_row("Config file", str(resolved_path))
    summary.add_row("Device ID", preview.device_id)
    summary.add_row("Files scanned", str(preview.scanned_files))
    summary.add_row("Files mapped", str(preview.mapped_files))
    summary.add_row("Files skipped", str(preview.skipped_files))
    summary.add_row("Negotiated session", str(preview.session_id or "-"))
    summary.add_row("Operations", str(len(selected_operations)))
    if conflict_count:
        summary.add_row("Conflicts", str(conflict_count))
    if effective_filters:
        summary.add_row("File filter", ", ".join(effective_filters))
    if on_event:
        summary.add_row("Event", on_event)
    if resync:
        summary.add_row("Mode", "forced resync (server negotiate bypassed)")
    console.print(summary)

    operations_table = ReportTable(title="Sync Operations")
    operations_table.add_column("Action")
    operations_table.add_column("ROM")
    operations_table.add_column("Save")
    operations_table.add_column("Reason")
    _SAVE_ACTION_PRIORITY = {"conflict": 0, "download": 1, "upload": 2, "skip": 3}
    for operation in sorted(
        selected_operations, key=lambda o: _SAVE_ACTION_PRIORITY.get(o.action, 9)
    )[:row_limit()]:
        operations_table.add_row(
            operation.action,
            str(operation.rom_id),
            escape(operation.file_name),
            escape(operation.reason),
        )

    if selected_operations:
        console.print(operations_table)
        if row_limit() is not None and len(selected_operations) > 25:
            console.print("[yellow]Showing first 25 operations only.[/yellow]")

    if preview.skipped_paths:
        skipped = ReportTable(title="Unmapped Local Saves")
        skipped.add_column("Path")
        for path in preview.skipped_paths[:row_limit()]:
            skipped.add_row(escape(str(path)))
        console.print(skipped)
        if row_limit() is not None and len(preview.skipped_paths) > 25:
            console.print("[yellow]Showing first 25 unmapped saves only.[/yellow]")

    if preview.cross_core_warnings:
        console.print("[yellow]Cross-core save notices:[/yellow]")
        for notice in preview.cross_core_warnings[:row_limit()]:
            console.print(f"  [yellow]![/yellow] {notice}")
        if row_limit() is not None and len(preview.cross_core_warnings) > 25:
            console.print("[yellow]Showing first 25 notices only.[/yellow]")

    if apply and execution is not None:
        result_table = ReportTable(title="Save Sync Execution")
        result_table.add_column("Metric")
        result_table.add_column("Value")
        result_table.add_row("Executed", str(execution.executed))
        result_table.add_row("Failed", str(execution.failed))
        result_table.add_row("Skipped", str(execution.skipped))
        console.print(result_table)

        details = ReportTable(title="Execution Details")
        details.add_column("Action")
        details.add_column("Save")
        details.add_column("Result")
        for action, file_name, result in execution.details[:row_limit()]:
            details.add_row(action, escape(file_name), escape(result))
        if execution.details:
            console.print(details)
            if row_limit() is not None and len(execution.details) > 25:
                console.print("[yellow]Showing first 25 execution rows only.[/yellow]")

        _cli_log.info(
            "save sync completed: executed=%d failed=%d skipped=%d",
            execution.executed,
            execution.failed,
            execution.skipped,
        )
    else:
        console.print(
            "[cyan]Preview only: no save files were uploaded or downloaded in this tranche.[/cyan]"
        )

    if apply and on_event in (None, "startup"):
        refresh_avatar(resolved_path, config.profile)  # downloads only when RomM's copy changed
        revoked, owed = pay_owed(resolved_path)  # logins of removed users still to revoke
        if revoked or owed:
            _cli_log.info("revocations of removed users: %d done, %d still owed", revoked, owed)
        # Other users' parked saves go out with their own login; never blocks this run.
        for owner, outcome in flush_pending(resolved_path, skip=config.profile).items():
            if isinstance(outcome, str):
                _cli_log.warning("queued saves of '%s' not sent: %s", owner, outcome)
            else:
                _cli_log.info(
                    "queued saves of '%s': %d sent, %d cleared, %d remaining",
                    owner,
                    outcome.sent,
                    outcome.cleared,
                    outcome.remaining,
                )

    if apply and execution is not None and execution.failed > 0:
        raise SystemExit(EXIT_API_ERROR)

    raise SystemExit(EXIT_OK)


@save_group.command(
    name="untrack",
    help="Stop syncing a save to this device (RomM will no longer push/pull it here).",
)
@click.argument("save_id", type=int)
@config_path_option
@click.option(
    "--device-id",
    type=str,
    default=None,
    help="Override RomM device_id (default: the enrolled device_id in config).",
)
def save_untrack(save_id: int, config_path: Path | None, device_id: str | None) -> None:
    """Mark a save as untracked for this device via POST /api/saves/{id}/untrack."""

    console = make_console()
    config, _resolved_path = load_config_or_exit(console, config_path)

    resolved_device_id = (device_id or config.romm.device_id).strip()
    if not resolved_device_id:
        console.print(
            "[red]No device_id configured or provided.[/red] Run 'bifrost device-enroll' "
            "first or pass --device-id."
        )
        raise SystemExit(EXIT_CONFIG_ERROR)

    with (
        api_errors(console),
        RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client,
    ):
        client.untrack_save(save_id, resolved_device_id)

    console.print(
        f"[green]Save {save_id} untracked for device {resolved_device_id}.[/green] "
        "It will no longer be synced to this device."
    )
    raise SystemExit(EXIT_OK)


def _enroll_device(
    console: Console,
    config: AppConfig,
    resolved_path: Path,
    *,
    replace: bool,
    name: str | None,
    platform: str | None,
    client_name: str | None,
    client_version: str | None,
    hostname: str | None,
    allow_duplicate: bool,
    allow_existing: bool,
    reset_syncs: bool,
) -> AppConfig:
    """Register this machine in RomM, persist the returned device ID, and return updated config."""

    if config.romm.device_id and not replace:
        console.print(
            "[yellow]Existing device_id found in config.[/yellow] Use --replace to re-enroll."
        )
        raise SystemExit(EXIT_CONFIG_ERROR)

    hostname_value = (hostname or sys_platform.node() or "bifrost").strip()
    device_name_value = (
        name or _ask_text("Device name", f"Bifrost on {hostname_value}")
    ).strip()
    platform_value = (
        platform or _ask_text("Device platform", sys_platform.system().lower())
    ).strip()
    client_value = (client_name or _ask_text("Client name", "bifrost")).strip()
    client_version_value = (
        client_version or _ask_text("Client version", _bifrost_version)
    ).strip()
    hostname_reported = (hostname or _ask_text("Hostname", hostname_value)).strip()

    mac_address_value = _get_mac_address()
    existing_device_id = config.romm.device_id  # non-empty only if previously enrolled

    try:
        with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
            response = client.register_device(
                DeviceCreatePayload(
                    name=device_name_value,
                    platform=platform_value,
                    client=client_value,
                    client_version=client_version_value,
                    hostname=hostname_reported,
                    mac_address=mac_address_value,
                    sync_mode="api",
                    allow_existing=allow_existing,
                    allow_duplicate=allow_duplicate,
                    reset_syncs=reset_syncs,
                )
            )
            # POST with allow_existing returns the existing device without updating its fields.
            # If the config already had this device_id, the device pre-existed → PUT to sync.
            if existing_device_id and existing_device_id == response.device_id:
                client.update_device(
                    response.device_id,
                    DeviceUpdatePayload(
                        name=device_name_value,
                        platform=platform_value,
                        client=client_value,
                        client_version=client_version_value,
                        hostname=hostname_reported,
                        mac_address=mac_address_value,
                        sync_mode="api",
                    ),
                )
    except AuthenticationError as exc:
        console.print(f"[red]Authentication error:[/red] {exc}")
        raise SystemExit(EXIT_AUTH_ERROR) from exc
    except (NetworkError, ApiError) as exc:
        console.print(f"[red]API error:[/red] {exc}")
        raise SystemExit(EXIT_API_ERROR) from exc

    updated_config = config.model_copy(
        update={
            "romm": config.romm.model_copy(update={"device_id": response.device_id}),
        }
    )
    if config.profile != DEFAULT_PROFILE:
        # The device belongs to the active user profile, not to config.toml.
        save_profile(
            resolved_path,
            config.profile,
            ProfileCredentials(config.romm.client_token, response.device_id),
        )
    else:
        save_config(updated_config, resolved_path)

    table = ReportTable(title="Bifrost Device Enrollment")
    table.add_column("Field")
    table.add_column("Value")
    table.add_row("Config file", str(resolved_path))
    table.add_row("Device ID", response.device_id)
    table.add_row("Device name", device_name_value)
    table.add_row("Platform", platform_value)
    table.add_row("Client", client_value)
    table.add_row("Version", client_version_value)
    table.add_row("Hostname", hostname_reported)
    table.add_row("Sync mode", "api")
    console.print(table)
    console.print("[green]Device enrollment saved to config.[/green]")
    return updated_config


@main.command(name="device-enroll", help="Register this machine in RomM and store its device_id.")
@config_path_option
@click.option(
    "--name",
    type=str,
    default=None,
    help="Device display name shown in RomM.",
)
@click.option(
    "--platform",
    type=str,
    default=None,
    help="Device platform label (for example linux).",
)
@click.option(
    "--client",
    "client_name",
    type=str,
    default=None,
    help="Client name reported to RomM.",
)
@click.option(
    "--client-version",
    type=str,
    default=None,
    help="Client version reported to RomM.",
)
@click.option(
    "--hostname",
    type=str,
    default=None,
    help="Hostname reported to RomM.",
)
@click.option(
    "--allow-duplicate/--no-allow-duplicate",
    default=False,
    help="Allow registering a duplicate device entry.",
)
@click.option(
    "--allow-existing/--no-allow-existing",
    default=True,
    help="Allow enrolling even if a device with similar identity already exists.",
)
@click.option(
    "--reset-syncs",
    is_flag=True,
    help="Reset sync history for the enrolled device.",
)
@click.option(
    "--replace",
    is_flag=True,
    help="Replace an existing romm.device_id in the config.",
)
def device_enroll(
    config_path: Path | None,
    name: str | None,
    platform: str | None,
    client_name: str | None,
    client_version: str | None,
    hostname: str | None,
    allow_duplicate: bool,
    allow_existing: bool,
    reset_syncs: bool,
    replace: bool,
) -> None:
    """Register this machine in RomM and persist the returned device ID."""

    console = make_console()
    config, resolved_path = load_config_or_exit(console, config_path)

    _enroll_device(
        console,
        config,
        resolved_path,
        replace=replace,
        name=name,
        platform=platform,
        client_name=client_name,
        client_version=client_version,
        hostname=hostname,
        allow_duplicate=allow_duplicate,
        allow_existing=allow_existing,
        reset_syncs=reset_syncs,
    )
    raise SystemExit(EXIT_OK)


@main.command(help="Configure RomM URL and Client Token for Bifrost.")
@click.option(
    "--url",
    "romm_url",
    type=str,
    default=None,
    help="RomM base URL, for example http://192.168.1.10:8080",
)
@click.option(
    "--token",
    "client_token",
    type=str,
    default=None,
    help="RomM Client API Token (rmm_...).",
)
@click.option(
    "--pair",
    is_flag=True,
    help="Use Device Pairing flow (exchange 8-digit code for a token).",
)
@click.option(
    "--pair-code",
    type=str,
    default=None,
    help="8-digit Device Pairing code from RomM UI.",
)
@click.option(
    "--device-auth",
    is_flag=True,
    help="Authorize this device from the RomM web UI (link or QR code); also enrolls it.",
)
@click.option(
    "--profile",
    "profile_name",
    type=str,
    default=None,
    help="Store this login as a user profile with this name (default: the RomM username).",
)
@config_path_option
@click.option(
    "--skip-verify",
    is_flag=True,
    help="Skip API heartbeat verification before saving config.",
)
@click.option(
    "--configure-paths",
    is_flag=True,
    help="Prompt for NAS/ES-DE/EmuDeck path settings during setup.",
)
@click.option("--nas-library-path", type=str, default=None, help="NAS RomM library root path.")
@click.option("--nas-resources-path", type=str, default=None, help="NAS RomM resources root path.")
@click.option("--esde-roms-path", type=str, default=None, help="ES-DE ROMs destination path.")
@click.option("--esde-gamelists-path", type=str, default=None, help="ES-DE gamelists path.")
@click.option(
    "--esde-custom-systems-path", type=str, default=None, help="ES-DE custom_systems path."
)
@click.option("--emudeck-bios-path", type=str, default=None, help="EmuDeck BIOS destination path.")
@click.option(
    "--emudeck-media-path",
    type=str,
    default=None,
    help="EmuDeck media destination path for asset symlinks.",
)
@click.option("--emudeck-saves-path", type=str, default=None, help="EmuDeck saves root path.")
@click.option(
    "--enroll-device",
    is_flag=True,
    help="Also enroll this device with RomM after saving config (needed for save sync).",
)
def setup(
    romm_url: str | None,
    client_token: str | None,
    pair: bool,
    pair_code: str | None,
    device_auth: bool,
    profile_name: str | None,
    config_path: Path | None,
    skip_verify: bool,
    configure_paths: bool,
    nas_library_path: str | None,
    nas_resources_path: str | None,
    esde_roms_path: str | None,
    esde_gamelists_path: str | None,
    esde_custom_systems_path: str | None,
    emudeck_bios_path: str | None,
    emudeck_media_path: str | None,
    emudeck_saves_path: str | None,
    enroll_device: bool,
) -> None:
    """Run setup using wizard defaults or CLI options."""

    console = make_console()
    resolved_path = config_path or default_config_path()

    existing_config: AppConfig | None = None
    if resolved_path.exists():
        try:
            existing_config = load_config(resolved_path)
        except ConfigError:
            console.print(
                "[yellow]Warning:[/yellow] Existing config could not be loaded. "
                "Path values will use defaults unless provided now."
            )

    use_interactive_wizard = not any(
        [
            romm_url,
            client_token,
            pair,
            pair_code,
            device_auth,
            profile_name,
            configure_paths,
            nas_library_path,
            nas_resources_path,
            esde_roms_path,
            esde_gamelists_path,
            esde_custom_systems_path,
            emudeck_bios_path,
            emudeck_media_path,
            emudeck_saves_path,
            skip_verify,
            enroll_device,
        ]
    )

    base_config = _resolve_interactive_base_config(existing_config)
    default_url = base_config.romm.url or "http://localhost:8080"

    if use_interactive_wizard:
        console.print("[bold cyan]Bifrost Setup[/bold cyan]")
        url_value = ask("RomM URL", default=default_url).strip().rstrip("/")

        authorized: DeviceAuthResult | None = None
        if confirm("Authorize this device from the RomM web UI (link or QR code)", default=False):
            authorized = _authorize_device(console, url_value)
            token_value = authorized.access_token
        use_pairing = authorized is None and confirm("Use Device Pairing code", default=False)
        if authorized is not None:
            pass
        elif use_pairing:
            code_value = ask("RomM Pairing Code (8 digits)").strip()
            if not PAIRING_CODE_PATTERN.fullmatch(code_value):
                console.print(
                    "[red]Configuration error:[/red] Pairing code must be 8 alphanumeric"
                    " characters, optionally formatted with a hyphen (AAAA-BBBB)."
                )
                raise SystemExit(EXIT_CONFIG_ERROR)
            normalized_code = code_value.replace("-", "").upper()
            try:
                token_value = exchange_pairing_code(url_value, normalized_code)
            except (NetworkError, ApiError) as exc:
                console.print(f"[red]API error:[/red] {exc}")
                raise SystemExit(EXIT_API_ERROR) from exc
            console.print("[green]Pairing exchange completed.[/green]")
        else:
            existing_token = (
                existing_config.file_romm.client_token if existing_config is not None else ""
            )
            keep_existing_token = bool(existing_token) and confirm(
                "Keep existing RomM Client Token",
                default=True,
            )
            if keep_existing_token:
                token_value = existing_token
            else:
                token_value = ask("RomM Client Token", password=True).strip()

        should_prompt_paths = confirm(
            "Update NAS/ES-DE/EmuDeck paths",
            default=existing_config is None,
        )
        resolved_paths = _resolve_setup_paths(
            base_config, prompt=should_prompt_paths, flag_values={}
        )

        save_sync_enabled_value = confirm(
            "Configure save sync with RomM",
            default=base_config.sync.save_sync_enabled,
        )
    else:
        url_value = (romm_url or _ask_text("RomM URL", default_url)).strip().rstrip("/")

        if pair and client_token:
            console.print("[red]Configuration error:[/red] Use either --pair or --token, not both.")
            raise SystemExit(EXIT_CONFIG_ERROR)

        if device_auth and (pair or client_token):
            console.print(
                "[red]Configuration error:[/red] --device-auth cannot be combined with "
                "--pair or --token."
            )
            raise SystemExit(EXIT_CONFIG_ERROR)

        if not pair and pair_code:
            console.print("[red]Configuration error:[/red] --pair-code requires --pair.")
            raise SystemExit(EXIT_CONFIG_ERROR)

        authorized = _authorize_device(console, url_value) if device_auth else None
        if authorized is not None:
            token_value = authorized.access_token
        elif pair:
            code_value = (pair_code or ask("RomM Pairing Code (8 digits)")).strip()
            if not PAIRING_CODE_PATTERN.fullmatch(code_value):
                console.print(
                    "[red]Configuration error:[/red] Pairing code must be 8 alphanumeric"
                    " characters, optionally formatted with a hyphen (AAAA-BBBB)."
                )
                raise SystemExit(EXIT_CONFIG_ERROR)
            normalized_code = code_value.replace("-", "").upper()
            try:
                token_value = exchange_pairing_code(url_value, normalized_code)
            except (NetworkError, ApiError) as exc:
                console.print(f"[red]API error:[/red] {exc}")
                raise SystemExit(EXIT_API_ERROR) from exc
            console.print("[green]Pairing exchange completed.[/green]")
        else:
            token_value = (
                client_token
                or ask(
                    "RomM Client Token",
                    password=True,
                )
            ).strip()

        resolved_paths = _resolve_setup_paths(
            base_config,
            prompt=configure_paths,
            flag_values={
                "nas_library": nas_library_path,
                "nas_resources": nas_resources_path,
                "esde_roms": esde_roms_path,
                "esde_gamelists": esde_gamelists_path,
                "esde_custom_systems": esde_custom_systems_path,
                "emudeck_bios": emudeck_bios_path,
                "emudeck_media": emudeck_media_path,
                "emudeck_saves": emudeck_saves_path,
            },
        )
        save_sync_enabled_value = base_config.sync.save_sync_enabled

    if not url_value:
        console.print("[red]Configuration error:[/red] RomM URL cannot be empty.")
        raise SystemExit(EXIT_CONFIG_ERROR)

    if not token_value.startswith("rmm_"):
        console.print("[red]Configuration error:[/red] RomM token must start with 'rmm_'.")
        raise SystemExit(EXIT_CONFIG_ERROR)

    config = AppConfig(
        romm=RommConfig(
            url=url_value,
            client_token=token_value,
            device_id=(
                authorized.device_id
                if authorized
                else base_config.file_romm.device_id
                if token_value == base_config.file_romm.client_token
                else ""
            ),
        ),
        nas=NasConfig(
            library_path=resolved_paths["nas_library"],
            resources_path=resolved_paths["nas_resources"],
            roms_subpath=base_config.nas.roms_subpath,
            bios_subpath=base_config.nas.bios_subpath,
        ),
        esde=EsdeConfig(
            roms_path=resolved_paths["esde_roms"],
            gamelists_path=resolved_paths["esde_gamelists"],
            custom_systems_path=resolved_paths["esde_custom_systems"],
        ),
        emudeck=EmudeckConfig(
            bios_path=resolved_paths["emudeck_bios"],
            media_path=resolved_paths["emudeck_media"],
            saves_path=resolved_paths["emudeck_saves"],
        ),
        assets=base_config.assets,
        sync=SyncConfig(
            save_sync_enabled=save_sync_enabled_value,
            conflict_strategy=base_config.sync.conflict_strategy,
            direction=base_config.sync.direction,
            parallel_workers=base_config.sync.parallel_workers,
            slot=base_config.sync.slot,
        ),
        output=base_config.output,
    )

    if not skip_verify:
        try:
            with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
                heartbeat = client.heartbeat()
        except AuthenticationError as exc:
            console.print(f"[red]Authentication error:[/red] {exc}")
            raise SystemExit(EXIT_AUTH_ERROR) from exc
        except (NetworkError, ApiError) as exc:
            console.print(f"[red]API error:[/red] {exc}")
            raise SystemExit(EXIT_API_ERROR) from exc

        console.print(f"[green]Heartbeat verified:[/green] {heartbeat.summary}")
        chosen_profile = _choose_profile_name(
            console, config, profile_name, interactive=use_interactive_wizard
        )
    else:
        chosen_profile = profile_name

    if chosen_profile:
        # The login lives in the user's profile; config.toml keeps only shared settings.
        try:
            validate_name(chosen_profile)
            save_profile(
                resolved_path,
                chosen_profile,
                ProfileCredentials(
                    config.romm.client_token,
                    config.romm.device_id,
                    authorized.token_id if authorized else None,
                ),
            )
            set_active_profile(resolved_path, chosen_profile)
            set_default_profile(resolved_path, chosen_profile)
            refresh_avatar(resolved_path, chosen_profile, force=True)
        except ConfigError as exc:
            console.print(f"[red]Configuration error:[/red] {exc}")
            raise SystemExit(EXIT_CONFIG_ERROR) from exc
        config = config.model_copy(
            update={"romm": config.romm.model_copy(update={"client_token": "", "device_id": ""})}
        )

    save_path = save_config(config, resolved_path)
    console.print(f"[green]Configuration saved:[/green] {save_path}")
    if chosen_profile:
        console.print(f"[green]Logged in as profile '{chosen_profile}'.[/green]")
        config = load_config(resolved_path)

    if not config.romm.device_id:
        if use_interactive_wizard:
            should_enroll = confirm(
                "Enroll this device with RomM now (required for save sync)",
                default=True,
            )
        else:
            should_enroll = enroll_device

        if should_enroll:
            _enroll_device(
                console,
                config,
                resolved_path,
                replace=False,
                name=None,
                platform=None,
                client_name=None,
                client_version=None,
                hostname=None,
                allow_duplicate=False,
                allow_existing=True,
                reset_syncs=False,
            )

    raise SystemExit(EXIT_OK)


# ---------------------------------------------------------------------------
# save watch
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


@main.command(help="Run diagnostics: check paths, connectivity, and service health.")
@config_path_option
@click.option("--log", "write_log", is_flag=True, help="Also write the report to the log file.")
def doctor(config_path: Path | None, write_log: bool) -> None:
    import subprocess

    from bifrost.logging_setup import _log_dir, setup_file_logging

    console = make_console()
    resolved_path = config_path or default_config_path()
    has_errors = False

    if write_log:
        setup_file_logging()
    _log = logging.getLogger("bifrost.doctor")

    def _ok(label: str, detail: str = "") -> None:
        check_result(console, "ok", label, detail)
        if write_log:
            _log.info("doctor OK: %s %s", label, detail)

    def _warn(label: str, detail: str = "") -> None:
        check_result(console, "warn", label, detail)
        if write_log:
            _log.warning("doctor WARN: %s %s", label, detail)

    def _err(label: str, detail: str = "") -> None:
        nonlocal has_errors
        has_errors = True
        check_result(console, "error", label, detail)
        if write_log:
            _log.error("doctor ERR: %s %s", label, detail)

    console.print("\n[bold]Bifrost Doctor[/bold]")

    # ── 1. Config ────────────────────────────────────────────────────────
    section(console, "Config")
    try:
        config = load_config(resolved_path)
        _ok("Config file loaded", str(resolved_path))
    except ConfigError as exc:
        _err("Config file", str(exc))
        console.print("\n[red]Cannot continue without a valid config.[/red]")
        raise SystemExit(EXIT_CONFIG_ERROR) from exc

    # ── 2. NAS paths ─────────────────────────────────────────────────────
    section(console, "NAS paths")
    nas_lib = Path(config.nas.library_path).expanduser()
    nas_res = Path(config.nas.resources_path).expanduser()
    for label, path in [("NAS library", nas_lib), ("NAS resources", nas_res)]:
        if not path.exists():
            _err(label, f"not found: {path}")
        else:
            try:
                count = sum(1 for _ in path.iterdir())
                if count == 0:
                    _warn(label, f"exists but empty (dead mount?): {path}")
                else:
                    _ok(label, str(path))
            except PermissionError:
                _err(label, f"permission denied: {path}")

    # ── 3. Local paths ───────────────────────────────────────────────────
    section(console, "Local paths")
    local_paths: list[tuple[str, str]] = [
        ("ES-DE ROMs", config.esde.roms_path),
        ("ES-DE gamelists", config.esde.gamelists_path),
        ("BIOS", config.emudeck.bios_path),
        ("Saves", config.emudeck.saves_path),
        ("Media", config.emudeck.media_path),
    ]
    for label, raw in local_paths:
        p = Path(raw).expanduser()
        if p.exists():
            _ok(label, str(p))
        else:
            _warn(label, f"does not exist yet (will be created on first sync): {p}")

    # ── 3b. ES-DE extension filters ──────────────────────────────────────
    section(console, "ES-DE extension filters")
    from bifrost.esde_check import hidden_links

    hidden = hidden_links(config)
    if not hidden:
        _ok("All ROM links match their ES-DE system extensions")
    for system, names in hidden.items():
        sample = ", ".join(names[:3]) + (", ..." if len(names) > 3 else "")
        _warn(
            f"{system}: {len(names)} link(s) hidden by ES-DE",
            f"{sample}. Add their extensions to the system in es_systems.xml.",
        )

    # ── 3b. Users: queued saves and logins still to revoke ───────────────
    section(console, "Users")
    queued_by_user = {
        name: len(queued_files(outbox_root(resolved_path, name)))
        for name in selectable_profiles(resolved_path)
    }
    waiting = {name: count for name, count in queued_by_user.items() if count}
    if waiting:
        _warn(
            "Saves waiting to be sent",
            ", ".join(f"{name}: {count}" for name, count in waiting.items()),
        )
    else:
        _ok("No saves waiting in a user's queue")
    owed_logins = len(load_owed(resolved_path))
    if owed_logins:
        _warn("Logins of removed users not yet revoked", f"{owed_logins}; retried by save sync")

    # ── 3c. GUI launcher ─────────────────────────────────────────────────
    section(console, "GUI launcher")
    from bifrost.gui import launcher as gui_launcher
    from bifrost.gui.app import pygame_available

    launcher_path = gui_launcher.default_directory(config) / gui_launcher.LAUNCHER_NAME
    if not pygame_available():
        _warn("pygame not installed", "Optional for 'bifrost gui': pipx inject romm-bifrost pygame")
    elif gui_launcher.is_managed(launcher_path):
        _ok("ES-DE launcher", str(launcher_path))
    else:
        _warn("ES-DE launcher not installed", "Run: bifrost gui install-launcher")

    # ── 4. Disk space ────────────────────────────────────────────────────
    section(console, "Disk space")
    try:
        usage = shutil.disk_usage(Path.home())
        free_gb = usage.free / (1024**3)
        total_gb = usage.total / (1024**3)
        detail = f"{free_gb:.1f} GB free / {total_gb:.1f} GB total"
        if free_gb < 0.5:
            _err("Home partition", detail + " — critically low!")
        elif free_gb < 2:
            _warn("Home partition", detail)
        else:
            _ok("Home partition", detail)
    except OSError as exc:
        _warn("Home partition", str(exc))

    # ── 5. RomM connectivity ─────────────────────────────────────────────
    section(console, "RomM connectivity")
    try:
        with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
            hb = client.heartbeat()
        _ok("Heartbeat", f"{config.romm.url} — {hb.summary}")
    except AuthenticationError as exc:
        _err("Authentication", str(exc))
    except (NetworkError, ApiError) as exc:
        _err("Connectivity", str(exc))
    else:
        if config.romm.device_id:
            try:
                with RommApiClient(config, timeout_seconds=config.romm.timeout_seconds) as client:
                    last = client.last_sync_session(config.romm.device_id)
            except (AuthenticationError, NetworkError, ApiError) as exc:
                _warn("Last sync of this device", f"could not read sync history: {exc}")
            else:
                if last is None:
                    _warn("Last sync of this device", "no sync session recorded yet")
                else:
                    detail = (
                        f"{last.initiated_at} — {last.status}, "
                        f"{last.operations_completed}/{last.operations_planned} done, "
                        f"{last.operations_failed} failed"
                    )
                    if last.operations_failed or last.error_message:
                        _warn("Last sync of this device", detail + (last.error_message or ""))
                    else:
                        _ok("Last sync of this device", detail)

    # ── 6. Systemd units ─────────────────────────────────────────────────
    section(console, "Systemd units")
    unit_names = [
        "bifrost-sync.timer",
        "bifrost-save-sync.timer",
        "bifrost-save-watch.service",
    ]
    for unit in unit_names:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True, text=True,
        )
        state = result.stdout.strip()
        if state == "active":
            _ok(unit, "active")
        elif state == "inactive":
            _warn(unit, "installed but not active — run: systemctl --user start " + unit)
        else:
            _warn(unit, f"state={state or 'not installed'}")

    # ── 7. Recent log ────────────────────────────────────────────────────
    section(console, "Recent log (last 20 lines)")
    log_file = _log_dir() / "bifrost.log"
    if log_file.exists():
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-20:]:
            lvl = "red" if " ERROR " in line else "yellow" if " WARNING " in line else "dim"
            console.print(f"  [{lvl}]{line}[/{lvl}]")
    else:
        console.print("  [dim]No log file yet.[/dim]")

    # ── summary ──────────────────────────────────────────────────────────
    console.print("")
    if has_errors:
        console.print("[red bold]Diagnostics found errors — see above.[/red bold]")
        raise SystemExit(EXIT_CONFIG_ERROR)
    console.print("[green bold]All checks passed.[/green bold]")
    raise SystemExit(EXIT_OK)


@save_group.command(
    name="watch",
    help="Watch the local save directory and trigger save sync on changes (for systemd).",
)
@config_path_option
def watch_saves(config_path: Path | None) -> None:
    import shutil

    from bifrost.logging_setup import setup_file_logging
    from bifrost.watcher import run_save_watcher

    setup_file_logging()
    logging.getLogger("bifrost.cli.save_watch").info(
        "bifrost save-watch starting, version=%s", _bifrost_version
    )
    console = make_console()
    cfg, _resolved_path = load_config_or_exit(console, config_path)

    saves_path = Path(cfg.emudeck.saves_path).expanduser()
    found_bin = shutil.which("bifrost")
    bifrost_cmd = [found_bin] if found_bin else [sys.executable, "-m", "bifrost.cli"]

    console.print(f"Watching [cyan]{saves_path}[/cyan] for save file changes...")
    console.print("Press Ctrl+C to stop.\n")

    run_save_watcher(saves_path, bifrost_cmd)
    raise SystemExit(EXIT_OK)


# ---------------------------------------------------------------------------
# systemd subcommand group
# ---------------------------------------------------------------------------

_UNIT_FILES = [
    "bifrost-update-check.service",
    "bifrost-update-check.timer",
    "bifrost-sync.service",
    "bifrost-sync.timer",
    "bifrost-save-sync.service",
    "bifrost-save-sync.timer",
    "bifrost-save-watch.service",
]

_TIMERS = ["bifrost-update-check.timer", "bifrost-sync.timer", "bifrost-save-sync.timer"]
_PERSISTENT_SERVICES = ["bifrost-save-watch.service"]


def _systemd_data_dir() -> Path:
    """Return the path to bundled systemd unit templates."""
    return Path(__file__).parent / "data" / "systemd"


def _systemd_user_dir() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return base / "systemd" / "user"


def _detect_nas_mount_unit(nas_path: str) -> str | None:
    """Try to find the systemd mount unit that covers nas_path.

    Queries both user and system mounts, returns the unit name (e.g. 'mnt-nas.mount')
    or None if not found.
    """
    import json
    import subprocess

    nas = Path(nas_path).expanduser().resolve()

    for scope in (["--user"], []):
        try:
            out = subprocess.run(
                ["systemctl", *scope, "list-units", "--type=mount", "--output=json", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if out.returncode != 0:
                continue
            units = json.loads(out.stdout)
        except (json.JSONDecodeError, subprocess.TimeoutExpired, FileNotFoundError):
            continue

        for entry in units:
            unit_name: str = entry.get("unit", "")
            if not unit_name.endswith(".mount"):
                continue
            # Derive the mount path from the unit name: unescape systemd path encoding
            try:
                escaped = unit_name[: -len(".mount")]
                # systemd replaces / with - (except leading /)
                # Use systemd-escape --unescape if available, else heuristic
                unescape = subprocess.run(
                    ["systemd-escape", "--unescape", "--path", escaped],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                mount_path = Path(unescape.stdout.strip()) if unescape.returncode == 0 else None
            except (subprocess.TimeoutExpired, FileNotFoundError):
                mount_path = None

            if mount_path and (nas == mount_path or str(nas).startswith(str(mount_path) + "/")):
                return unit_name

    return None


def _patch_unit_with_mount(content: str, mount_unit: str) -> str:
    """Inject After=<mount_unit> and BindsTo=<mount_unit> into [Unit] section."""
    marker = "After=network-online.target"
    inject = f"After={mount_unit}\nBindsTo={mount_unit}\n"
    if mount_unit in content:
        return content  # already patched
    return content.replace(marker, inject + marker)


@main.group(name="systemd", help="Manage Bifrost systemd user services and timers.")
def systemd_group() -> None:
    """Systemd unit management."""


@systemd_group.command(name="install", help="Install and enable Bifrost systemd units.")
@click.option("--dry-run", is_flag=True, help="Show what would be done without changing anything.")
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Override config file path (used to detect NAS mount unit).",
)
@click.option(
    "--nas-mount",
    "nas_mount_unit",
    default=None,
    help="Systemd mount unit for the NAS (e.g. mnt-nas.mount). Auto-detected if omitted.",
)
@click.option(
    "--no-save-sync",
    "no_save_sync",
    is_flag=True,
    help="Skip installing save-sync and save-watch units (use when save sync is disabled).",
)
@click.option(
    "--bifrost-bin",
    "bifrost_bin",
    type=str,
    default=None,
    help="Override path to the bifrost binary baked into ExecStart (default: auto-detected).",
)
def systemd_install(
    dry_run: bool,
    config_path: Path | None,
    nas_mount_unit: str | None,
    no_save_sync: bool,
    bifrost_bin: str | None,
) -> None:
    import subprocess

    console = make_console()
    src_dir = _systemd_data_dir()
    dst_dir = _systemd_user_dir()

    if not src_dir.exists():
        console.print(f"[red]Unit templates not found:[/red] {src_dir}")
        raise SystemExit(EXIT_CONFIG_ERROR)

    # ── resolve the bifrost binary to bake into ExecStart ─────────────────
    # The bundled templates hardcode %h/.local/bin/bifrost, which only exists
    # if bifrost was installed via pipx/pip --user. Resolve the actual
    # binary on this machine (same pattern as `esde-hooks install`) so the
    # units work for editable/dev installs and non-standard prefixes too.
    resolved_bin = bifrost_bin or shutil.which("bifrost") or (sys.executable + " -m bifrost.cli")
    default_bin = str(Path.home() / ".local" / "bin" / "bifrost")
    if resolved_bin != default_bin:
        console.print(f"[cyan]Using bifrost binary:[/cyan] {resolved_bin}")
        if not shutil.which("bifrost") and not bifrost_bin:
            console.print(
                "[yellow]Warning:[/yellow] 'bifrost' not found on PATH — units will invoke it via "
                f"[dim]{sys.executable} -m bifrost.cli[/dim]. If this interpreter is a venv or "
                "dev checkout, reinstalling it elsewhere will break these units."
            )

    # ── NAS mount unit detection ──────────────────────────────────────────
    if nas_mount_unit is None:
        resolved_path = config_path or default_config_path()
        try:
            cfg = load_config(resolved_path)
            nas_mount_unit = _detect_nas_mount_unit(cfg.nas.library_path)
        except ConfigError:
            cfg = None
            nas_mount_unit = None

        if nas_mount_unit:
            console.print(f"[green]Detected NAS mount unit:[/green] {nas_mount_unit}")
        elif is_interactive():
            console.print(
                "[yellow]Could not auto-detect NAS mount unit.[/yellow]\n"
                "  Service files will use network-online.target only.\n"
                "  If your NAS is mounted via systemd, provide the unit name with --nas-mount\n"
                "  (e.g. --nas-mount mnt-nas.mount). You can find it with:\n"
                "    systemctl list-units --type=mount"
            )
        else:
            console.print(
                "[yellow]NAS mount unit not detected — "
                "services will depend on network only.[/yellow]"
            )

    # ── copy (and optionally patch) unit files ───────────────────────────
    _SAVE_SYNC_UNITS = {
        "bifrost-save-sync.service",
        "bifrost-save-sync.timer",
        "bifrost-save-watch.service",
    }
    units_to_install = [u for u in _UNIT_FILES if not (no_save_sync and u in _SAVE_SYNC_UNITS)]
    active_timers = [t for t in _TIMERS if not (no_save_sync and t in _SAVE_SYNC_UNITS)]
    active_services = [
        s for s in _PERSISTENT_SERVICES if not (no_save_sync and s in _SAVE_SYNC_UNITS)
    ]

    if no_save_sync:
        console.print(
            "[yellow]--no-save-sync:[/yellow] skipping save-sync and save-watch units."
        )

    if not dry_run:
        dst_dir.mkdir(parents=True, exist_ok=True)

    for unit in units_to_install:
        src = src_dir / unit
        dst = dst_dir / unit
        if not src.exists():
            console.print(f"[yellow]Missing template:[/yellow] {unit} — skipping")
            continue

        content = src.read_text(encoding="utf-8")
        content = content.replace("%h/.local/bin/bifrost", resolved_bin)
        if nas_mount_unit and unit.endswith(".service"):
            content = _patch_unit_with_mount(content, nas_mount_unit)

        if dry_run:
            patch_note = f" [dim](+{nas_mount_unit})[/dim]" if nas_mount_unit else ""
            console.print(f"[cyan]would write[/cyan]  {dst}{patch_note}")
        else:
            dst.write_text(content, encoding="utf-8")
            console.print(f"[green]written[/green]  {dst}")

    def _ctl(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True
        )

    # Persistent services (Type=simple, long-running) hold old code in memory
    # once started — unlike timers/oneshots, which spawn a fresh process per
    # run and always pick up updates automatically. Decide per-service now
    # (read-only: is-active + a non-blocking lock probe) so --dry-run can
    # report the real action and the live pass below can just execute it.
    service_actions: dict[str, str] = {}
    for unit in active_services:
        is_active = _ctl("is-active", unit).stdout.strip() == "active"
        if not is_active:
            service_actions[unit] = "start"
        else:
            try:
                with save_sync_lock():
                    pass
                service_actions[unit] = "restart"
            except SaveSyncLockError:
                service_actions[unit] = "skip"

    if dry_run:
        for unit in active_timers:
            console.print(f"[cyan]would enable + start[/cyan]  {unit}")
        for unit, action in service_actions.items():
            if action == "start":
                console.print(f"[cyan]would enable + start[/cyan]  {unit}")
            elif action == "restart":
                console.print(
                    f"[cyan]would restart[/cyan]  {unit} (picking up updated code)"
                )
            else:
                console.print(
                    f"[cyan]would skip restart[/cyan]  {unit} (save sync in progress)"
                )
        console.print("\n[cyan]Dry run — no changes made.[/cyan]")
        raise SystemExit(EXIT_OK)

    # ── reload + enable ───────────────────────────────────────────────────
    reload = _ctl("daemon-reload")
    if reload.returncode != 0:
        console.print(f"[yellow]daemon-reload warning:[/yellow] {reload.stderr.strip()}")

    for unit in active_timers:
        enable = _ctl("enable", "--now", unit)
        if enable.returncode == 0:
            console.print(f"[green]enabled + started[/green]  {unit}")
        else:
            console.print(f"[yellow]enable failed[/yellow]  {unit}: {enable.stderr.strip()}")

    for unit, action in service_actions.items():
        if action == "start":
            enable = _ctl("enable", "--now", unit)
            if enable.returncode == 0:
                console.print(f"[green]enabled + started[/green]  {unit}")
            else:
                console.print(f"[yellow]enable failed[/yellow]  {unit}: {enable.stderr.strip()}")
        elif action == "restart":
            # Already active — enable --now can't restart it, so ensure the
            # enabled symlink is correct, then explicitly restart to pick up
            # the code/config the reinstall just brought in.
            _ctl("enable", "--now", unit)
            restart = _ctl("restart", unit)
            if restart.returncode == 0:
                console.print(f"[green]restarted[/green]  {unit} (picking up updated code)")
            else:
                console.print(f"[yellow]restart failed[/yellow]  {unit}: {restart.stderr.strip()}")
        else:
            console.print(
                f"[yellow]skipped restart[/yellow]  {unit}: a save sync is in progress — "
                f"restart it manually once idle with: systemctl --user restart {unit}"
            )

    # Enable linger so user services survive logout (important on Steam Deck game mode)
    username = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if username:
        linger = subprocess.run(
            ["loginctl", "enable-linger", username], capture_output=True, text=True
        )
        if linger.returncode == 0:
            console.print(f"[green]linger enabled[/green] for user {username}")
        else:
            console.print(
                f"[yellow]linger not enabled[/yellow] ({linger.stderr.strip()}) "
                "— services may stop on logout"
            )

    console.print(
        "\n[green]Systemd units installed.[/green] "
        "Use [cyan]bifrost systemd status[/cyan] to verify."
    )
    raise SystemExit(EXIT_OK)


def _systemd_time(stamp: str) -> str:
    """'Fri 2026-12-11 10:34:56 CET' as '2026-12-11 10:34'; anything else unchanged."""
    parts = stamp.split()
    if len(parts) >= 3 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]):
        return f"{parts[1]} {parts[2][:5]}"
    return stamp


@systemd_group.command(name="status", help="Show status of all Bifrost systemd units.")
def systemd_status() -> None:
    import subprocess

    console = make_console()
    table = ReportTable(title="Bifrost Systemd Units")
    table.add_column("Unit")
    table.add_column("Loaded")
    table.add_column("Active")
    table.add_column("Last run / trigger")

    for unit in _UNIT_FILES:
        result = subprocess.run(
            ["systemctl", "--user", "show", unit,
             "--property=LoadState,ActiveState,SubState,ExecMainExitTimestamp,NextElapseUSecRealtime"],
            capture_output=True,
            text=True,
        )
        props: dict[str, str] = {}
        for line in result.stdout.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                props[k] = v

        loaded = props.get("LoadState", "?")
        active = props.get("ActiveState", "?")
        sub = props.get("SubState", "")
        active_str = f"{active}/{sub}" if sub and sub != active else active

        if unit.endswith(".timer"):
            ts = props.get("NextElapseUSecRealtime", "")
            last_str = f"next: {_systemd_time(ts)}" if ts and ts != "0" else "—"
        else:
            ts = props.get("ExecMainExitTimestamp", "")
            last_str = _systemd_time(ts) if ts and ts != "0" else "—"

        color = "green" if active in ("active", "inactive") and loaded == "loaded" else "yellow"
        table.add_row(unit, loaded, f"[{color}]{active_str}[/{color}]", last_str)

    console.print(table)
    raise SystemExit(EXIT_OK)


@systemd_group.command(name="uninstall", help="Disable and remove Bifrost systemd units.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def systemd_uninstall(yes: bool) -> None:
    import subprocess

    console = make_console()
    dst_dir = _systemd_user_dir()

    if not yes:
        if not confirm("This will stop and remove all Bifrost systemd units. Continue?"):
            console.print("Aborted.")
            raise SystemExit(EXIT_OK)

    def _ctl(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True
        )

    for unit in _TIMERS + _PERSISTENT_SERVICES:
        _ctl("disable", "--now", unit)
        console.print(f"[yellow]disabled[/yellow]  {unit}")

    _ctl("daemon-reload")

    for unit in _UNIT_FILES:
        dst = dst_dir / unit
        if dst.exists():
            dst.unlink()
            console.print(f"[red]removed[/red]  {dst}")

    console.print("\n[green]Uninstall complete.[/green]")
    raise SystemExit(EXIT_OK)


# ---------------------------------------------------------------------------
# esde-hooks
# ---------------------------------------------------------------------------


def _esde_scripts_dir() -> Path:
    return Path("~/ES-DE/scripts").expanduser()


def _hook_command(bifrost_bin: str | None = None) -> str:
    """Shell-ready command that runs Bifrost from an ES-DE hook script.

    Hooks run without the user's PATH, so prefer the ``bifrost`` script that sits
    next to the running interpreter (the pipx or venv bin directory) before
    falling back to ``python -m bifrost``. Each word is quoted on its own: a
    single quoted ``"python -m bifrost"`` would be looked up as one file name.
    """
    if bifrost_bin:
        return shlex.quote(bifrost_bin)
    found = shutil.which("bifrost")
    if found:
        return shlex.quote(found)
    sibling = Path(sys.executable).parent / "bifrost"
    if sibling.is_file():
        return shlex.quote(str(sibling))
    return f"{shlex.quote(sys.executable)} -m bifrost"


def _esde_script_content(event: str, bifrost_bin: str) -> str:
    """Script text for ``event``; ``bifrost_bin`` is a shell-ready command."""
    b = bifrost_bin
    if event == "startup":
        return (
            "#!/bin/sh\n"
            "# Bifrost startup — incremental ROM sync + stale check + save sync.\n"
            "# Managed by bifrost esde-hooks install — do not edit manually.\n"
            f'timeout 15 {b} sync --apply --incremental --quiet >/dev/null 2>&1 || true\n'
            f'setsid {b} sync --check-stale --quiet >/dev/null 2>&1 &\n'
            f'setsid {b} save sync --apply \\\n'
            "    --on-event startup >/dev/null 2>&1 &\n"
            "exit 0\n"
        )
    if event == "game-start":
        return (
            "#!/bin/sh\n"
            "# Bifrost save sync — pull save before game launch.\n"
            "# Managed by bifrost esde-hooks install — do not edit manually.\n"
            f'exec {b} save sync --apply \\\n'
            '    --rom-path "$1" --on-event game-start --timeout 8 >/dev/null 2>&1 || exit 0\n'
        )
    if event == "game-end":
        return (
            "#!/bin/sh\n"
            "# Bifrost save sync — push save after game exits.\n"
            "# Managed by bifrost esde-hooks install — do not edit manually.\n"
            f'setsid {b} save sync --apply \\\n'
            '    --rom-path "$1" --on-event game-end >/dev/null 2>&1 &\n'
            "exit 0\n"
        )
    if event in {"quit", "poweroff", "reboot"}:
        return (
            "#!/bin/sh\n"
            f"# Bifrost save sync — flush saves on {event}.\n"
            "# Managed by bifrost esde-hooks install — do not edit manually.\n"
            f'{b} save sync --apply \\\n'
            f"    --on-event {event} --timeout 30 >/dev/null 2>&1 || exit 0\n"
        )
    if event == "suspend":
        return (
            "#!/bin/sh\n"
            "# Bifrost save sync — best-effort push on suspend.\n"
            "# Managed by bifrost esde-hooks install — do not edit manually.\n"
            f'setsid {b} save sync --apply \\\n'
            "    --on-event suspend >/dev/null 2>&1 &\n"
            "exit 0\n"
        )
    raise ValueError(f"Unknown ES-DE event: {event}")


@main.group(name="esde-hooks", help="Install and manage Bifrost ES-DE custom event scripts.")
def esde_hooks_group() -> None:
    """ES-DE event script management."""


@esde_hooks_group.command(name="install", help="Write Bifrost event scripts to ~/ES-DE/scripts/.")
@click.option(
    "--scripts-path",
    "scripts_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override ES-DE scripts root (default: ~/ES-DE/scripts/).",
)
@click.option(
    "--bifrost-bin",
    "bifrost_bin",
    type=str,
    default=None,
    help="Override path to the bifrost binary.",
)
@click.option("--dry-run", is_flag=True, help="Show what would be written without making changes.")
def esde_hooks_install(
    scripts_path: Path | None,
    bifrost_bin: str | None,
    dry_run: bool,
) -> None:
    console = make_console()
    dst_root = scripts_path or _esde_scripts_dir()

    resolved_bin = _hook_command(bifrost_bin)

    if not dry_run:
        dst_root.mkdir(parents=True, exist_ok=True)

    for event, script_name in _ESDE_HOOK_EVENTS:
        event_dir = dst_root / event
        script_path = event_dir / script_name
        content = _esde_script_content(event, resolved_bin)

        if dry_run:
            console.print(f"[cyan]would write[/cyan]  {script_path}")
        else:
            event_dir.mkdir(parents=True, exist_ok=True)
            script_path.write_text(content, encoding="utf-8")
            script_path.chmod(0o755)
            console.print(f"[green]written[/green]  {script_path}")

    if dry_run:
        console.print("\n[cyan]Dry run — no changes made.[/cyan]")
    else:
        console.print(
            "\n[green]ES-DE hooks installed.[/green]\n"
            "Enable in ES-DE: [bold]Main menu → Other settings → Enable custom event scripts[/bold]"
        )
    raise SystemExit(EXIT_OK)


@esde_hooks_group.command(
    name="status", help="Show status of installed Bifrost ES-DE event scripts."
)
@click.option(
    "--scripts-path",
    "scripts_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override ES-DE scripts root (default: ~/ES-DE/scripts/).",
)
def esde_hooks_status(scripts_path: Path | None) -> None:
    console = make_console()
    dst_root = scripts_path or _esde_scripts_dir()

    table = ReportTable(title="Bifrost ES-DE Hooks")
    table.add_column("Event")
    table.add_column("Script")
    table.add_column("Exists")
    table.add_column("Executable")

    for event, script_name in _ESDE_HOOK_EVENTS:
        script_path = dst_root / event / script_name
        exists = script_path.exists()
        executable = exists and os.access(script_path, os.X_OK)
        table.add_row(
            event,
            str(script_path),
            "[green]yes[/green]" if exists else "[red]no[/red]",
            "[green]yes[/green]" if executable else ("[yellow]no[/yellow]" if exists else "—"),
        )

    console.print(table)
    console.print(
        f"\n[dim]ES-DE scripts root: {dst_root}[/dim]\n"
        "[dim]Enable in ES-DE: Main menu → Other settings → Enable custom event scripts[/dim]"
    )
    raise SystemExit(EXIT_OK)


@esde_hooks_group.command(name="uninstall", help="Remove Bifrost ES-DE event scripts.")
@click.option(
    "--scripts-path",
    "scripts_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override ES-DE scripts root (default: ~/ES-DE/scripts/).",
)
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def esde_hooks_uninstall(scripts_path: Path | None, yes: bool) -> None:
    console = make_console()
    dst_root = scripts_path or _esde_scripts_dir()

    if not yes:
        if not confirm("Remove all Bifrost ES-DE event scripts?"):
            console.print("Aborted.")
            raise SystemExit(EXIT_OK)

    removed = 0
    for event, script_name in _ESDE_HOOK_EVENTS:
        script_path = dst_root / event / script_name
        if script_path.exists():
            script_path.unlink()
            console.print(f"[red]removed[/red]  {script_path}")
            removed += 1

    console.print(f"\n[green]Removed {removed} script(s).[/green]")
    raise SystemExit(EXIT_OK)


if __name__ == "__main__":
    main()

"""pygame front end: window, input mapping and drawing for the GUI screens."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bifrost import add_user
from bifrost.config import AppConfig, save_config
from bifrost.device_auth import qr_matrix
from bifrost.errors import BifrostError
from bifrost.gui import pixel, widgets
from bifrost.gui import theme as t
from bifrost.gui.actions_screen import ActionScreen, Command, Link
from bifrost.gui.blocks import Text
from bifrost.gui.catalog import build_screens, user_cards, user_rows
from bifrost.gui.home import HomeScreen
from bifrost.gui.inputs import Action, Event
from bifrost.gui.logview import FIELD_GAP, STATUS_INDENT, layout_blocks, shorten, wrap
from bifrost.gui.osk import OnScreenKeyboard
from bifrost.gui.picker import PickerAction, PickerScreen
from bifrost.gui.runner import CommandRunner, cli_argv
from bifrost.gui.schema import display_text
from bifrost.gui.settings_screen import SettingsScreen
from bifrost.gui.table_screen import TableScreen
from bifrost.gui.users_screen import AddUserScreen, ManageUsersScreen
from bifrost.outbox import switch_profile
from bifrost.update import pending_update
from bifrost.users import remove_user

Screen = (
    HomeScreen | SettingsScreen | ActionScreen | PickerScreen | AddUserScreen | ManageUsersScreen
)

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")  # no banner on import

STICK_DEADZONE = 0.6
REPEAT_DELAY_MS = 350  # pause before a held direction starts repeating
REPEAT_FAST_MS = 60  # gap between repeats once it has
STICK_POLL_MS = 30
LOG_POLL_MS = 100

FONT_FILE = Path(__file__).resolve().parent.parent / "data" / "fonts" / "NotoSans-Regular.ttf"
# Tried in order when the bundled font lacks a glyph (CJK titles and the like).
MONO_FONTS = "dejavusansmono,liberationmono,notosansmono,freemono"
FALLBACK_FONTS = "notosanscjksc,notosanscjk,notosanssc,wenquanyi,droidsansfallback,unifont"

# Footer hints per context: (button badge, what it does). Keyboard equivalents follow the dot.
_HINTS: dict[str, list[tuple[str, str]]] = {
    "home": [("A", "Open · Enter"), ("B", "Quit · Esc")],
    "picker": [("A", "Choose · Enter"), ("B", "Back · Esc")],
    "add_user": [("B", "Cancel · Esc")],
    "add_user_end": [("A", "Continue · Enter")],
    "manage_users": [("A", "Remove · Enter"), ("B", "Back · Esc")],
    "manage_dialog": [("< >", "Choose"), ("A", "Select · Enter"), ("B", "Cancel · Esc")],
    "sections": [("A", "Open · Enter"), ("B", "Home · Esc")],
    "rows": [("A", "Change · Enter"), ("<  >", "Adjust"), ("B", "Back · Esc")],
    "edit": [("A", "Key · Enter"), ("Start", "Save · Enter"), ("B", "Cancel · Esc")],
    "list": [("A", "Run · Enter"), ("B", "Back · Esc")],
    "confirm": [("A", "Run · Enter"), ("B", "Cancel · Esc")],
    "running": [("Up/Down", "Scroll"), ("LB RB", "Page"), ("B", "Cancel · Esc")],
    "done": [("Up/Down", "Scroll"), ("LB RB", "Page"), ("B", "Back · Esc")],
    "table": [
        ("< >", "Filter"),
        ("LB RB", "Page"),
        ("X", "Search · /"),
        ("B", "Back · Esc"),
    ],
    "ask_confirm": [("A", "Yes · Enter"), ("B", "No · Esc")],
    "ask_choice": [("< >", "Choose"), ("A", "Select · Enter"), ("B", "Default · Esc")],
}


def pygame_available() -> bool:
    try:
        import pygame  # noqa: F401
    except ImportError:
        return False
    return True


class UiFont:
    """The bundled font with a system fallback for glyphs it does not contain."""

    def __init__(self, pygame: Any, size: int, *, monospace: bool = False) -> None:
        mono = pygame.font.match_font(MONO_FONTS) if monospace else None
        self._main = pygame.font.Font(mono or str(FONT_FILE), size)
        found = pygame.font.match_font(FALLBACK_FONTS)
        self._fallback = pygame.font.Font(found, size) if found else None
        # A glyph the font lacks renders as its .notdef box, so it shares these metrics.
        self._notdef = self._main.metrics("\uffff")[0]

    def _pick(self, text: str) -> Any:
        if self._fallback is not None and any(
            m is None or m == self._notdef for m in self._main.metrics(text)
        ):
            return self._fallback
        return self._main

    def render(self, text: str, color: tuple[int, int, int]) -> Any:
        return self._pick(text).render(text, True, color)

    def size(self, text: str) -> tuple[int, int]:
        width, height = self._pick(text).size(text)
        return int(width), int(height)

    @property
    def linesize(self) -> int:
        return int(self._main.get_linesize())


@dataclass
class _Fonts:
    display: UiFont  # big names on the picker
    title: UiFont
    body: UiFont
    note: UiFont
    log: UiFont  # monospace when the system has one, so command tables line up


POWER_OFF = "poweroff"
ADD_USER = "add_user"
MANAGE_USERS = "manage_users"


def run(
    config: AppConfig,
    config_path: Path,
    *,
    fullscreen: bool = False,
    pick_user: bool = False,
    power_off_tile: bool = False,
) -> str | None:
    """Open the window and block until the user quits.

    pick_user opens straight on the "Who's playing?" screen and quits as soon as a
    user is chosen (or the screen is left): a prompt to show before ES-DE starts.
    power_off_tile adds a "Power off" tile there; choosing it quits and returns
    ``POWER_OFF`` so the caller can shut the device down.
    """
    outcome: str | None = None

    import pygame
    from pygame._sdl2 import controller

    def save(updated: AppConfig) -> None:
        save_config(updated, config_path)

    def start(command: Command) -> CommandRunner:
        args = command.args
        return CommandRunner(cli_argv(args, config_path if command.takes_config else None))

    home = HomeScreen()
    if (latest := pending_update()) is not None:
        home.notice = f"Update available: {latest} (Maintenance > Install update)"
    settings = SettingsScreen(config, save)
    screens = build_screens(start)
    picker = PickerScreen(())
    active: Screen = home
    previous: Screen = home  # where the settings screen returns to
    pygame.init()
    controller.init()
    pygame.key.set_repeat(350, 60)
    flags = pygame.FULLSCREEN if fullscreen else pygame.RESIZABLE
    surface = pygame.display.set_mode((1280, 720), flags)
    pygame.display.set_caption("Bifrost")
    pygame.mouse.set_visible(not fullscreen)
    try:
        pygame.scrap.init()
    except pygame.error:
        pass
    fonts = _Fonts(
        UiFont(pygame, t.DISPLAY_SIZE),
        UiFont(pygame, t.TITLE_SIZE),
        UiFont(pygame, t.BODY_SIZE),
        UiFont(pygame, t.NOTE_SIZE),
        UiFont(pygame, t.NOTE_SIZE, monospace=True),
    )
    controllers: dict[int, Any] = {}
    stick = _StickRepeater()

    def open_controller(index: int) -> None:
        if controller.is_controller(index):
            pad = controller.Controller(index)
            controllers[pad.as_joystick().get_instance_id()] = pad

    for index in range(controller.get_count()):
        open_controller(index)

    def open_picker() -> None:
        nonlocal active, picker
        actions = [PickerAction(ADD_USER, "Add user", "plus", "primary")]
        if not pick_user:
            actions.append(PickerAction(MANAGE_USERS, "Manage users", "user"))
        if power_off_tile:
            actions.append(PickerAction(POWER_OFF, "Power off", "power", "danger"))
        picker = PickerScreen(user_cards(config_path), tuple(actions))
        active = picker

    def go(target: str, origin: Screen) -> None:
        nonlocal active, previous, picker
        previous = origin
        if target.startswith("settings"):
            settings.restrict(target.partition(":")[2] or None)
            active = settings
        elif target == "users":
            open_picker()
        elif target == "add_user":
            active = AddUserScreen(
                lambda: add_user.begin(config),
                lambda request, cancel: add_user.finish(config_path, config, request, cancel),
                qr_matrix,
            )
        elif target == "manage_users":
            active = ManageUsersScreen(
                lambda: user_rows(config_path),
                lambda name, discard: remove_user(config_path, name, discard_saves=discard),
            )
        else:
            active = screens[target]

    def choose_user(name: str) -> None:
        """Switch to ``name`` (saves are parked/restored locally; sending is left to a sync)."""
        nonlocal active, outcome
        picker.opened = None
        if name in (ADD_USER, MANAGE_USERS):
            go(name, picker)
            return
        if name == POWER_OFF:
            outcome = POWER_OFF
            home.done = True
            return
        try:
            result = switch_profile(config_path, name, send=False)
        except BifrostError as exc:
            picker.notice = f"Could not switch to {name}: {exc}"
            return  # stay on the picker so the reason is read and another user can be chosen
        home.notice = f"Playing as {name}"
        if result.parked.parked:  # the previous user's queue goes out in the background
            subprocess.Popen(
                cli_argv(("save", "sync", "--apply"), config_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        active = home
        if pick_user:
            home.done = True

    def dispatch(event: Event) -> None:
        nonlocal active
        active.handle(event)
        if active is picker:
            if picker.opened:
                choose_user(picker.opened)
            elif picker.done:
                picker.done = False
                active = home
                if pick_user:
                    home.done = True
        elif isinstance(active, (AddUserScreen, ManageUsersScreen)):
            if active.done:
                open_picker()  # shows the users again, with any change
        elif isinstance(active, HomeScreen):
            if active.opened:
                target, active.opened = active.opened, None
                go(target, home)
        elif isinstance(active, ActionScreen):
            if active.opened:
                target, active.opened = active.opened, None
                go(target, active)
            elif active.done:
                active.done = False
                active = home
                if pick_user:
                    home.done = True
        elif settings.done:
            settings.done = False
            settings.restrict(None)
            active = previous

    if pick_user:
        go("users", home)
    layout = _Layout()
    dirty = True
    while not home.done:
        if dirty:
            layout = _Layout()
            _draw(pygame, surface, fonts, active, layout)
            pygame.display.flip()
            dirty = False
        # Sleep until something happens; poll quickly only while the stick is tilted.
        busy = isinstance(active, (ActionScreen, AddUserScreen, ManageUsersScreen)) and active.busy
        timeout = STICK_POLL_MS if stick.active else LOG_POLL_MS if busy else 0
        events = [pygame.event.wait(timeout)]
        events += pygame.event.get()
        if isinstance(active, (ActionScreen, AddUserScreen, ManageUsersScreen)) and active.tick():
            dirty = True
        for raw in events:
            if raw.type == pygame.NOEVENT:
                continue
            dirty = True
            if raw.type == pygame.QUIT:
                home.done = True
            elif raw.type == pygame.CONTROLLERDEVICEADDED:
                open_controller(raw.device_index)
            elif raw.type == pygame.CONTROLLERDEVICEREMOVED:
                controllers.pop(raw.instance_id, None)
            else:
                for event in _translate(pygame, raw, active, layout, stick):
                    dispatch(event)
        for event in stick.due(pygame.time.get_ticks()):
            dispatch(event)
            dirty = True
    if isinstance(active, AddUserScreen):
        active.shutdown()
    for screen in screens.values():
        screen.shutdown()
    pygame.quit()
    return outcome


class _Layout:
    """Hit rectangles recorded while drawing, used to resolve mouse events."""

    def __init__(self) -> None:
        self.tiles: list[Any] = []
        self.sections: list[Any] = []
        self.rows: list[tuple[int, Any]] = []  # (row index, rect)
        self.keys: list[tuple[int, int, Any]] = []  # (osk row, osk col, rect)


class _StickRepeater:
    """Repeats a held direction: an analog stick tilt, or a held D-pad button.

    Like a held key: one step at once, then a pause, then a quick run, so long lists can
    be crossed without pressing a button per line.
    """

    def __init__(self) -> None:
        self._axes = [0.0, 0.0]
        self._held: Action | None = None  # D-pad button currently down
        self._last = 0
        self._since = 0

    @property
    def active(self) -> bool:
        tilted = max(abs(self._axes[0]), abs(self._axes[1])) >= STICK_DEADZONE
        return tilted or self._held is not None

    def move(self, axis: int, value: float) -> None:
        if axis in (0, 1):
            self._axes[axis] = value

    def hold(self, action: Action | None, now: int = 0) -> None:
        """A D-pad button went down (its first step was already sent) or came up."""
        self._held = action
        if action is not None:
            self._last = self._since = now

    def _direction(self) -> Action | None:
        if self._held is not None:
            return self._held
        x, y = self._axes
        if not self.active:
            return None
        if abs(x) > abs(y):
            return Action.RIGHT if x > 0 else Action.LEFT
        return Action.DOWN if y > 0 else Action.UP

    def due(self, now: int) -> list[Event]:
        direction = self._direction()
        if direction is None:
            self._last = self._since = 0
            return []
        if not self._since:
            self._since = now
        waited = now - self._last
        if self._last and waited < (
            REPEAT_FAST_MS if now - self._since >= REPEAT_DELAY_MS else REPEAT_DELAY_MS
        ):
            return []
        self._last = now
        return [Event(direction)]


_DIRECTIONS = (Action.UP, Action.DOWN, Action.LEFT, Action.RIGHT)


def _clipboard_text(pygame: Any) -> str:
    """Clipboard contents as one line of text; empty when unavailable."""
    try:
        data = pygame.scrap.get("text/plain;charset=utf-8")
    except (pygame.error, AttributeError):
        return ""
    if not data:
        return ""
    text = data.decode("utf-8", errors="ignore") if isinstance(data, bytes) else str(data)
    return "".join(text.replace("\x00", "").splitlines()).strip()


def _wants_text(state: Screen) -> bool:
    if isinstance(state, SettingsScreen):
        return state.mode == "edit"
    if isinstance(state, ActionScreen):
        return state.wants_text
    return False


def _translate(
    pygame: Any,
    raw: Any,
    state: Screen,
    layout: _Layout,
    stick: _StickRepeater,
) -> list[Event]:
    if raw.type == pygame.KEYDOWN:
        keys = {
            pygame.K_UP: Action.UP,
            pygame.K_DOWN: Action.DOWN,
            pygame.K_LEFT: Action.LEFT,
            pygame.K_RIGHT: Action.RIGHT,
            pygame.K_RETURN: Action.CONFIRM,
            pygame.K_KP_ENTER: Action.CONFIRM,
            pygame.K_ESCAPE: Action.BACK,
            pygame.K_BACKSPACE: Action.BACKSPACE,
            pygame.K_PAGEUP: Action.PAGE_UP,
            pygame.K_PAGEDOWN: Action.PAGE_DOWN,
        }
        if raw.key in keys:
            return [Event(keys[raw.key])]
        if not _wants_text(state):
            if raw.key == pygame.K_SLASH or (raw.key == pygame.K_f and raw.mod & pygame.KMOD_CTRL):
                return [Event(Action.FIND)]
            return []
        pasting = (raw.key == pygame.K_v and raw.mod & pygame.KMOD_CTRL) or (
            raw.key == pygame.K_INSERT and raw.mod & pygame.KMOD_SHIFT
        )
        if pasting:
            pasted = _clipboard_text(pygame)
            return [Event(Action.TEXT, pasted)] if pasted else []
        if raw.unicode and raw.unicode.isprintable():
            return [Event(Action.TEXT, raw.unicode)]
        return []
    if raw.type == pygame.CONTROLLERBUTTONDOWN:
        buttons = {
            pygame.CONTROLLER_BUTTON_DPAD_UP: Action.UP,
            pygame.CONTROLLER_BUTTON_DPAD_DOWN: Action.DOWN,
            pygame.CONTROLLER_BUTTON_DPAD_LEFT: Action.LEFT,
            pygame.CONTROLLER_BUTTON_DPAD_RIGHT: Action.RIGHT,
            pygame.CONTROLLER_BUTTON_A: Action.ACCEPT,
            pygame.CONTROLLER_BUTTON_B: Action.BACK,
            pygame.CONTROLLER_BUTTON_START: Action.CONFIRM,
            pygame.CONTROLLER_BUTTON_X: Action.FIND,
            pygame.CONTROLLER_BUTTON_LEFTSHOULDER: Action.PAGE_UP,
            pygame.CONTROLLER_BUTTON_RIGHTSHOULDER: Action.PAGE_DOWN,
        }
        if raw.button not in buttons:
            return []
        action = buttons[raw.button]
        if action in _DIRECTIONS:
            stick.hold(action, pygame.time.get_ticks())
        return [Event(action)]
    if raw.type == pygame.CONTROLLERBUTTONUP:
        stick.hold(None)
        return []
    if raw.type == pygame.CONTROLLERAXISMOTION:
        axes = {pygame.CONTROLLER_AXIS_LEFTX: 0, pygame.CONTROLLER_AXIS_LEFTY: 1}
        if raw.axis in axes:
            stick.move(axes[raw.axis], raw.value / 32768)
        return []
    if raw.type == pygame.MOUSEWHEEL:
        return [Event(Action.UP if raw.y > 0 else Action.DOWN)]
    if raw.type in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN):
        return _mouse(pygame, raw, state, layout)
    return []


def _mouse(pygame: Any, raw: Any, state: Screen, layout: _Layout) -> list[Event]:
    click = raw.type == pygame.MOUSEBUTTONDOWN
    if click and raw.button != 1:
        return [Event(Action.BACK)] if raw.button == 3 else []
    if isinstance(state, (HomeScreen, PickerScreen)):
        for index, rect in enumerate(layout.tiles):
            if rect.collidepoint(raw.pos):
                state.focus(index)
                return [Event(Action.ACCEPT)] if click else []
        return []
    if isinstance(state, ManageUsersScreen):
        for index, rect in layout.rows:
            if rect.collidepoint(raw.pos):
                state.focus(index)
                return [Event(Action.ACCEPT)] if click else []
        return []
    if isinstance(state, AddUserScreen):
        return []
    if isinstance(state, ActionScreen):
        if state.table is not None:
            table = state.table
            if table.mode == "search":
                if click:
                    for row, col, rect in layout.keys:
                        if rect.collidepoint(raw.pos):
                            table.click_osk(row, col)
                return []
            for position, rect in layout.rows:
                if rect.collidepoint(raw.pos):
                    table.focus(position)
            return []
        if state.pending is not None:
            if click and state.pending.kind == "text":
                for row, col, rect in layout.keys:
                    if rect.collidepoint(raw.pos):
                        state.click_osk(row, col)
            return []
        for index, rect in layout.rows:
            if rect.collidepoint(raw.pos):
                state.focus_row(index)
                return [Event(Action.ACCEPT)] if click else []
        return []
    if state.mode == "edit":
        if click:
            for row, col, rect in layout.keys:
                if rect.collidepoint(raw.pos):
                    state.click_osk(row, col)
        return []
    for index, rect in enumerate(layout.sections):
        if rect.collidepoint(raw.pos):
            state.focus_section(index)
            return [Event(Action.ACCEPT)] if click else []
    for index, rect in layout.rows:
        if rect.collidepoint(raw.pos):
            state.focus_row(index)
            return [Event(Action.ACCEPT)] if click else []
    return []


def _draw(
    pygame: Any,
    surface: Any,
    fonts: _Fonts,
    state: Screen,
    layout: _Layout,
) -> None:
    widgets.backdrop(pygame, surface)
    if isinstance(state, ActionScreen):
        _draw_actions(pygame, surface, fonts, state, layout)
        return
    if isinstance(state, AddUserScreen):
        _draw_header(pygame, surface, fonts, "Users / Add user", "", t.MUTED)
        _draw_add_user(pygame, surface, fonts, state)
        _draw_footer(pygame, surface, fonts, _HINTS["add_user" if state.busy else "add_user_end"])
        return
    if isinstance(state, ManageUsersScreen):
        _draw_header(pygame, surface, fonts, "Users / Manage", "", t.MUTED)
        _draw_manage(pygame, surface, fonts, state, layout)
        dialog = state.state in ("confirm", "unsent")
        _draw_footer(pygame, surface, fonts, _HINTS["manage_dialog" if dialog else "manage_users"])
        return
    if isinstance(state, PickerScreen):
        _draw_header(pygame, surface, fonts, "Users", state.notice, t.WARN)
        _draw_picker(pygame, surface, fonts, state, layout)
        _draw_footer(pygame, surface, fonts, _HINTS["picker"])
        return
    if isinstance(state, HomeScreen):
        _draw_header(pygame, surface, fonts, "Home", state.notice, t.OK)
        _draw_home(pygame, surface, fonts, state, layout)
        _draw_footer(pygame, surface, fonts, _HINTS["home"])
        return
    status, color = ("Saved", t.OK) if state.saved else ("", t.MUTED)
    crumb = f"Settings / {state.sections[state.section]}"
    _draw_header(pygame, surface, fonts, crumb, status, color)
    _draw_settings(pygame, surface, fonts, state, layout)
    _draw_footer(pygame, surface, fonts, _HINTS[state.mode])
    if state.mode == "edit":
        _draw_editor(pygame, surface, fonts, state, layout)


def _draw_header(
    pygame: Any, surface: Any, fonts: _Fonts, crumb: str, status: str, status_color: t.Color
) -> None:
    width = surface.get_width()
    body_h = t.HEADER_H - t.BRIDGE_H
    pygame.draw.rect(surface, t.SURFACE, pygame.Rect(0, 0, width, t.HEADER_H))
    widgets.bridge(pygame, surface, body_h)
    scale = 3
    x = t.MARGIN
    x += widgets.wordmark(pygame, surface, x, (body_h - pixel.text_height(scale)) // 2, scale)
    x += t.GAP * 2
    pygame.draw.rect(surface, t.BORDER, pygame.Rect(x, 22, 2, body_h - 44))
    x += t.GAP * 2
    label = fonts.body.render(crumb, t.MUTED)
    surface.blit(label, (x, (body_h - label.get_height()) // 2))
    if status:
        tag = fonts.note.render(status, status_color)
        surface.blit(tag, (width - t.MARGIN - tag.get_width(), (body_h - tag.get_height()) // 2))


def _draw_footer(pygame: Any, surface: Any, fonts: _Fonts, hints: list[tuple[str, str]]) -> None:
    width, height = surface.get_size()
    top = height - t.FOOTER_H
    pygame.draw.rect(surface, t.SURFACE, pygame.Rect(0, top, width, t.FOOTER_H))
    pygame.draw.line(surface, t.BORDER, (0, top), (width, top))
    x = t.MARGIN
    for badge, label in hints:
        x += _badge(pygame, surface, fonts.note, badge, x, top + t.FOOTER_H // 2) + 8
        text = fonts.note.render(label, t.MUTED)
        surface.blit(text, (x, top + (t.FOOTER_H - text.get_height()) // 2))
        x += text.get_width() + t.GAP * 3


def _badge(pygame: Any, surface: Any, font: UiFont, text: str, x: int, cy: int) -> int:
    """Draw a button badge centred on cy; returns its width."""
    label = font.render(text, t.TEXT)
    height = label.get_height() + 6
    width = max(height, label.get_width() + 16)
    rect = pygame.Rect(x, cy - height // 2, width, height)
    pygame.draw.rect(surface, t.SURFACE_HI, rect, border_radius=height // 2)
    pygame.draw.rect(surface, t.BORDER, rect, width=1, border_radius=height // 2)
    surface.blit(label, label.get_rect(center=rect.center))
    return int(width)


def _draw_home(
    pygame: Any, surface: Any, fonts: _Fonts, state: HomeScreen, layout: _Layout
) -> None:
    width, height = surface.get_size()
    area = pygame.Rect(
        t.MARGIN,
        t.HEADER_H + t.MARGIN,
        width - 2 * t.MARGIN,
        height - t.HEADER_H - t.FOOTER_H - 2 * t.MARGIN,
    )
    cols = state.columns
    gap = t.GAP * 2
    tile_w = (area.width - gap * (cols - 1)) // cols
    tile_h = 188
    for index, tile in enumerate(state.tiles):
        row, col = divmod(index, cols)
        rect = pygame.Rect(
            area.x + col * (tile_w + gap), area.y + row * (tile_h + gap), tile_w, tile_h
        )
        layout.tiles.append(rect)
        focused = index == state.index
        band = t.BRIDGE[index % len(t.BRIDGE)] if tile.enabled else t.FAINT
        widgets.panel(
            pygame,
            surface,
            rect,
            fill=t.SURFACE_HI if focused else t.SURFACE,
            border=t.ACCENT if focused else t.BORDER,
        )
        if focused:
            widgets.focus_ring(pygame, surface, rect)
        surface.fill(band, (rect.x + 24, rect.y + 24, 28, 4))  # the tile's colour on the bridge
        number = pixel.text_surface(pygame, f"{index + 1:02d}", 2, t.FAINT)
        surface.blit(number, (rect.right - number.get_width() - 24, rect.y + 20))
        label_color = t.TEXT if tile.enabled else t.FAINT
        label = _fit_end(fonts.title, tile.label, rect.width - 48)
        surface.blit(fonts.title.render(label, label_color), (rect.x + 24, rect.y + 52))
        note = _fit_end(fonts.note, tile.description, rect.width - 48)
        note_color = t.MUTED if tile.enabled else t.FAINT
        surface.blit(fonts.note.render(note, note_color), (rect.x + 24, rect.y + 112))
        if not tile.enabled:
            widgets.caption(pygame, surface, "COMING SOON", rect.x + 24, rect.bottom - 34, t.FAINT)


def _draw_picker(
    pygame: Any, surface: Any, fonts: _Fonts, state: PickerScreen, layout: _Layout
) -> None:
    width, height = surface.get_size()
    top, bottom = t.HEADER_H, height - t.FOOTER_H
    card_w, card_h, gap = 280, 340, 24
    action_h = 60
    per_row = max(1, (width - 2 * t.MARGIN + gap) // (card_w + gap))
    count = len(state.users)
    first = 0
    if count > per_row:
        first = min(max(0, state.last_user - per_row // 2), count - per_row)
    visible = state.users[first : first + per_row]

    caption_h = pixel.text_height(4)
    block_h = caption_h + 36 + card_h + (action_h + 36 if state.actions else 0)
    y = top + max(t.MARGIN, (bottom - top - block_h) // 2)

    title = pixel.text_surface(pygame, "Who's playing?", 4, t.TEXT)
    surface.blit(title, ((width - title.get_width()) // 2, y))
    pygame.draw.rect(surface, t.ACCENT, pygame.Rect((width - 64) // 2, y + caption_h + 12, 64, 4))
    y += caption_h + 36

    total_w = len(visible) * card_w + max(0, len(visible) - 1) * gap
    x0 = (width - total_w) // 2
    hidden = pygame.Rect(-10, -10, 0, 0)
    layout.tiles.extend(hidden for _ in range(first))
    for offset, user in enumerate(visible):
        rect = pygame.Rect(x0 + offset * (card_w + gap), y, card_w, card_h)
        layout.tiles.append(rect)
        focused = state.row == 0 and first + offset == state.index
        widgets.panel(
            pygame,
            surface,
            rect,
            fill=t.SURFACE_HI if focused else t.SURFACE,
            border=t.ACCENT if focused else t.BORDER,
            border_width=1,
        )
        if focused:
            widgets.focus_ring(pygame, surface, rect)
        picture = pygame.Rect(0, 0, 168, 168)
        picture.midtop = (rect.centerx, rect.y + 32)
        widgets.avatar(pygame, surface, fonts, picture, user.name, user.picture)
        name = _fit_end(fonts.title, user.name, rect.width - 32)
        label = fonts.title.render(name, t.TEXT)
        surface.blit(label, label.get_rect(midtop=(rect.centerx, picture.bottom + 24)))
        note_y = picture.bottom + 24 + label.get_height() + 10
        if user.playing:
            note, color = "Playing now", t.OK
        elif user.queued:
            note, color = f"{user.queued} saves waiting", t.WARN
        else:
            note, color = "", t.MUTED
        if note:
            note_w = widgets.tag(pygame, surface, fonts.note, note, 0, -999, color)
            widgets.tag(
                pygame, surface, fonts.note, note, rect.centerx - note_w // 2, note_y, color
            )
    layout.tiles.extend(hidden for _ in range(count - first - len(visible)))

    if state.actions:
        y += card_h + 36
        button_w, button_gap = 240, 16
        row_w = len(state.actions) * button_w + (len(state.actions) - 1) * button_gap
        bx = (width - row_w) // 2
        for index, item in enumerate(state.actions):
            rect = pygame.Rect(bx + index * (button_w + button_gap), y, button_w, action_h)
            layout.tiles.append(rect)
            widgets.button(
                pygame,
                surface,
                fonts.body,
                rect,
                item.label,
                item.icon,
                item.role,
                state.row == 1 and index == state.index,
            )


def _draw_add_user(pygame: Any, surface: Any, fonts: _Fonts, state: AddUserScreen) -> None:
    width, height = surface.get_size()
    top, bottom = t.HEADER_H, height - t.FOOTER_H
    if state.state in ("done", "failed") or state.request is None:
        if state.state == "done" and state.added is not None:
            icon, tone, head = "check", t.OK, f"{state.added.name} is ready"
            line = "Login replaced." if state.added.replaced else "Pick them on the next screen."
        elif state.state == "failed":
            icon, tone, head, line = "warn", t.ERROR, "Could not add the user", state.message
        else:
            icon, tone, head, line = "dot", t.ACCENT, "Asking RomM", "One moment"
        glyph = pixel.icon_surface(pygame, icon, 8, tone)
        surface.blit(glyph, glyph.get_rect(center=(width // 2, top + 150)))
        title = fonts.title.render(head, t.TEXT)
        surface.blit(title, title.get_rect(center=(width // 2, top + 250)))
        text = fonts.body.render(_fit_end(fonts.body, line, width - 4 * t.MARGIN), t.MUTED)
        surface.blit(text, text.get_rect(center=(width // 2, top + 310)))
        return
    request = state.request
    area = pygame.Rect(0, top, width, bottom - top)
    side = area.height - 2 * t.MARGIN
    matrix = state.matrix
    qr_rect = pygame.Rect(t.MARGIN * 2, area.y + t.MARGIN, side, side)
    if matrix:
        n = len(matrix)
        quiet = 4  # modules of light border, as QR readers expect
        cell = max(1, side // (n + 2 * quiet))
        size = cell * (n + 2 * quiet)
        qr_rect = pygame.Rect(qr_rect.x, area.centery - size // 2, size, size)
        widgets.panel(pygame, surface, qr_rect.inflate(16, 16), fill=(255, 255, 255), border=None)
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    pygame.draw.rect(
                        surface,
                        (10, 12, 20),
                        (
                            qr_rect.x + (x + quiet) * cell,
                            qr_rect.y + (y + quiet) * cell,
                            cell,
                            cell,
                        ),
                    )
    left = qr_rect.right + t.MARGIN * 2
    room = width - left - t.MARGIN * 2
    lines = [
        (fonts.title, "Approve on your phone", t.TEXT),
        (fonts.note, "Scan the code, sign in to RomM and approve.", t.MUTED),
    ]
    y = area.y + 90
    for font, text, color in lines:
        surface.blit(font.render(_fit_end(font, text, room), color), (left, y))
        y += font.linesize + 14
    y += 18
    widgets.caption(pygame, surface, "OR TYPE THIS ADDRESS", left, y, t.FAINT)
    y += 34
    # RomM's page has no code field: the code travels in the address.
    address = request.verification_url_complete
    # Never cut the end: it carries the code. Break before the query when too wide.
    parts = [address]
    if fonts.body.size(address)[0] > room and "?" in address:
        head, query = address.split("?", 1)
        parts = [head, f"?{query}"]
    for text in parts:
        surface.blit(fonts.body.render(_fit_end(fonts.body, text, room), t.ACCENT), (left, y))
        y += fonts.body.linesize + 18
    widgets.caption(pygame, surface, "CODE TO CHECK", left, y, t.FAINT)
    y += 34
    code = pixel.text_surface(pygame, request.user_code.upper(), 6, t.TEXT)
    surface.blit(code, (left, y))
    y += code.get_height() + 30
    minutes, seconds = divmod(state.seconds_left, 60)
    surface.blit(
        fonts.note.render(f"Waiting... expires in {minutes}:{seconds:02d}", t.MUTED), (left, y)
    )


def _draw_manage(
    pygame: Any, surface: Any, fonts: _Fonts, state: ManageUsersScreen, layout: _Layout
) -> None:
    width, height = surface.get_size()
    row_h = 92
    area = pygame.Rect(
        t.MARGIN * 2,
        t.HEADER_H + t.MARGIN,
        width - 4 * t.MARGIN,
        height - t.HEADER_H - t.FOOTER_H - 2 * t.MARGIN - 36,
    )
    per_page = max(1, area.height // (row_h + t.GAP))
    first = min(max(0, state.index - per_page + 1), max(0, len(state.rows) - per_page))
    modal = state.state != "list"
    for slot, row in enumerate(state.rows[first : first + per_page]):
        index = first + slot
        rect = pygame.Rect(area.x, area.y + slot * (row_h + t.GAP), area.width, row_h)
        layout.rows.append((index, rect))
        focused = index == state.index and not modal
        widgets.panel(
            pygame,
            surface,
            rect,
            fill=t.SURFACE_HI if focused else t.SURFACE,
            border=t.ACCENT if focused else t.BORDER,
            border_width=2 if focused else 1,
        )
        widgets.avatar(
            pygame,
            surface,
            fonts,
            pygame.Rect(rect.x + 16, rect.y + 12, 68, 68),
            row.name,
            row.picture,
            cut=8,
        )
        name = fonts.body.render(row.name, t.TEXT)
        surface.blit(name, (rect.x + 104, rect.y + 14))
        x = rect.x + 104
        if row.playing:
            x += widgets.tag(pygame, surface, fonts.note, "Playing now", x, rect.y + 54, t.OK) + 24
        if row.queued:
            widgets.tag(
                pygame, surface, fonts.note, f"{row.queued} saves waiting", x, rect.y + 54, t.WARN
            )
        label = "Remove" if not row.locked else "Locked"
        tone = t.ERROR if not row.locked else t.FAINT
        text = fonts.note.render(label, tone)
        surface.blit(
            text, (rect.right - text.get_width() - 24, rect.centery - text.get_height() // 2)
        )
    if state.message and state.state in ("list", "result"):
        note = fonts.note.render(_fit_end(fonts.note, state.message, area.width), t.WARN)
        surface.blit(note, (area.x, area.bottom + 8))
    if state.state == "confirm":
        _draw_choice_dialog(
            pygame,
            surface,
            fonts,
            f"Remove {state.target}?",
            [
                "Their saved games are sent to RomM first,",
                "their RomM login is revoked and the profile is deleted.",
            ],
            ("Cancel", "Remove"),
            state.choice,
        )
    elif state.state == "unsent":
        reason = f"({state.message})" if state.message else ""
        _draw_choice_dialog(
            pygame,
            surface,
            fonts,
            "Saves could not be sent",
            [
                f"{state.unsent} file(s) of {state.target} still waiting {reason}".strip(),
                "Remove anyway and throw them away?",
            ],
            ("Cancel", "Remove anyway"),
            state.choice,
        )
    elif state.state == "working":
        _draw_dialog(
            pygame, surface, fonts, "Removing", ["Sending saves and revoking the login..."], [], 200
        )


def _draw_choice_dialog(
    pygame: Any,
    surface: Any,
    fonts: _Fonts,
    title: str,
    body: list[str],
    labels: tuple[str, str],
    choice: int,
) -> None:
    """A dialog with a safe button (left, preselected) and a destructive one (right)."""
    panel = _draw_dialog(pygame, surface, fonts, title, body, [], 300)
    for index, (label, role) in enumerate(zip(labels, ("neutral", "danger"), strict=True)):
        rect = pygame.Rect(0, 0, 270, 60)
        rect.bottomleft = (panel.x + 28 + index * 290, panel.bottom - 24)
        widgets.button(pygame, surface, fonts.body, rect, label, None, role, index == choice)


def _draw_settings(
    pygame: Any, surface: Any, fonts: _Fonts, state: SettingsScreen, layout: _Layout
) -> None:
    width, height = surface.get_size()
    top = t.HEADER_H + t.MARGIN
    bottom = height - t.FOOTER_H - 44  # room for the message line
    side_w = 240

    # Sections: a rail of cards; the open one stays lit while its rows have the focus
    item_h = fonts.body.linesize + 20
    rail = []
    for index, name in enumerate(state.sections):
        rect = pygame.Rect(t.MARGIN, top + index * (item_h + t.GAP), side_w, item_h)
        layout.sections.append(rect)
        rail.append((index == state.section, rect, name))
    for current, rect, name in _focus_last(rail, lambda i: i[0] and state.mode == "sections"):
        _card(pygame, surface, rect, current and state.mode == "sections", current, cut=8)
        label = _fit_end(fonts.body, name, rect.width - 32)
        color = t.TEXT if current else t.MUTED
        surface.blit(fonts.body.render(label, color), (rect.x + 16, rect.y + 10))

    # Rows: label with its description underneath, value on the right
    rows_x = t.MARGIN + side_w + t.GAP * 3
    area = pygame.Rect(rows_x, top, width - rows_x - t.MARGIN - 14, bottom - top)
    row_h = fonts.body.linesize + fonts.note.linesize + 22
    visible = max(1, area.height // (row_h + t.GAP))
    total = len(state.rows)
    first = max(0, min(state.row - visible // 2, total - visible))
    shown = []
    for position, setting in enumerate(state.rows[first : first + visible]):
        index = first + position
        rect = pygame.Rect(area.x, area.y + position * (row_h + t.GAP), area.width, row_h)
        layout.rows.append((index, rect))
        shown.append((index == state.row and state.mode != "sections", rect, setting))
    for focused, rect, setting in _focus_last(shown, lambda i: i[0]):
        _card(pygame, surface, rect, focused)
        value = display_text(state.config, setting) or "-"
        value_w = rect.width // 2 - 24
        value_color = t.ACCENT if focused else t.MUTED
        rendered = fonts.body.render(_fit(fonts.body, value, value_w), value_color)
        surface.blit(rendered, (rect.right - rendered.get_width() - 20, rect.y + 10))
        label_w = rect.width - value_w - 64
        label = _fit_end(fonts.body, setting.label, label_w)
        surface.blit(fonts.body.render(label, t.TEXT), (rect.x + 20, rect.y + 8))
        note = _fit_end(fonts.note, setting.description, rect.width - 40)
        note_y = rect.y + 12 + fonts.body.linesize
        surface.blit(fonts.note.render(note, t.MUTED), (rect.x + 20, note_y))

    if total > visible:
        track = pygame.Rect(area.right + 6, area.y, 6, area.height)
        _scrollbar(pygame, surface, track, visible, total, first)

    if state.error:
        text = _fit_end(fonts.note, state.error, width - 2 * t.MARGIN)
        message = fonts.note.render(text, t.ERROR)
        surface.blit(message, (t.MARGIN, height - t.FOOTER_H - 34))


def _draw_actions(
    pygame: Any, surface: Any, fonts: _Fonts, state: ActionScreen, layout: _Layout
) -> None:
    width, height = surface.get_size()
    command = state.command
    running = state.mode in ("running", "done")
    crumb = f"{state.title} / {command.label}" if running and command else state.title
    status, color = "", t.MUTED
    if state.mode == "running":
        status, color = ("Cancelling..." if state.cancelled else "Running..."), t.MUTED
    elif state.mode == "done":
        ok = state.exit_code == 0
        status = "Done" if ok else f"Failed (exit {state.exit_code})"
        color = t.OK if ok else t.ERROR
    if state.table is not None:
        crumb += f" / {state.table.table.title or 'Table'}"
    _draw_header(pygame, surface, fonts, crumb, status, color)
    prompt = state.pending
    hints: str = state.mode
    if prompt is not None:
        hints = {"confirm": "ask_confirm", "choice": "ask_choice"}.get(prompt.kind, "edit")
    if state.table is not None:
        hints = "table"
    footer = list(_HINTS[hints])
    if running and prompt is None and state.table is None and state.browsable:
        footer.insert(0, ("A", "Browse table"))
    _draw_footer(pygame, surface, fonts, footer)

    top = t.HEADER_H + t.MARGIN
    if state.table is not None:
        _draw_table_view(pygame, surface, fonts, state.table, layout)
        return
    if running:
        _draw_log(
            pygame,
            surface,
            fonts,
            state,
            pygame.Rect(t.MARGIN, top, width - 2 * t.MARGIN, height - t.FOOTER_H - t.MARGIN - top),
        )
        if prompt is not None:
            _draw_prompt(pygame, surface, fonts, state, layout)
        return

    area = pygame.Rect(t.MARGIN, top, width - 2 * t.MARGIN - 14, height - t.FOOTER_H - top - 20)
    row_h = fonts.body.linesize + fonts.note.linesize + 22
    visible = max(1, area.height // (row_h + t.GAP))
    total = len(state.entries)
    first = max(0, min(state.index - visible // 2, total - visible))
    shown = []
    for position, entry in enumerate(state.entries[first : first + visible]):
        index = first + position
        rect = pygame.Rect(area.x, area.y + position * (row_h + t.GAP), area.width, row_h)
        layout.rows.append((index, rect))
        shown.append((index == state.index, rect, entry))
    for focused, rect, entry in _focus_last(shown, lambda i: i[0]):
        _card(pygame, surface, rect, focused)
        label = _fit_end(fonts.body, entry.label, rect.width - 80)
        surface.blit(fonts.body.render(label, t.TEXT), (rect.x + 20, rect.y + 8))
        note = _fit_end(fonts.note, entry.description, rect.width - 40)
        note_y = rect.y + 12 + fonts.body.linesize
        surface.blit(fonts.note.render(note, t.MUTED), (rect.x + 20, note_y))
        if isinstance(entry, Link):  # opens another screen
            tone = t.ACCENT if focused else t.FAINT
            chevron = pixel.icon_surface(pygame, "chevron", 3, tone)
            pos = (rect.right - chevron.get_width() - 20, rect.centery - chevron.get_height() // 2)
            surface.blit(chevron, pos)
    if total > visible:
        _scrollbar(
            pygame,
            surface,
            pygame.Rect(area.right + 6, area.y, 6, area.height),
            visible,
            total,
            first,
        )
    if state.mode == "confirm" and command is not None:
        _draw_confirm(pygame, surface, fonts, command.label, command.description)


def _card(
    pygame: Any, surface: Any, rect: Any, focused: bool, selected: bool = False, cut: int = 10
) -> None:
    """A list row as a cut-corner card; the focused one is raised and ringed."""
    widgets.panel(
        pygame,
        surface,
        rect,
        fill=t.SURFACE_HI if focused or selected else t.SURFACE,
        border=t.ACCENT if focused else t.BORDER,
        border_width=2 if focused else 1,
        cut=cut,
        raised=focused,
    )
    if focused:
        widgets.focus_ring(pygame, surface, rect, cut)


def _focus_last(items: list[Any], is_focused: Callable[[Any], bool]) -> list[Any]:
    """Draw order that puts the focused card last, so its glow is not painted over."""
    return [i for i in items if not is_focused(i)] + [i for i in items if is_focused(i)]


def _scrollbar(pygame: Any, surface: Any, track: Any, visible: int, total: int, first: int) -> None:
    pygame.draw.rect(surface, t.SURFACE, track, border_radius=3)
    thumb_h = max(24, track.height * visible // total)
    thumb_y = track.y + (track.height - thumb_h) * first // max(1, total - visible)
    thumb = pygame.Rect(track.x, thumb_y, track.width, thumb_h)
    pygame.draw.rect(surface, t.FAINT, thumb, border_radius=3)


def _draw_dialog(
    pygame: Any,
    surface: Any,
    fonts: _Fonts,
    title: str,
    body: list[str],
    buttons: list[tuple[str, str]],
    height: int = 250,
) -> Any:
    """Dimmed backdrop with a centred panel; returns the panel rect."""
    width, full_height = surface.get_size()
    shade = pygame.Surface((width, full_height), pygame.SRCALPHA)
    shade.fill((0, 0, 0, 150))
    surface.blit(shade, (0, 0))
    panel = pygame.Rect(0, 0, min(760, width - 2 * t.MARGIN), height)
    panel.center = (width // 2, full_height // 2)
    widgets.panel(pygame, surface, panel, border=t.ACCENT, border_width=2, lift=10)
    surface.fill(t.ACCENT, (panel.x + 28, panel.y + 24, 28, 4))
    surface.blit(fonts.title.render(title, t.TEXT), (panel.x + 28, panel.y + 34))
    y = panel.y + 100
    for index, line in enumerate(body):
        font = fonts.body if index == 0 else fonts.note
        color = t.TEXT if index == 0 else t.MUTED
        surface.blit(font.render(_fit_end(font, line, panel.width - 56), color), (panel.x + 28, y))
        y += font.linesize + 6
    x, cy = panel.x + 28, panel.bottom - 36
    for badge, label in buttons:
        x += _badge(pygame, surface, fonts.note, badge, x, cy) + 8
        x += surface.blit(fonts.note.render(label, t.TEXT), (x, cy - 12)).width + 36
    return panel


def _draw_confirm(pygame: Any, surface: Any, fonts: _Fonts, label: str, detail: str) -> None:
    _draw_dialog(
        pygame, surface, fonts, "Run this?", [label, detail], [("A", "Run"), ("B", "Cancel")]
    )


def _draw_prompt(
    pygame: Any, surface: Any, fonts: _Fonts, state: ActionScreen, layout: _Layout
) -> None:
    """The question the running command is waiting on."""
    prompt = state.pending
    if prompt is None:
        return
    measure = _measurer(fonts.body)
    lines = wrap(measure, prompt.question, min(760, surface.get_width() - 2 * t.MARGIN) - 56)
    if prompt.kind == "text":
        _draw_text_editor(
            pygame, surface, fonts, " ".join(lines), state.osk, prompt.secret, "", layout
        )
    elif prompt.kind == "confirm":
        _draw_dialog(
            pygame, surface, fonts, "Question", lines[:3], [("A", "Yes"), ("B", "No")], 260
        )
    else:
        panel = _draw_dialog(pygame, surface, fonts, "Question", lines[:3], [("A", "Select")], 330)
        x, y = panel.x + 28, panel.y + 176
        for index, choice in enumerate(prompt.choices):
            chip = fonts.body.render(choice, t.TEXT)
            rect = pygame.Rect(x, y, chip.get_width() + 40, chip.get_height() + 16)
            role = "primary" if index == state.choice else "neutral"
            widgets.button(
                pygame, surface, fonts.body, rect, choice, None, role, index == state.choice
            )
            x = rect.right + 14


def _measurer(font: UiFont) -> Any:
    return lambda text: font.size(text)[0]


_TONE_COLOR = {"ok": t.OK, "warn": t.WARN, "error": t.ERROR}
_STATUS_STYLE = {
    "ok": ("check", t.OK),
    "warn": ("warn", t.WARN),
    "error": ("cross", t.ERROR),
}


def _draw_log(pygame: Any, surface: Any, fonts: _Fonts, state: ActionScreen, area: Any) -> None:
    widgets.panel(pygame, surface, area, raised=False)
    inner = area.inflate(-32, -24)
    font = fonts.log
    line_h = font.linesize
    visible = max(1, inner.height // line_h)
    state.page = visible
    lines, widest = layout_blocks(list(state.lines)[-300:], _measurer(font), inner.width - 12)
    if not lines:
        lines = layout_blocks([Text("Starting...")], _measurer(font), inner.width)[0]
    state.scroll = min(state.scroll, max(0, len(lines) - visible))
    state.pan = min(state.pan, max(0, widest - inner.width))
    end = len(lines) - state.scroll
    previous_clip = surface.get_clip()
    surface.set_clip(inner)
    for position, line in enumerate(lines[max(0, end - visible) : end]):
        y = inner.y + position * line_h
        indent = STATUS_INDENT if line.indent else 0
        if line.kind == "text":
            surface.blit(font.render(line.text or " ", t.TEXT), (inner.x + indent, y))
        elif line.kind == "title":
            surface.blit(font.render(line.text, t.TEXT), (inner.x - state.pan, y))
        elif line.kind == "note":
            surface.blit(font.render(line.text, t.MUTED), (inner.x - state.pan + indent, y))
        elif line.kind == "section":
            surface.fill(t.ACCENT, (inner.x, y + line_h // 2 - 2, 14, 4))
            title = font.render(line.text, t.ACCENT)
            surface.blit(title, (inner.x + 26, y))
        elif line.kind == "record":
            dot = pixel.icon_surface(pygame, "dot", 3, _TONE_COLOR.get(line.tone, t.FAINT))
            surface.blit(dot, (inner.x + 4, y + (line_h - dot.get_height()) // 2))
            surface.blit(font.render(line.text, t.TEXT), (inner.x + STATUS_INDENT, y))
        elif line.kind == "fields":
            x = inner.x + STATUS_INDENT
            for label, value, field_tone in zip(
                line.cells[::2], line.cells[1::2], line.tones[1::2], strict=True
            ):
                label_img = font.render(label, t.FAINT)
                surface.blit(label_img, (x, y))
                x += label_img.get_width() + 10
                value_img = font.render(value, _TONE_COLOR.get(field_tone, t.MUTED))
                surface.blit(value_img, (x, y))
                x += value_img.get_width() + FIELD_GAP
        elif line.kind in _STATUS_STYLE:
            icon, tone = _STATUS_STYLE[line.kind]
            glyph = pixel.icon_surface(pygame, icon, 3, tone)
            surface.blit(glyph, (inner.x + 4, y + (line_h - glyph.get_height()) // 2))
            surface.blit(font.render(line.text, t.TEXT), (inner.x + STATUS_INDENT, y))
        elif line.kind in ("head", "row"):
            _draw_table_line(pygame, surface, font, line, inner.x - state.pan, y, line_h)
    surface.set_clip(previous_clip)
    if len(lines) > visible:
        track = pygame.Rect(area.right - 12, inner.y, 6, inner.height)
        _scrollbar(pygame, surface, track, visible, len(lines), max(0, end - visible))


def _draw_table_view(
    pygame: Any, surface: Any, fonts: _Fonts, view: TableScreen, layout: _Layout
) -> None:
    width, height = surface.get_size()
    font, note = fonts.log, fonts.note
    line_h = font.linesize + 6
    x0, x1 = t.MARGIN, width - t.MARGIN
    y = t.HEADER_H + 16

    # Filter chips and counts
    if view.filter_column is not None:
        label = note.render(f"{view.filter_label}:", t.MUTED)
        surface.blit(label, (x0, y + 4))
        x = x0 + label.get_width() + 12
        first = max(0, view.filter_index - 3)
        for index in range(first, len(view.filter_values)):
            value = view.filter_values[index]
            chip = note.render(f"{value} {view.count_for(value)}", t.TEXT)
            rect = pygame.Rect(x, y, chip.get_width() + 24, chip.get_height() + 10)
            if rect.right > x1 - 200:
                break
            focused = index == view.filter_index
            widgets.panel(
                pygame,
                surface,
                rect,
                fill=t.ACCENT_DIM if focused else t.SURFACE,
                border=t.ACCENT if focused else t.BORDER,
                border_width=2 if focused else 1,
                cut=6,
                raised=False,
            )
            surface.blit(chip, (rect.x + 12, rect.y + 5))
            x = rect.right + 8
    count = note.render(f"{len(view.view)} of {view.total} rows", t.MUTED)
    surface.blit(count, (x1 - count.get_width(), y + 4))
    y += note.linesize + 16
    if view.query:
        surface.blit(note.render(f"Search: {view.query}   (B clears)", t.ACCENT), (x0, y))
        y += note.linesize + 6
    for name, prefix in zip(view.table.columns, view.prefixes, strict=False):
        if prefix:
            text = f"{name}: {shorten(prefix, 110)}..."
            surface.blit(note.render(text, t.MUTED), (x0, y))
            y += note.linesize + 2
    y += 6

    # Rows
    detail_h = min(170, (height - y) * 3 // 10)
    area = pygame.Rect(x0, y, x1 - x0 - 14, height - t.FOOTER_H - detail_h - y - 24)
    visible = max(1, area.height // line_h - 1)  # one line goes to the header
    measure = _measurer(font)
    char_w = max(1, measure("0"))
    sample = [view.row_cells(i) for i in range(min(len(view.view), 400))]
    chars = [
        max([len(name)] + [len(row[i]) for row in sample if i < len(row)])
        for i, name in enumerate(view.table.columns)
    ]
    room = area.width // char_w - 2 * len(chars)
    while sum(chars) > room and max(chars) > 8:
        chars[chars.index(max(chars))] -= 1
    columns = [c * char_w + 2 * char_w for c in chars]
    right = [
        bool(sample)
        and all(i < len(r) and r[i].replace(",", "").replace(".", "").isdigit() for r in sample)
        for i in range(len(chars))
    ]

    head = pygame.Rect(area.x, area.y, area.width, line_h)
    pygame.draw.rect(surface, t.SURFACE_HI, head)
    cx = area.x + 6
    for name, w in zip(view.table.columns, columns, strict=True):
        surface.blit(font.render(shorten(name, w // char_w), t.ACCENT), (cx, area.y + 3))
        cx += w
    top_row = max(0, min(view.cursor - visible // 2, len(view.view) - visible))
    for offset in range(min(visible, len(view.view) - top_row)):
        position = top_row + offset
        rect = pygame.Rect(area.x, area.y + (offset + 1) * line_h, area.width, line_h)
        layout.rows.append((position, rect))
        focused = position == view.cursor
        if focused:
            pygame.draw.rect(surface, t.ACCENT_DIM, rect)
        elif offset % 2:
            pygame.draw.rect(surface, t.BG, rect)
        cx = area.x + 6
        for i, (cell, w) in enumerate(zip(view.row_cells(position), columns, strict=False)):
            text = font.render(shorten(cell, w // char_w - 1), t.TEXT)
            offset_x = w - 2 * char_w - text.get_width() if right[i] else 0
            surface.blit(text, (cx + offset_x, rect.y + 3))
            cx += w
    if not view.view:
        surface.blit(note.render("No rows match.", t.MUTED), (area.x + 6, area.y + line_h + 6))
    if len(view.view) > visible:
        track = pygame.Rect(area.right + 6, area.y + line_h, 6, area.height - line_h)
        _scrollbar(pygame, surface, track, visible, len(view.view), top_row)

    # Full selected row
    panel = pygame.Rect(x0, height - t.FOOTER_H - detail_h - 8, x1 - x0, detail_h)
    widgets.panel(pygame, surface, panel, raised=False)
    row = view.current
    if row is not None:
        label_w = max(font.size(name)[0] for name in view.table.columns) + 20
        py = panel.y + 10
        for name, value in zip(view.table.columns, row, strict=False):
            pieces = wrap(measure, value or "-", panel.width - label_w - 28)
            if py + line_h * len(pieces) > panel.bottom - 4:
                break
            surface.blit(font.render(name, t.MUTED), (panel.x + 14, py))
            for piece in pieces:
                surface.blit(font.render(piece, t.TEXT), (panel.x + 14 + label_w, py))
                py += line_h
    if view.mode == "search":
        _draw_text_editor(pygame, surface, fonts, "Search all columns", view.osk, False, "", layout)


def _draw_table_line(
    pygame: Any, surface: Any, font: UiFont, line: Any, x: int, y: int, line_h: int
) -> None:
    if line.kind == "head" or line.alt:
        band = pygame.Rect(x - 6, y, sum(line.widths), line_h)
        pygame.draw.rect(surface, t.SURFACE_HI if line.kind == "head" else t.BG, band)
    color = t.ACCENT if line.kind == "head" else t.TEXT
    for cell, width, right in zip(line.cells, line.widths, line.right, strict=False):
        text = font.render(cell, color)
        offset = width - 18 - text.get_width() if right else 0
        surface.blit(text, (x + offset, y))
        x += width


def _fit(font: UiFont, text: str, max_width: int) -> str:
    """Keep the tail of text, e.g. the end of a long path."""
    if font.size(text)[0] <= max_width:
        return text
    while text and font.size("…" + text)[0] > max_width:
        text = text[1:]
    return "…" + text


def _fit_end(font: UiFont, text: str, max_width: int) -> str:
    """Keep the head of text, e.g. the start of a description."""
    if font.size(text)[0] <= max_width:
        return text
    while text and font.size(text + "…")[0] > max_width:
        text = text[:-1]
    return text + "…"


def _draw_editor(
    pygame: Any, surface: Any, fonts: _Fonts, state: SettingsScreen, layout: _Layout
) -> None:
    layout.sections.clear()
    layout.rows.clear()
    setting = state.current
    secret = setting.kind == "secret"
    _draw_text_editor(pygame, surface, fonts, setting.key, state.osk, secret, state.error, layout)


def _draw_text_editor(
    pygame: Any,
    surface: Any,
    fonts: _Fonts,
    label: str,
    osk: OnScreenKeyboard,
    secret: bool,
    error: str,
    layout: _Layout,
) -> None:
    """Dimmed backdrop with the text box and on-screen keyboard."""
    width, height = surface.get_size()
    shade = pygame.Surface((width, height), pygame.SRCALPHA)
    shade.fill((0, 0, 0, 150))
    surface.blit(shade, (0, 0))
    panel = pygame.Rect(0, 0, min(880, width - 2 * t.MARGIN), min(520, height - 2 * t.MARGIN))
    panel.center = (width // 2, height // 2)
    widgets.panel(pygame, surface, panel, border=t.ACCENT, border_width=2, lift=10)
    surface.blit(
        fonts.note.render(_fit_end(fonts.note, label, panel.width - 48), t.MUTED),
        (panel.x + 24, panel.y + 18),
    )
    shown = "•" * len(osk.buffer) if secret else osk.buffer
    box = pygame.Rect(panel.x + 24, panel.y + 52, panel.width - 48, 52)
    widgets.panel(
        pygame, surface, box, fill=t.BG, border=t.ACCENT, border_width=2, cut=8, raised=False
    )
    typed = fonts.body.render(_fit(fonts.body, shown, box.width - 44), t.TEXT)
    surface.blit(typed, (box.x + 14, box.y + (box.height - typed.get_height()) // 2))
    caret_x = box.x + 16 + typed.get_width()
    pygame.draw.rect(surface, t.TEXT, pygame.Rect(caret_x, box.y + 12, 2, box.height - 24))
    if error:
        message = fonts.note.render(_fit_end(fonts.note, error, box.width), t.ERROR)
        surface.blit(message, (box.x, box.bottom + 8))

    grid = osk.grid
    gap, key_h = 6, 50
    top = box.bottom + 44
    key_h = min(key_h, (panel.bottom - 24 - top - gap * (len(grid) - 1)) // len(grid))
    for row_index, keys in enumerate(grid):
        key_w = (panel.width - 48 - gap * (len(keys) - 1)) // len(keys)
        for col_index, key in enumerate(keys):
            x = panel.x + 24 + col_index * (key_w + gap)
            rect = pygame.Rect(x, top + row_index * (key_h + gap), key_w, key_h)
            layout.keys.append((row_index, col_index, rect))
            focused = (row_index, col_index) == (osk.row, osk.col)
            widgets.panel(
                pygame,
                surface,
                rect,
                fill=t.ACCENT_DIM if focused else t.SURFACE_HI,
                border=t.ACCENT if focused else t.BORDER,
                border_width=2 if focused else 1,
                cut=6,
                raised=False,
            )
            label_surface = fonts.body.render(key, t.TEXT)
            surface.blit(label_surface, label_surface.get_rect(center=rect.center))

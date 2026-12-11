"""Home screen state: a grid of tiles leading to the other screens."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from bifrost.gui.inputs import Action, Event


@dataclass(frozen=True)
class Tile:
    key: str
    label: str
    description: str
    enabled: bool = True
    avatar: Path | None = None  # a picture to show on the tile (user picker)


TILES = (
    Tile("settings", "Settings", "Connection, paths, options"),
    Tile("setup", "Setup", "Connect to RomM, enroll device"),
    Tile("sync", "Sync", "Library, gamelists and saves"),
    Tile("services", "Services", "Timers and ES-DE hooks"),
    Tile("maintenance", "Maintenance", "Diagnostics, cache, scan"),
    Tile("users", "Users", "Who is playing; saves follow the user"),
)
COLUMNS = 3


class HomeScreen:
    """Move over the tiles; opening an enabled one sets ``opened`` for the app to act on."""

    mode = "home"

    def __init__(
        self, tiles: tuple[Tile, ...] = TILES, columns: int = COLUMNS, title: str = "Home"
    ) -> None:
        self.title = title
        self.notice = ""  # a short result shown in the header, e.g. who is playing now
        self.tiles = tiles
        self.columns = columns
        self.index = 0
        self.opened: str | None = None
        self.done = False

    @property
    def current(self) -> Tile:
        return self.tiles[self.index]

    def handle(self, event: Event) -> None:
        action = event.action
        step = {
            Action.LEFT: -1,
            Action.RIGHT: 1,
            Action.UP: -self.columns,
            Action.DOWN: self.columns,
        }.get(action)
        if step is not None:
            moved = self.index + step
            # Horizontal moves stay on their row; vertical moves stop at the grid edge.
            same_row = moved // self.columns == self.index // self.columns
            if 0 <= moved < len(self.tiles) and (abs(step) != 1 or same_row):
                self.index = moved
        elif action in (Action.ACCEPT, Action.CONFIRM):
            if self.current.enabled:
                self.opened = self.current.key
        elif action is Action.BACK:
            self.done = True

    def focus(self, index: int) -> None:
        if 0 <= index < len(self.tiles):
            self.index = index

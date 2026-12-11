"""The "Who's playing?" screen: a row of user cards and a row of secondary actions."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from bifrost.gui.inputs import Action, Event


@dataclass(frozen=True)
class UserCard:
    key: str
    name: str
    playing: bool = False
    queued: int = 0  # saves waiting to be sent
    picture: Path | None = None


@dataclass(frozen=True)
class PickerAction:
    key: str
    label: str
    icon: str
    role: str = "neutral"  # primary | neutral | danger


class PickerScreen:
    """Move over the users (left/right) and the actions below them (down/up).

    Opening an entry sets ``opened`` to its key for the app to act on; B leaves.
    """

    mode = "picker"
    title = "Who's playing?"

    def __init__(self, users: tuple[UserCard, ...], actions: tuple[PickerAction, ...] = ()) -> None:
        self.users = users
        self.actions = actions
        self.row = 0
        self.index = next((i for i, user in enumerate(users) if user.playing), 0)
        self.last_user = self.index  # the user card to keep in view while an action is focused
        self.opened: str | None = None
        self.done = False
        self.notice = ""
        if not users and actions:
            self.row = 1

    @property
    def _row_size(self) -> int:
        return len(self.users) if self.row == 0 else len(self.actions)

    def handle(self, event: Event) -> None:
        action = event.action
        if action is Action.LEFT:
            self.index = max(0, self.index - 1)
        elif action is Action.RIGHT:
            self.index = min(self._row_size - 1, self.index + 1)
        elif action is Action.DOWN and self.row == 0 and self.actions:
            self.row, self.index = 1, min(self.index, len(self.actions) - 1)
        elif action is Action.UP and self.row == 1 and self.users:
            self.row, self.index = 0, min(self.index, len(self.users) - 1)
        elif action in (Action.ACCEPT, Action.CONFIRM) and self._row_size:
            self.opened = (self.users if self.row == 0 else self.actions)[self.index].key
        elif action is Action.BACK:
            self.done = True
        if self.row == 0:
            self.last_user = self.index

    def focus(self, flat_index: int) -> None:
        """Focus by position in drawing order: every user, then every action."""
        if 0 <= flat_index < len(self.users):
            self.row, self.index = 0, flat_index
            self.last_user = flat_index
        elif flat_index - len(self.users) < len(self.actions):
            self.row, self.index = 1, flat_index - len(self.users)

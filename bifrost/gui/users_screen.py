"""Screens that add a user (approve a login on a phone) and manage or remove users.

Both do their slow work (RomM calls) on a background thread; the app polls ``tick``.
The RomM calls are injected so the screens can be driven without a server.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bifrost.add_user import AddedUser, AddUserCancelled
from bifrost.device_auth import DeviceAuthRequest
from bifrost.errors import BifrostError
from bifrost.gui.inputs import Action, Event
from bifrost.users import RemovalResult, UnsentSavesError

QrMatrix = list[list[bool]]


class AddUserScreen:
    """Show the link, code and QR to approve, then wait for the approval.

    ``begin`` returns the request to show; ``finish`` waits (until the event is set)
    and stores the new profile. A fixed order: asking, waiting, then done or failed.
    """

    mode = "add_user"
    title = "Add user"

    def __init__(
        self,
        begin: Callable[[], DeviceAuthRequest],
        finish: Callable[[DeviceAuthRequest, threading.Event], AddedUser],
        qr: Callable[[str], QrMatrix | None],
    ) -> None:
        self._begin, self._finish, self._qr = begin, finish, qr
        self.state = "asking"  # asking | waiting | done | failed
        self.request: DeviceAuthRequest | None = None
        self.matrix: QrMatrix | None = None
        self.added: AddedUser | None = None
        self.message = ""
        self.done = False
        self.started = time.monotonic()
        self._cancel = threading.Event()
        self._seen = (self.state, -1)
        self._thread = threading.Thread(target=self._work, daemon=True)
        self._thread.start()

    @property
    def busy(self) -> bool:
        return self.state in ("asking", "waiting")

    @property
    def seconds_left(self) -> int:
        if self.request is None:
            return 0
        return max(0, int(self.request.expires_in - (time.monotonic() - self.started)))

    def _work(self) -> None:
        try:
            request = self._begin()
            self.matrix = self._qr(request.verification_url_complete)
            self.started = time.monotonic()
            self.request = request
            self.state = "waiting"
            self.added = self._finish(request, self._cancel)
            self.state = "done"
        except AddUserCancelled:
            pass
        except BifrostError as exc:
            self.message = str(exc)
            self.state = "failed"

    def tick(self) -> bool:
        """True when something visible changed (state, or the countdown's next second)."""
        now = (self.state, self.seconds_left if self.state == "waiting" else -1)
        changed, self._seen = now != self._seen, now
        return changed

    def handle(self, event: Event) -> None:
        if event.action is Action.BACK or (
            event.action in (Action.ACCEPT, Action.CONFIRM) and not self.busy
        ):
            self._cancel.set()
            self.done = True

    def shutdown(self) -> None:
        self._cancel.set()


@dataclass(frozen=True)
class UserRow:
    name: str
    picture: Path | None = None
    queued: int = 0  # saves waiting to be sent
    playing: bool = False
    legacy: bool = False  # the login kept in config.toml, not a profile of its own

    @property
    def locked(self) -> str:
        """Why this user cannot be removed, or empty."""
        if self.playing:
            return "Playing now: switch to someone else first"
        if self.legacy:
            return "This login lives in config.toml"
        return ""


class ManageUsersScreen:
    """A list of users; removing one asks first and says what will happen.

    ``remove(name, discard)`` raises ``UnsentSavesError`` when queued saves cannot be sent,
    which offers to throw them away. ``load`` returns the current rows.
    """

    mode = "manage_users"
    title = "Manage users"

    def __init__(
        self,
        load: Callable[[], tuple[UserRow, ...]],
        remove: Callable[[str, bool], RemovalResult],
    ) -> None:
        self._load, self._remove = load, remove
        self.rows = load()
        self.index = 0
        self.state = "list"  # list | confirm | working | unsent | result
        self.choice = 0  # in a dialog: 0 is the safe button
        self.target = ""
        self.message = ""
        self.unsent = 0
        self.done = False
        self.removed = False  # something was removed: the app refreshes the picker
        self._outcome: tuple[str, str] | None = None
        self._lock = threading.Lock()

    @property
    def busy(self) -> bool:
        return self.state == "working"

    def focus(self, index: int) -> None:
        if self.state == "list" and 0 <= index < len(self.rows):
            self.index = index

    def handle(self, event: Event) -> None:
        action = event.action
        if self.state == "working":
            return
        if self.state == "list":
            self._handle_list(action)
        elif self.state == "result":
            if action in (Action.ACCEPT, Action.CONFIRM, Action.BACK):
                self.state = "list"
        elif action in (Action.LEFT, Action.RIGHT):
            self.choice = 1 - self.choice
        elif action is Action.BACK:
            self.state = "list"
        elif action in (Action.ACCEPT, Action.CONFIRM):
            if self.choice == 0:
                self.state = "list"
            else:
                self._start(discard=self.state == "unsent")

    def _handle_list(self, action: Action) -> None:
        if action is Action.UP:
            self.index = max(0, self.index - 1)
        elif action is Action.DOWN:
            self.index = min(len(self.rows) - 1, self.index + 1)
        elif action is Action.BACK:
            self.done = True
        elif action in (Action.ACCEPT, Action.CONFIRM) and self.rows:
            row = self.rows[self.index]
            if row.locked:
                self.message = row.locked
                return
            self.message = ""
            self.target, self.state, self.choice = row.name, "confirm", 0

    def _start(self, discard: bool) -> None:
        self.state = "working"
        threading.Thread(target=self._work, args=(self.target, discard), daemon=True).start()

    def _work(self, name: str, discard: bool) -> None:
        try:
            result = self._remove(name, discard)
        except UnsentSavesError as exc:
            self.unsent = exc.count
            outcome = ("unsent", exc.reason.strip(" ()"))
        except BifrostError as exc:
            outcome = ("result", str(exc))
        else:
            self.removed = True
            if result.revoked:
                text = f"{name} removed. Their RomM login is revoked."
            else:
                text = f"{name} removed. RomM was unreachable; revoked at a later sync."
            outcome = ("result", text)
        with self._lock:
            self._outcome = outcome

    def tick(self) -> bool:
        with self._lock:
            outcome, self._outcome = self._outcome, None
        if outcome is None:
            return False
        self.state, self.message = outcome
        self.choice = 0
        self.rows = self._load()
        self.index = min(self.index, max(0, len(self.rows) - 1))
        return True
